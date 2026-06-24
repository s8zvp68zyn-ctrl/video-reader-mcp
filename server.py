#!/usr/bin/env python3
"""
video-reader MCP server
=======================

Lets Claude "read or watch" videos from YouTube, TikTok, Douyin, Facebook and
Instagram by exposing four tools:

  * get_media_info  – title, author, stats, description, hashtags, top comments
  * get_transcript  – spoken words (captions first, then Whisper fallback)
  * get_frames      – sample N frames so Claude can actually SEE the video
  * download_media  – save the raw video or audio file locally

Engine: yt-dlp (download + metadata) + ffmpeg (frames) + youtube-transcript-api
(fast YouTube captions) + optional faster-whisper (audio -> text fallback).

Private / login-walled platforms (Facebook, Instagram, Douyin and age-gated
YouTube) need your browser cookies. Set VIDEO_READER_COOKIES_BROWSER (e.g.
"chrome", "safari", "edge", "firefox") or VIDEO_READER_COOKIES_FILE to a
Netscape-format cookies.txt. See README.md.
"""

from __future__ import annotations

import os
import re
import glob
import json
import shutil
import tempfile
import subprocess
from typing import Any, Optional

from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.utilities.types import Image

# Custom Douyin page-scrape extractor (bypasses Douyin's signed API).
try:
    import douyin as _douyin
except Exception:  # noqa: BLE001
    _douyin = None

# --------------------------------------------------------------------------- #
# Configuration (via environment variables)
# --------------------------------------------------------------------------- #
COOKIES_BROWSER = os.environ.get("VIDEO_READER_COOKIES_BROWSER", "").strip()
COOKIES_FILE = os.environ.get("VIDEO_READER_COOKIES_FILE", "").strip()
DOWNLOAD_DIR = os.environ.get(
    "VIDEO_READER_DOWNLOAD_DIR",
    os.path.join(os.path.expanduser("~"), "Downloads", "video-reader"),
)
# Whisper model size when captions are unavailable: tiny/base/small/medium/large-v3
WHISPER_MODEL = os.environ.get("VIDEO_READER_WHISPER_MODEL", "base").strip()

# Only these platforms need cookies. Crucially, YouTube BREAKS when cookies are
# attached (it triggers bot defenses), and TikTok doesn't need them — so we
# apply cookies only to the domains below.
COOKIE_DOMAINS = (
    "douyin.com",
    "iesdouyin.com",
    "facebook.com",
    "fb.watch",
    "fb.com",
    "instagram.com",
)

mcp = FastMCP("video-reader")


def _url_needs_cookies(url: Optional[str]) -> bool:
    if not url:
        return False
    return any(d in url.lower() for d in COOKIE_DOMAINS)


def _is_douyin(url: Optional[str]) -> bool:
    return bool(url) and ("douyin.com" in url.lower())


def _douyin_download_video(play_url: str, dest: str) -> bool:
    """Stream a scraped Douyin CDN URL to disk. Returns True on success."""
    import requests

    headers = {
        "User-Agent": _douyin.MOBILE_UA if _douyin else "Mozilla/5.0",
        "Referer": "https://www.douyin.com/",
    }
    jar = None
    if COOKIES_FILE:
        import http.cookiejar

        try:
            jar = http.cookiejar.MozillaCookieJar()
            jar.load(COOKIES_FILE, ignore_discard=True, ignore_expires=True)
        except Exception:  # noqa: BLE001
            jar = None
    try:
        with requests.get(
            play_url, headers=headers, cookies=jar, stream=True, timeout=60
        ) as r:
            r.raise_for_status()
            with open(dest, "wb") as fh:
                for chunk in r.iter_content(chunk_size=1 << 16):
                    if chunk:
                        fh.write(chunk)
        return os.path.getsize(dest) > 1024
    except Exception:  # noqa: BLE001
        return False


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def _check_binary(name: str) -> Optional[str]:
    return shutil.which(name)


def _ydl_opts(extra: Optional[dict] = None, url: Optional[str] = None) -> dict:
    """Base yt-dlp options. Cookies are applied only for platforms that need
    them (see COOKIE_DOMAINS), because YouTube actively breaks when cookies are
    attached."""
    opts: dict[str, Any] = {
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "skip_download": True,
        "socket_timeout": 30,
        "extractor_retries": 2,
    }
    if _url_needs_cookies(url):
        if COOKIES_FILE:
            opts["cookiefile"] = COOKIES_FILE
        elif COOKIES_BROWSER:
            # yt-dlp expects a tuple: (browser, profile, keyring, container)
            opts["cookiesfrombrowser"] = (COOKIES_BROWSER,)
    if extra:
        opts.update(extra)
    return opts


def _extract_info(url: str, extra: Optional[dict] = None) -> dict:
    import yt_dlp

    with yt_dlp.YoutubeDL(_ydl_opts(extra, url=url)) as ydl:
        info = ydl.extract_info(url, download=False)
    # Playlists / multi-entry results: take the first entry.
    if info.get("_type") == "playlist" and info.get("entries"):
        info = info["entries"][0]
    return info


def _platform_of(info: dict) -> str:
    return (info.get("extractor_key") or info.get("extractor") or "unknown").lower()


def _human_int(n: Any) -> Optional[int]:
    try:
        return int(n)
    except (TypeError, ValueError):
        return None


# --------------------------------------------------------------------------- #
# Tool: get_media_info
# --------------------------------------------------------------------------- #
@mcp.tool()
def get_media_info(url: str, max_comments: int = 0) -> str:
    """Get metadata for a video: title, uploader, duration, view/like/comment
    counts, upload date, description, hashtags, thumbnail and (optionally) the
    top comments.

    Works for YouTube, TikTok, Douyin, Facebook and Instagram. Private or
    login-walled posts require cookies (see server README).

    Args:
        url: The full video / post URL.
        max_comments: How many top comments to include (0 = none, max 50).
                      Fetching comments is slower and not supported everywhere.
    """
    # Douyin: use the custom page-scrape path (yt-dlp's signed API is blocked).
    if _is_douyin(url) and _douyin is not None:
        try:
            d = _douyin.extract(url, cookiefile=COOKIES_FILE or None)
            return json.dumps(
                {
                    "platform": "douyin",
                    "title": d.get("title"),
                    "uploader": d.get("uploader"),
                    "duration_seconds": d.get("duration_seconds"),
                    "like_count": d.get("like_count"),
                    "comment_count": d.get("comment_count"),
                    "play_count": d.get("play_count"),
                    "thumbnail": d.get("cover"),
                    "webpage_url": d.get("webpage_url"),
                    "_has_playable_url": bool(d.get("play_url")),
                },
                ensure_ascii=False,
                indent=2,
            )
        except Exception as e:  # noqa: BLE001
            return json.dumps({"error": f"Douyin: {e}"}, ensure_ascii=False)

    extra: dict[str, Any] = {}
    max_comments = max(0, min(int(max_comments or 0), 50))
    if max_comments:
        extra["getcomments"] = True
        # Stop yt-dlp after grabbing a small number of comments instead of
        # scraping the entire thread (which can be thousands and looks like a
        # hang). Format: max_comments,max_parents,max_replies,max_replies_per_thread
        extra["extractor_args"] = {
            "youtube": {"max_comments": [str(max_comments), "all", "0"]}
        }

    try:
        info = _extract_info(url, extra)
    except Exception as e:  # noqa: BLE001
        return json.dumps({"error": f"Could not read video info: {e}"}, ensure_ascii=False)

    tags = info.get("tags") or info.get("hashtags") or []
    result: dict[str, Any] = {
        "platform": _platform_of(info),
        "title": info.get("title") or info.get("fulltitle"),
        "uploader": info.get("uploader") or info.get("channel") or info.get("creator"),
        "uploader_url": info.get("uploader_url") or info.get("channel_url"),
        "upload_date": info.get("upload_date"),
        "duration_seconds": info.get("duration"),
        "view_count": _human_int(info.get("view_count")),
        "like_count": _human_int(info.get("like_count")),
        "comment_count": _human_int(info.get("comment_count")),
        "repost_count": _human_int(info.get("repost_count")),
        "description": info.get("description"),
        "tags": tags if isinstance(tags, list) else [],
        "thumbnail": info.get("thumbnail"),
        "webpage_url": info.get("webpage_url") or url,
    }

    if max_comments and info.get("comments"):
        comments = info["comments"][:max_comments]
        result["comments"] = [
            {
                "author": c.get("author"),
                "text": c.get("text"),
                "likes": _human_int(c.get("like_count")),
            }
            for c in comments
        ]

    return json.dumps(result, ensure_ascii=False, indent=2)


# --------------------------------------------------------------------------- #
# Tool: get_transcript
# --------------------------------------------------------------------------- #
def _youtube_id(info: dict) -> Optional[str]:
    if _platform_of(info).startswith("youtube"):
        return info.get("id")
    return None


def _transcript_via_api(video_id: str, languages: list[str]) -> Optional[str]:
    """Fast path for YouTube using youtube-transcript-api."""
    try:
        from youtube_transcript_api import YouTubeTranscriptApi
    except ImportError:
        return None
    try:
        chunks = YouTubeTranscriptApi.get_transcript(
            video_id, languages=languages or ["en"]
        )
    except Exception:  # noqa: BLE001
        try:
            # Fall back to whatever transcript exists, translated to first lang.
            tl = YouTubeTranscriptApi.list_transcripts(video_id)
            tr = next(iter(tl))
            chunks = tr.translate((languages or ["en"])[0]).fetch()
        except Exception:  # noqa: BLE001
            return None
    lines = []
    for c in chunks:
        ts = int(c["start"])
        lines.append(f"[{ts // 60:02d}:{ts % 60:02d}] {c['text']}")
    return "\n".join(lines) if lines else None


def _transcript_via_subs(url: str, languages: list[str]) -> Optional[str]:
    """Use yt-dlp to grab uploaded or auto-generated subtitles (any platform)."""
    import yt_dlp

    tmp = tempfile.mkdtemp(prefix="vr_subs_")
    try:
        opts = _ydl_opts(
            {
                "skip_download": True,
                "writesubtitles": True,
                "writeautomaticsub": True,
                "subtitleslangs": (languages or ["en"]) + ["en"],
                "subtitlesformat": "vtt",
                "outtmpl": os.path.join(tmp, "%(id)s.%(ext)s"),
            },
            url=url,
        )
        with yt_dlp.YoutubeDL(opts) as ydl:
            ydl.download([url])
        vtts = glob.glob(os.path.join(tmp, "*.vtt"))
        if not vtts:
            return None
        return _vtt_to_text(vtts[0])
    except Exception:  # noqa: BLE001
        return None
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _vtt_to_text(path: str) -> str:
    out, seen = [], set()
    with open(path, encoding="utf-8", errors="ignore") as f:
        for raw in f:
            line = raw.strip()
            if (
                not line
                or line.startswith("WEBVTT")
                or "-->" in line
                or line.isdigit()
                or line.startswith(("Kind:", "Language:"))
            ):
                continue
            # strip inline timestamp tags like <00:00:01.000>
            import re

            line = re.sub(r"<[^>]+>", "", line).strip()
            if line and line not in seen:
                seen.add(line)
                out.append(line)
    return "\n".join(out)


def _transcript_via_whisper(url: str) -> Optional[str]:
    """Last resort: download audio and transcribe with faster-whisper."""
    try:
        from faster_whisper import WhisperModel
    except ImportError:
        return None
    if not _check_binary("ffmpeg"):
        return None
    import yt_dlp

    tmp = tempfile.mkdtemp(prefix="vr_audio_")
    try:
        audio_path = os.path.join(tmp, "audio.m4a")
        opts = _ydl_opts(
            {
                "skip_download": False,
                "format": "bestaudio/best",
                "outtmpl": os.path.join(tmp, "audio.%(ext)s"),
                "postprocessors": [
                    {"key": "FFmpegExtractAudio", "preferredcodec": "m4a"}
                ],
            },
            url=url,
        )
        with yt_dlp.YoutubeDL(opts) as ydl:
            ydl.download([url])
        files = glob.glob(os.path.join(tmp, "audio.*"))
        if not files:
            return None
        audio_path = files[0]
        model = WhisperModel(WHISPER_MODEL, device="cpu", compute_type="int8")
        segments, _ = model.transcribe(audio_path)
        lines = []
        for seg in segments:
            ts = int(seg.start)
            lines.append(f"[{ts // 60:02d}:{ts % 60:02d}] {seg.text.strip()}")
        return "\n".join(lines) if lines else None
    except Exception:  # noqa: BLE001
        return None
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _douyin_transcript(url: str) -> Optional[str]:
    """Download the scraped Douyin video and transcribe it with Whisper."""
    try:
        from faster_whisper import WhisperModel
    except ImportError:
        return None
    try:
        d = _douyin.extract(url, cookiefile=COOKIES_FILE or None)
    except Exception:  # noqa: BLE001
        return None
    if not d.get("play_url"):
        return None
    tmp = tempfile.mkdtemp(prefix="vr_dy_")
    try:
        path = os.path.join(tmp, "video.mp4")
        if not _douyin_download_video(d["play_url"], path):
            return None
        model = WhisperModel(WHISPER_MODEL, device="cpu", compute_type="int8")
        segments, _ = model.transcribe(path)
        lines = []
        for seg in segments:
            ts = int(seg.start)
            lines.append(f"[{ts // 60:02d}:{ts % 60:02d}] {seg.text.strip()}")
        return "\n".join(lines) if lines else None
    except Exception:  # noqa: BLE001
        return None
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


@mcp.tool()
def get_transcript(url: str, languages: Optional[list[str]] = None) -> str:
    """Get the spoken-word transcript of a video.

    Strategy, in order: (1) YouTube caption API, (2) yt-dlp subtitles
    (uploaded or auto-generated, works on TikTok/Douyin/etc. when present),
    (3) Whisper speech-to-text if faster-whisper is installed.

    Args:
        url: The full video URL.
        languages: Preferred language codes in priority order, e.g.
                   ["en"], ["zh-Hans", "zh"]. Defaults to ["en"].
    """
    languages = languages or ["en"]

    # Douyin: no captions API; scrape the video and run Whisper on its audio.
    if _is_douyin(url) and _douyin is not None:
        text = _douyin_transcript(url)
        return text or (
            "No transcript available for this Douyin video. Either it has no "
            "speech, Whisper (faster-whisper) isn't installed, or the video "
            "stream couldn't be downloaded. Try get_frames to read it visually."
        )

    try:
        info = _extract_info(url)
    except Exception as e:  # noqa: BLE001
        return f"Error: could not read the video ({e})."

    yid = _youtube_id(info)
    if yid:
        text = _transcript_via_api(yid, languages)
        if text:
            return text

    text = _transcript_via_subs(url, languages)
    if text:
        return text

    text = _transcript_via_whisper(url)
    if text:
        return text

    return (
        "No transcript available. No captions were found and Whisper "
        "speech-to-text is not installed (pip install faster-whisper) or "
        "ffmpeg is missing. You can still use get_frames to read the video "
        "visually, or get_media_info for the description and comments."
    )


# --------------------------------------------------------------------------- #
# Tool: get_frames
# --------------------------------------------------------------------------- #
@mcp.tool()
def get_frames(url: str, count: int = 8, max_width: int = 768):
    """Sample frames from a video so Claude can SEE its visual content
    (scenes, on-screen text, products, people, etc.).

    Downloads the video, then extracts `count` frames spaced evenly across its
    duration and returns them as images. Use this when the transcript isn't
    enough or the video is mostly visual.

    Args:
        url: The full video URL.
        count: Number of frames to sample (1-16). Default 8.
        max_width: Downscale frames to this width in px to keep them small.
    """
    count = max(1, min(int(count or 8), 16))
    if not _check_binary("ffmpeg"):
        raise RuntimeError(
            "ffmpeg is not installed. Install it (brew install ffmpeg) to use get_frames."
        )

    import yt_dlp

    tmp = tempfile.mkdtemp(prefix="vr_frames_")
    try:
        video_path = None
        duration = 0

        # Douyin: scrape the play URL and stream it directly.
        if _is_douyin(url) and _douyin is not None:
            d = _douyin.extract(url, cookiefile=COOKIES_FILE or None)
            if not d.get("play_url"):
                raise RuntimeError("Douyin: no playable video URL found.")
            video_path = os.path.join(tmp, "video.mp4")
            if not _douyin_download_video(d["play_url"], video_path):
                raise RuntimeError("Douyin: could not download the video stream.")
            duration = d.get("duration_seconds") or _probe_duration(video_path) or 0
        else:
            # Grab a modest-resolution copy to keep download + processing light.
            opts = _ydl_opts(
                {
                    "skip_download": False,
                    "format": "bestvideo[height<=720]+bestaudio/best[height<=720]/best",
                    "outtmpl": os.path.join(tmp, "video.%(ext)s"),
                },
                url=url,
            )
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=True)
            vids = [
                f
                for f in glob.glob(os.path.join(tmp, "video.*"))
                if not f.endswith((".part", ".ytdl"))
            ]
            if not vids:
                raise RuntimeError("Download failed; no video file produced.")
            video_path = vids[0]
            duration = info.get("duration") or _probe_duration(video_path) or 0
        timestamps = _even_timestamps(duration, count)

        images: list[Image] = []
        for i, ts in enumerate(timestamps):
            out = os.path.join(tmp, f"frame_{i:02d}.jpg")
            cmd = [
                "ffmpeg", "-y", "-loglevel", "error",
                "-ss", str(ts), "-i", video_path,
                "-frames:v", "1",
                "-vf", f"scale='min({max_width},iw)':-2",
                "-q:v", "4", out,
            ]
            subprocess.run(cmd, check=False, capture_output=True)
            if os.path.exists(out):
                with open(out, "rb") as fh:
                    images.append(Image(data=fh.read(), format="jpeg"))
        if not images:
            raise RuntimeError("ffmpeg produced no frames.")
        return images
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _probe_duration(path: str) -> Optional[float]:
    if not _check_binary("ffprobe"):
        return None
    try:
        out = subprocess.run(
            [
                "ffprobe", "-v", "error", "-show_entries", "format=duration",
                "-of", "default=noprint_wrappers=1:nokey=1", path,
            ],
            capture_output=True, text=True, check=False,
        )
        return float(out.stdout.strip())
    except (ValueError, subprocess.SubprocessError):
        return None


def _even_timestamps(duration: float, count: int) -> list[float]:
    if not duration or duration <= 0:
        return [0.0] * count
    # Space frames across the middle, skipping the very start/end.
    step = duration / (count + 1)
    return [round(step * (i + 1), 2) for i in range(count)]


# --------------------------------------------------------------------------- #
# Tool: download_media
# --------------------------------------------------------------------------- #
@mcp.tool()
def download_media(
    url: str, audio_only: bool = False, output_dir: Optional[str] = None
) -> str:
    """Download the raw video (or just the audio) to a local folder.

    Args:
        url: The full video URL.
        audio_only: If true, extract audio only (m4a).
        output_dir: Where to save. Defaults to VIDEO_READER_DOWNLOAD_DIR
                    (~/Downloads/video-reader).
    """
    import yt_dlp

    out_dir = output_dir or DOWNLOAD_DIR
    os.makedirs(out_dir, exist_ok=True)

    # Douyin: scrape the play URL and stream it (yt-dlp can't reach it).
    if _is_douyin(url) and _douyin is not None:
        try:
            d = _douyin.extract(url, cookiefile=COOKIES_FILE or None)
            if not d.get("play_url"):
                return json.dumps(
                    {"error": "Douyin: no playable URL found."}, ensure_ascii=False
                )
            safe = re.sub(r"[^\w一-鿿 -]", "", (d.get("title") or "douyin"))[:60].strip()
            dest = os.path.join(out_dir, f"{safe} [{d['id']}].mp4")
            if not _douyin_download_video(d["play_url"], dest):
                return json.dumps(
                    {"error": "Douyin: video stream download failed."},
                    ensure_ascii=False,
                )
            return json.dumps(
                {"saved_to": dest, "title": d.get("title")}, ensure_ascii=False
            )
        except Exception as e:  # noqa: BLE001
            return json.dumps({"error": f"Douyin: {e}"}, ensure_ascii=False)

    if audio_only:
        fmt_opts = {
            "format": "bestaudio/best",
            "postprocessors": [
                {"key": "FFmpegExtractAudio", "preferredcodec": "m4a"}
            ],
        }
    else:
        fmt_opts = {"format": "bestvideo*+bestaudio/best"}

    opts = _ydl_opts(
        {
            "skip_download": False,
            "outtmpl": os.path.join(out_dir, "%(title).80s [%(id)s].%(ext)s"),
            **fmt_opts,
        },
        url=url,
    )
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=True)
            path = ydl.prepare_filename(info)
        # Audio postprocessing may have changed the extension.
        if audio_only:
            base = os.path.splitext(path)[0]
            cand = glob.glob(base + ".*")
            if cand:
                path = cand[0]
        return json.dumps(
            {"saved_to": path, "title": info.get("title")},
            ensure_ascii=False,
        )
    except Exception as e:  # noqa: BLE001
        return json.dumps({"error": f"Download failed: {e}"}, ensure_ascii=False)


# --------------------------------------------------------------------------- #
if __name__ == "__main__":
    mcp.run()
