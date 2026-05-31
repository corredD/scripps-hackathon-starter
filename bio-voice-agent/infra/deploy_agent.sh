#!/usr/bin/env bash
# Temporary public demo: run the agent ON THE GPU BOX and expose it via a
# cloudflared quick tunnel (stable https/wss URL, no inbound ports to open).
# The agent reaches the local Qwen server at localhost:8800 (no SSH tunnel) and
# uses the EC2 instance role for AWS (Bedrock brain; Polly/Transcribe if granted).
#
# Run on the box:  bash deploy_agent.sh
set -euo pipefail
BUCKET="s3://scrippsresearch-hackathon/voice-agent"
cd ~

echo "==> pull + extract agent bundle"
aws s3 cp "$BUCKET/agent-deploy.tgz" ~/agent-deploy.tgz
rm -rf ~/agent-app && mkdir -p ~/agent-app && tar xzf ~/agent-deploy.tgz -C ~/agent-app

echo "==> venv + deps"
python3.10 -m venv ~/agent-venv 2>/dev/null || true
~/agent-venv/bin/pip install -q -U pip
~/agent-venv/bin/pip install -q boto3 fastapi "uvicorn[standard]" websockets strands-agents amazon-transcribe

echo "==> AWS perms probe (instance role)"
~/agent-venv/bin/python - <<'PY'
import boto3
s = boto3.Session(region_name="us-west-2")
try:
    print("  identity:", s.client("sts").get_caller_identity()["Arn"])
except Exception as e:
    print("  identity FAIL:", e)
for svc, call in [
    ("polly", lambda c: c.synthesize_speech(Text="hi", VoiceId="Ruth", Engine="neural", OutputFormat="mp3")),
    ("transcribe", lambda c: c.list_vocabularies(MaxResults=1)),
]:
    try:
        call(s.client(svc)); print(f"  {svc}: OK")
    except Exception as e:
        print(f"  {svc}: FAIL {type(e).__name__}: {str(e)[:90]}")
PY

echo "==> run agent (instance role; cloned voice via local Qwen :8800)"
pkill -f "agent-app/agent/server.py" 2>/dev/null || true
cd ~/agent-app/agent
AWS_REGION=us-west-2 TTS_BACKEND=qwen QWEN_TTS_URL=http://localhost:8800 \
  QWEN_TTS_TIMEOUT=60 FILLER_ENABLED=0 \
  nohup ~/agent-venv/bin/python server.py --port 8000 > ~/agent.log 2>&1 & disown
sleep 8
echo -n "  agent health: "; curl -s --max-time 5 localhost:8000/health || echo "(not up — see ~/agent.log)"; echo

echo "==> cloudflared quick tunnel (stable https/wss URL, no open ports)"
[ -x ~/cloudflared ] || { wget -q https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64 -O ~/cloudflared && chmod +x ~/cloudflared; }
pkill -f "cloudflared tunnel" 2>/dev/null || true
nohup ~/cloudflared tunnel --url http://localhost:8000 > ~/cloudflared.log 2>&1 & disown
URL=""
for i in $(seq 1 30); do
  URL=$(grep -oE "https://[a-z0-9-]+\.trycloudflare\.com" ~/cloudflared.log | head -1)
  [ -n "$URL" ] && break
  sleep 2
done
echo "=================================================================="
echo "  AGENT PUBLIC URL : ${URL:-<not found — check ~/cloudflared.log>}"
echo "  PLAYGROUND PARAM : ?agent=${URL/https/wss}/chat"
echo "=================================================================="
