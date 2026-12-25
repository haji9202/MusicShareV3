import datetime
import os
import re
import shutil
import sys
import time
from pathlib import Path

from yt_dlp import YoutubeDL
from yt_dlp.utils import DownloadError
from yt_dlp.version import __version__ as YT_DLP_VERSION


COVER_TYPES = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
               ".webp": "image/webp", ".avif": "image/avif"}
MAX_TRACK_SECONDS = 20 * 60      # 이보다 긴 영상(방송 다시보기 등)은 노래가 아니라고 보고 받지 않음
JS_RUNTIMES = ("deno", "node", "bun")
STALE_AFTER_DAYS = 60            # 유튜브가 자주 바뀌어서 이보다 오래된 yt-dlp 는 받기에 실패하기 쉽다
ANSI = re.compile(r"\x1b\[[0-9;]*m")


class TrackRejected(ValueError):
    """받지 않기로 한 영상 (너무 긴 영상, 생방송). 메시지는 그대로 사용자에게 보여 준다."""


class TrackFailed(ValueError):
    """유튜브에서 받지 못함. 메시지는 사용자에게 보여 줄 짧은 문장 (원래 오류는 yt-dlp 가 서버 로그에 남긴다)."""


def failure_message(error):
    """yt-dlp 오류를 사용자에게 보여 줄 짧은 문장으로 (색 코드·내부 주소 없이)."""
    text = ANSI.sub("", str(error))
    if "HTTP Error 403" in text:
        return "유튜브가 다운로드를 막았어요 (HTTP 403). 잠시 뒤 다시 해 보세요."
    if "not a bot" in text or "Sign in to confirm" in text:
        return "유튜브가 서버 접속을 막았어요. 잠시 뒤 다시 해 보세요."
    if any(word in text for word in ("Private video", "Video unavailable", "This video is not available",
                                      "members-only", "available to this channel's members")):
        return "볼 수 없는 영상이에요 (비공개·삭제·지역 제한 등)."
    return "곡을 가져오지 못했어요. 링크와 영상의 공개 상태를 확인해 주세요."


def js_runtime():
    """yt-dlp 가 유튜브의 JS 문제를 풀 때 쓸 실행기 {이름: {"path": 경로}}, 없으면 None.
    이게 없으면 유튜브가 영상 받기를 403 으로 막는다. 서비스 계정의 PATH 에 node·deno 가 없으면
    환경 변수 MUSICSHARE_JS_RUNTIME 에 실행 파일 경로를 준다 (예: /usr/local/bin/deno)."""
    configured = os.environ.get("MUSICSHARE_JS_RUNTIME", "").strip()
    for candidate in ([configured] if configured else []) + list(JS_RUNTIMES):
        path = shutil.which(candidate)
        name = path and next((n for n in JS_RUNTIMES if n in Path(path).stem.lower()), None)
        if name:
            return {name: {"path": path}}
    return None


def _ydl_options(**options):
    """모든 yt-dlp 호출에 공통: 조용히, 색 코드 없이, JS 실행기 지정"""
    base = {"quiet": True, "color": "never"}
    runtime = js_runtime()
    if runtime:
        base["js_runtimes"] = runtime
    return {**base, **options}


def _ffmpeg_dir():
    # A project-local FFmpeg also works when Python is started without activating the venv.
    scripts = Path(sys.executable).parent
    return str(scripts) if (scripts / "ffmpeg.exe").is_file() else None


def environment_report():
    """서버를 켤 때 로그에 남길 점검 결과: 유튜브에서 곡을 받는 데 필요한 것들이 갖춰졌는지"""
    runtime = js_runtime()
    js = "없음"
    if runtime:
        name, conf = next(iter(runtime.items()))
        js = f"{name} ({conf['path']})"
    ffmpeg = shutil.which("ffmpeg", path=_ffmpeg_dir()) or shutil.which("ffmpeg") or "없음"
    lines = [f"[유튜브 받기] yt-dlp {YT_DLP_VERSION} · JS 실행기 {js} · FFmpeg {ffmpeg}"]
    if not runtime:
        lines.append("  경고: Node.js 나 Deno 를 찾지 못했어요. 유튜브가 영상 받기를 403 으로 막을 수 있어요. "
                     "설치하거나 MUSICSHARE_JS_RUNTIME 에 실행 파일 경로를 지정하세요.")
    try:
        released = datetime.date(*map(int, YT_DLP_VERSION.split(".")[:3]))
    except ValueError:
        released = None
    if released and (datetime.date.today() - released).days > STALE_AFTER_DAYS:
        lines.append(f"  경고: yt-dlp 가 {released} 판이에요. 유튜브 변경 때문에 받기가 실패할 수 있으니 "
                     "pip install -U \"yt-dlp[default]\" 로 업데이트하세요.")
    if ffmpeg == "없음":
        lines.append("  경고: FFmpeg 를 찾지 못했어요. 받은 곡을 mp3 로 바꿀 수 없어요.")
    return "\n".join(lines)


def track_rejection(info):
    """곡으로 받지 않을 영상이면 그 이유(사용자에게 보여 줄 문장), 받아도 되면 None.
    길이를 모르는 영상은 받는다."""
    if info.get("is_live") or info.get("live_status") in ("is_live", "is_upcoming"):
        return "생방송이나 예정된 방송은 넣을 수 없어요."
    if (info.get("duration") or 0) > MAX_TRACK_SECONDS:
        return f"{MAX_TRACK_SECONDS // 60}분이 넘는 영상은 넣을 수 없어요."
    return None


def _progress_hooks(progress):
    """yt-dlp 훅 → progress(phase, percent). phase: "download"(percent 0~99 또는 모름 None)·"convert"(None).
    받기가 끝나도 MP3 변환이 남아 있으므로 100% 대신 99% 까지만 보내고 이어서 "convert" 를 보낸다."""
    def on_download(d):
        if d.get("status") == "finished":
            progress("convert", None)
        elif d.get("status") == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate")
            done = d.get("downloaded_bytes")
            ratio = None
            if total and done is not None:
                ratio = done / total
            elif d.get("fragment_count") and d.get("fragment_index") is not None:
                ratio = d["fragment_index"] / d["fragment_count"]
            progress("download", None if ratio is None else max(0, min(99, int(ratio * 100))))

    def on_postprocess(d):
        if d.get("status") == "started":
            progress("convert", None)

    return {"progress_hooks": [on_download], "postprocessor_hooks": [on_postprocess]}


def download_track(url, directory, name, *, artwork=True, attempts=1, progress=None):
    """Download one MP3 and return its path and display metadata.
    progress(phase, percent) 를 주면 받는 동안 진행을 알려 준다 (_progress_hooks).
    Raises TrackRejected for videos that are too long or live (checked before downloading),
    TrackFailed (with a message for the user) when YouTube does not let us download."""
    os.makedirs(directory, exist_ok=True)

    outtmpl = os.path.join(directory, f"{name}.%(ext)s")
    rejected = []

    def check(info, *, incomplete=False):
        # yt-dlp 가 받기 전에 부른다. 이유를 돌려주면 그 영상은 받지 않고 넘어간다.
        reason = track_rejection(info)
        if reason:
            rejected.append(reason)
        return reason

    ydl_opts = _ydl_options(
        format="bestaudio/best",
        outtmpl=outtmpl,
        noprogress=True,
        noplaylist=True,
        writethumbnail=artwork,
        match_filter=check,
        postprocessors=[{
            "key": "FFmpegExtractAudio",
            "preferredcodec": "mp3",
            "preferredquality": "192",
        }],
    )
    if progress:
        ydl_opts.update(_progress_hooks(progress))
    if _ffmpeg_dir():
        ydl_opts["ffmpeg_location"] = _ffmpeg_dir()
    with YoutubeDL(ydl_opts) as ydl:
        for attempt in range(attempts):
            try:
                info = ydl.extract_info(url, download=True)
                break
            except DownloadError as error:
                if attempt + 1 < attempts:
                    time.sleep(2)
                    continue
                if "HTTP Error 403" in str(error):
                    # 서버 관리자용: 403 은 대개 오래된 yt-dlp 나 JS 실행기(Node.js·Deno)가 없어서 생긴다
                    print("YOUTUBE 403:", url, "\n" + environment_report(), flush=True)
                raise TrackFailed(failure_message(error)) from error
    if rejected:
        raise TrackRejected(rejected[-1])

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


def list_playlist(url, limit):
    """플레이리스트의 곡 목록. 반환: (제목, [{"id","title","duration"}], 건너뛴 수, 전체 곡 수)
    비공개·삭제·생방송·너무 긴 영상은 건너뛰고, 같은 곡은 한 번만, 앞에서부터 limit 곡까지만.
    url 은 playlist?list=… 또는 (추천 믹스) watch?v=…&list=RD…"""
    ydl_opts = _ydl_options(
        skip_download=True,
        extract_flat="in_playlist",
        playlistend=limit * 2,             # 건너뛸 영상이 있어도 limit 곡을 채울 수 있게
    )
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
        if vid in seen:                    # 같은 곡이 두 번 (유튜브 뮤직 믹스 등)
            continue
        if (not VIDEO_ID.fullmatch(vid) or title.lower() in UNAVAILABLE_TITLES
                or e.get("availability") in UNAVAILABLE or track_rejection(e)):
            skipped += 1
            continue
        seen.add(vid)
        tracks.append({"id": vid, "title": title or vid, "duration": e.get("duration") or 0})
    total = info.get("playlist_count") or len(raw)
    return info.get("title") or "플레이리스트", tracks, skipped, total
