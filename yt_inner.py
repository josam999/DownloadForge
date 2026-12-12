"""YouTube access through YouTube's own innertube player API.

Datacenter hosts are refused by YouTube's web page path, but the ANDROID_VR
player client answers with the full format list, exact byte sizes and direct
stream URLs, so nothing has to be guessed or deciphered.
"""
import json
import os
import re
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional

UA = ("com.google.android.apps.youtube.vr.oculus/1.60.19 "
      "(Linux; U; Android 12; en_US; Quest 3) gzip")
CLIENT = {
    "clientName": "ANDROID_VR", "clientVersion": "1.60.19",
    "deviceMake": "Oculus", "deviceModel": "Quest 3",
    "androidSdkVersion": 32, "osName": "Android", "osVersion": "12",
    "hl": "en", "gl": "US",
}


PROXY = os.environ.get("YT_PROXY", "https://downloadforge-resolver.josami0001.workers.dev").rstrip("/")


class InnertubeError(Exception):
    pass


def video_id(url: str) -> Optional[str]:
    m = re.search(r"(?:v=|/shorts/|youtu\.be/|/embed/|/live/)([A-Za-z0-9_-]{11})", url or "")
    return m.group(1) if m else None


def is_youtube(url: str) -> bool:
    return "youtube.com" in (url or "") or "youtu.be" in (url or "")


def player(url: str) -> Dict[str, Any]:
    vid = video_id(url)
    if not vid:
        raise InnertubeError("مش لاقي رقم الفيديو في الرابط")
    body = json.dumps({
        "context": {"client": CLIENT},
        "videoId": vid,
        "contentCheckOk": True,
        "racyCheckOk": True,
    }).encode()
    if PROXY:
        # The resolver refuses at random: YouTube asks it to prove it is not a robot, and
        # roughly half of all requests get that answer. A fresh request gets through often
        # enough that retrying is worth it, so try a few times before believing the refusal.
        # Measured against the live resolver on 2026-12-12: one attempt ~40% success,
        # four attempts ~50%, so this helps but does not cure it.
        last = ""
        for attempt in range(4):
            if attempt:
                time.sleep(0.6 + 0.9 * attempt)
            get = urllib.request.Request(f"{PROXY}/raw?v={vid}", headers={"User-Agent": UA})
            try:
                with urllib.request.urlopen(get, timeout=40) as r:
                    data = json.loads(r.read().decode("utf-8", "replace"))
            except Exception as exc:  # noqa: BLE001
                last = f"YouTube lookup failed: {exc}"
                continue
            status = (data.get("playabilityStatus") or {})
            if status.get("status") == "OK":
                return data
            # the resolver says why in its own words; keep them instead of inventing
            # "Video unavailable", which blames the video for the server being refused
            why = (data.get("error") or status.get("reason") or "").strip()
            tried = data.get("tried") or []
            if why:
                last = why + (" (" + ", ".join(map(str, tried)) + ")" if tried else "")
            else:
                last = "Video unavailable: " + (status.get("status") or "unknown")
            # only a refusal is worth another go; a private or deleted video stays that way
            if not re.search(r"bot|robot|LOGIN_REQUIRED|sign in to confirm", why, re.I):
                break
        raise InnertubeError(last or "YouTube would not hand the video over")
    req = urllib.request.Request(
        "https://www.youtube.com/youtubei/v1/player?prettyPrint=false", data=body,
        headers={"Content-Type": "application/json", "User-Agent": UA,
                 "X-YouTube-Client-Name": "28", "X-YouTube-Client-Version": "1.60.19"})
    try:
        with urllib.request.urlopen(req, timeout=25) as r:
            data = json.loads(r.read().decode("utf-8", "replace"))
    except Exception as exc:  # noqa: BLE001
        raise InnertubeError(f"تعذر الوصول لبيانات الفيديو: {exc}") from exc

    status = (data.get("playabilityStatus") or {})
    if status.get("status") != "OK":
        reason = status.get("reason") or status.get("status") or "غير متاح"
        raise InnertubeError(f"الفيديو مش متاح: {reason}")
    if not (data.get("streamingData") or {}).get("adaptiveFormats"):
        raise InnertubeError("مفيش صيغ متاحة للفيديو ده")
    return data


def _num(v) -> Optional[int]:
    try:
        return int(v)
    except Exception:  # noqa: BLE001
        return None


def formats(data: Dict[str, Any]) -> Dict[str, List[Dict[str, Any]]]:
    sd = data.get("streamingData") or {}
    out = {"video": [], "audio": [], "progressive": []}
    for f in sd.get("adaptiveFormats") or []:
        mime = f.get("mimeType") or ""
        rec = {
            "itag": f.get("itag"), "url": f.get("url"), "mime": mime,
            "size": _num(f.get("contentLength")),
            "height": f.get("height"), "fps": f.get("fps"),
            "bitrate": f.get("bitrate"), "codec": mime.split('"')[1] if '"' in mime else "",
            "ext": "mp4" if "mp4" in mime else ("webm" if "webm" in mime else "bin"),
        }
        if mime.startswith("video/"):
            out["video"].append(rec)
        elif mime.startswith("audio/"):
            out["audio"].append(rec)
    for f in sd.get("formats") or []:
        mime = f.get("mimeType") or ""
        if not mime.startswith("video/"):
            continue
        out["progressive"].append({
            "itag": f.get("itag"), "url": f.get("url"), "mime": mime,
            "size": _num(f.get("contentLength")), "height": f.get("height"),
            "fps": f.get("fps"), "ext": "mp4" if "mp4" in mime else "webm",
        })
    return out


def best_audio(fs: Dict[str, List[Dict[str, Any]]]) -> Optional[Dict[str, Any]]:
    audio = [a for a in fs["audio"] if a["url"]]
    if not audio:
        return None
    audio.sort(key=lambda a: (1 if "mp4a" in a["codec"] else 0, a["bitrate"] or 0), reverse=True)
    return audio[0]


def _estimate(bitrate, duration) -> Optional[int]:
    try:
        if bitrate and duration:
            return int(float(bitrate) * float(duration) / 8)
    except Exception:  # noqa: BLE001
        pass
    return None


def video_options(fs: Dict[str, List[Dict[str, Any]]],
                  duration: int = 0) -> List[Dict[str, Any]]:
    """Every height the source offers. A format without a byte count is kept and
    its size is estimated from bitrate x duration, so no quality disappears."""
    audio = best_audio(fs)
    by_height: Dict[int, Dict[str, Any]] = {}
    for v in fs["video"]:
        h = v["height"]
        if not h or not v["url"]:
            continue
        if not v["size"]:
            v = {**v, "size": _estimate(v.get("bitrate"), duration)}
        pref = 2 if "avc1" in v["codec"] else (1 if "av01" in v["codec"] else 0)
        cur = by_height.get(h)
        if cur is None or pref > cur["_pref"]:
            by_height[h] = {**v, "_pref": pref}
    opts = []
    for h in sorted(by_height, reverse=True):
        v = by_height[h]
        size = (v["size"] + (audio["size"] or 0)) if v["size"] else None
        label = f"{h}p" + (f" {int(v['fps'])}fps" if (v.get("fps") or 0) >= 50 else "")
        opts.append({
            "id": f"v{h}", "label": label, "height": h, "ext": "mp4",
            "size": size, "approx": True, "codec": "h264" if "avc1" in v["codec"] else v["codec"][:12],
            "v_itag": v["itag"], "v_url": v["url"], "v_ext": v["ext"],
            "a_itag": audio["itag"] if audio else None,
            "a_url": audio["url"] if audio else None, "a_ext": audio["ext"] if audio else None,
        })
    return opts


def progressive_options(fs: Dict[str, List[Dict[str, Any]]]) -> List[Dict[str, Any]]:
    out = []
    for p in sorted(fs["progressive"], key=lambda p: p["height"] or 0, reverse=True):
        if not p["url"]:
            continue
        out.append({"id": f"p{p['height']}", "label": f"{p['height']}p · one file",
                    "height": p["height"], "ext": p["ext"], "size": p["size"],
                    "approx": False, "single_url": p["url"], "single_ext": p["ext"]})
    return out


def audio_options(data: Dict[str, Any], fs: Dict[str, List[Dict[str, Any]]],
                  duration: int) -> List[Dict[str, Any]]:
    out = []
    a = best_audio(fs)
    if a:
        out.append({"id": "native", "label": f"audio {a['ext']} · as-is (no re-encode)",
                    "ext": a["ext"], "bitrate": (a["bitrate"] or 0) // 1000,
                    "size": a["size"], "approx": False,
                    "a_itag": a["itag"], "a_url": a["url"], "a_ext": a["ext"]})
    if duration:
        for kbps in (320, 192, 128):
            out.append({"id": f"mp3-{kbps}", "label": f"MP3 · {kbps} kbps", "ext": "mp3",
                        "bitrate": kbps, "size": int(duration * kbps * 125), "approx": True,
                        "a_itag": a["itag"] if a else None,
                        "a_url": a["url"] if a else None, "a_ext": a["ext"] if a else None})
        out.append({"id": "m4a-128", "label": "M4A · 128 kbps", "ext": "m4a", "bitrate": 128,
                    "size": int(duration * 128 * 125), "approx": True,
                    "a_itag": a["itag"] if a else None,
                    "a_url": a["url"] if a else None, "a_ext": a["ext"] if a else None})
    return out


def _open_stream(target: str, start, end, ua: str):
    headers = {"User-Agent": ua}
    if start is not None:
        headers["Range"] = f"bytes={start}-{end}"
    return urllib.request.urlopen(urllib.request.Request(target, headers=headers), timeout=60)


def fetch(url: str, dest: str, on_progress=None, ua: str = UA,
          chunk: int = 4194304) -> int:
    """Download a stream URL to dest in byte ranges, reporting progress 0-100.

    googlevideo throttles a single long request to a crawl but serves ranged
    requests at full speed, so pull the file in chunks. Direct first; if that
    fails, fall back to the resolver proxy.
    """
    targets = [url]
    if PROXY and "googlevideo.com" in url:
        name = os.path.basename(dest) or "stream"
        targets.append(f"{PROXY}/dl?u={urllib.parse.quote(url, safe='')}&n={urllib.parse.quote(name)}")
    last = None
    for idx, target in enumerate(targets):
        try:
            got = 0
            total = 0
            with open(dest, "wb") as fh:
                while True:
                    with _open_stream(target, got, got + chunk - 1, ua) as r:
                        cr = r.headers.get("Content-Range") or ""
                        if "/" in cr:
                            try:
                                total = int(cr.rsplit("/", 1)[1])
                            except ValueError:
                                total = 0
                        elif got == 0:
                            cl = r.headers.get("Content-Length")
                            total = int(cl) if cl else 0
                        body = r.read()
                    if not body:
                        break
                    fh.write(body)
                    got += len(body)
                    if on_progress and total:
                        on_progress(min(99.0, got * 100.0 / total), got, total)
                    if total and got >= total:
                        break
                    if not cr:
                        break
            if got:
                return got
            raise IOError("empty stream")
        except Exception as exc:  # noqa: BLE001
            last = exc
            if idx == len(targets) - 1:
                raise
    raise last
