FROM python:3.12-slim
WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
# boto3, for MEDIA_BACKEND=s3: renders are written to S3 by the media worker on another host, so
# the web host must read the same bucket to serve and publish them. Pure Python and ~15 MB
# installed -- the heavy parts (FFmpeg, edge-tts, the Gen AI SDK) stay in Dockerfile.worker.
RUN pip install --no-cache-dir "boto3>=1.34,<2"
COPY app ./app
EXPOSE 8080
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8080"]
