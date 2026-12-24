# mp4

Paste a YouTube, TikTok, Instagram or Facebook link on an iPhone and save the video or photos.

- `index.html`, `style.css`: the page, hosted on GitHub Pages.
- `server/app.py`: the service (FastAPI, yt-dlp, gallery-dl, ffmpeg), hosted on Render from `Dockerfile` and `render.yaml`.

TikTok and Facebook are fetched by the service itself. YouTube and Instagram refuse data centre addresses, so with `RAPIDAPI_KEY` set they go through the "Auto download all in one" API on RapidAPI. Without the key everything runs through yt-dlp, which works on a home connection.

| Variable | |
|---|---|
| `RAPIDAPI_KEY` | secret; set it only in the Render dashboard |
| `DAILY_CREDITS` | API credits the service may spend a day, 150 by default (YouTube 15, Instagram 2). Counted in memory, so a restart resets it |
| `LIGHT` | `1` on a weak server: avoids re-encoding |

The service has no login. Files are deleted once sent, unused ones after 15 minutes.

## Develop

```
python -m venv .venv
.venv/Scripts/python -m pip install -r server/requirements.txt
.venv/Scripts/python -m uvicorn app:app --app-dir server --port 8000
npx @tailwindcss/cli@4 -i style.src.css -o style.css --minify
```

Rebuild `style.css` after changing classes in `index.html`. When downloads start failing, redeploy on Render without the build cache to get the newest yt-dlp.
