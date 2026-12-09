# VoxCPM2 speech server (GPU). Built and run on the on-demand GPU instance, never on the web host
# or the media worker. See README.md.
FROM pytorch/pytorch:2.5.1-cuda12.4-cudnn9-runtime
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg libsndfile1 \
 && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir voxcpm soundfile "fastapi>=0.110" "uvicorn[standard]>=0.29"
WORKDIR /srv
COPY server.py .
ENV HF_HOME=/data/hf VOXCPM_DATA=/data
EXPOSE 8808
CMD ["uvicorn", "server:app", "--host", "0.0.0.0", "--port", "8808"]
