"""MediaForge engine: inspect a video link, then prepare video/audio files.

Runs yt-dlp + ffmpeg behind a small HTTP API used by the MediaForge web app.
Every size the API reports comes from the exact streams it will download.
"""
import ipaddress
import json
import os
import re
import shutil
import subprocess
import threading
import time
import secrets
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse
import urllib.error
import urllib.parse
import urllib.request

from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi import Request
from fastapi.responses import FileResponse, JSONResponse
import yt_dlp
import yt_inner

APP_VERSION = "2.1.1"


def code_id(*extra_paths: Path) -> str:
    """Which code this process is running.

    The version string above changes by hand, so it cannot tell a rebuilt engine from a
    stale one: on 12 Dec two standby engines looked identical to the primary and the only
    way to judge them was a route-by-route probe. Render sets RENDER_GIT_COMMIT on every
    deploy; the standby images write GIT_SHA at build time from the commit they fetched.
    Either way /health and / answer with the commit, so drift is one request to see.
    """
    for name in ("RENDER_GIT_COMMIT", "GIT_COMMIT", "SOURCE_VERSION"):
        value = (os.environ.get(name) or "").strip()
        if value:
            return value[:12]
    for path in (*extra_paths, Path(__file__).with_name("GIT_SHA"), Path("/app/GIT_SHA")):
        try:
            value = path.read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if value:
            return value.split()[0][:12]
    return "unknown"


CODE_ID = code_id()
WORK = Path(os.environ.get("MEDIAFORGE_WORK", "/tmp/mediaforge"))
WORK.mkdir(parents=True, exist_ok=True)

MAX_DURATION_S = 4 * 3600            # 4 hours
MAX_BYTES = 1_400 * 1024 * 1024      # ~1.4 GB
JOB_TTL_S = 3600                     # finished files live one hour
# A free instance holds every finished file for that hour, so one person looping the app
# could fill the disk. Twelve files at the sizes this app actually produces (tens to a
# couple of hundred MB) is well under a gigabyte; the byte ceiling is the real guard and
# the count stops a run of tiny files from holding twelve slots for an hour each.
MAX_RETAINED_JOBS = 12
MAX_RETAINED_BYTES = 2 * 1024 * 1024 * 1024

app = FastAPI(title="MediaForge engine", version=APP_VERSION)
ORIGINS = [o.strip() for o in os.environ.get(
    "ALLOWED_ORIGINS",
    "https://josam999.github.io,http://localhost:8000,http://127.0.0.1:8000").split(",") if o.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=ORIGINS,
    allow_methods=["GET", "POST", "OPTIONS"],
    # x-df-token makes every poll a non-simple request, so the browser asks with an
    # OPTIONS preflight first and refuses the poll if this list does not name the
    # header. Leaving it out broke every poll while /api/start kept working.
    allow_headers=["Content-Type", "Range", "X-DF-Key", "X-DF-Token"],
    expose_headers=["Content-Disposition"],
    max_age=86400,
)

API_KEY = os.environ.get("API_KEY", "").strip()
OPEN_PATHS = ("/", "/health", "/docs", "/openapi.json")
RATE: Dict[str, List[float]] = {}
RATE_LOCK = threading.Lock()


def _client_ip(request) -> str:
    fwd = request.headers.get("x-forwarded-for") or ""
    return (fwd.split(",")[0].strip() or (request.client.host if request.client else "?"))


def _rate_ok(request, bucket: str, limit: int, window: int = 600) -> bool:
    key = bucket + ":" + _client_ip(request)
    now = time.time()
    with RATE_LOCK:
        hits = [t for t in RATE.get(key, []) if now - t < window]
        if len(hits) >= limit:
            RATE[key] = hits
            return False
        hits.append(now)
        RATE[key] = hits
        if len(RATE) > 5000:
            for k in [k for k, v in RATE.items() if not v or now - v[-1] > window]:
                RATE.pop(k, None)
    return True


@app.middleware("http")
async def guard(request, call_next):
    path = request.url.path
    if request.method == "OPTIONS" or path.startswith("/api/file/") or path in OPEN_PATHS:
        return await call_next(request)
    if API_KEY:
        if (request.headers.get("x-df-key") or "") != API_KEY:
            return JSONResponse({"detail": "This server is private. Use the app page."}, status_code=401)
    if path.startswith("/api/start"):
        ok, limit, msg = _rate_ok(request, "start", 12), 12, "Too many downloads started from here. Wait a few minutes and try again."
    elif path.startswith("/api/job/"):
        ok, limit, msg = _rate_ok(request, "job", 600), 600, "Too many requests. Slow down for a minute."
    else:
        ok, limit, msg = _rate_ok(request, "info", 60), 60, "Too many link lookups from here. Wait a few minutes."
    if not ok:
        return JSONResponse({"detail": msg}, status_code=429)
    return await call_next(request)


# ---------------------------------------------------------------- helpers
def ffmpeg_dir() -> Optional[str]:
    explicit = os.environ.get("FFMPEG_DIR")
    if explicit and Path(explicit, "ffmpeg").exists():
        return explicit
    found = shutil.which("ffmpeg")
    if found:
        return str(Path(found).parent)
    try:  # imageio-ffmpeg ships a static build
        import imageio_ffmpeg

        return str(Path(imageio_ffmpeg.get_ffmpeg_exe()).parent)
    except Exception:
        return None


FFMPEG = ffmpeg_dir()


def base_opts() -> Dict[str, Any]:
    opts: Dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "nocheckcertificate": True,
        "retries": 3,
        "socket_timeout": 30,
        "geo_bypass": True,
        # one connection to YouTube sits around 1 MB/s; several fragment streams
        # fill the pipe instead of waiting on each other
        "concurrent_fragment_downloads": 4,
    }
    if FFMPEG:
        opts["ffmpeg_location"] = FFMPEG
    return opts


CLIENTS = [None, "android_vr", "tv", "ios", "mweb"]


def extract_any(url: str, extra: Optional[Dict[str, Any]] = None,
                download: bool = False) -> Tuple[Dict[str, Any], Optional[str]]:
    """Extract info, retrying with other YouTube clients when one is refused."""
    last: Optional[Exception] = None
    for client in CLIENTS:
        opts = base_opts()
        if extra:
            opts.update(extra)
        if client:
            opts["extractor_args"] = {"youtube": {"player_client": [client]}}
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=False)
            if info.get("entries"):
                info = info["entries"][0]
            if info.get("formats"):
                return info, client
            last = RuntimeError("no formats returned")
        except Exception as exc:  # noqa: BLE001
            last = exc
    if last:
        raise last
    raise RuntimeError("That link could not be read. Try a different link.")


ALLOWED_HOSTS = (
    "youtube.com", "youtu.be", "m.youtube.com", "music.youtube.com",
    "instagram.com", "tiktok.com", "vm.tiktok.com",
    "facebook.com", "fb.watch", "fb.com",
    "x.com", "twitter.com", "t.co",
    "threads.net", "threads.com", "pinterest.com", "pin.it",
    "snapchat.com", "vimeo.com", "soundcloud.com", "dailymotion.com",
    "dai.ly", "twitch.tv", "reddit.com", "redd.it",
)


def host_allowed(host: str) -> bool:
    """Only the platforms we actually support. No IP literals, no local names."""
    host = (host or "").lower().strip(".")
    if not host or host == "localhost":
        return False
    try:
        ipaddress.ip_address(host)
        return False
    except ValueError:
        pass
    if host.endswith(".local") or host.endswith(".internal") or host.endswith(".localhost"):
        return False
    for dom in ALLOWED_HOSTS:
        if host == dom or host.endswith("." + dom):
            return True
    return False


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def redirect_checked(url: str) -> str:
    """Follow the redirect chain one hop at a time and refuse a hop that leaves the
    supported hosts. yt-dlp follows redirects on its own, so without this a supported
    host with an open redirect (a share link, a tracking link) could make the server
    fetch an address of someone else's choosing. A host that answers without a
    redirect, or refuses a HEAD, is left exactly as it was."""
    cur = url
    opener = urllib.request.build_opener(_NoRedirect)
    for _ in range(6):
        try:
            req = urllib.request.Request(cur, method="HEAD",
                                         headers={"User-Agent": "Mozilla/5.0 (compatible; MediaForge)"})
            # three seconds, not twelve: the worker in front gives a backend two seconds before
            # it moves on, so a slow HEAD here would hold that window open and the person would
            # see "the operation was aborted" instead of a clean refusal. Failing fast leaves
            # the decision to the engine, which is where it belongs.
            opener.open(req, timeout=3)
            return cur
        except urllib.error.HTTPError as exc:
            loc = exc.headers.get("Location") if exc.headers else None
            if not loc:
                return cur
        except HTTPException:
            raise
        except Exception:  # noqa: BLE001  no HEAD support: leave the url to yt-dlp
            return cur
        nxt = urllib.parse.urljoin(cur, loc)
        host = (urlparse(nxt).hostname or "").lower()
        if not host_allowed(host):
            raise HTTPException(status_code=400,
                                detail="That link redirects to a site this app does not support.")
        cur = nxt
    return cur


def clean_url(url: str) -> str:
    """Validate a user-supplied link: http(s) only, allowlisted platform only."""
    url = (url or "").strip()
    if not url:
        raise HTTPException(status_code=400, detail="Paste a link first.")
    if len(url) > 2000:
        raise HTTPException(status_code=400, detail="That link is too long.")
    # a paste from a chat app can carry a line break or a stray space; the host
    # check would only see the first line, and yt-dlp then fails with something
    # the reader cannot act on
    if re.search(r"[\s\x00-\x1f\x7f]", url):
        raise HTTPException(status_code=400,
                            detail="That link has a space or a line break in it. Paste it as one line.")
    if not re.match(r"^https?://", url, re.I):
        url = "https://" + url.lstrip("/")
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise HTTPException(status_code=400, detail="That does not look like a link.")
    host = (parsed.hostname or "").lower()
    if not host_allowed(host):
        raise HTTPException(status_code=400,
                            detail="That site is not supported. Paste a YouTube, Instagram, "
                                   "TikTok, Facebook, X, Twitch or SoundCloud link.")
    return redirect_checked(url)


def ytdlp_message(exc: Exception) -> str:
    """One readable English sentence, whatever yt-dlp threw."""
    msg = re.sub(r"\x1b\[[0-9;]*m", "", str(exc))
    low = msg.lower()
    if "sign in to confirm" in low or "not a bot" in low:
        return "The site refused the server's request as automated traffic. Try again in a little while."
    if "unsupported url" in low or "no suitable extractor" in low:
        return "That link is not supported yet."
    if "logged-in" in low or "logged in" in low or "authentication is required" in low \
            or "cookies-from-browser" in low or "login required" in low:
        return "That link needs an account login, and DownloadForge never signs in anywhere. A link that plays for anyone works better."
    if "no video formats found" in low:
        return "The site gave the server nothing to download for that link. A link that plays for anyone works better."
    if "impersonat" in low:
        return "The site blocked the server's request. Try again in a little while."
    if "private video" in low or "unavailable" in low or "removed" in low or "404" in low:
        return "That content is not available (private, deleted, or blocked in the server's country)."
    if "age" in low and "confirm" in low:
        return "That content needs a sign-in to confirm age."
    if "duration" in low or "too long" in low:
        return "That video is longer than the 4-hour limit."
    return "That link could not be read. Try a different link."


def resolve(ydl: "yt_dlp.YoutubeDL", info: Dict[str, Any], fmt: str) -> List[Dict[str, Any]]:
    """Run yt-dlp's own selector so the size matches the eventual download."""
    try:
        selector = ydl.build_format_selector(fmt)
        ctx = {"formats": info.get("formats") or [], "has_merged_format": True,
               "incomplete_formats": False}
        return list(selector(ctx))
    except Exception:
        return []


def size_of(formats: List[Dict[str, Any]]) -> Tuple[Optional[int], bool]:
    total = 0
    known = True
    for f in formats:
        s = f.get("filesize") or f.get("filesize_approx")
        if s:
            total += int(s)
        else:
            known = False
    return (total or None, known)


def video_selector(height: int, prefer_h264: bool) -> str:
    """A ready-made combined file at the exact height first, so those downloads need
    no merge step at all; otherwise the separate picture and sound streams, unchanged."""
    if prefer_h264:
        return (f"b[height={height}][vcodec^=avc1]/"
                f"bv*[height<={height}][vcodec^=avc1]+ba[ext=m4a]/"
                f"bv*[height<={height}][vcodec^=avc1]+ba")
    return (f"b[height={height}][ext=mp4]/"
            f"bv*[height<={height}][ext=mp4]+ba[ext=m4a]/"
            f"bv*[height<={height}]+ba/"
            f"b[height<={height}]/b")


def best_audio_format(info) -> Optional[str]:
    best = None
    for f in (info.get("formats") or []):
        if f.get("acodec") in (None, "none") or f.get("vcodec") not in (None, "none"):
            continue
        if not f.get("format_id"):
            continue
        key = (1 if f.get("ext") == "m4a" else 0, f.get("abr") or 0)
        if best is None or key > best[0]:
            best = (key, f)
    return best[1]["format_id"] if best else None


GEN_HEIGHTS = (720, 480, 360)
GEN_KBPS = {720: 2000, 480: 1200, 360: 800}


def ffmpeg_progress(job_id: str, args: List[str], total_s: float = 0.0,
                    start_pct: float = 95.0, end_pct: float = 99.0,
                    timeout_s: float = 1800.0, stage: Optional[str] = None) -> None:
    """Run ffmpeg and turn its own progress reports into job progress."""
    cmd = [FFMPEG + "/ffmpeg", "-y", "-loglevel", "error", "-nostats",
           "-progress", "pipe:1", *args]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    began = time.time()
    last = start_pct
    try:
        if proc.stdout is not None:
            for line in proc.stdout:
                line = line.strip()
                if not line.startswith("out_time_ms=") or not total_s:
                    continue
                try:
                    done = int(line.split("=", 1)[1]) / 1_000_000.0
                except ValueError:
                    continue
                frac = max(0.0, min(1.0, done / total_s))
                last = max(last, round(start_pct + frac * (end_pct - start_pct), 1))
                patch: Dict[str, Any] = {"progress": last}
                if frac >= 0.02:
                    # time left, measured against the work already done
                    patch["eta"] = max(1, int(round((time.time() - began) * (1.0 - frac) / frac)))
                if stage:
                    patch["stage"] = stage
                _set(job_id, **patch)
        try:
            proc.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            proc.kill()
            raise RuntimeError("That step took too long on the free server. "
                               "Try a smaller quality.")
    finally:
        if proc.poll() is None:
            proc.kill()
    if proc.returncode != 0:
        try:
            err = (proc.stderr.read() or "") if proc.stderr else ""
        except Exception:  # noqa: BLE001
            err = ""
        raise RuntimeError("ffmpeg failed: " + err.strip()[:200])


DUR_RE = re.compile(r"Duration:\s*(\d+):(\d{2}):(\d{2}(?:\.\d+)?)")


def media_duration(path: Path) -> float:
    """The file's own length, read from the file itself.

    Some sources (Instagram among them) report no duration at all, and with no
    length the conversion cannot say how far along it is. The downloaded file
    always knows, so read it there.
    """
    if not FFMPEG:
        return 0.0
    probe = Path(FFMPEG) / "ffprobe"
    if probe.exists():
        try:
            r = subprocess.run([str(probe), "-v", "error", "-show_entries",
                                "format=duration", "-of", "default=nw=1:nk=1", str(path)],
                               capture_output=True, text=True, timeout=60)
            return max(0.0, float((r.stdout or "").strip() or 0))
        except Exception:  # noqa: BLE001
            pass
    try:
        r = subprocess.run([str(Path(FFMPEG) / "ffmpeg"), "-hide_banner", "-i", str(path)],
                           capture_output=True, text=True, timeout=60)
        m = DUR_RE.search(r.stderr or "")
        if not m:
            return 0.0
        return int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3))
    except Exception:  # noqa: BLE001
        return 0.0


DIMS_RE = re.compile(r"Video:.*?(\d{2,5})x(\d{2,5})")


CODEC_RE = re.compile(r"Video:\s*([A-Za-z0-9_]+)")


def media_vcodec(path: Path) -> str:
    """The picture codec of the file itself, lowercase."""
    if not FFMPEG:
        return ""
    probe = Path(FFMPEG) / "ffprobe"
    if probe.exists():
        try:
            r = subprocess.run([str(probe), "-v", "error", "-select_streams", "v:0",
                                "-show_entries", "stream=codec_name",
                                "-of", "csv=p=0", str(path)],
                               capture_output=True, text=True, timeout=60)
            got = (r.stdout or "").strip().split(",")[0].strip().lower()
            if got:
                return got
        except Exception:  # noqa: BLE001
            pass
    try:
        r = subprocess.run([str(Path(FFMPEG) / "ffmpeg"), "-hide_banner", "-i", str(path)],
                           capture_output=True, text=True, timeout=60)
        m = CODEC_RE.search(r.stderr or "")
        if m:
            return m.group(1).lower()
    except Exception:  # noqa: BLE001
        pass
    return ""


PLAYS_EVERYWHERE = ("h264", "avc1", "avc")


def media_dims(path: Path) -> Tuple[int, int]:
    """The file's own picture size, read from the file itself."""
    if not FFMPEG:
        return (0, 0)
    probe = Path(FFMPEG) / "ffprobe"
    if probe.exists():
        try:
            r = subprocess.run([str(probe), "-v", "error", "-select_streams", "v:0",
                                "-show_entries", "stream=width,height",
                                "-of", "csv=p=0", str(path)],
                               capture_output=True, text=True, timeout=60)
            parts = (r.stdout or "").strip().split(",")
            if len(parts) >= 2 and parts[0].strip().isdigit() and parts[1].strip().isdigit():
                return (int(parts[0]), int(parts[1]))
        except Exception:  # noqa: BLE001
            pass
    try:
        r = subprocess.run([str(Path(FFMPEG) / "ffmpeg"), "-hide_banner", "-i", str(path)],
                           capture_output=True, text=True, timeout=60)
        m = DIMS_RE.search(r.stderr or "")
        if m:
            return (int(m.group(1)), int(m.group(2)))
    except Exception:  # noqa: BLE001
        pass
    return (0, 0)


TARGET_HEIGHTS = (1080, 480, 360)


def _codec_short(codec: object) -> str:
    """'vp09' -> 'VP9', so the label stays short enough for one line on a phone."""
    c = str(codec or "").lower()
    if c.startswith("vp09") or c == "vp9":
        return "VP9"
    if c.startswith("avc") or c == "h264":
        return "H264"
    if c.startswith("hev") or c in ("h265", "hevc"):
        return "H265"
    if c.startswith("av01") or c == "av1":
        return "AV1"
    return c.upper() or "SOURCE"


def _target_label(h: int) -> str:
    return "2160p · 4K" if h == 2160 else f"{h}p"


def finalize_video_options(options: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The four standard heights (360p, 480p, 1080p, 2160p) that the source can reach,
    plus the source's own best rendition when its height is not one of them, so a
    720p source still shows 720p as an exact file.

    Nothing above what the source actually has: an upscaled option would add no detail,
    make a bigger file and burn CPU for it. Heights that are missing below the source's
    own best become converted renditions, with no size until the file is made.
    """
    by_height: Dict[int, Dict[str, Any]] = {}
    for v in options or []:
        h = v.get("height")
        if not h:
            continue
        # "1080p" means the short side: a portrait 1080x1920 source is a 1080p
        # file already, so it is offered as itself instead of being re-encoded
        # down to 1080 tall for no gain.
        w = v.get("width") or 0
        h = min(int(h), int(w)) if w else int(h)
        cur = by_height.get(h)
        # Prefer a real video stream over a progressive "one file" rendition.
        if cur is None or (str(cur.get("id", "")).startswith("p") and not str(v.get("id", "")).startswith("p")):
            by_height[h] = v
    if not by_height:
        return []
    best_all = max(by_height)
    best = min(best_all, TARGET_HEIGHTS[0])
    wanted = {h for h in TARGET_HEIGHTS if h <= best}
    wanted.add(best)
    out: List[Dict[str, Any]] = []
    for h in sorted(wanted, reverse=True):
        v = by_height.get(h)
        if v is not None and str(v.get("codec") or "").lower() in PLAYS_EVERYWHERE:
            out.append({**v, "label": _target_label(h)})
            continue
        if v is not None and h == best and best == best_all:
            # the source itself is the right size: offer it untouched and first.
            # There is no h264 rendition to offer at the source, and re-encoding
            # this picture here takes minutes on the free host, so it is not
            # offered at all; the page says what the codec is and what the
            # h264 fallback below it is.
            out.append({**v, "label": _target_label(h) + " · "
                        + _codec_short(v.get("codec"))})
            continue
        out.append({
            "id": f"g{h}", "label": _target_label(h) + " · converted", "height": h,
            "ext": "mp4", "size": None, "approx": True, "generated": True,
            "codec": "h264",
        })
    return out


def build_video_options(ydl, info) -> List[Dict[str, Any]]:
    heights = sorted({f.get("height") for f in (info.get("formats") or [])
                      if f.get("vcodec") not in (None, "none") and f.get("height")}, reverse=True)
    out = []
    for h in heights:
        if h > 4320:
            continue
        picked, fmt_str = [], ""
        for prefer_h264 in (True, False):
            sel = video_selector(h, prefer_h264)
            cand = resolve(ydl, info, sel)
            if cand and (max((f.get("height") or 0) for f in cand) or h) == h:
                picked, fmt_str = cand, sel
                break
        if not picked:
            continue  # every selector fell back to another height; that one is listed itself
        real_h = max((f.get("height") or 0) for f in picked) or h
        size, known = size_of(picked)
        merged = len(picked) > 1
        fps = max([f.get("fps") or 0 for f in picked] or [0])
        label = f"{real_h}p" + (f" {int(fps)}fps" if fps >= 50 else "")
        out.append({
            "id": f"v{real_h}",
            "label": label,
            "height": real_h,
            "width": max((f.get("width") or 0) for f in picked) or None,
            "ext": "mp4",
            "size": size,
            "approx": merged or not known,
            "format": fmt_str,
            "codec": (picked[0].get("vcodec") or "").split(".")[0],
        })
    if out:
        return out

    # Fallback for extractors whose format ids the selectors cannot express
    # (Instagram, TikTok and friends): list every height straight from the
    # format list instead of showing nothing.
    audio_id = best_audio_format(info)
    by_h: Dict[int, tuple] = {}
    for f in (info.get("formats") or []):
        h = f.get("height") or 0
        if not h or h > 4320 or f.get("vcodec") in (None, "none") or not f.get("format_id"):
            continue
        pref = 2 if str(f.get("vcodec") or "").startswith("avc1") else (
            1 if (f.get("ext") or "") == "mp4" else 0)
        cur = by_h.get(h)
        if cur is None or pref > cur[0]:
            by_h[h] = (pref, f)
    for h in sorted(by_h, reverse=True):
        f = by_h[h][1]
        size = f.get("filesize") or f.get("filesize_approx")
        fmt = f"{f['format_id']}+{audio_id}" if audio_id else f["format_id"]
        fps = f.get("fps") or 0
        label = f"{h}p" + (f" {int(fps)}fps" if fps >= 50 else "")
        out.append({
            "id": f"v{h}", "label": label, "height": h, "width": f.get("width"),
            "ext": f.get("ext") or "mp4",
            "size": int(size) if size else None,
            "approx": not bool(size),
            "format": fmt,
            "codec": str(f.get("vcodec") or "").split(".")[0],
        })
    return out


def build_audio_options(ydl, info) -> List[Dict[str, Any]]:
    duration = info.get("duration") or 0
    out = []
    native = resolve(ydl, info, "ba[ext=m4a]/ba[ext=webm]/ba")
    if native:
        size, known = size_of(native)
        ext = native[0].get("ext") or "m4a"
        abr = native[0].get("abr") or 0
        out.append({
            "id": "native", "label": f"{ext} audio · as-is (no re-encode)",
            "ext": ext, "bitrate": int(abr) if abr else None,
            "size": size, "approx": not known, "format": "ba[ext=m4a]/ba[ext=webm]/ba",
        })
    if duration:
        for kbps in (320, 192, 128):
            out.append({
                "id": f"mp3-{kbps}", "label": f"MP3 · {kbps} kbps", "ext": "mp3",
                "bitrate": kbps, "size": int(duration * kbps * 125), "approx": True,
                "format": "ba/b",
            })
        out.append({
            "id": "m4a-128", "label": "M4A · 128 kbps", "ext": "m4a", "bitrate": 128,
            "size": int(duration * 128 * 125), "approx": True, "format": "ba/b",
        })
    else:
        for kbps in (320, 192, 128):
            out.append({
                "id": f"mp3-{kbps}", "label": f"MP3 · {kbps} kbps · converted", "ext": "mp3",
                "bitrate": kbps, "size": None, "approx": True, "format": "ba/b",
            })
    return out



# ---------------------------------------------------------------- direct resolvers
# Platforms whose own public pages or endpoints hand out a plain mp4 without a
# login. Each one is tried before yt-dlp, and anything that fails falls through
# to yt-dlp so nothing is lost.
UA_BROWSER = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36")


def http_text(url: str, headers: Optional[Dict[str, str]] = None, timeout: int = 30) -> str:
    hdr = {"User-Agent": UA_BROWSER, "Accept-Language": "en-US,en;q=0.9"}
    hdr.update(headers or {})
    with urllib.request.urlopen(urllib.request.Request(url, headers=hdr), timeout=timeout) as r:
        final = urllib.parse.urlsplit(r.geturl()).hostname or ""
        if not host_allowed(final):
            raise RuntimeError("redirected to a host we do not support")
        return r.read().decode("utf-8", "replace")


def size_of_url(url: str, timeout: int = 20) -> Optional[int]:
    """Byte size of a direct media URL, read from one range request."""
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA_BROWSER, "Range": "bytes=0-0"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            cr = r.headers.get("Content-Range") or ""
            if "/" in cr:
                return int(cr.rsplit("/", 1)[1])
            cl = r.headers.get("Content-Length")
            return int(cl) if cl else None
    except Exception:  # noqa: BLE001
        return None


def _clean(u: str) -> str:
    return (u or "").replace("\\u002F", "/").replace("\\/", "/").replace("&amp;", "&")


def _meta(html: str, prop: str) -> Optional[str]:
    m = re.search(r'<meta[^>]+(?:property|name)="' + prop + r'"[^>]+content="([^"]+)"', html)
    if not m:
        m = re.search(r'<meta[^>]+content="([^"]+)"[^>]+(?:property|name)="' + prop + r'"', html)
    return _clean(m.group(1)) if m else None


def resolve_x(url: str) -> Optional[Dict[str, Any]]:
    m = re.search(r"/status(?:es)?/(\d{6,25})", url) or re.search(r"[?&]id=(\d{6,25})", url)
    if not m:
        return None
    d = json.loads(http_text(
        "https://cdn.syndication.twimg.com/tweet-result?id=" + m.group(1) + "&lang=en&token=a"))
    urls: List[Any] = []
    thumb = None
    for md in (d.get("mediaDetails") or []):
        thumb = thumb or md.get("media_url_https")
        vi = md.get("video_info") or {}
        for v in (vi.get("variants") or []):
            if (v.get("content_type") or "") == "video/mp4" and v.get("url"):
                urls.append((_clean(v["url"]), int(v.get("bitrate") or 0)))
    if not urls:
        return None
    urls.sort(key=lambda t: t[1], reverse=True)
    return {"title": (d.get("text") or "X video")[:80],
            "uploader": (d.get("user") or {}).get("screen_name"),
            "thumbnail": thumb, "duration": None,
            "video": [{"url": u, "label": "mp4 · " + str(round(b / 1000)) + " kbps",
                       "height": None, "ext": "mp4", "size": size_of_url(u)}
                      for u, b in urls[:3]],
            "audio": []}


def resolve_page(url: str) -> Optional[Dict[str, Any]]:
    """Threads, Pinterest, Facebook, Snapchat: read the public page for a media URL."""
    html = http_text(url)
    cands: List[str] = []
    patterns = [
        r'"video_url"\s*:\s*"([^"]+)"',
        r'"contentUrl"\s*:\s*"([^"]+)"',
        r'"(?:hd|sd)_src"\s*:\s*"([^"]+)"',
        r'"playbackUrl"\s*:\s*"([^"]+)"',
        r'<meta[^>]+property="og:video(?::secure_url|:url)?"[^>]+content="([^"]+)"',
    ]
    for pat in patterns:
        for m in re.finditer(pat, html):
            u = _clean(m.group(1))
            if u.startswith("http") and u not in cands:
                cands.append(u)
    if not cands:
        return None
    return {"title": (_meta(html, "og:title") or "video")[:80], "uploader": None,
            "thumbnail": _meta(html, "og:image"), "duration": None,
            "video": [{"url": u, "label": "mp4 · source", "height": None, "ext": "mp4",
                       "size": size_of_url(u)} for u in cands[:3]],
            "audio": []}


def resolve_dailymotion(url: str) -> Optional[Dict[str, Any]]:
    """Dailymotion's own player metadata: no login, real renditions, HLS delivery."""
    m = re.search(r"/(?:video|embed/video)/([A-Za-z0-9]{6,12})", url) or \
        re.search(r"dai\.ly/([A-Za-z0-9]{6,12})", url)
    if not m:
        return None
    d = json.loads(http_text("https://www.dailymotion.com/player/metadata/video/" + m.group(1)))
    dur = int(d.get("duration") or 0)
    q = d.get("qualities") or {}
    thumbs = d.get("thumbnails") or {}
    thumb = thumbs.get("720") or thumbs.get("480") or thumbs.get("240")
    title = (d.get("title") or "")[:80]
    owner = (d.get("owner") or {}).get("screenname")

    vids: List[Dict[str, Any]] = []
    for key, arr in q.items():
        if key == "auto":
            continue
        for item in (arr or []):
            u = item.get("url") or ""
            if "mp4" in (item.get("type") or "") and u:
                vids.append({"url": u, "height": int(key) if str(key).isdigit() else None,
                             "ext": "mp4", "label": (str(key) + "p") if str(key).isdigit() else "mp4",
                             "size": size_of_url(u)})
    if vids:
        vids.sort(key=lambda v: v.get("height") or 0, reverse=True)
        return {"title": title, "uploader": owner, "thumbnail": thumb,
                "duration": dur or None, "video": vids, "audio": []}

    master = None
    for item in (q.get("auto") or []):
        u = item.get("url") or ""
        if ".m3u8" in u:
            master = u
            break
    if not master:
        return None

    try:
        req = urllib.request.Request(master, headers={"User-Agent": UA_BROWSER})
        with urllib.request.urlopen(req, timeout=20) as r:
            txt = r.read().decode("utf-8", "replace")
    except Exception:  # noqa: BLE001
        txt = ""
    if not txt.strip():
        # The CDN refuses non-player clients from a server, so there is nothing we can fetch.
        return None
    base = master.rsplit("/", 1)[0] + "/"
    lines = [ln.strip() for ln in txt.splitlines()]
    variants: List[Dict[str, Any]] = []
    for i, ln in enumerate(lines):
        if not ln.startswith("#EXT-X-STREAM-INF"):
            continue
        hh = re.search(r"RESOLUTION=\d+x(\d+)", ln)
        bw = re.search(r"BANDWIDTH=(\d+)", ln)
        uri = lines[i + 1] if i + 1 < len(lines) and not lines[i + 1].startswith("#") else ""
        if not uri:
            continue
        height = int(hh.group(1)) if hh else None
        band = int(bw.group(1)) if bw else 0
        variants.append({"url": uri if uri.startswith("http") else base + uri,
                         "height": height, "ext": "mp4", "hls": True, "approx": True,
                         "label": (str(height) + "p") if height else "auto",
                         "size": int(band / 8 * dur) if (band and dur) else None})
    if not variants:
        variants = [{"url": master, "height": None, "ext": "mp4", "hls": True,
                     "approx": True, "label": "auto", "size": None}]
    variants.sort(key=lambda v: v.get("height") or 0, reverse=True)
    return {"title": title, "uploader": owner, "thumbnail": thumb,
            "duration": dur or None, "video": variants, "audio": []}


DIRECT_HOSTS = {"x.com": resolve_x, "twitter.com": resolve_x,
                "threads.net": resolve_page, "threads.com": resolve_page,
                "pinterest.com": resolve_page, "pin.it": resolve_page,
                "facebook.com": resolve_page, "fb.watch": resolve_page,
                "snapchat.com": resolve_page,
                "dailymotion.com": resolve_dailymotion, "dai.ly": resolve_dailymotion}


def resolve_direct(url: str) -> Optional[Dict[str, Any]]:
    host = (urllib.parse.urlsplit(url).netloc or "").lower()
    if host.startswith("www."):
        host = host[4:]
    for key, fn in DIRECT_HOSTS.items():
        if host == key or host.endswith("." + key):
            try:
                return fn(url)
            except Exception:  # noqa: BLE001
                return None
    return None


def direct_options(info: Dict[str, Any], duration: int = 0) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    heights: List[int] = []
    for idx, v in enumerate(info.get("video") or []):
        h = v.get("height")
        if h:
            heights.append(int(h))
        out.append({"id": "d" + str(idx), "label": v.get("label") or "mp4", "height": h,
                    "ext": v.get("ext") or "mp4", "size": v.get("size"),
                    "approx": bool(v.get("approx")) or not bool(v.get("size")), "direct": True})
    return finalize_video_options(out)

# ---------------------------------------------------------------- API
TECH_RE = re.compile(
    r"(Traceback|invalid literal|ValueError|TypeError|KeyError|AttributeError|"
    r"NoneType|int\(\)|float\(\)|object has no attribute|unexpected keyword)", re.I)


def friendly_error(exc: object) -> str:
    """Never let a raw Python exception reach the page."""
    msg = re.sub(r"\x1b\[[0-9;]*m", "", str(exc)).strip()
    if not msg or TECH_RE.search(msg):
        return ("The server could not prepare this file. "
                "Try another quality, or a different link.")
    return msg[:300]


def choice_height(choice: object) -> int:
    """'v1080', 'p360' or '1080' -> 1080, without a raw int() ValueError."""
    m = re.fullmatch(r"[vpg]?(\d{3,4})", str(choice or "").strip())
    if not m:
        raise RuntimeError("That quality is not one of the ones offered for this video.")
    return int(m.group(1))


@app.exception_handler(Exception)
async def unhandled_exception(request: Request, exc: Exception):  # noqa: ANN001
    return JSONResponse(
        status_code=500,
        content={"ok": False, "detail": "The server hit an unexpected problem. Try again in a moment."},
    )


@app.get("/")
def root():
    return {"service": "MediaForge engine", "version": APP_VERSION, "code": CODE_ID, "ffmpeg": bool(FFMPEG)}


@app.get("/health")
def health():
    return {"ok": True, "ffmpeg": bool(FFMPEG), "code": CODE_ID}


def diag_allowed(token: Optional[str]) -> bool:
    want = os.environ.get("DIAG_TOKEN")
    return bool(want) and token == want


@app.get("/api/itest")
def api_itest(v: str = "dQw4w9WgXcQ", token: Optional[str] = None):
    if not diag_allowed(token):
        raise HTTPException(status_code=404)
    """Test YouTube's own innertube player API from this host."""
    import urllib.request
    body = json.dumps({
        "context": {"client": {"clientName": "ANDROID_VR", "clientVersion": "1.60.19",
                               "deviceMake": "Oculus", "deviceModel": "Quest 3",
                               "androidSdkVersion": 32, "osName": "Android", "osVersion": "12",
                               "hl": "en", "gl": "US"}},
        "videoId": v, "contentCheckOk": True, "racyCheckOk": True,
    }).encode()
    req = urllib.request.Request(
        "https://www.youtube.com/youtubei/v1/player?prettyPrint=false", data=body,
        headers={"Content-Type": "application/json",
                 "User-Agent": "com.google.android.apps.youtube.vr.oculus/1.60.19 (Linux; U; Android 12; en_US; Quest 3) gzip",
                 "X-YouTube-Client-Name": "28", "X-YouTube-Client-Version": "1.60.19"})
    try:
        with urllib.request.urlopen(req, timeout=25) as r:
            d = json.loads(r.read().decode())
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)[:200]}
    sd = d.get("streamingData") or {}
    ps = d.get("playabilityStatus") or {}
    return {"ok": ps.get("status") == "OK", "status": ps.get("status"), "reason": ps.get("reason"),
            "adaptive": len(sd.get("adaptiveFormats") or []),
            "progressive": len(sd.get("formats") or []),
            "sample": [{"itag": f.get("itag"), "q": f.get("qualityLabel"), "len": f.get("contentLength")}
                       for f in (sd.get("adaptiveFormats") or [])[:4]],
            "title": (d.get("videoDetails") or {}).get("title")}


@app.get("/api/diag")
def api_diag(url: str = "", token: Optional[str] = None):
    if not diag_allowed(token):
        raise HTTPException(status_code=404)
    """Report what each YouTube client does from this server's IP."""
    url = clean_url(url)
    out = {"version": APP_VERSION, "clients": []}
    for client in [None, "android_vr", "tv", "ios", "mweb", "web"]:
        opts = base_opts()
        if client:
            opts["extractor_args"] = {"youtube": {"player_client": [client]}}
        rec = {"client": client or "default"}
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=False)
            rec["ok"] = True
            rec["title"] = (info.get("title") or "")[:60]
            rec["formats"] = len(info.get("formats") or [])
        except Exception as exc:  # noqa: BLE001
            rec["ok"] = False
            rec["error"] = re.sub(r"\x1b\[[0-9;]*m", "", str(exc))[:200].replace("\n", " ")
        out["clients"].append(rec)
    return out


@app.get("/api/info")
def api_info(url: str):
    url = clean_url(url)
    if yt_inner.is_youtube(url):
        try:
            data = yt_inner.player(url)
            fs = yt_inner.formats(data)
            vd = data.get("videoDetails") or {}
            duration = int(vd.get("lengthSeconds") or 0)
            if duration > MAX_DURATION_S:
                raise HTTPException(status_code=413, detail="That video is longer than the 4-hour limit.")
            video = yt_inner.video_options(fs, duration) + yt_inner.progressive_options(fs)
            video.sort(key=lambda v: v["height"] or 0, reverse=True)
            thumbs = (vd.get("thumbnail") or {}).get("thumbnails") or []
            return {
                "ok": True, "source": "innertube",
                "title": vd.get("title"), "uploader": vd.get("author"),
                "duration": duration or None,
                "thumbnail": thumbs[-1]["url"] if thumbs else None,
                "webpage_url": url, "extractor": "youtube",
                "video": finalize_video_options(
                    [v for v in video if (v["size"] or 0) <= MAX_BYTES]),
                "audio": yt_inner.audio_options(data, fs, duration),
                "max_bytes": MAX_BYTES,
            }
        except yt_inner.InnertubeError as exc:
            raise HTTPException(status_code=502, detail=str(exc))
    direct = resolve_direct(url)
    if direct:
        return {
            "ok": True, "source": "direct",
            "title": direct.get("title"), "uploader": direct.get("uploader"),
            "duration": direct.get("duration"), "thumbnail": direct.get("thumbnail"),
            "webpage_url": url, "extractor": "direct",
            "video": direct_options(direct), "audio": [], "max_bytes": MAX_BYTES,
        }
    try:
        info, client = extract_any(url)
        with yt_dlp.YoutubeDL(base_opts()) as ydl:
            duration = info.get("duration") or 0
            if duration and duration > MAX_DURATION_S:
                raise HTTPException(status_code=413, detail="That video is longer than the 4-hour limit.")
            video = finalize_video_options(build_video_options(ydl, info))
            audio = build_audio_options(ydl, info)
    except HTTPException:
        raise
    except yt_dlp.utils.DownloadError as exc:
        raise HTTPException(status_code=502, detail=ytdlp_message(exc))
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=ytdlp_message(exc))

    video = [v for v in video if (v["size"] or 0) <= MAX_BYTES]
    return {
        "ok": True,
        "title": info.get("title"),
        "uploader": info.get("uploader") or info.get("channel"),
        "duration": int(duration) if duration else None,
        "thumbnail": info.get("thumbnail"),
        "webpage_url": info.get("webpage_url") or url,
        "extractor": info.get("extractor_key") or info.get("extractor"),
        "video": video,
        "audio": audio,
        "max_bytes": MAX_BYTES,
    }


JOBS: Dict[str, Dict[str, Any]] = {}
LOCK = threading.Lock()


def _set(job_id: str, **kw):
    with LOCK:
        if job_id in JOBS:
            JOBS[job_id].update(kw)


def _run_job(job_id: str, url: str, kind: str, choice: str):
    d = WORK / job_id
    d.mkdir(parents=True, exist_ok=True)

    planned = {"gen": 0}

    def hook(p):
        # when a conversion follows the download, the bar keeps its last stretch
        # for the conversion, so it has somewhere to go while ffmpeg works
        cap = 88.0 if planned["gen"] else 99.0
        if p.get("status") == "downloading":
            total = p.get("total_bytes") or p.get("total_bytes_estimate") or 0
            got = p.get("downloaded_bytes") or 0
            if total:
                _set(job_id, stage="downloading",
                     progress=round(min(cap, got * 100.0 / total), 1),
                     speed=p.get("speed"), eta=p.get("eta"))
        elif p.get("status") == "finished":
            _set(job_id, stage="processing", progress=min(cap, 99.0), speed=None, eta=None)

    opts = base_opts()
    opts["progress_hooks"] = [hook]
    opts["outtmpl"] = str(d / "%(title).100B.%(ext)s")

    gen_height = 0
    try:
        _set(job_id, stage="preparing", progress=0.0, started=time.time())
        info, client = extract_any(url)
        total_s = float(info.get("duration") or 0) if isinstance(info, dict) else 0.0
        if client:
            opts["extractor_args"] = {"youtube": {"player_client": [client]}}
        with yt_dlp.YoutubeDL(base_opts()) as ydl:
            if kind == "video":
                want = str(choice)
                vids = {v["height"]: v for v in build_video_options(ydl, info)}
                if want.startswith("g"):
                    # a rendition we make ourselves: fetch the best the source has
                    gen_height = choice_height(want)
                    planned["gen"] = gen_height
                    src = max(vids.values(), key=lambda v: v["height"]) if vids else None
                    opts["format"] = src["format"] if src else "bv*+ba/b"
                    opts["merge_output_format"] = "mp4"
                else:
                    height = choice_height(want)
                    if height not in vids:
                        raise RuntimeError("That quality is not available for this link.")
                    opts["format"] = vids[height]["format"]
                    opts["merge_output_format"] = "mp4"
            else:
                if choice == "native":
                    opts["format"] = "ba[ext=m4a]/ba[ext=webm]/ba"
                else:
                    codec, kbps = choice.split("-")
                    opts["format"] = "ba/b"
                    opts["postprocessors"] = [{
                        "key": "FFmpegExtractAudio",
                        "preferredcodec": codec,
                        "preferredquality": kbps,
                    }]
            title = info.get("title") or "media"

        _set(job_id, stage="downloading")
        with yt_dlp.YoutubeDL(opts) as ydl:
            ydl.download([url])

        files = [p for p in d.iterdir() if p.is_file() and p.suffix != ".part"]
        if not files:
            raise RuntimeError("No file was produced for that link.")
        out = max(files, key=lambda p: p.stat().st_size)
        if gen_height:
            # the source may not have said how long it is; the file always knows
            total_s = total_s or media_duration(out)
            src_w, src_h = media_dims(out)
            short = min(src_w, src_h) if (src_w and src_h) else 0
            scaled = d / "converted.mp4"
            if short and gen_height >= short and media_vcodec(out) in PLAYS_EVERYWHERE:
                # nothing to scale: copy the streams into mp4 instead of re-encoding
                _set(job_id, stage="converting", progress=95.0, eta=None, speed=None,
                     mode="copy")
                ffmpeg_progress(job_id, ["-i", str(out), "-c", "copy",
                                         "-movflags", "+faststart", str(scaled)],
                                total_s, start_pct=95.0, end_pct=99.0, timeout_s=300.0,
                                stage="converting")
            else:
                _set(job_id, stage="converting", progress=90.0, eta=None, speed=None,
                     mode="encode")
                # scale the short side, so a portrait file keeps its shape
                vf = f"scale={gen_height}:-2" if src_h > src_w else f"scale=-2:{gen_height}"
                ffmpeg_progress(job_id, ["-i", str(out), "-vf", vf,
                                         "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
                                         "-c:a", "aac", "-b:a", "128k",
                                         "-movflags", "+faststart", str(scaled)],
                                total_s, start_pct=90.0, end_pct=99.0,
                                timeout_s=max(420.0, total_s * 12.0), stage="converting")
            out = scaled
        size = out.stat().st_size
        if size > MAX_BYTES:
            raise RuntimeError("The file is bigger than 1.4 GB.")
        if not media_duration(out):
            raise RuntimeError("The file came out incomplete. Start the download again.")
        safe = re.sub(r"[\\/:*?\"<>|\n\r\t]+", "_", title)[:80].strip() or "media"
        name = f"{safe} ({gen_height}p converted).mp4" if gen_height else f"{safe}.{out.suffix.lstrip('.')}"
        _set(job_id, stage="done", progress=100.0, path=str(out),
             filename=name, size=size, finished=time.time(), speed=None, eta=None)
    except Exception as exc:  # noqa: BLE001
        _set(job_id, stage="error", error=friendly_error(exc), finished=time.time())


def _run_job_yt(job_id: str, url: str, kind: str, choice: str):
    d = WORK / job_id
    d.mkdir(parents=True, exist_ok=True)

    state = {"total": 0.0}

    def ff(*args, stage="processing"):
        ffmpeg_progress(job_id, list(args), state["total"], stage=stage)

    try:
        _set(job_id, stage="preparing", progress=0.0, started=time.time())
        data = yt_inner.player(url)
        fs = yt_inner.formats(data)
        vd = data.get("videoDetails") or {}
        title = vd.get("title") or "video"
        duration = int(vd.get("lengthSeconds") or 0)
        state["total"] = float(duration)

        audio = yt_inner.best_audio(fs)

        def make_prog(lo, hi):
            def cb(pct, got, total):
                _set(job_id, stage="downloading",
                     progress=round(lo + (hi - lo) * pct / 100.0, 1),
                     downloaded=got, total=total)
            return cb

        _set(job_id, stage="downloading")
        out_path = None

        if kind == "video":
            want = str(choice)
            if want.startswith("p"):
                height = choice_height(want)
                single = [p for p in yt_inner.progressive_options(fs) if p["height"] == height]
                if not single:
                    raise RuntimeError("That quality is not offered as a single file for this video.")
                out_path = d / ("out." + single[0]["single_ext"])
                yt_inner.fetch(single[0]["single_url"], str(out_path), make_prog(0, 99))
            else:
                height = choice_height(want)
                opts = {v["height"]: v for v in yt_inner.video_options(fs, duration)}
                if height not in opts:
                    raise RuntimeError("That quality is not available for this video.")
                v = opts[height]
                vfile = d / ("v." + v["v_ext"])
                yt_inner.fetch(v["v_url"], str(vfile), make_prog(0, 55))
                if v.get("a_url"):
                    afile = d / ("a." + v["a_ext"])
                    yt_inner.fetch(v["a_url"], str(afile), make_prog(55, 90))
                    _set(job_id, stage="processing", progress=92.0)
                    ext = "mp4" if v["v_ext"] == "mp4" else "webm"
                    out_path = d / ("out." + ext)
                    if ext == "mp4":
                        ff("-i", str(vfile), "-i", str(afile), "-c", "copy",
                           "-movflags", "+faststart", str(out_path))
                    else:
                        ff("-i", str(vfile), "-i", str(afile), "-c", "copy", str(out_path))
                    Path(vfile).unlink(missing_ok=True)
                    Path(afile).unlink(missing_ok=True)
                else:
                    out_path = vfile
        else:
            if not audio:
                raise RuntimeError("That video has no audio to save.")
            afile = d / ("a." + audio["ext"])
            yt_inner.fetch(audio["url"], str(afile), make_prog(0, 85))
            if choice == "native":
                out_path = afile
            else:
                codec, kbps = choice.split("-")
                _set(job_id, stage="converting", progress=90.0, eta=None)
                out_path = d / ("out." + codec)
                ff("-i", str(afile), "-vn", "-c:a",
                   "libmp3lame" if codec == "mp3" else "aac",
                   "-b:a", kbps + "k", str(out_path), stage="converting")
                Path(afile).unlink(missing_ok=True)

        if not out_path or not Path(out_path).exists():
            raise RuntimeError("The file came out empty. Start the download again.")
        size = Path(out_path).stat().st_size if Path(out_path).exists() else None
        if size > MAX_BYTES:
            raise RuntimeError("That file would be bigger than the 1.4 GB limit. Pick a lower quality.")
        if not media_duration(Path(out_path)):
            raise RuntimeError("The file came out incomplete. Start the download again.")
        safe = re.sub(r"[\\/:*?\"<>|\n\r\t]+", "_", title)[:80].strip() or "video"
        _set(job_id, stage="done", progress=100.0, path=str(out_path),
             filename=safe + "." + Path(out_path).suffix.lstrip("."), size=size,
             finished=time.time())
    except Exception as exc:  # noqa: BLE001
        _set(job_id, stage="error", error=friendly_error(exc), finished=time.time())


def _run_direct(job_id: str, url: str, kind: str, choice: str):
    """Download straight from a resolved page URL, no yt-dlp involved."""
    d = WORK / job_id
    d.mkdir(parents=True, exist_ok=True)
    try:
        _set(job_id, stage="preparing", progress=0.0, started=time.time())
        info = resolve_direct(url)
        if not info:
            raise RuntimeError("This link could not be read without a login.")
        vids = info.get("video") or []
        if not vids:
            raise RuntimeError("No video file was found on this page.")
        want = str(choice)
        gen_height = choice_height(want) if want.startswith("g") else 0
        if want.startswith("d"):
            idx = int(want[1:] or 0)
            src = vids[idx] if 0 <= idx < len(vids) else vids[0]
        else:
            src = vids[0]
        dest = d / ("src." + (src.get("ext") or "mp4"))

        def prog(pct, got, total):
            _set(job_id, stage="downloading", progress=round(min(94.0, pct * 0.94), 1),
                 downloaded=got, total=total)

        _set(job_id, stage="downloading")
        if src.get("hls"):
            dest = d / "src.mp4"
            ffmpeg_progress(job_id, ["-i", src["url"], "-c", "copy",
                                     "-bsf:a", "aac_adtstoasc", str(dest)],
                            float(info.get("duration") or 0))
        else:
            yt_inner.fetch(src["url"], str(dest), prog)
        out = dest
        if kind == "audio":
            _set(job_id, stage="processing", progress=96.0)
            if want == "native":
                out = d / "audio.m4a"
                ffmpeg_progress(job_id, ["-i", str(dest), "-vn", "-c:a", "copy", str(out)],
                                float(info.get("duration") or 0))
            else:
                kbps = want.split("-")[-1] if "-" in want else "192"
                out = d / "audio.mp3"
                ffmpeg_progress(job_id, ["-i", str(dest), "-vn", "-c:a", "libmp3lame",
                                         "-b:a", kbps + "k", str(out)],
                                float(info.get("duration") or 0))
        elif gen_height:
            _set(job_id, stage="processing", progress=96.0)
            scaled = d / "converted.mp4"
            ffmpeg_progress(job_id, ["-i", str(dest),
                                     "-vf", "scale=-2:" + str(gen_height),
                                     "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
                                     "-c:a", "aac", "-b:a", "128k",
                                     "-movflags", "+faststart", str(scaled)],
                            float(info.get("duration") or 0))
            out = scaled
        size = out.stat().st_size
        if size > MAX_BYTES:
            raise RuntimeError("The file is bigger than 1.4 GB.")
        safe = re.sub(r"[\\/:*?\"<>|\n\r\t]+", "_", info.get("title") or "video")[:80].strip() or "video"
        name = (safe + " (" + str(gen_height) + "p converted).mp4") if gen_height \
            else (safe + "." + out.suffix.lstrip("."))
        _set(job_id, stage="done", progress=100.0, path=str(out), filename=name,
             size=size, finished=time.time(), speed=None, eta=None)
    except Exception as exc:  # noqa: BLE001
        _set(job_id, stage="error", error=friendly_error(exc), finished=time.time())


@app.post("/api/start")
def api_start(payload: Dict[str, Any]):
    url = clean_url(payload.get("url", ""))
    kind = payload.get("kind")
    choice = str(payload.get("choice", ""))
    if kind not in ("video", "audio"):
        raise HTTPException(status_code=400, detail="Unknown download type.")
    if kind == "video" and not re.fullmatch(r"(v|p|g|d)?\d{1,4}", choice):
        raise HTTPException(status_code=400, detail="Unknown quality.")
    if kind == "audio" and not re.fullmatch(r"native|mp3-\d{2,3}|m4a-\d{2,3}", choice):
        raise HTTPException(status_code=400, detail="That quality is not one of the ones offered for this video.")
    # check and reserve in one lock, so parallel requests cannot overshoot the cap
    with LOCK:
        active = sum(1 for j in JOBS.values() if j.get("stage") in
                     ("queued", "preparing", "downloading", "processing"))
        if active >= 3:
            raise HTTPException(status_code=429,
                                detail="Three downloads are already running. Try again in a moment.")
        finished = [j for j in JOBS.values() if j.get("stage") == "done"]
        held = sum(int(j.get("size") or 0) for j in finished)
        if len(finished) >= MAX_RETAINED_JOBS or held >= MAX_RETAINED_BYTES:
            raise HTTPException(status_code=503,
                                detail="السيرفر مشغول دلوقتي: فيه ملفات لسه محفوظة عليه. استنى شوية وجرّب تاني.")
        job_id = uuid.uuid4().hex[:16]
        # the id names the job, the token unlocks it: an id alone is worth nothing
        token = secrets.token_hex(24)
        JOBS[job_id] = {"id": job_id, "stage": "queued", "progress": 0.0, "token": token,
                        "created": time.time(), "kind": kind, "choice": choice}
    try:
        direct_ok = resolve_direct(url) is not None
    except Exception:  # noqa: BLE001
        direct_ok = False
    if direct_ok:
        target = _run_direct
    else:
        target = _run_job_yt if yt_inner.is_youtube(url) else _run_job
    threading.Thread(target=target, args=(job_id, url, kind, choice), daemon=True).start()
    return {"job": job_id, "token": token}


@app.get("/api/job/{job_id}")
def api_job(job_id: str, request: Request):
    with LOCK:
        job = JOBS.get(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="That download no longer exists.")
        if not _token_ok(request, job):
            return _deny()
        return {k: v for k, v in job.items() if k not in ("path", "token", "ticket")}


def _deny():
    """The same refusal the edge gives for a bare id, so a wrong token discloses nothing."""
    return JSONResponse({"ok": False, "error": "private"}, status_code=403)


def _token_ok(request: Request, job: Dict[str, Any]) -> bool:
    # The token may arrive in the header or in ?tok=. The page uses the query string
    # because a header makes the request non-simple, and the edge's own preflight answer
    # does not name x-df-token, so the browser blocked every poll before sending it. The
    # header stays accepted so a fixed edge needs no change here.
    got = request.headers.get("x-df-token") or request.query_params.get("tok") or ""
    want = job.get("token") or ""
    return bool(want) and bool(got) and secrets.compare_digest(got, want)


@app.post("/api/ticket/{job_id}")
def api_ticket(job_id: str, request: Request):
    """A file too large to hold in memory is saved by letting the browser fetch the URL
    itself, and a navigation cannot carry a header. This mints a two-minute, single-use
    ticket for exactly that case, so the ordinary path never puts a usable URL anywhere."""
    with LOCK:
        job = JOBS.get(job_id)
        if not job:
            return _deny()
        if not _token_ok(request, job):
            return _deny()
        if job.get("stage") != "done" or not job.get("path"):
            raise HTTPException(status_code=404, detail="That file is not ready.")
        t = secrets.token_hex(16)
        job["ticket"] = (t, time.time() + 120)
    return {"t": t}


@app.get("/api/file/{job_id}")
def api_file(job_id: str, request: Request, t: Optional[str] = None):
    with LOCK:
        job = JOBS.get(job_id)
        if not job:
            return _deny()
        allowed = _token_ok(request, job)
        if not allowed and t:
            tick = job.get("ticket")
            if tick and tick[1] > time.time() and secrets.compare_digest(str(t), tick[0]):
                job["ticket"] = None          # single use
                allowed = True
        if not allowed:
            return _deny()
        ready = job.get("stage") == "done" and job.get("path")
    if not ready:
        raise HTTPException(status_code=404, detail="That file is not ready.")
    path = Path(job["path"])
    if not path.exists():
        raise HTTPException(status_code=410, detail="That file has expired. Start the download again.")
    return FileResponse(path, media_type="application/octet-stream",
                        filename=job.get("filename") or path.name)


def _janitor():
    while True:
        time.sleep(300)
        now = time.time()
        with LOCK:
            dead = [j for j, v in JOBS.items()
                    if v.get("finished") and now - v["finished"] > JOB_TTL_S]
            for j in dead:
                JOBS.pop(j, None)
        for j in dead:
            shutil.rmtree(WORK / j, ignore_errors=True)


threading.Thread(target=_janitor, daemon=True).start()
