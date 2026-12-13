# The engine

`app.py` and `yt_inner.py` at the repository root are the engine: the FastAPI
service that resolves a link, pulls the streams, muxes them with ffmpeg and
serves the finished file. They are the same files the page's Worker calls.

The engine runs on three hosts, and all three build from this repository's
`main` branch:

| Host | Address | How it builds |
| --- | --- | --- |
| Render | `mediaforge-api-th5n.onrender.com` | Builds `main` directly: `pip install -r requirements.txt`, then `uvicorn app:app --host 0.0.0.0 --port $PORT`. Auto-deploys on every push to `main`. The service is still named `mediaforge-api` after the repository it was created with; the name is cosmetic and the hostname must stay as it is, because the Cloudflare Worker holds that address. |
| Reverhost | `mediaforge-standby-189d7bc1.easyhost.fun` | Uploaded build context, with `engine/Dockerfile` kept in the app's Build tab. The image downloads `app.py` and `yt_inner.py` from `main` at build time. |
| Reverhost | `mediaforge-third-8adada73.easyhost.fun` | Same as standby. |

`Dockerfile` in this folder is that Reverhost image, with the build commit
recorded in `GIT_SHA`. Paste it into an app's Build tab, or connect the app to
this repository and point it at this path.

## Checking what an engine is running

```bash
curl -s https://mediaforge-api-th5n.onrender.com/health
# {"ok":true,"ffmpeg":true,"code":"f24a60db2514"}
```

`code` is the commit the engine was built from: Render sets it on every deploy,
the Reverhost images write it at build time. An engine with no `code` was built
before that change and is behind `main`.

`/`, `/health`, `/docs` and `/openapi.json` are open. Every `/api` route needs
the shared key the Worker holds, so the engines cannot be used from outside the
page.
