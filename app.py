import os
import uuid
import time
import datetime
from threading import Lock
from functools import wraps

from flask import (
    Flask, request, jsonify, send_file, render_template,
    redirect, url_for
)
from yt_dlp import YoutubeDL
from automix import automix_two_files
import jwt

app = Flask(__name__)
app.secret_key = "CHANGE_THIS_FLASK_SECRET"

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
os.makedirs(DATA_DIR, exist_ok=True)

ROOMS = {}
ROOM_LOCK = Lock()

# JWT 설정
JWT_SECRET = "CHANGE_THIS_JWT_SECRET"
JWT_ALGO = "HS256"


# 유틸 함수
def generate_room_code():
    return uuid.uuid4().hex[:6].upper()


def download_audio(url: str, room_code: str, name: str) -> str:
    room_dir = os.path.join(DATA_DIR, room_code)
    os.makedirs(room_dir, exist_ok=True)

    out = os.path.join(room_dir, f"{name}.%(ext)s")

    ydl_opts = {
        "format": "bestaudio/best",
        "outtmpl": out,
        "quiet": True,
        "postprocessors": [{
            "key": "FFmpegExtractAudio",
            "preferredcodec": "mp3",
            "preferredquality": "192",
        }],
    }
    with YoutubeDL(ydl_opts) as ydl:
        ydl.extract_info(url, download=True)
        return os.path.join(room_dir, f"{name}.mp3")


def create_room():
    code = generate_room_code()
    with ROOM_LOCK:
        ROOMS[code] = {
            "code": code,
            "current_file": None,
            "version": 0,          # 파일이 바뀔 때만 증가
            "seek_version": 0,     # SEEK할 때만 증가
            "is_playing": False,
            "position": 0.0,
            "last_update": time.time(),
        }
    return code


def get_room(code):
    with ROOM_LOCK:
        return ROOMS.get(code)


def update_room(code, **kwargs):
    with ROOM_LOCK:
        if code not in ROOMS:
            return

        room = ROOMS[code]

        # 파일 변경 여부 체크
        if "current_file" in kwargs:
            if room.get("current_file") != kwargs["current_file"]:
                room["version"] += 1

        # SEEK 체크
        if kwargs.get("seek") is True:
            room["seek_version"] += 1

        # 나머지 상태 업데이트
        for k, v in kwargs.items():
            if k != "seek":
                room[k] = v

        room["last_update"] = time.time()


# JWT 함수
def create_host_token(room_code: str) -> str:
    payload = {
        "room": room_code,
        "role": "host",
        "exp": datetime.datetime.utcnow() + datetime.timedelta(days=3),
    }
    token = jwt.encode(payload, JWT_SECRET, algorithm=JWT_ALGO)
    return token if isinstance(token, str) else token.decode()


def verify_token(token: str):
    if not token:
        return None
    try:
        return jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGO])
    except:
        return None


def host_required(f):
    @wraps(f)
    def wrapper(*args, **kwargs):
        auth_header = request.headers.get("Authorization", "")
        token = auth_header.replace("Bearer ", "").strip()
        data = verify_token(token)

        if not data or data.get("role") != "host":
            return jsonify({"error": "host only"}), 403

        room_code = kwargs.get("code")
        if data.get("room") != room_code:
            return jsonify({"error": "host only"}), 403

        return f(*args, **kwargs)
    return wrapper


# Routes
@app.route("/")
def landing():
    return render_template("landing.html")


@app.route("/host")
def host():
    room = create_room()
    token = create_host_token(room)
    return redirect(url_for("room_page", code=room, token=token))


@app.route("/join", methods=["POST"])
def join():
    code = request.form.get("code", "").upper().strip()
    return redirect(url_for("room_page", code=code))


@app.route("/room/<code>")
def room_page(code):
    room = get_room(code)
    if not room:
        return "존재하지 않는 방", 404

    token = request.args.get("token", "")
    data = verify_token(token)

    role = "guest"
    if data and data.get("role") == "host" and data.get("room") == code:
        role = "host"

    return render_template("room.html", code=code, role=role, token=token)


# API
@app.route("/api/state/<code>")
def api_state(code):
    room = get_room(code)
    if not room:
        return jsonify({"error": "no room"}), 404
    return jsonify(room)


@app.route("/api/set_state/<code>", methods=["POST"])
@host_required
def api_set_state(code):
    data = request.json or {}
    update_room(code, **data)
    return jsonify({"ok": True})


@app.route("/api/load/<code>", methods=["POST"])
@host_required
def api_load(code):
    url = (request.json or {}).get("url")
    if not url:
        return jsonify({"error": "no url"}), 400

    file_path = download_audio(url, code, "current")
    update_room(code, current_file=file_path, position=0.0, is_playing=False, seek=True)
    return jsonify({"ok": True})


@app.route("/api/automix/<code>", methods=["POST"])
@host_required
def api_automix(code):
    url = (request.json or {}).get("url")
    if not url:
        return jsonify({"error": "no url"}), 400

    room = get_room(code)
    if not room or not room["current_file"]:
        return jsonify({"error": "no current track"}), 400

    first = room["current_file"]
    second = download_audio(url, code, "second")

    room_dir = os.path.join(DATA_DIR, code)
    output = os.path.join(room_dir, "automix.mp3")

    automix_two_files(first, second, output)

    update_room(code, current_file=output, position=0.0, is_playing=False, seek=True)
    return jsonify({"ok": True})


@app.route("/stream/<code>")
def stream_audio(code):
    room = get_room(code)
    if not room or not room["current_file"]:
        return "no file", 404
    return send_file(room["current_file"], mimetype="audio/mpeg")


# 실행
if __name__ == "__main__":
    app.run(
        host="0.0.0.0",
        port=60000,
        debug=True,
    )
