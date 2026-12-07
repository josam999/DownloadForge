# DownloadForge

Paste a video link, pick a quality, get the file. Video or audio only, with the real size of every option shown before you choose.

Live app: **https://josam999.github.io/DownloadForge/**

<!-- keywords: youtube downloader, video downloader, audio extractor, mp3 converter, yt-dlp, pwa, javascript, fastapi, cloudflare worker, github pages -->

## What it does

- Reads a YouTube link and lists every available quality (144p up to 2160p) and every audio track.
- Shows the exact byte size of each option, straight from the video source.
- Joins video and sound on the server so the finished file plays anywhere, or converts the audio to MP3.
- Works on a phone: the page installs to the home screen and the download lands in the phone's Downloads.

## How it works

The chain has three parts, each doing the one job the others cannot:

1. **The page** (`index.html`, `manifest.webmanifest`, `sw.js`) is plain HTML, CSS and JavaScript, served by GitHub Pages. It only talks to the API and draws the result.
2. **The resolver** is a Cloudflare Worker (`downloadforge-resolver`). YouTube refuses the player API to datacenter addresses, and it refuses cross-origin calls from a browser, so the Worker is the one place that can ask YouTube for the format list. It answers with exact sizes and direct stream URLs, and it can also relay bytes.
3. **The engine** (`app.py`, `yt_inner.py`) is a FastAPI service on Render with ffmpeg. It pulls the chosen video and audio streams, muxes them, converts MP3 when asked, and serves the finished file. Finished files are deleted after an hour.

Streams are fetched in byte ranges. A single long request to the video CDN crawls at a couple of hundred kilobytes a second; ranged requests come back at tens of megabytes a second, which is the difference between a four minute download and a four second one.

## Running it yourself

The engine:

```bash
pip install -r requirements.txt
uvicorn app:app --host 0.0.0.0 --port 8000
```

`GET /api/info?url=<video url>` lists the formats, `POST /api/start` begins a job, `GET /api/job/<id>` reports progress, `GET /api/file/<id>` serves the finished file.

The resolver is a single Worker script: it proxies `youtubei/v1/player` with the Android VR client and streams `googlevideo` URLs through `/dl`. Point `YT_PROXY` at your own Worker if you deploy your own copy.

The page is static: open `index.html`, or set the `API` constant at the top of the script to your own engine URL.

## Honest limits

- **Speed depends on the CDN, not on the app.** Ranged fetches are fast, but a very large 2160p file still takes a while on a slow connection.
- **The engine sleeps.** Render's free instance spins down after 15 minutes idle and takes up to a minute to wake, so the first request after a pause is slow. Jobs live in memory: a restart loses a job that has not been downloaded yet.
- **One file at a time is realistic on the free tier.** The instance has 512 MB of memory; 2160p downloads are near that ceiling.
- **Sizes marked ≈ are calculated, not read.** MP3 sizes come from bitrate × duration. Video sizes are exact stream sizes plus the muxed audio.
- **YouTube only for now.** Other sites fall back to yt-dlp, but YouTube is the path that is tested end to end.
- **Nothing is stored.** Files are deleted from the server an hour after they are made, and there are no accounts, no history and no tracking.
- **Personal use.** Download what you have the right to download.

## Stack

JavaScript, HTML, CSS, a service worker and a web manifest on the front end; FastAPI, yt-dlp and ffmpeg on the back end; a Cloudflare Worker for the resolver; GitHub Pages and Render for hosting.

## Keywords

video downloader · YouTube video downloader · download in 1080p, 720p, 480p, 360p · audio only MP3 · yt-dlp · FastAPI · Cloudflare Worker · GitHub Pages · Render · installable PWA · تنزيل فيديو من يوتيوب

## More projects by the same developer

Everything here is free, runs in the browser or on your own machine, and is built by [josam999](https://github.com/josam999).

| Project | What it does | Try it |
| --- | --- | --- |
| **FrameForge** | Type a script, get a finished short video. One Go binary, runs on a phone in Termux. | [repo](https://github.com/josam999/frameforge) |
| **CVForge** | Free ATS-friendly CV builder: 24 templates, ATS score, job-ad keyword match, Word and PDF. | [live](https://josam999.github.io/cvforge/) |
| **FileForge** | Converts files inside the browser: PDF, Word, Excel, images, OCR, PDF tools. Nothing is uploaded. | [live](https://josam999.github.io/fileforge/) |
| **EngForge** | English course from zero to C2 for Arabic speakers, offline in the browser. | [live](https://josam999.github.io/EngForge/) |
| **FrenForge** | French course from zero to C2 for Arabic speakers, with recorded audio. | [live](https://josam999.github.io/FrenForge/) |
