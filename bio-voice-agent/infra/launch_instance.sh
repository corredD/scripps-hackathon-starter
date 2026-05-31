#!/usr/bin/env bash
# Launch a GPU instance for the self-hosted voice stack, in the hackathon VPC's
# public subnet, reachable over HTTPS from your IP. Requires the G/VT vCPU quota
# to be > 0 (check: aws service-quotas get-service-quota --service-code ec2 \
#   --quota-code L-DB2E81BA --region us-west-2 --profile $PROFILE).
#
# Usage: ./launch_instance.sh <your-aws-profile> [instance-type]
set -euo pipefail

PROFILE="${1:?usage: launch_instance.sh <aws-profile> [instance-type]}"
TYPE="${2:-g6e.xlarge}"     # L40S 48GB; ASR+TTS NIMs fit easily (brain is on Bedrock)
REGION="us-west-2"
VPC="vpc-0c7b131a02a1b3b85"
PUBLIC_SUBNET="subnet-0e1bdfbc00c6b98d6"   # PublicSubnet1A (from hackathon-aws skill)
INSTANCE_PROFILE="hackathon-ec2-profile"   # grants Bedrock + S3
SG_NAME="bio-voice-agent-sg"
EICE_SG="sg-09d5ef7889a26f56a"             # EC2 Instance Connect Endpoint SG (eice-0ecadad192e23f430, same VPC)
aws_p() { aws --profile "$PROFILE" --region "$REGION" "$@"; }

echo "==> Resolving a Deep Learning GPU AMI (NVIDIA driver + Docker preinstalled)"
AMI=$(aws_p ssm get-parameter --name \
  /aws/service/deeplearning/ami/x86_64/base-oss-nvidia-driver-gpu-ubuntu-22.04/latest/ami-id \
  --query 'Parameter.Value' --output text 2>/dev/null || true)
[ -z "$AMI" ] && { echo "Could not resolve DLAMI via SSM — set AMI manually (see AWS DLAMI release notes)."; exit 1; }
echo "    AMI: $AMI"

echo "==> Ensuring security group $SG_NAME (443/80 from your IP; 22 from the EICE endpoint)"
MYIP=$(curl -s https://checkip.amazonaws.com)/32
SG=$(aws_p ec2 describe-security-groups --filters "Name=group-name,Values=$SG_NAME" \
  --query 'SecurityGroups[0].GroupId' --output text 2>/dev/null)
if [ "$SG" = "None" ] || [ -z "$SG" ]; then
  SG=$(aws_p ec2 create-security-group --group-name "$SG_NAME" --vpc-id "$VPC" \
    --description "bio-voice-agent inbound HTTPS" --query 'GroupId' --output text)
  for PORT in 443 80; do
    aws_p ec2 authorize-security-group-ingress --group-id "$SG" \
      --protocol tcp --port "$PORT" --cidr "$MYIP" >/dev/null
  done
fi
# SSH (22) from the EC2 Instance Connect Endpoint's SG so EICE SSH works out of
# the box — the agent reaches the box's Qwen :8800 over an EICE-proxied `ssh -L`
# tunnel. Run every time (idempotent): ignore "rule already exists".
aws_p ec2 authorize-security-group-ingress --group-id "$SG" \
  --protocol tcp --port 22 --source-group "$EICE_SG" >/dev/null 2>&1 || true
echo "    SG: $SG  ($MYIP on 443,80; EICE SG $EICE_SG on 22)"

echo "==> Launching $TYPE"
IID=$(aws_p ec2 run-instances \
  --image-id "$AMI" --instance-type "$TYPE" \
  --subnet-id "$PUBLIC_SUBNET" --security-group-ids "$SG" \
  --associate-public-ip-address \
  --iam-instance-profile "Name=$INSTANCE_PROFILE" \
  --metadata-options HttpTokens=required \
  --block-device-mappings '[{"DeviceName":"/dev/sda1","Ebs":{"VolumeSize":150,"VolumeType":"gp3","DeleteOnTermination":true}}]' \
  --user-data file://"$(dirname "$0")/user-data.sh" \
  --tag-specifications 'ResourceType=instance,Tags=[{Key=Name,Value=bio-voice-agent}]' \
  --query 'Instances[0].InstanceId' --output text)
echo "    Instance: $IID"

aws_p ec2 wait instance-running --instance-ids "$IID"
PUBIP=$(aws_p ec2 describe-instances --instance-ids "$IID" \
  --query 'Reservations[0].Instances[0].PublicIpAddress' --output text)
cat <<EOF

Running. Instance: $IID   Public IP: $PUBIP
SG already allows EICE SSH (22 from $EICE_SG) — no manual rule needed.

Restore the cloned ("Art Olson") voice — gapless streaming fork:

  1. SSH in (EICE) AND forward Qwen's :8800 in one shot (send-ssh-public-key has a
     ~60s window, so run it right before ssh):
       aws ec2-instance-connect send-ssh-public-key --instance-id $IID \\
         --instance-os-user ubuntu --ssh-public-key file://~/.ssh/id_ed25519.pub \\
         --profile $PROFILE --region $REGION
       ssh -i ~/.ssh/id_ed25519 -N -L 8800:localhost:8800 ubuntu@$IID \\
         -o ProxyCommand="aws ec2-instance-connect open-tunnel --instance-id $IID \\
           --instance-connect-endpoint-id eice-0ecadad192e23f430 \\
           --profile $PROFILE --region $REGION"
     (open a 2nd EICE ssh WITHOUT -N -L to run step 2)

  2. On the box — pull the bundle (instance role has S3) + start the voice server:
       aws s3 cp s3://scrippsresearch-hackathon/voice-agent/voice-agent-deploy.tgz ~/v.tgz
       mkdir -p ~/voice && tar xzf ~/v.tgz -C ~/voice
       nohup bash ~/voice/qwen_stream_setup.sh > ~/qwen.log 2>&1 & disown
       tail -f ~/qwen.log        # wait for "[qwen] ready." (first compile warmup is several min)

  3. Back home (with the -L 8800 tunnel up), relaunch the agent:
       TTS_BACKEND=qwen QWEN_TTS_URL=http://localhost:8800 QWEN_TTS_TIMEOUT=60 FILLER_ENABLED=0 \\
         <relaunch agent/server.py on :8000>

Terminate when done (it's billing):
  aws ec2 terminate-instances --instance-ids $IID --profile $PROFILE --region $REGION
EOF
