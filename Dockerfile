FROM node:24-slim AS node

FROM python:3.13-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg && rm -rf /var/lib/apt/lists/*
# yt-dlp needs a JavaScript runtime for YouTube.
COPY --from=node /usr/local/bin/node /usr/local/bin/node
WORKDIR /app
COPY server/requirements.txt server/
RUN pip install --no-cache-dir -r server/requirements.txt
COPY index.html style.css ./
COPY fonts fonts
COPY server/app.py server/
RUN useradd --create-home app
USER app
ENV LIGHT=1 PYTHONUNBUFFERED=1
CMD ["sh", "-c", "exec uvicorn app:app --app-dir server --no-access-log --host 0.0.0.0 --port ${PORT:-8000}"]
