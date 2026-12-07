import os
import re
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


# 플레이리스트: 영상을 받지 않고 제목·ID 만 먼저 가져온다 (yt-dlp --flat-playlist)
VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")
UNAVAILABLE_TITLES = {"[private video]", "[deleted video]", "[unavailable video]"}
UNAVAILABLE = {"private", "needs_auth", "subscriber_only", "premium_only"}
MAX_TRACK_SECONDS = 20 * 60      # 이보다 긴 영상(방송 다시보기 등)은 노래가 아니라고 보고 건너뜀


def list_playlist(url, limit):
    """플레이리스트의 곡 목록. 반환: (제목, [{"id","title","duration"}], 건너뛴 수, 전체 곡 수)
    비공개·삭제·생방송·너무 긴 영상은 건너뛰고, 같은 곡은 한 번만, 앞에서부터 limit 곡까지만.
    url 은 playlist?list=… 또는 (추천 믹스) watch?v=…&list=RD…"""
    ydl_opts = {
        "quiet": True,
        "skip_download": True,
        "extract_flat": "in_playlist",
        "playlistend": limit * 2,          # 건너뛸 영상이 있어도 limit 곡을 채울 수 있게
    }
    if shutil.which("node"):
        ydl_opts["js_runtimes"] = {"node": {}, "deno": {}}
    with YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=False)
    if info.get("_type") != "playlist":
        raise ValueError("플레이리스트가 아닙니다.")
    tracks, skipped, seen = [], 0, set()
    raw = [e for e in (info.get("entries") or []) if e]
    for e in raw:
        if len(tracks) >= limit:
            break
        vid, title = str(e.get("id") or ""), str(e.get("title") or "")
        duration = e.get("duration") or 0
        if vid in seen:                    # 같은 곡이 두 번 (유튜브 뮤직 믹스 등)
            continue
        if (not VIDEO_ID.fullmatch(vid) or title.lower() in UNAVAILABLE_TITLES
                or e.get("availability") in UNAVAILABLE
                or e.get("live_status") in ("is_live", "is_upcoming")
                or duration > MAX_TRACK_SECONDS):
            skipped += 1
            continue
        seen.add(vid)
        tracks.append({"id": vid, "title": title or vid, "duration": duration})
    total = info.get("playlist_count") or len(raw)
    return info.get("title") or "플레이리스트", tracks, skipped, total
