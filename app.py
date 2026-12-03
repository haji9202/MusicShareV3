import os
import uuid
import time
from threading import Lock, Thread

from flask import (
    Flask, request, jsonify, send_file, render_template,
    session, redirect, url_for
)

from yt_dlp import YoutubeDL
from automix import automix_make_next_track      # ★ 통합 버전만 사용

app = Flask(__name__)
app.secret_key = "CHANGE_THIS"

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
os.makedirs(DATA_DIR, exist_ok=True)

ROOMS = {}
ROOM_LOCK = Lock()


# ===========================
# 유틸
# ===========================

def generate_room_code():
    return uuid.uuid4().hex[:6].upper()


def run_async(func, *args, **kwargs):
    t = Thread(target=func, args=args, kwargs=kwargs, daemon=True)
    t.start()


def download_audio(url: str, room_code: str, name: str) -> dict:
    """Download audio and return dict with path, title, thumbnail, duration."""
    room_dir = os.path.join(DATA_DIR, room_code)
    os.makedirs(room_dir, exist_ok=True)

    outtmpl = os.path.join(room_dir, f"{name}.%(ext)s")

    ydl_opts = {
        "format": "bestaudio/best",
        "outtmpl": outtmpl,
        "quiet": True,
        "postprocessors": [{
            "key": "FFmpegExtractAudio",
            "preferredcodec": "mp3",
            "preferredquality": "192",
        }],
    }

    with YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=True)

    title = info.get("title", name)
    thumbnail = info.get("thumbnail", "")
    artist = info.get("uploader", "") or info.get("artist", "")
    duration = info.get("duration", 0)

    return {
        "path": os.path.join(room_dir, f"{name}.mp3"),
        "title": title,
        "thumbnail": thumbnail,
        "artist": artist,
        "duration": duration,
    }


def create_room():
    code = generate_room_code()
    with ROOM_LOCK:
        ROOMS[code] = {
            "code": code,
            "current_file": None,
            "version": 0,
            "is_playing": False,
            "position": 0.0,
            "last_update": time.time(),
            "playlist": [],
            "is_loading": False,
            "automix_enabled": False,
            "track_meta": {},  # path -> {title, thumbnail, artist, duration}
        }
    return code



def get_room(code):
    with ROOM_LOCK:
        return ROOMS.get(code)


def update_room(code, **kwargs):
    with ROOM_LOCK:
        room = ROOMS.get(code)
        if not room:
            return

        file_changed = False

        if "current_file" in kwargs:
            if room.get("current_file") != kwargs["current_file"]:
                file_changed = True

        room.update(kwargs)

        # ★ 플레이리스트 비었으면 초기화
        if isinstance(room.get("playlist"), list) and len(room["playlist"]) == 0:
            room["current_file"] = None
            room["is_playing"] = False
            room["position"] = 0.0
            room["version"] += 1   # 파일 변경 알림
            room["last_update"] = time.time()
            return

        if file_changed:
            room["version"] += 1

        room["last_update"] = time.time()



# ==========================================
# ★ 통합 자동 믹스 엔진
# ==========================================

# def automix_apply(code, fileA, fileB, initial=False):
#     room = get_room(code)
#     if not room:
#         return
#
#     update_room(code, is_loading=True)
#
#     room_dir = os.path.join(DATA_DIR, code)
#     os.makedirs(room_dir, exist_ok=True)
#
#     prefix = "initmix" if initial else f"mix_{int(time.time())}"
#
#     try:
#         result = automix_split_files(fileA, fileB, room_dir, prefix=prefix)
#     except Exception as e:
#         print("AUTOMIX ERROR:", e)
#         update_room(code, is_loading=False)
#         return
#
#     mix = result["mix"]
#     t1 = float(result.get("t1", 0.0))
#
#     room = get_room(code)
#     if not room:
#         return
#
#     old_pl = list(room.get("playlist", []))
#
#     # playlist에서 fileA, fileB 위치 찾기
#     try:
#         idxA = old_pl.index(fileA)
#         idxB = old_pl.index(fileB)
#     except ValueError:
#         update_room(code, is_loading=False)
#         return
#
#     # fileA~fileB 사이에 이전 믹스가 있으면 제거
#     new_pl = []
#     for i, p in enumerate(old_pl):
#         if i == idxA:
#             new_pl.append(p)
#             new_pl.append(mix)  # fileA 바로 뒤에 새 mix 삽입
#         elif idxA < i < idxB and "_mix" in os.path.basename(p):
#             continue  # 옛날 mix는 버림
#         else:
#             new_pl.append(p)
#
#     update_room(
#         code,
#         playlist=new_pl,
#         is_loading=False,
#         pending_mix=mix,
#         pending_from=fileA,
#         mix_trigger_time=t1,
#         pending_tail_target=fileB,  # mix 끝나면 넘어갈 대상 파일
#         pending_tail_offset=float(result["tail_offset"])
#     )


def automix_replace_next(code, fileA, fileB):
    room = get_room(code)
    if not room:
        return

    update_room(code, is_loading=True)

    room_dir = os.path.join(DATA_DIR, code)
    os.makedirs(room_dir, exist_ok=True)

    try:
        res = automix_make_next_track(
            fileA, fileB, room_dir,
            overlap_sec=12.0,
            search_window_sec=30.0,
            step_sec=1.0,
        )
    except Exception as e:
        print("AUTOMIX ERROR:", e)
        update_room(code, is_loading=False)
        return

    newB_path = res["newB"]
    t1 = float(res["t1"])
    mix_offset = float(res["mix_offset"])

    room = get_room(code)
    if not room:
        return

    pl = list(room.get("playlist", []))

    # B -> B' 교체
    try:
        idxB = pl.index(fileB)
        pl[idxB] = newB_path
    except ValueError:
        update_room(code, is_loading=False)
        return

    # 원본 B 제거
    try:
        if os.path.exists(fileB):
            os.remove(fileB)
    except:
        pass

    # --- 파일별 믹스정보 추가 ---
    mix_map = room.get("mix_map", {})
    mix_map[fileA] = {
        "t1": t1,
        "offset": mix_offset,
        "next": newB_path
    }

    # --- track_meta 이전: B -> B' ---
    track_meta = dict(room.get("track_meta", {}))
    if fileB in track_meta:
        track_meta[newB_path] = track_meta[fileB]

    update_room(
        code,
        playlist=pl,
        is_loading=False,
        mix_map=mix_map,
        track_meta=track_meta
    )


# ============================
# 백그라운드 LOAD
# ============================

def load_worker(code, url):
    try:
        result = download_audio(url, code, f"track_{int(time.time())}")
        file_path = result["path"]
    except Exception as e:
        print("DOWNLOAD ERROR:", e)
        update_room(code, is_loading=False)
        return

    room = get_room(code)
    if not room:
        return

    playlist = list(room["playlist"])
    playlist.append(file_path)

    # Store track metadata
    track_meta = dict(room.get("track_meta", {}))
    track_meta[file_path] = {
        "title": result.get("title", ""),
        "thumbnail": result.get("thumbnail", ""),
        "artist": result.get("artist", ""),
        "duration": result.get("duration", 0),
    }

    kwargs = {
        "playlist": playlist,
        "is_loading": False,
        "track_meta": track_meta,
    }

    # 첫 트랙
    if room["current_file"] is None:
        kwargs["current_file"] = file_path
        kwargs["position"] = 0.0

    update_room(code, **kwargs)

    # ★ 오토믹스 ON이면 바로 직전 곡과 믹스된 B’로 교체
    room = get_room(code)
    if room and room.get("automix_enabled"):
        pl = list(room["playlist"])
        if len(pl) >= 2:
            fileA = pl[-2]  # 이전 곡
            fileB = pl[-1]  # 방금 추가된 곡
            run_async(automix_replace_next, code, fileA, fileB)


# ============================
# ROUTES
# ============================

@app.route("/")
def landing():
    return render_template("landing.html")


@app.route("/host")
def host():
    room = create_room()
    session["role"] = "host"
    session["room"] = room
    return redirect(url_for("room_page", code=room))


@app.route("/join", methods=["POST"])
def join():
    code = request.form.get("code", "").upper().strip()
    session["role"] = "guest"
    session["room"] = code
    return redirect(url_for("room_page", code=code))


@app.route("/room/<code>")
def room_page(code):
    room = get_room(code)
    if not room:
        return "존재하지 않는 방", 404
    role = session.get("role", "guest")
    return render_template("room.html", code=code, role=role)


# ============================
# API – 상태
# ============================

@app.route("/api/state/<code>")
def api_state(code):
    room = get_room(code)
    if not room:
        return jsonify({"error": "no room"}), 404
    return jsonify(room)


@app.route("/api/set_state/<code>", methods=["POST"])
def api_set_state(code):
    role = session.get("role", "guest")
    if role != "host":
        return jsonify({"error": "host only"}), 403

    data = request.json or {}
    # ★ 허용 키 확장
    allowed = {k: data[k] for k in (
        "position", "is_playing", "current_file",
        "mix_trigger_time", "mix_offset",
    ) if k in data}

    if "current_file" in allowed:
        pass  # 아무 것도 하지 마라

    update_room(code, **allowed)
    return jsonify({"ok": True})



# ============================
# LOAD API
# ============================

@app.route("/api/load/<code>", methods=["POST"])
def api_load(code):
    role = session.get("role", "guest")
    if role != "host":
        return jsonify({"error": "host only"}), 403

    url = (request.json or {}).get("url")
    if not url:
        return jsonify({"error": "no url"}), 400

    update_room(code, is_loading=True)
    run_async(load_worker, code, url)

    return jsonify({"ok": True})


# ============================
# AUTOMIX TOGGLE
# ============================

@app.route("/api/automix/<code>", methods=["POST"])
def api_automix_toggle(code):
    role = session.get("role", "guest")
    if role != "host":
        return jsonify({"error": "host only"}), 403

    room = get_room(code)
    if not room:
        return jsonify({"error": "no room"}), 404

    new_state = not room["automix_enabled"]
    update_room(code, automix_enabled=new_state)

    # 처음 ON 했는데 playlist가 이미 2곡 → 바로 초기믹스
    room = get_room(code)
    if new_state and len(room["playlist"]) >= 2:
        pl = list(room["playlist"])
        fileA = pl[-2]
        fileB = pl[-1]
        run_async(automix_replace_next, code, fileA, fileB)

    return jsonify({"automix_enabled": new_state})


# ============================
# 스트리밍
# ============================

@app.route("/stream/<code>")
def stream_audio(code):
    room = get_room(code)
    if not room:
        return "no room", 404

    file_param = request.args.get("file")

    # 프리로드 등 특정 파일 직접 요청
    if file_param and os.path.exists(file_param):
        return send_file(file_param, mimetype="audio/mpeg")

    # 기존: current_file 요청
    if not room.get("current_file"):
        return "no file", 404

    return send_file(room["current_file"], mimetype="audio/mpeg")


# ============================
# 썸네일 프록시 (CORS 우회)
# ============================

@app.route("/api/thumb_proxy")
def thumb_proxy():
    """Proxy thumbnail images to avoid CORS issues for canvas color extraction."""
    import urllib.request
    thumb_url = request.args.get("url", "")
    if not thumb_url:
        return "no url", 400
    try:
        req = urllib.request.Request(thumb_url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = resp.read()
            content_type = resp.headers.get("Content-Type", "image/jpeg")
        from flask import Response
        return Response(data, content_type=content_type, headers={
            "Cache-Control": "public, max-age=86400"
        })
    except Exception:
        return "proxy error", 502



# # ============================
# # 연속 믹스 API
# # ============================
#
# @app.route("/api/automix_next/<code>", methods=["POST"])
# def api_automix_next(code):
#     role = session.get("role", "guest")
#     if role != "host":
#         return jsonify({"error": "host only"}), 403
#
#     data = request.json or {}
#     fileA = data.get("fileA")
#     fileB = data.get("fileB")
#
#     # mix 세그먼트끼리면 그냥 무시 (무한 루프 방지)
#     def is_mix_segment(path: str) -> bool:
#         if not path:
#             return False
#         name = os.path.basename(path)
#         return any(tag in name for tag in ["_1_head", "_2_tail", "_mix"])
#
#     if is_mix_segment(fileA) and is_mix_segment(fileB):
#         return jsonify({"ok": True, "skipped": True})
#
#     run_async(automix_apply, code, fileA, fileB, False)
#     return jsonify({"ok": True})

@app.route("/api/remove_from_playlist/<code>", methods=["POST"])
def api_remove_from_playlist(code):
    role = session.get("role", "guest")
    if role != "host":
        return jsonify({"error": "host only"}), 403

    room = get_room(code)
    if not room:
        return jsonify({"error": "no room"}), 404

    data = request.json or {}
    path = data.get("path")
    if not path:
        return jsonify({"error": "no path"}), 400

    filename = os.path.basename(path)

    new_playlist = [
        p for p in room["playlist"]
        if os.path.basename(p) != filename
    ]

    update_room(code, playlist=new_playlist)

    return jsonify({"ok": True})



# ============================

if __name__ == "__main__":
    app.run(
        host="0.0.0.0",
        port=60000,
        debug=True,
    )
