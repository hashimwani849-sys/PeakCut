# PeakCut: one image with the web server, the clip pipeline and ffmpeg.
FROM python:3.11-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg ca-certificates bzip2 fonts-noto-core fonts-noto-cjk fonts-noto-color-emoji \
 && rm -rf /var/lib/apt/lists/*
# yt-dlp needs a JavaScript runtime for YouTube
COPY --from=denoland/deno:bin /deno /usr/local/bin/deno

# Hugging Face Spaces runs as user 1000
RUN useradd -m -u 1000 user
ENV HOME=/home/user \
    PATH=/home/user/.local/bin:$PATH

WORKDIR /home/user/app

COPY --chown=user:user requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY --chown=user:user studio studio
COPY --chown=user:user web web
COPY --chown=user:user auto_uploader.py viral_hunter.py start_railway.sh ./
RUN chmod +x start_railway.sh

ENV PEAKCUT_DATA=/home/user/app/data \
    PEAKCUT_HOST=0.0.0.0 \
    PORT=7860 \
    PEAKCUT_TRUST_PROXY=1 \
    PEAKCUT_KEEP_SOURCE=0 \
    PEAKCUT_TIDY=1 \
    PYTHONUNBUFFERED=1

RUN mkdir -p /home/user/app/data && chown -R user:user /home/user
USER user

EXPOSE 7860
HEALTHCHECK --interval=30s --timeout=5s --start-period=120s CMD python -c "import os, urllib.request; p = os.environ.get('PEAKCUT_PORT') or os.environ.get('PORT') or '8765'; urllib.request.urlopen(f'http://127.0.0.1:{p}/healthz', timeout=4)"
CMD ["bash", "start_railway.sh"]
