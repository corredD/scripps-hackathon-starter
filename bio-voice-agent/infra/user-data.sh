#!/bin/bash
# EC2 user-data: prep the GPU host and pull the repo. Runs once at first boot.
# The Deep Learning Base GPU AMI already ships NVIDIA drivers, Docker, and the
# NVIDIA container toolkit, so this is mostly a sanity check + clone.
set -eux

# Verify the GPU + container toolkit are present (DLAMI provides these).
nvidia-smi || true
docker info | grep -i nvidia || systemctl restart docker || true

# Clone the project so `docker compose up` is ready for the operator.
cd /home/ubuntu
sudo -u ubuntu git clone https://github.com/scripps-cbb/scripps-hackathon-starter.git || true

# Operator finishes interactively (needs NGC_API_KEY + DOMAIN in .env):
#   cd scripps-hackathon-starter/bio-voice-agent
#   cp .env.example .env && edit .env
#   echo "$NGC_API_KEY" | docker login nvcr.io --username '$oauthtoken' --password-stdin
#   docker compose up -d
