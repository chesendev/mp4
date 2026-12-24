# mp4

Paste a TikTok, Instagram or Facebook link on an iPhone and save the video to Photos. YouTube works only when the service runs on a home connection; it refuses Render's servers.

- `index.html`: the page, hosted on GitHub Pages.
- `server/server.py`: the download service (yt-dlp and ffmpeg). GitHub Pages cannot run code, so it runs on Render from `Dockerfile` and `render.yaml`.

## Service settings

| Variable | |
|---|---|
| `HOST`, `PORT` | listening address, `127.0.0.1:8765` by default |
| `WORKERS` | downloads at the same time, 2 by default |
| `LIGHT` | `1` on a weak server: takes Facebook's smaller file instead of re-encoding |

## Use

Open https://chesendev.github.io/mp4/ in Safari and choose Add to Home Screen. The service has no login, so anyone who finds it can use it.

## Maintenance

Sites change often. When downloads start failing, redeploy the service without the build cache to get the newest yt-dlp.

## Run locally

Needs Python 3.10 or later, ffmpeg and Node.js.

```
python -m venv .venv
.venv/Scripts/python -m pip install -r server/requirements.txt
.venv/Scripts/python server/server.py
```
