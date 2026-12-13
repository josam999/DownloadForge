# DownloadForge

Paste a video link, pick a quality, get the file. Video or audio only, with the real size of every option shown before you choose.

Live app: **https://josam999.github.io/DownloadForge/**

## What it does

- Reads a link from YouTube, Instagram, TikTok, Facebook, X, Twitch clips or SoundCloud and lists the renditions that link really offers, with the byte size of each one where the source gives one.
- Offers 360p, 480p, 1080p and 2160p (4K), limited to what the source can actually reach: nothing above the source's own best, because an upscaled file adds no detail and only makes a bigger, slower download. When the source ships a file at one of those heights you get that file with its exact size. The source's own best rendition always appears even when its height is not one of the four, so a 720p source shows 720p exact. A standard height that is missing below the source's best is a converted rendition, labelled "converted", with no size until the file is made.
- Joins video and sound on the server so the finished file plays anywhere, or converts the audio to MP3.
- Installable on a phone and on a desktop: the browser's own install prompt is offered in the page, and the Download button hands the file to the browser's download manager, so the transfer and its progress notification come from Chrome rather than from the page.

## How it works

The chain has three parts, each doing the one job the others cannot:

1. **The page** (`index.html`, `manifest.webmanifest`, `sw.js`) is plain HTML, CSS and JavaScript, served by GitHub Pages. It draws the result and holds no secrets.
2. **The resolver** is a Cloudflare Worker (`downloadforge-resolver`). YouTube refuses the player API to datacenter addresses, and it refuses cross-origin calls from a browser, so the Worker is the one place that can ask YouTube for the format list. It answers with exact sizes and direct stream URLs, it can relay bytes, and it is also the only caller allowed to talk to the engine.
3. **The engine** (`app.py`, `yt_inner.py`) is a FastAPI service on Render with ffmpeg. It pulls the chosen video and audio streams, muxes them, converts MP3 when asked, and serves the finished file. Finished files are deleted after an hour. Every engine answers `/health` with the commit it was built from (`code`), so a host running older code says so in one request instead of looking identical to the others: the version string is written by hand and cannot tell a rebuilt engine from a stale one.

Streams are fetched in byte ranges. A single long request to the video CDN crawls at a couple of hundred kilobytes a second; ranged requests come back at tens of megabytes a second, which is the difference between a four minute download and a four second one.

The engine is not publicly usable. Every `/api` call must carry a key that only the Worker holds, the Worker only answers requests whose origin is the page, and requests are rate limited per address. The one exception is the finished file: a browser's download manager cannot attach headers, so `/api/file/<job id>` is open to whoever holds the random 32-character id, and that file is deleted an hour after it is made.

## Where it runs

The page and the engine are in this one repository.

| Piece | Files | Runs on |
| --- | --- | --- |
| Page | `index.html`, `about.html`, `manifest.webmanifest`, `sw.js`, the icons | GitHub Pages, built from the `gh-pages` branch |
| Engine | `app.py`, `yt_inner.py`, `requirements.txt`, `Procfile`, `engine/` | three hosts behind the Worker: Render, plus two Reverhost apps |
| Resolver | the Cloudflare Worker `downloadforge-edge` | Cloudflare, configured in its own dashboard |

All three engines build from this repository's `main` branch. Render builds
`main` itself and redeploys on every push; the two Reverhost apps run
`engine/Dockerfile`, which downloads the engine files from `main` at build time.
`engine/README.md` holds each host's address and build settings.

To see which commit an engine is running, ask it:

```bash
curl -s https://mediaforge-api-th5n.onrender.com/health
# {"ok":true,"ffmpeg":true,"code":"f24a60db2514"}
```

The `mediaforge-api` repository was the engine's first home on 7 December 2026
and `downloadforge-standby3` was a Dockerfile-only mirror; neither is built by
any host any more, and the engine lives here.

## Running it yourself

The engine:

```bash
pip install -r requirements.txt
uvicorn app:app --host 0.0.0.0 --port 8000
```

`GET /api/info?url=` lists the formats, `POST /api/start` begins a job, `GET /api/job/` reports progress, `GET /api/file/` serves the finished file. Set `API_KEY` to the shared key and `ALLOWED_ORIGINS` to your own page origin.

The resolver is a single Worker script: it proxies `youtubei/v1/player` with several clients and streams `googlevideo` URLs through `/dl`. It also proxies `/api/*` to the engine with the shared key.

The page is static: open `index.html`, or change the `API` constant (the Worker) and the `ENGINE` constant (the engine) at the top of the script.

## Honest limits

- **These sites work today:** YouTube, Instagram, TikTok, Facebook, X, Twitch clips, and SoundCloud (audio only).
- **These do not work, and say so:** Vimeo and Reddit need an account login; Dailymotion's CDN refuses anything that is not their own player; Threads and Pinterest serve video only to signed-in sessions. Snapchat Spotlight has not been tested. Each of them answers with one plain sentence instead of a broken button.
- **Speed depends on the CDN, not on the app.** Ranged fetches are fast, but a very large 2160p file still takes a while on a slow connection.
- **Converted renditions are slow.** They are made by ffmpeg on a free instance: a 38-second clip takes about four minutes to reach 360p. Sizes the source already has are fast.
- **The engine sleeps.** Render's free instance spins down after 15 minutes idle and takes up to a minute to wake, so the first request after a pause is slow. Jobs live in memory: a restart loses a job that has not been downloaded yet, and the page says so and offers a retry.
- **One file at a time is realistic on the free tier.** The instance has 512 MB of memory; 2160p downloads are near that ceiling.
- **A size on a chip is the real byte count.** Exact sizes come from the source stream, and the downloaded file matches them byte for byte. MP3 sizes are calculated from a fixed bitrate and duration, so they carry a ≈.
- **Converted renditions show no size until they are made.** Their real size depends on what the encoder produces, so the page says "size set when it converts" and shows the measured size when the job is ready.
- **The phone path is checked, not proven.** It has been run end to end in a 390-pixel-wide browser session against the live file endpoint, but not yet on a physical phone.
- **Nothing is stored.** Files are deleted from the server an hour after they are made, and there are no accounts, no history and no tracking.
- **Personal use.** Download what you have the right to download.
