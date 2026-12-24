# mp4

Paste a YouTube, TikTok, Facebook or Instagram link on an iPhone and save the video to Photos.

- `index.html`: the page, hosted on GitHub Pages.
- `server/server.py`: the download service (yt-dlp and ffmpeg). GitHub Pages cannot run code, so it runs on Render from `Dockerfile` and `render.yaml`.

## Service settings

| Variable | |
|---|---|
| `MP4_KEY` | secret key, at least 20 characters; without it a random key is written to `server/key.txt` |
| `HOST`, `PORT` | listening address, `127.0.0.1:8765` by default |
| `WORKERS` | downloads at the same time, 2 by default |
| `LIGHT` | `1` on a weak server: takes Facebook's smaller file instead of re-encoding |

## Setup link

```
https://chesendev.github.io/mp4/#s=<service address>&k=<key>
```

Open it once in Safari and choose Add to Home Screen. Do not post this link: whoever has it can use the service.

## Maintenance

Sites change often. When downloads start failing, redeploy the service without the build cache to get the newest yt-dlp.

## Run locally

Needs Python 3.10 or later, ffmpeg and Node.js.

```
python -m venv .venv
.venv/Scripts/python -m pip install -r server/requirements.txt
.venv/Scripts/python server/server.py
```
