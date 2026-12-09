# Self-hosted GPU media server (replaces paid Google Veo)

One GPU instance you own runs three open models. There are no per-second or per-call fees:

| Job | Model | Licence | Notes |
|---|---|---|---|
| Voice | [VoxCPM2](https://github.com/OpenBMB/VoxCPM) | Apache-2.0 (code + weights) | 48 kHz, 30 languages incl. Hindi, one pinned narrator |
| AI footage | [Wan2.2-TI2V-5B](https://github.com/Wan-Video/Wan2.2) | Apache-2.0 | text- and image-to-video, 1280×704 / 704×1280, 24 fps, ~5 s per shot |
| Images | [FLUX.1-schnell](https://github.com/black-forest-labs/flux) | Apache-2.0 | 4-step stills (FLUX.1-dev is non-commercial, so not used) |

Considered and not used: **LTX-2.5**, which is 22B parameters with a ~66 GB download, and whose
licence needs a paid agreement above US$10M revenue. **ComfyUI** adds a second workflow system
that isn't needed for three fixed jobs.

**Only one model is in memory at a time.** The server unloads one model before loading another,
and runs one request at a time. The pipeline voices every scene before rendering any, so a
video swaps models once.

## Instance and cost (ap-south-1, on-demand; check current prices)

| Instance | GPU | Fit |
|---|---|---|
| `g6e.xlarge` (recommended) | L40S 48 GB | every model fully on the GPU |
| `g6.xlarge` / `g5.xlarge` | L4 / A10G 24 GB | works with CPU offload (`GPU_MEDIA_OFFLOAD=auto`), slower |

The instance is **stopped unless working**, so the bill is GPU minutes plus its disk (100 GB gp3,
about $8 a month). Wan2.2 is documented at under 9 minutes for a 5 s 720p shot on one consumer
GPU. With the default 30 steps on an L40S, expect a few minutes per shot. The storyboard uses AI
footage for at most `VIDEO_MAX_AI_SCENES` (default 3) scenes per video, and caches every shot by
its prompt.

## Set up (once)

1. Launch the instance in the worker's VPC from an **AWS Deep Learning Base GPU AMI (Ubuntu)**,
   which has the NVIDIA driver, Docker and the container toolkit. Use 100 GB gp3.
2. Security group: inbound TCP 8808 **only from the media worker's private IP**.
3. On the instance:
   ```bash
   git clone <this repo> && cd vyomquant-os-growth/infra/gpu-media
   echo "GPU_MEDIA_API_KEY=$(openssl rand -hex 24)" > .env      # keep this value
   docker compose up -d --build
   curl -s localhost:8808/health
   ```
   Optional: put a 10-20 s clean recording of your narrator, recorded with their consent, at
   `/data/narrator.wav` in the volume to clone that voice.
4. Stop the instance. From then on the worker starts it when needed.
5. In Growth OS, go to Setup → Self-hosted GPU and enter the URL `http://<private-ip>:8808`, the
   token and the instance id. Set Voice to `voxcpm` under Video and voice.
6. Give the media worker's IAM role `ec2:StartInstances` and `ec2:StopInstances` on that
   instance, plus `ec2:DescribeInstances`.

`growth_api/app/gpumedia.py` starts the instance when a stage needs it and waits for `/health`.
It records "last used" on every call, and stops the instance after `GPU_MEDIA_IDLE_MINUTES`
(default 10) idle. If the server can't be reached, voice falls back to edge-tts and AI footage
scenes fall back to motion-graphics cards. The video page says which was used.
