FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    QUILT_DATA_DIR=/data

WORKDIR /app
# ffmpeg is only needed for X1/H2/P2-series cameras (RTSP).
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg && rm -rf /var/lib/apt/lists/*
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY quilt3d ./quilt3d

RUN useradd --system --uid 1000 quilt && mkdir -p /data && chown quilt /data
USER quilt

VOLUME /data
EXPOSE 8000
CMD ["python", "-m", "quilt3d"]
