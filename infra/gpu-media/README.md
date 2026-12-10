# Self-hosted GPU media (launch-per-batch, deletes itself)

No GPU runs 24/7, and the only paid API in the video pipeline is Grok. When a video needs GPU
work, the media worker **creates** a GPU instance. Every waiting video uses it. When it has
been idle for 3 minutes it **deletes itself**.

| Job | Model | Licence |
|---|---|---|
| Voice | [VoxCPM2](https://github.com/OpenBMB/VoxCPM) | Apache-2.0 |
| AI footage | [Wan2.2-TI2V-5B](https://github.com/Wan-Video/Wan2.2), started from a FLUX keyframe | Apache-2.0 |
| Keyframes / images | [FLUX.1-schnell](https://github.com/black-forest-labs/flux) | Apache-2.0 |
| Music (opt-in) | [ACE-Step 1.5](https://github.com/ACE-Step/ACE-Step-1.5) | code MIT; check the weights' licence on its model card before switching it on |

The server is `growth_api/app/data/gpu_media_server.py`, and the launcher is
`growth_api/app/gpumedia.py`. The full list of engines, including those considered and not
used, is on the Video engines page (`/admin/video/engines`).

## Lifecycle

1. A stage needs the GPU and no server is answering. The worker launches an instance:
   - spot first, then on-demand;
   - the smallest type that fits: `g4dn.xlarge` (T4) for voice only, `g6.xlarge` (L4 24 GB)
     when the video has AI footage or music;
   - shutdown behaviour **terminate**, and the root disk is deleted with the instance.
2. The boot script runs on the AWS Deep Learning GPU AMI, which already has PyTorch:
   - it installs a few Python packages, using a pip cache kept in S3;
   - it restores models from `s3://<media bucket>/gpu-media/hf`;
   - it starts the server.
   The first launch downloads the models from Hugging Face and saves them to S3. Later
   launches restore them from S3, in the same region, in a minute or two.
3. Work is done one model at a time, in the order voice → keyframes → video → music.
4. After 3 idle minutes (`GPU_MEDIA_IDLE_MINUTES`) the server saves any new models to S3 and
   powers off, which deletes the instance. Two backstops:
   - a hard power-off at `GPU_MEDIA_MAX_HOURS` (3);
   - the worker's sweep terminates any tagged instance that has gone quiet.

## Cost (ap-south-1, Dec 2026)

| | on-demand | spot |
|---|---|---|
| g4dn.xlarge (voice) | $0.58/h | ~$0.38/h |
| g6.xlarge (voice + footage) | $0.97/h | ~$0.42/h |

Always-on cost is only the S3 model cache, about 60 GB, roughly $1.5 a month. The rest is per
video:
- **10-minute video, voice only:** about $0.10.
- **With 3 AI shots:** about $0.30–0.60.

## AWS pieces (already created)

- Role and instance profile `vyomquant-gpu-media`: read/write on `s3://<media bucket>/gpu-media/*`
  only, plus SSM for debugging.
- Security group `sg-08483bf81780fcfbc`: TCP 8808 from the media worker's security group only.
- Worker role policy `gpu-media-launch`: allowed to
  - run tagged `g4dn/g5/g6/g6e` instances;
  - terminate only instances tagged `Project=vyomquant-gpu-media`;
  - pass the GPU role.
- Spot quota: the account's "All G and VT Spot Instance Requests" quota was 0. An increase to 8
  vCPUs was requested. Until AWS approves it, launches fall back to on-demand automatically.

## Settings (Setup → Self-hosted GPU)

Launch a GPU only when needed: on. Security group: `sg-08483bf81780fcfbc`. Subnets: the three
subnets of the worker's VPC. Then set Voice to `voxcpm`, and turn on AI footage, and music if
you want it.

## Fallback region (us-east-1)

ap-south-1 can run out of GPUs entirely (December 2026: every g4dn/g5/g6/g6e size refused in
every zone, spot and on-demand, for hours). The launcher then tries a second region:

| | ap-south-1 (home) | us-east-1 (fallback) |
|---|---|---|
| VPC | `vpc-083ef926dc9c1f16c` 172.31.0.0/16 (worker) | `vpc-00806896178720543` 10.77.0.0/16 |
| Peering | `pcx-00675dd75095a6a58`, routes both ways | |
| Subnets | `GPU_MEDIA_SUBNET_IDS` | `subnet-076e18062cf6a417c,subnet-07859728c12cf79ad,subnet-0cf303cd65a472475,subnet-0fdc7181c3add904d` (1a–1d, public, S3 gateway endpoint) |
| Security group | `sg-08483bf81780fcfbc` | `sg-0b9d69ed530e9d48c`: tcp 8808 from 172.31.0.0/16 only |
| Model cache | `s3://vyomquant-growth-media-947018/gpu-media` | `s3://vyomquant-gpu-media-use1-947018/gpu-media` (a copy, ~80 GB) |

Settings (Setup → Self-hosted GPU): `GPU_MEDIA_FALLBACK_REGION=us-east-1`,
`GPU_MEDIA_FALLBACK_SUBNET_IDS`, `GPU_MEDIA_FALLBACK_SECURITY_GROUP`,
`GPU_MEDIA_FALLBACK_BUCKET=vyomquant-gpu-media-use1-947018`.

IAM: `vyomquant-growth-ec2/gpu-media-launch` allows RunInstances in both regions (same tag and
type conditions) and both cache buckets; `vyomquant-gpu-media/model-cache` reads/writes both.
Quotas in us-east-1: on-demand G 32 vCPU; spot G requested (8 vCPU).

New models land in the home cache first. To refresh the copy:
`aws s3 sync s3://vyomquant-growth-media-947018/gpu-media/hf s3://vyomquant-gpu-media-use1-947018/gpu-media/hf --source-region ap-south-1 --region us-east-1`
