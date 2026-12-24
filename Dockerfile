FROM node:24-slim AS node

FROM python:3.13-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg && rm -rf /var/lib/apt/lists/*
# yt-dlp needs a JavaScript runtime for YouTube.
COPY --from=node /usr/local/bin/node /usr/local/bin/node
WORKDIR /app
COPY server/requirements.txt server/
RUN pip install --no-cache-dir -r server/requirements.txt
COPY index.html ./
COPY server/server.py server/
RUN useradd --create-home app
USER app
ENV HOST=0.0.0.0 WORKERS=1 LIGHT=1 PYTHONUNBUFFERED=1
CMD ["python", "server/server.py"]
