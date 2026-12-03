import os
import shutil
import sys
import time
from pathlib import Path

from yt_dlp import YoutubeDL
from yt_dlp.utils import DownloadError


COVER_TYPES = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
               ".webp": "image/webp", ".avif": "image/avif"}


def download_track(url, directory, name, *, artwork=True, attempts=1):
    """Download one MP3 and return its path and display metadata."""
    os.makedirs(directory, exist_ok=True)

    outtmpl = os.path.join(directory, f"{name}.%(ext)s")

    ydl_opts = {
        "format": "bestaudio/best",
        "outtmpl": outtmpl,
        "quiet": True,
        "noprogress": True,
        "noplaylist": True,
        "writethumbnail": artwork,
        "postprocessors": [{
            "key": "FFmpegExtractAudio",
            "preferredcodec": "mp3",
            "preferredquality": "192",
        }],
    }

    # A project-local FFmpeg also works when Python is started without activating the venv.
    scripts = Path(sys.executable).parent
    if (scripts / "ffmpeg.exe").is_file():
        ydl_opts["ffmpeg_location"] = str(scripts)
    if shutil.which("node"):
        ydl_opts["js_runtimes"] = {"node": {}, "deno": {}}
    with YoutubeDL(ydl_opts) as ydl:
        for attempt in range(attempts):
            try:
                info = ydl.extract_info(url, download=True)
                break
            except DownloadError:
                if attempt + 1 == attempts:
                    raise
                time.sleep(2)

    path = os.path.join(directory, f"{name}.mp3")
    if not os.path.isfile(path):
        raise ValueError("한 곡의 오디오 URL을 입력해 주세요.")
    cover = next((t["filepath"] for t in reversed(info.get("thumbnails") or [])
                  if t.get("filepath") and os.path.isfile(t["filepath"])
                  and Path(t["filepath"]).suffix.lower() in COVER_TYPES), None)
    return path, {
        "title": info.get("title") or name,
        "artist": info.get("artist") or info.get("uploader") or "",
        "duration": info.get("duration") or 0,
        "cover": cover,
    }
