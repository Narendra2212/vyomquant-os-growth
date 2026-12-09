# VoxCPM2 voice server (on-demand GPU)

VoxCPM2 (OpenBMB) is the narration voice for the storyboard video engine: 2B parameters, 48 kHz,
30 languages including English and Hindi, Apache-2.0 for code **and** weights (commercial use
allowed). It needs a CUDA GPU with about 8 GB of memory, so it cannot run on the media worker
(2 ARM cores, 3.8 GB). It runs here, on its own GPU instance, which is **stopped except while a
video is being voiced**.

## Cost

| | |
|---|---|
| Instance | `g4dn.xlarge` (NVIDIA T4 16 GB), ap-south-1, ~$0.58/h on-demand |
| Stopped | only the disk: 60 GB gp3 ≈ $5/month |
| Per video | boot ~2-4 min + synthesis ~1-2x the narration length + 10 min idle tail before the sweep stops it. A 1-minute video ≈ 15 min of GPU ≈ **$0.15**; videos voiced back to back share one boot. |
| Reuse | every scene's voice is cached by its text: re-making a video after editing one scene voices that scene only. |

edge-tts stays the free default and the automatic fallback.

## Set up (once)

1. Launch `g4dn.xlarge` in the worker's VPC from an **AWS Deep Learning Base GPU AMI (Ubuntu)**
   (it has the NVIDIA driver, Docker and the NVIDIA container toolkit), 60 GB gp3.
2. Security group: inbound TCP 8808 **only from the media worker's private IP**. No public port.
3. On the instance:
   ```bash
   git clone <this repo> && cd vyomquant-os-growth/infra/voxcpm
   echo "VOXCPM_API_KEY=$(openssl rand -hex 24)" > .env    # keep this value
   docker compose up -d --build
   curl -s localhost:8808/health                           # {"ok": true, ...} once loaded
   ```
   Optional: put a 10-20 s clean recording of your narrator at `/data/narrator.wav` inside the
   volume to clone that voice; otherwise one is designed from `VOXCPM_VOICE_PROMPT` on first use
   and reused for every video.
4. Stop the instance. From now on the worker starts it when needed.
5. In Growth OS → Setup → Video and voice:
   - Voice: `voxcpm`
   - VoxCPM server URL: `http://<private-ip>:8808`
   - VoxCPM server token: the `VOXCPM_API_KEY` above
   - VoxCPM GPU instance id: `i-…`
6. Give the media worker's IAM role `ec2:StartInstances`, `ec2:StopInstances` on that instance and
   `ec2:DescribeInstances`.

## How it runs

`growth_api/app/voxcpm.py`: the voiceover stage calls `/health`; if it does not answer, it starts
the instance and waits (up to `VOXCPM_BOOT_SECONDS`, default 480). Each scene is one
`POST /v1/audio/speech`. Every call records "last used"; the `voxcpm.sweep_idle` sweep stops the
instance after `VOXCPM_IDLE_MINUTES` (default 10) without a call. If the server cannot be reached,
the scene is voiced with edge-tts and the video page says so.
