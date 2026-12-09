# Self-hosted GPU media server (VoxCPM2 voice, Wan 2.2 video, FLUX.1-schnell images). Built and
# run on the on-demand GPU instance only. See README.md.
FROM pytorch/pytorch:2.5.1-cuda12.4-cudnn9-runtime
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg libsndfile1 \
 && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir voxcpm soundfile "diffusers>=0.35" "transformers>=4.51" \
      accelerate sentencepiece ftfy imageio imageio-ffmpeg pillow \
      "fastapi>=0.110" "uvicorn[standard]>=0.29"
WORKDIR /srv
COPY server.py .
ENV HF_HOME=/data/hf GPU_MEDIA_DATA=/data
EXPOSE 8808
CMD ["uvicorn", "server:app", "--host", "0.0.0.0", "--port", "8808"]
