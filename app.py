import os
import uuid
import time
import copy
from threading import Lock, Thread

from flask import (
    Flask, request, jsonify, send_file, render_template,
    session, redirect, url_for
)

from yt_dlp import YoutubeDL
from automix import automix_make_next_track

app = Flask(__name__)
# 운영 시에는 환경변수로 고정 키를 지정하세요. (미지정 시 재시작마다 세션이 초기화됨)
app.secret_key = os.environ.get("MUSICSHARE_SECRET_KEY") or os.urandom(32).hex()

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
os.makedirs(DATA_DIR, exist_ok=True)

ROOMS = {}
ROOM_LOCK = Lock()
DUET_LOCK = Lock()   # 듀엣 믹스는 GPU를 많이 써서 한 번에 하나씩


# ===========================
# 유틸
# ===========================

def generate_room_code():
    return uuid.uuid4().hex[:6].upper()


def run_async(func, *args, **kwargs):
    t = Thread(target=func, args=args, kwargs=kwargs, daemon=True)
    t.start()


def download_audio(url: str, room_code: str, name: str) -> str:
    room_dir = os.path.join(DATA_DIR, room_code)
    os.makedirs(room_dir, exist_ok=True)

    outtmpl = os.path.join(room_dir, f"{name}.%(ext)s")

    ydl_opts = {
        "format": "bestaudio/best",
        "outtmpl": outtmpl,
        "quiet": True,
        "noplaylist": True,
        "postprocessors": [{
            "key": "FFmpegExtractAudio",
            "preferredcodec": "mp3",
            "preferredquality": "192",
        }],
    }

    with YoutubeDL(ydl_opts) as ydl:
        ydl.extract_info(url, download=True)

    return os.path.join(room_dir, f"{name}.mp3")


def is_host(code):
    """호스트 권한은 자신이 만든 방에만 유효하다."""
    return session.get("role") == "host" and session.get("room") == code


def create_room():
    code = generate_room_code()
    with ROOM_LOCK:
        ROOMS[code] = {
            "code": code,
            "current_file": None,
            "version": 0,
            "is_playing": False,
            "position": 0.0,
            "position_time": time.time(),
            "last_update": time.time(),
            "playlist": [],
            "loading_count": 0,
            "automix_enabled": False,
            "mix_map": {},
            "duet_status": None,
        }
    return code


def get_room(code):
    """방 상태의 스냅샷(깊은 복사)을 돌려준다. 수정은 update_room/mutate_room으로만."""
    with ROOM_LOCK:
        room = ROOMS.get(code)
        return copy.deepcopy(room) if room else None


def _apply(room, **kwargs):
    """ROOM_LOCK을 잡은 상태에서 호출해야 한다."""
    file_changed = (
        "current_file" in kwargs
        and room.get("current_file") != kwargs["current_file"]
    )

    room.update(kwargs)
    now = time.time()

    if "position" in kwargs:
        room["position_time"] = now

    # 플레이리스트가 비었으면 초기화
    if not room["playlist"]:
        if room["current_file"] is not None:
            room["version"] += 1
        room["current_file"] = None
        room["is_playing"] = False
        room["position"] = 0.0
        room["position_time"] = now
    elif file_changed:
        room["version"] += 1

    room["last_update"] = now


def update_room(code, **kwargs):
    with ROOM_LOCK:
        room = ROOMS.get(code)
        if room:
            _apply(room, **kwargs)


def mutate_room(code, fn):
    """lock 안에서 fn(room)을 실행한다. fn이 dict를 반환하면 그 값으로 _apply.
    읽기-수정-쓰기를 원자적으로 처리해 동시 요청 시 곡이 유실되지 않게 한다."""
    with ROOM_LOCK:
        room = ROOMS.get(code)
        if not room:
            return None
        changes = fn(room)
        if changes is not None:
            _apply(room, **changes)
        return changes


def change_loading(code, delta):
    def fn(room):
        room["loading_count"] = max(0, room["loading_count"] + delta)
        return {}
    mutate_room(code, fn)


def resolve_file(room, name):
    """클라이언트가 보낸 파일 이름을 이 방에 속한 실제 경로로 바꾼다.
    플레이리스트에 없는 파일은 None (임의 경로 접근 차단)."""
    if not name:
        return None
    name = os.path.basename(str(name))
    for p in room["playlist"]:
        if os.path.basename(p) == name:
            return p
    return None


def client_view(room):
    """서버 내부 경로를 숨기고 파일 이름만 노출한 상태."""
    def b(p):
        return os.path.basename(p) if p else p

    return {
        "code": room["code"],
        "current_file": b(room["current_file"]),
        "version": room["version"],
        "is_playing": room["is_playing"],
        "position": room["position"],
        "position_time": room["position_time"],
        "server_time": time.time(),
        "playlist": [b(p) for p in room["playlist"]],
        "is_loading": room["loading_count"] > 0,
        "automix_enabled": room["automix_enabled"],
        "mix_map": {
            b(k): {**v, "next": b(v.get("next"))}
            for k, v in room.get("mix_map", {}).items()
        },
        "duet_status": room.get("duet_status"),
    }


# ==========================================
# 오토믹스: B를 "A→B 크로스페이드가 포함된 B'"로 교체
# ==========================================

def automix_replace_next(code, fileA, fileB):
    if not get_room(code):
        return

    change_loading(code, +1)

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
        change_loading(code, -1)
        return

    newB_path = res["newB"]
    replaced = {"ok": False}

    def fn(room):
        room["loading_count"] = max(0, room["loading_count"] - 1)
        pl = list(room["playlist"])
        # 믹스하는 동안 A나 B가 지워졌거나, B가 이미 재생 중이면 교체하지 않는다
        if fileA not in pl or fileB not in pl or room["current_file"] == fileB:
            return {}
        pl[pl.index(fileB)] = newB_path
        mix_map = dict(room.get("mix_map", {}))
        mix_map[fileA] = {
            "t1": float(res["t1"]),
            "offset": float(res["mix_offset"]),
            "next": newB_path,
        }
        replaced["ok"] = True
        return {"playlist": pl, "mix_map": mix_map}

    mutate_room(code, fn)

    # 사용되지 않는 쪽 파일 정리
    stale = fileB if replaced["ok"] else newB_path
    try:
        if os.path.exists(stale):
            os.remove(stale)
    except OSError:
        pass


# ============================
# 백그라운드 LOAD
# ============================

def load_worker(code, url):
    try:
        file_path = download_audio(url, code, f"track_{uuid.uuid4().hex[:8]}")
    except Exception as e:
        print("DOWNLOAD ERROR:", e)
        change_loading(code, -1)
        return

    mix_pair = {}

    def fn(room):
        room["loading_count"] = max(0, room["loading_count"] - 1)
        playlist = room["playlist"] + [file_path]
        changes = {"playlist": playlist}
        if room["current_file"] is None:
            changes["current_file"] = file_path
            changes["position"] = 0.0
        if room["automix_enabled"] and len(playlist) >= 2:
            mix_pair["pair"] = (playlist[-2], playlist[-1])
        return changes

    mutate_room(code, fn)

    # 오토믹스 ON이면 직전 곡과 믹스된 B'로 교체
    if "pair" in mix_pair:
        run_async(automix_replace_next, code, *mix_pair["pair"])


# ============================
# 듀엣 믹스 (같은 노래 두 버전 → 좌우 듀엣)
# ============================

def set_duet_status(code, msg):
    def fn(room):
        room["duet_status"] = msg
        return None
    mutate_room(code, fn)


def download_with_retry(url, code, name, tries=3):
    last = None
    for _ in range(tries):
        try:
            return download_audio(url, code, name)
        except Exception as e:   # 유튜브 403이 간헐적으로 발생
            last = e
            time.sleep(2)
    raise last


def duet_worker(code, main_url, sub_url, match_key=True):
    tag = uuid.uuid4().hex[:8]
    tmp_files = []
    try:
        set_duet_status(code, "메인 곡 다운로드 중")
        main_path = download_with_retry(main_url, code, f"duetsrc_{tag}_main")
        tmp_files.append(main_path)
        set_duet_status(code, "서브 곡 다운로드 중")
        sub_path = download_with_retry(sub_url, code, f"duetsrc_{tag}_sub")
        tmp_files.append(sub_path)

        set_duet_status(code, "믹스 대기 중")
        with DUET_LOCK:
            # 좌우음향 모드: 각 원곡 그대로 한쪽 귀에, 키가 낮은 곡만 높은 쪽 키로 맞춤
            from duet import make_lr_duet
            out_path = os.path.join(DATA_DIR, code, f"duet_{tag}.mp3")
            info = make_lr_duet(main_path, sub_path, out_path, match_key=match_key,
                                progress=lambda m: set_duet_status(code, m))
        print("DUET:", info)

        if info["pitch_shift"]:
            who = "메인" if info["lower"] == "main" else "서브"
            key_msg = f"{who} 곡 +{info['pitch_shift']}반음 키 맞춤"
        elif not match_key:
            key_msg = "키 맞춤 끔 (원키 그대로)"
        else:
            key_msg = "키 동일"

        def fn(room):
            room["loading_count"] = max(0, room["loading_count"] - 1)
            room["duet_status"] = (
                f"완료: {key_msg} ({info['main_key']} / {info['sub_key']})"
            )
            changes = {"playlist": room["playlist"] + [out_path]}
            if room["current_file"] is None:
                changes["current_file"] = out_path
                changes["position"] = 0.0
            return changes
        mutate_room(code, fn)
    except Exception as e:
        print("DUET ERROR:", repr(e))
        def fn(room):
            room["loading_count"] = max(0, room["loading_count"] - 1)
            room["duet_status"] = f"실패: {e}"
            return None
        mutate_room(code, fn)
    finally:
        for f in tmp_files:
            try:
                os.remove(f)
            except OSError:
                pass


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
    if not get_room(code):
        return "존재하지 않는 방", 404
    # 자기가 만든 방에 다시 들어오는 경우는 호스트 유지
    if not is_host(code):
        session["role"] = "guest"
        session["room"] = code
    return redirect(url_for("room_page", code=code))


@app.route("/room/<code>")
def room_page(code):
    if not get_room(code):
        return "존재하지 않는 방", 404
    role = "host" if is_host(code) else "guest"
    return render_template("room.html", code=code, role=role)


# ============================
# API – 상태
# ============================

@app.route("/api/state/<code>")
def api_state(code):
    room = get_room(code)
    if not room:
        return jsonify({"error": "no room"}), 404
    return jsonify(client_view(room))


@app.route("/api/set_state/<code>", methods=["POST"])
def api_set_state(code):
    if not is_host(code):
        return jsonify({"error": "host only"}), 403

    data = request.json or {}

    def fn(room):
        changes = {}
        if "position" in data:
            try:
                changes["position"] = max(0.0, float(data["position"]))
            except (TypeError, ValueError):
                pass
        if "is_playing" in data:
            changes["is_playing"] = bool(data["is_playing"])
        if "current_file" in data:
            path = resolve_file(room, data["current_file"])
            if path:
                changes["current_file"] = path
        return changes

    if mutate_room(code, fn) is None:
        return jsonify({"error": "no room"}), 404
    return jsonify({"ok": True})


# ============================
# LOAD API
# ============================

@app.route("/api/load/<code>", methods=["POST"])
def api_load(code):
    if not is_host(code):
        return jsonify({"error": "host only"}), 403

    url = (request.json or {}).get("url")
    if not url:
        return jsonify({"error": "no url"}), 400

    if not get_room(code):
        return jsonify({"error": "no room"}), 404

    change_loading(code, +1)
    run_async(load_worker, code, url)

    return jsonify({"ok": True})


# ============================
# DUET MIX
# ============================

@app.route("/api/duet/<code>", methods=["POST"])
def api_duet(code):
    if not is_host(code):
        return jsonify({"error": "host only"}), 403

    data = request.json or {}
    main_url = (data.get("main_url") or "").strip()
    sub_url = (data.get("sub_url") or "").strip()
    match_key = bool(data.get("match_key", True))
    if not main_url or not sub_url:
        return jsonify({"error": "메인/서브 URL을 모두 입력하세요"}), 400

    if not get_room(code):
        return jsonify({"error": "no room"}), 404

    change_loading(code, +1)
    set_duet_status(code, "시작")
    run_async(duet_worker, code, main_url, sub_url, match_key)
    return jsonify({"ok": True})


# ============================
# AUTOMIX TOGGLE
# ============================

@app.route("/api/automix/<code>", methods=["POST"])
def api_automix_toggle(code):
    if not is_host(code):
        return jsonify({"error": "host only"}), 403

    result = {}

    def fn(room):
        new_state = not room["automix_enabled"]
        result["state"] = new_state
        pl = room["playlist"]
        # 처음 ON 했는데 플레이리스트가 이미 2곡 이상 → 마지막 두 곡 믹스
        if new_state and len(pl) >= 2 and pl[-2] not in room.get("mix_map", {}):
            result["pair"] = (pl[-2], pl[-1])
        return {"automix_enabled": new_state}

    if mutate_room(code, fn) is None:
        return jsonify({"error": "no room"}), 404

    if "pair" in result:
        run_async(automix_replace_next, code, *result["pair"])

    return jsonify({"automix_enabled": result["state"]})


# ============================
# 스트리밍
# ============================

@app.route("/stream/<code>")
def stream_audio(code):
    room = get_room(code)
    if not room:
        return "no room", 404

    file_param = request.args.get("file")
    if file_param:
        # 이 방 플레이리스트에 있는 파일만 허용
        path = resolve_file(room, file_param)
    else:
        path = room.get("current_file")

    if not path or not os.path.exists(path):
        return "no file", 404

    return send_file(path, mimetype="audio/mpeg")


@app.route("/api/remove_from_playlist/<code>", methods=["POST"])
def api_remove_from_playlist(code):
    if not is_host(code):
        return jsonify({"error": "host only"}), 403

    data = request.json or {}
    path = data.get("path")
    if not path:
        return jsonify({"error": "no path"}), 400

    filename = os.path.basename(str(path))
    delete_file = bool(data.get("delete_file"))   # 사용자가 직접 삭제한 경우 디스크 파일도 지움
    removed_paths = []

    def fn(room):
        pl = room["playlist"]
        removed = [p for p in pl if os.path.basename(p) == filename]
        if not removed:
            return {}
        removed_paths.extend(removed)
        new_pl = [p for p in pl if p not in removed]
        # 지운 곡에서 출발하거나, 지운 곡으로 넘어가는 오토믹스 전환은 모두 제거
        mix_map = {
            k: v for k, v in room.get("mix_map", {}).items()
            if k not in removed and v.get("next") not in removed
        }
        changes = {"playlist": new_pl, "mix_map": mix_map}

        # 재생 중인 곡을 지우면 바로 다음 곡으로, 다음 곡이 없으면 첫 곡에서 정지
        cur = room["current_file"]
        if cur in removed and new_pl:
            idx = pl.index(cur)
            nxt = next((p for p in pl[idx + 1:] if p not in removed), None)
            if nxt:
                changes.update(current_file=nxt, position=0.0)
            else:
                changes.update(current_file=new_pl[0], position=0.0, is_playing=False)
        return changes

    if mutate_room(code, fn) is None:
        return jsonify({"error": "no room"}), 404

    if delete_file:
        for p in removed_paths:
            try:
                os.remove(p)
            except OSError:
                pass   # 게스트가 스트리밍 중이라 잠겨 있으면 남겨둠

    return jsonify({"ok": True, "removed": len(removed_paths)})


# ============================

if __name__ == "__main__":
    app.run(
        host="0.0.0.0",
        port=60000,
        debug=os.environ.get("FLASK_DEBUG") == "1",
    )
