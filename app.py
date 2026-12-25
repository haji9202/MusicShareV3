import os
import json
import shutil
import uuid
import time
import copy
import re
import json
from pathlib import Path
from urllib.parse import urlsplit, parse_qs
from threading import Event, Lock, Thread

from flask import (
    Flask, request, jsonify, send_file, render_template,
    session, redirect, url_for
)

from flask.sessions import SecureCookieSessionInterface
from audio_download import (COVER_TYPES, VIDEO_ID, TrackFailed, TrackRejected, download_track,
                            environment_report, list_playlist)
from automix import automix_make_next_track

app = Flask(__name__)
if os.environ.get("MUSICSHARE_TRUST_PROXY") == "1":
    # Cloudflare Tunnel·ngrok 등 프록시 뒤에서 실행할 때 X-Forwarded-For 의 실제 사용자 IP 사용
    from werkzeug.middleware.proxy_fix import ProxyFix
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1)
# 운영 시에는 환경변수로 고정 키를 지정하세요. (미지정 시 재시작마다 세션이 초기화됨)
app.secret_key = os.environ.get("MUSICSHARE_SECRET_KEY") or os.urandom(32).hex()


class PortSessionInterface(SecureCookieSessionInterface):
    """세션 쿠키 이름에 포트를 붙인다. 쿠키는 포트를 구분하지 않아서, 같은 PC 에 서버를 두 개 띄우면
    서로의 쿠키를 덮어써 상태 요청마다 새 참가자가 생기고 호스트 권한이 사라진다."""
    def get_cookie_name(self, app):
        return f"{super().get_cookie_name(app)}_{request.environ.get('SERVER_PORT', '')}"


app.session_interface = PortSessionInterface()

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
os.makedirs(DATA_DIR, exist_ok=True)

ROOMS = {}
ROOM_LOCK = Lock()

# ---- 방 수명 / IP 제한 ----
# IP 하나당 동시에 열 수 있는 방 페이지는 1개. 같은 PC에서 호스트·게스트를 같이 시험할 때는
# MUSICSHARE_ONE_PAGE_PER_IP=0 으로 끈다.
ONE_PAGE_PER_IP = os.environ.get("MUSICSHARE_ONE_PAGE_PER_IP", "1") != "0"
PAGE_TTL = 15.0       # 이 시간 동안 상태 요청이 없으면 그 페이지는 닫힌 것으로 본다
NAME_MAX = 16         # 닉네임 최대 글자 수
AWAY_AFTER = 15.0     # 이 시간 동안 상태 요청이 없으면 참가자 목록에 '자리 비움'
MEMBER_DROP = 180.0   # 이 시간 동안 없으면 목록에서 뺀다 (백그라운드 탭은 1분에 한 번만 깨기도 함)
HOST_GRACE = 30.0     # 호스트 페이지가 이 시간 동안 없으면 방과 파일을 지운다 (새로고침 여유)
ORPHAN_AGE = 60.0     # 방이 없는 data 폴더는 이 시간이 지나면 지운다
# 이 시간 동안 노래를 틀지 않으면(재생도, 곡 받는 중도 아니면) 방과 파일을 지운다.
# 호스트가 '세션 종료' 없이 탭을 열어 둔 채 떠나도 방이 계속 남지 않게.
IDLE_LIMIT = float(os.environ.get("MUSICSHARE_IDLE_MINUTES", "30")) * 60
ENDED_REASONS = {}    # 지운 방 코드 -> (이유, 시각). 열려 있던 화면에 왜 닫혔는지 알려 주는 용도
PAGES = {}            # ip -> {"client": 탭 ID 또는 None(입장 직후 예약), "room": 코드, "seen": 시각}
# 플레이리스트 링크 한 번에 넣는 최대 곡 수 (긴 목록은 앞에서부터 이만큼만)
PLAYLIST_LIMIT = max(1, int(os.environ.get("MUSICSHARE_PLAYLIST_LIMIT", "50")))
DUET_LOCK = Lock()   # 듀엣 믹스는 GPU를 많이 써서 한 번에 하나씩

# 듀엣 실시간 믹스 설정 기본값. 호스트가 바꾸면 게스트도 같은 값으로 섞는다.
STUDIO_DEFAULT = {
    "mode": "stereo",      # stereo(좌우 고정) / sweep(좌우 넘기기) / alternate(소절 번갈아) / follow(높은 쪽 메인)
    "pan": 1.0,            # 좌우 벌림 0~1
    "swap": False,         # 메인/서브 좌우 바꾸기
    "both": False,         # 동시 음향: 두 곡을 양쪽 귀에 똑같이 (좌우 분리 없음)
    "sweep": 16.0,         # sweep 한 바퀴 시간(초)
    "other_gain": 0.15,    # alternate/follow 에서 쉬는 쪽 볼륨
    "loud": False,         # 성량 맞춤 (2-1)
    "chorus": False,       # 코러스 메꾸기 (2-2)
    "harmony": False,      # 화음 트랙 켜기
    "harmony_gain": 0.35,  # 화음 트랙 볼륨 (3-3)
    "key": "normal",       # DUET MIX 키 맞춤: normal(키 맞춤) / formant(목소리 톤 유지) / off(원키)
    "place": "lr",         # ONE BACKING 목소리 배치: lr(메인 보컬 왼쪽·서브 보컬 오른쪽, 반주 가운데) / center
    "vshift": 0,           # VOCAL SWAP 보컬 위치: 제안 위치에서 몇 박 옮길지 (-128 ~ 128)
}
STUDIO_MODES = ("stereo", "sweep", "alternate", "follow")
VOICE_PLACES = ("lr", "center")
VSHIFT_LIMIT = 128
DUET_KEY_MODES = ("normal", "formant", "off")


def client_ip():
    return request.remote_addr or "unknown"


def _page_active(page, now):
    return page is not None and now - page["seen"] < PAGE_TTL


def _hosted_room(ip):
    """이 IP 가 호스트인 살아 있는 방 코드 (ROOM_LOCK 안에서 호출)"""
    for code, room in ROOMS.items():
        if room.get("host_ip") == ip:
            return code
    return None


def _remove_dir_later(path, delays=(0, 3, 10, 30)):
    """방 폴더 삭제. 게스트가 받는 중이라 잠긴 파일이 있으면 몇 초 뒤 다시 시도."""
    def work():
        for d in delays:
            if d:
                time.sleep(d)
            shutil.rmtree(path, ignore_errors=True)
            if not os.path.exists(path):
                return
        print("ROOM DIR REMOVE FAILED (locked):", path)
    Thread(target=work, daemon=True).start()


def delete_room(code, reason="ended"):
    """방과 그 방의 모든 파일을 지운다 (호스트 종료·호스트 부재·오래 재생 없음)."""
    with ROOM_LOCK:
        room = ROOMS.pop(code, None)
        if room is not None:
            now = time.time()
            ENDED_REASONS[code] = (reason, now)
            for old in [c for c, (_, t) in ENDED_REASONS.items() if now - t > 3600]:
                del ENDED_REASONS[old]
        for ip in [ip for ip, page in PAGES.items() if page["room"] == code]:
            del PAGES[ip]
    _remove_dir_later(os.path.join(DATA_DIR, code))
    return room is not None


def sweep_rooms(now=None):
    """호스트가 떠난 방, 오래 노래를 틀지 않은 방, 닫힌 페이지, 방이 없는 data 폴더 정리."""
    now = now or time.time()
    with ROOM_LOCK:
        for r in ROOMS.values():
            if r.get("is_playing") or r.get("loading_count", 0) > 0 or r.get("pending"):
                r["last_active"] = now
        expired = [c for c, r in ROOMS.items() if now - r.get("host_seen", now) > HOST_GRACE]
        idle = [c for c, r in ROOMS.items()
                if c not in expired and now - r.get("last_active", now) > IDLE_LIMIT]
        for ip in [ip for ip, page in PAGES.items() if not _page_active(page, now)]:
            del PAGES[ip]
        live = set(ROOMS) - set(expired) - set(idle)
    for code in expired:
        print("ROOM EXPIRED (host left):", code)
        delete_room(code)
    for code in idle:
        print(f"ROOM EXPIRED (no music for {IDLE_LIMIT / 60:g} min):", code)
        delete_room(code, reason="idle")
    expired = expired + idle
    if os.path.isdir(DATA_DIR):
        for name in os.listdir(DATA_DIR):
            path = os.path.join(DATA_DIR, name)
            if name in live or name in expired or not os.path.isdir(path):
                continue
            try:
                if now - os.path.getmtime(path) > ORPHAN_AGE:
                    _remove_dir_later(path)
            except OSError:
                pass
    return expired


def _sweeper():
    while True:
        time.sleep(5)
        try:
            sweep_rooms()
        except Exception as e:   # 정리 실패가 서버를 멈추지 않게
            print("SWEEP ERROR:", repr(e))


Thread(target=_sweeper, daemon=True, name="room-sweeper").start()
print(environment_report(), flush=True)   # 유튜브 받기에 필요한 것(yt-dlp·Node.js/Deno·FFmpeg) 점검


def is_studio_file(p):
    return bool(p) and str(p).endswith(".duet")


def remove_files_later(paths, delays=(0, 3, 10, 30)):
    """파일 삭제. Windows 에서는 게스트가 받는 중인 파일이 잠겨 바로 지워지지 않으므로
    실패한 파일은 몇 초 뒤 다시 시도한다 (백그라운드)."""
    def work():
        left = list(paths)
        for d in delays:
            if d:
                time.sleep(d)
            still = []
            for p in left:
                try:
                    if os.path.exists(p):
                        os.remove(p)
                except OSError:
                    still.append(p)
            left = still
            if not left:
                return
        print("REMOVE FAILED (locked):", left)
    work_thread = Thread(target=work, daemon=True)
    work_thread.start()
    return work_thread


# ===========================
# 유틸
# ===========================

def generate_room_code():
    return uuid.uuid4().hex[:6].upper()


def run_async(func, *args, **kwargs):
    t = Thread(target=func, args=args, kwargs=kwargs, daemon=True)
    t.start()


def is_host(code):
    """호스트 권한은 자신이 만든 방에만 유효하다."""
    return session.get("role") == "host" and session.get("room") == code


# ============================
# 닉네임 · 참가자 목록
# ============================
# 브라우저마다 session["mid"] (비밀) 로 구분하고, 화면에는 따로 만든 공개 id(pid)만 보낸다.
# room["members"] = {mid: {"pid", "name", "named", "host", "joined", "seen"}}

def clean_name(raw):
    """닉네임 정리: 줄바꿈·연속 공백을 한 칸으로, 보이지 않는 문자 제거. 잘못되면 ValueError(안내 문구)."""
    name = " ".join(str(raw or "").split())
    name = "".join(ch for ch in name if ch.isprintable())
    if not name:
        raise ValueError("닉네임을 입력해 주세요 (공백만은 안 돼요)")
    if len(name) > NAME_MAX:
        raise ValueError(f"닉네임은 {NAME_MAX}자까지 쓸 수 있어요")
    return name


def unique_name(room, name, mid):
    """같은 방에 같은 이름이 있으면 '이름 (2)', '이름 (3)' … 으로 구분"""
    taken = {m["name"].casefold() for k, m in room.get("members", {}).items() if k != mid}
    if name.casefold() not in taken:
        return name
    n = 2
    while f"{name} ({n})".casefold() in taken:
        n += 1
    return f"{name} ({n})"


def member_id():
    mid = session.get("mid")
    if not mid:
        mid = session["mid"] = uuid.uuid4().hex
    return mid


def touch_member(room, mid, host, now, name=None):
    """ROOM_LOCK 안에서: 참가자 등록·하트비트. name 을 주면 그 이름으로 (중복이면 번호)."""
    members = room.setdefault("members", {})
    m = members.get(mid)
    if m is None:
        # 잠깐 목록에서 빠졌다 돌아온 사람은 이 브라우저 세션에 기억해 둔 이름으로
        remembered = session.get("nick") if name is None else None
        default = "호스트" if host else f"참가자 {sum(not x['host'] for x in members.values()) + 1}"
        m = members[mid] = {"pid": uuid.uuid4().hex[:10], "name": unique_name(room, remembered or default, mid),
                            "named": bool(remembered), "host": host, "joined": now, "seen": now}
    m["seen"] = now
    m["host"] = host or m["host"]
    if name is not None:
        m["name"] = unique_name(room, name, mid)
        m["named"] = True
        session["nick"] = name
    return m


def prune_members(room, now):
    members = room.get("members", {})
    for mid in [k for k, m in members.items() if now - m["seen"] > MEMBER_DROP]:
        del members[mid]


def members_view(room, mid, now):
    """호스트 먼저, 그다음 들어온 순서"""
    out = []
    for k, m in sorted(room.get("members", {}).items(), key=lambda kv: (not kv[1]["host"], kv[1]["joined"])):
        out.append({"id": m["pid"], "name": m["name"], "named": m["named"], "host": m["host"], "me": k == mid,
                    "away": now - m["seen"] > AWAY_AFTER})
    return out


def create_room(host_ip=None):
    with ROOM_LOCK:
        code = generate_room_code()
        while code in ROOMS or os.path.exists(os.path.join(DATA_DIR, code)):
            code = generate_room_code()
        ROOMS[code] = {
            "code": code,
            "current_file": None,
            "version": 0,
            "is_playing": False,
            "position": 0.0,
            "position_time": time.time(),
            "last_update": time.time(),
            "playlist": [],
            "track_meta": {},
            "load_error": None,
            "loading_count": 0,
            "pending": [],                     # 플레이리스트에서 받을 차례를 기다리는 곡 (제목·ID 만)
            "pending_worker": False,
            "downloads": [],                   # 링크 하나로 넣은 곡의 받기 진행 {"uid","phase","percent"}
            "playlist_status": None,
            "playlist_note": None,             # 상한·건너뜀 안내 (받는 동안 진행 표시 뒤에 붙음)
            "automix_enabled": False,
            "mix_map": {},
            "mix_queue": [],
            "mix_worker_active": False,
            "automix_original": {},            # 오토믹스 B' 경로 -> 원래 B {"path","meta"} (순서가 바뀌면 되돌림)
            "duet_status": None,
            "duet_confirm": None,              # 만들기 전 주의 {"id","label","reasons","seconds"} (호스트가 답할 때까지)
            "stems": {},                       # 듀엣 스템 파일 이름 -> 경로
            "studio": dict(STUDIO_DEFAULT),
            "members": {},                     # 참가자 (닉네임 · 접속 상태)
            "host_ip": host_ip,
            "host_seen": time.time(),          # 호스트 페이지가 마지막으로 상태를 받은 시각
            "last_active": time.time(),        # 마지막으로 노래를 틀거나 곡을 받던 시각 (IDLE_LIMIT)
        }
        if host_ip is not None:
            # 첫 상태 요청 전까지 이 IP 의 페이지 자리를 예약 (그사이 다른 탭이 못 끼어들게)
            PAGES[host_ip] = {"client": None, "room": code, "seen": time.time()}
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
    if room.get("is_playing"):
        room["last_active"] = now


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
    # 플레이리스트에 있는 듀엣의 스템 파일
    return room.get("stems", {}).get(name)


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
        "track_meta": {
            b(p): {"title": m["title"], "artist": m["artist"], "duration": m["duration"],
                   "method": m.get("method"),      # 듀엣 곡만: 만든 방식 (일반 곡은 None)
                   "thumbnail": url_for("artwork", code=room["code"], name=b(p)) if m["cover"] else ""}
            for p, m in room["track_meta"].items()
        },
        "load_error": room["load_error"],
        "is_loading": room["loading_count"] > 0,
        # 화면에서 '곡 받는 중'과 '오토믹스 만드는 중'을 구분해 보여 주려고 (오토믹스 작업도 loading_count 에 들어감)
        "loading_count": room["loading_count"],
        "mixing": bool(room.get("mix_worker_active")),
        "pending": [{"id": t["uid"], "title": t["title"], "duration": t["duration"],
                     "downloading": t.get("downloading", False),
                     "phase": t.get("phase"), "percent": t.get("percent")} for t in room.get("pending", [])],
        "downloads": [{"id": d["uid"], "phase": d["phase"], "percent": d["percent"]}
                      for d in room.get("downloads", [])],
        "playlist_status": room.get("playlist_status"),
        "automix_enabled": room["automix_enabled"],
        "mix_map": {
            b(k): {**v, "next": b(v.get("next"))}
            for k, v in room.get("mix_map", {}).items()
        },
        "duet_status": room.get("duet_status"),
        "duet_confirm": room.get("duet_confirm"),
        "studio": room.get("studio", STUDIO_DEFAULT),
        # DUET MIX 보컬 분석: 파일 이름 -> {"status": running·done·failed, "message"}
        "duet_analysis": {b(p): m["analysis"] for p, m in room["track_meta"].items() if m.get("analysis")},
    }


# ==========================================
# 오토믹스: B를 "A→B 크로스페이드가 포함된 B'"로 교체
# ==========================================

def automix_replace_next(code, fileA, fileB):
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
        update_room(code, load_error="오토믹스를 만들 수 없습니다. 원곡으로 재생합니다.")
        return

    newB_path = res["newB"]
    replaced = {"ok": False}

    def fn(room):
        pl = list(room["playlist"])
        # 믹스하는 동안 A나 B가 지워졌거나, B가 이미 재생 중이면 교체하지 않는다
        if (not room["automix_enabled"] or fileB not in pl or pl.index(fileB) == 0
                or pl[pl.index(fileB) - 1] != fileA or room["current_file"] == fileB):
            return {}
        pl[pl.index(fileB)] = newB_path
        mix_map = dict(room.get("mix_map", {}))
        mix_map[fileA] = {
            "t1": float(res["t1"]),
            "offset": float(res["mix_offset"]),
            "next": newB_path,
        }
        replaced["ok"] = True
        meta = room["track_meta"].pop(fileB)
        # 원곡 B 는 보관: 나중에 순서가 바뀌어 A 뒤가 아니게 되면 B' (A 끝부분이 섞인 파일) 대신 되돌린다
        room["automix_original"][newB_path] = {"path": fileB, "meta": dict(meta)}
        room["track_meta"][newB_path] = {**meta, "duration": res["duration"]}
        return {"playlist": pl, "mix_map": mix_map}

    mutate_room(code, fn)

    if not replaced["ok"]:                 # 쓰이지 않은 믹스 파일 정리
        remove_files_later([newB_path])


def queue_mix(room, fileB):
    """Called under ROOM_LOCK. One worker processes a room's transitions in playlist order."""
    if fileB not in room["mix_queue"]:
        room["mix_queue"].append(fileB)
    if not room["mix_worker_active"]:
        room["mix_worker_active"] = True
        room["loading_count"] += 1
        run_async(process_mix_queue, room["code"])


def process_mix_queue(code):
    while True:
        with ROOM_LOCK:
            room = ROOMS[code]
            if not room["mix_queue"]:
                room["mix_worker_active"] = False
                room["loading_count"] -= 1
                return
            target = room["mix_queue"].pop(0)
            playlist = room["playlist"]
            if not room["automix_enabled"] or target not in playlist:
                continue
            index = playlist.index(target)
            if not index or is_studio_file(target):
                continue
            previous = playlist[index - 1]
            if is_studio_file(previous) or previous in room["mix_map"] or target == room["current_file"]:
                continue
        automix_replace_next(code, previous, target)


# ============================
# 백그라운드 LOAD
# ============================

def append_track(room, path, metadata):
    room["track_meta"][path] = metadata
    changes = {"playlist": room["playlist"] + [path]}
    if room["current_file"] is None:
        changes.update(current_file=path, position=0.0)
    return changes


def add_downloaded(room, file_path, metadata):
    changes = append_track(room, file_path, metadata)
    if room["automix_enabled"] and room["playlist"]:
        queue_mix(room, file_path)
    return changes


def progress_reporter(code, find):
    """download_track 의 progress 콜백: find(room) 가 돌려준 항목에 phase·percent 를 적는다.
    값이 바뀔 때만 방 상태를 고친다 (yt-dlp 훅은 조각마다 불린다)."""
    last = []

    def report(phase, percent):
        if last == [phase, percent]:
            return
        last[:] = [phase, percent]

        def fn(room):
            item = find(room)
            if item is not None:
                item["phase"], item["percent"] = phase, percent
        mutate_room(code, fn)
    return report


def _drop_download(room, uid):
    room["downloads"] = [d for d in room.get("downloads", []) if d["uid"] != uid]


def load_worker(code, url):
    uid = uuid.uuid4().hex[:10]

    def register(room):
        room.setdefault("downloads", []).append({"uid": uid, "phase": "download", "percent": None})
    mutate_room(code, register)
    progress = progress_reporter(
        code, lambda room: next((d for d in room.get("downloads", []) if d["uid"] == uid), None))
    try:
        file_path, metadata = download_track(url, os.path.join(DATA_DIR, code), f"track_{uuid.uuid4().hex[:8]}",
                                             progress=progress)
    except Exception as e:
        print("DOWNLOAD ERROR:", e)
        mutate_room(code, lambda room: _drop_download(room, uid))
        update_room(code, load_error=str(e) if isinstance(e, (TrackRejected, TrackFailed))
                    else "곡을 가져오지 못했습니다. URL과 영상의 공개 상태를 확인해 주세요.")
        change_loading(code, -1)
        return

    def fn(room):
        room["loading_count"] = max(0, room["loading_count"] - 1)
        _drop_download(room, uid)
        return add_downloaded(room, file_path, metadata)

    mutate_room(code, fn)


# ============================
# 플레이리스트 링크 → 곡 목록 (제목·ID 먼저, 다운로드는 한 곡씩 순서대로)
# ============================

YOUTUBE_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be"}
LIST_ID = re.compile(r"[A-Za-z0-9_-]{2,64}")
# 로그인한 본인만 볼 수 있는 목록: 나중에 볼 동영상(WL)·좋아요(LL, 유튜브 뮤직 LM)·내 믹스(RDMM…)
PRIVATE_LISTS = ("WL", "LL", "LM")
PRIVATE_LIST_MESSAGE = ("'나중에 볼 동영상'·'좋아요'·'내 믹스' 같은 본인 목록은 유튜브 로그인이 필요해서 "
                        "가져올 수 없어요. 공개(또는 일부 공개) 재생목록이나 추천 믹스 링크를 넣어 주세요.")
NOT_YOUTUBE_MESSAGE = "유튜브 곡 링크나 플레이리스트 링크만 넣을 수 있어요."
DUET_URL_MESSAGE = "메인/서브 칸에는 유튜브 곡 링크를 넣어 주세요."
# 영상 ID 가 주소 경로에 들어가는 형식: /shorts/<ID>, /live/<ID>, /embed/<ID>, /v/<ID>, /e/<ID>
VIDEO_PATHS = ("shorts", "live", "embed", "v", "e")


def _youtube_parts(url):
    """유튜브 주소면 (urlsplit 결과, 호스트), 아니면 None.
    'youtu.be/…' 처럼 https:// 없이 붙여 넣은 주소도 받는다."""
    text = str(url or "").strip()
    if "://" not in text:
        text = "https://" + text
    try:
        parts = urlsplit(text)
        host = (parts.hostname or "").lower()
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or host not in YOUTUBE_HOSTS:
        return None
    return parts, host


def youtube_video_url(url):
    """곡 하나 링크 → 영상 ID 만 남긴 표준 주소 https://www.youtube.com/watch?v=<ID>.
    유튜브 영상 링크가 아니면 None. 서버는 이렇게 다시 만든 주소만 yt-dlp 에 넘긴다
    (방을 만든 사람이 다른 사이트나 서버 내부망 주소를 서버에게 대신 요청하게 하지 못하도록)."""
    found = _youtube_parts(url)
    if not found:
        return None
    parts, host = found
    path = [p for p in parts.path.split("/") if p]
    if host == "youtu.be":
        video = path[0] if len(path) == 1 else ""
    elif path == ["watch"]:
        video = (parse_qs(parts.query).get("v") or [""])[0]
    elif len(path) == 2 and path[0] in VIDEO_PATHS:
        video = path[1]
    else:
        return None
    return f"https://www.youtube.com/watch?v={video}" if VIDEO_ID.fullmatch(video) else None


def youtube_playlist(url):
    """유튜브 링크에 목록(list=)이 있으면 {"list": 목록 ID, "video": 함께 있는 영상 ID 또는 None}.
    watch?v=X&list=Y 처럼 둘 다 있으면 목록을 우선한다 (추천 믹스 RD… 도 목록 전체)."""
    found = _youtube_parts(url)
    if not found:
        return None
    parts, host = found
    query = parse_qs(parts.query)
    pid = (query.get("list") or [""])[0]
    if not LIST_ID.fullmatch(pid):
        return None
    video = (query.get("v") or [""])[0] if host != "youtu.be" else parts.path.strip("/")
    return {"list": pid, "video": video if VIDEO_ID.fullmatch(video or "") else None}


def is_private_list(pid):
    return pid in PRIVATE_LISTS or pid.startswith("RDMM")


def mix_seed(pid):
    """추천 믹스 ID 에 들어 있는 시작 영상 ID (RD<영상>, 유튜브 뮤직 RDAMVM<영상>).
    앨범·라디오(RDCLAK…, RDTMAK…)·채널 믹스(RDEM…, RDGMEM…) 등은 영상 ID 가 아니다."""
    if pid.startswith(("RDCLAK", "RDTMAK", "RDEM", "RDGMEM", "RDQM", "RDMM")):
        return None
    for prefix in ("RDAMVM", "RD"):
        rest = pid[len(prefix):]
        if pid.startswith(prefix) and VIDEO_ID.fullmatch(rest):
            return rest
    return None


def playlist_sources(pid, video=None):
    """yt-dlp 에 넘길 주소 후보. 추천 믹스는 playlist?list= 로 열면 유튜브가 거부하므로
    (This playlist type is unviewable) 시작 영상과 함께 watch?v=…&list=… 로 연다."""
    urls = []
    if pid.startswith("RD"):
        seed = video or mix_seed(pid)
        if seed:
            urls.append(f"https://www.youtube.com/watch?v={seed}&list={pid}")
    urls.append(f"https://www.youtube.com/playlist?list={pid}")
    return urls


def _with_note(room, msg):
    note = room.get("playlist_note")
    return f"{msg} · {note}" if note else msg


def playlist_worker(code, pid, video=None):
    """목록(제목·ID)만 먼저 받아 대기 곡으로 넣고, 다운로드 워커를 깨운다."""
    is_mix = pid.startswith("RD")
    listing = None
    for source in playlist_sources(pid, video):
        try:
            listing = list_playlist(source, PLAYLIST_LIMIT)
            break
        except Exception as e:
            print("PLAYLIST ERROR:", source, e)
    if listing is None:
        update_room(code, load_error=(
            "추천 믹스를 가져오지 못했습니다. 믹스 안의 곡 링크(watch?v=…&list=RD…)로 다시 넣어 주세요."
            if is_mix else "플레이리스트를 가져오지 못했습니다. 공개(또는 일부 공개) 목록인지 확인해 주세요."))
        change_loading(code, -1)
        return
    title, tracks, skipped, total = listing

    start = []

    def fn(room):
        room["loading_count"] = max(0, room["loading_count"] - 1)
        if not tracks:
            return {"load_error": "플레이리스트에 받을 수 있는 곡이 없습니다 (비공개·삭제된 영상만 있음)."}
        room["pending"] = room["pending"] + [
            {**t, "uid": uuid.uuid4().hex[:10]} for t in tracks]
        notes = []
        if is_mix:                       # 추천 믹스는 끝이 없어서 전체 곡 수 대신 상한만 안내
            if len(tracks) >= PLAYLIST_LIMIT:
                notes.append(f"추천 믹스는 앞에서부터 {PLAYLIST_LIMIT}곡까지만")
        elif total > len(tracks) + skipped:
            notes.append(f"전체 {total}곡 중 앞에서부터 {PLAYLIST_LIMIT}곡까지만")
        if skipped:
            notes.append(f"비공개·삭제·긴 영상 {skipped}곡 건너뜀")
        room["playlist_note"] = " · ".join(notes) or None
        kind = "추천 믹스 " if is_mix else ""
        room["playlist_status"] = _with_note(room, f"{kind}'{title}' {len(tracks)}곡을 목록에 넣었어요")
        if not room["pending_worker"]:
            room["pending_worker"] = True
            start.append(True)
        return {}

    mutate_room(code, fn)
    if start:
        pending_worker(code)


def pending_worker(code):
    """대기 곡을 앞에서부터 한 곡씩 받아 플레이리스트로 옮긴다. 방이 사라지면 멈춘다."""
    failed = 0
    while True:
        job = {}

        def take(room):
            if not room["pending"]:
                room["pending_worker"] = False
                return None
            item = room["pending"][0]
            item["downloading"] = True
            item["phase"], item["percent"] = "download", None
            job.update(item)
            # 남은 곡 수는 목록 머리의 '대기 N곡' 에 (호스트가 빼면 바로 바뀌도록)
            room["playlist_status"] = _with_note(room, "플레이리스트 곡 받는 중")
            return {}

        if mutate_room(code, take) is None or not job:
            break
        try:
            file_path, metadata = download_track(
                f"https://www.youtube.com/watch?v={job['id']}",
                os.path.join(DATA_DIR, code), f"track_{uuid.uuid4().hex[:8]}",
                progress=progress_reporter(
                    code, lambda room: next((t for t in room["pending"] if t["uid"] == job["uid"]), None)))
        except Exception as e:
            print("PLAYLIST TRACK ERROR:", job["id"], e)
            file_path = None
            failed += 1

        cancelled = []

        def finish(room):
            still = any(t["uid"] == job["uid"] for t in room["pending"])
            room["pending"] = [t for t in room["pending"] if t["uid"] != job["uid"]]
            if not file_path:
                return {}
            if not still:                       # 받는 동안 호스트가 목록에서 지움
                cancelled.append(file_path)
                return {}
            return add_downloaded(room, file_path, metadata)

        if mutate_room(code, finish) is None:
            cancelled.extend([file_path] if file_path else [])
        if cancelled:
            remove_files_later(cancelled + ([metadata["cover"]] if metadata.get("cover") else []))

    def done(room):
        msg = "플레이리스트 곡을 다 받았어요" + (f" · 받지 못한 곡 {failed}곡" if failed else "")
        room["playlist_status"] = _with_note(room, msg)
        room["playlist_note"] = None

    mutate_room(code, done)


# ============================
# 듀엣 믹스 (같은 노래 두 버전 → 좌우 듀엣)
# ============================

def set_duet_status(code, msg):
    def fn(room):
        room["duet_status"] = msg
        return None
    mutate_room(code, fn)


CONFIRM_TIMEOUT = 120           # 주의에 답이 없으면 이 시간 뒤 취소 (작업이 계속 멈춰 있지 않게)
DUET_CONFIRMS = {}              # 방 코드 -> 답을 기다리는 확인 {"id","event","proceed","reason"}


class DuetCancelled(Exception):
    """호스트가 주의를 보고 취소했거나 답이 없었음. superseded 면 새 만들기가 시작돼서 상태 줄을 건드리지 않는다."""
    def __init__(self, message, superseded=False):
        super().__init__(message)
        self.superseded = superseded


def cancel_duet_confirm(code, reason="superseded"):
    with ROOM_LOCK:
        entry = DUET_CONFIRMS.pop(code, None)
    if entry:
        entry.update(proceed=False, reason=reason)
        entry["event"].set()


def confirm_duet(code, label, align, main, sub):
    """두 곡을 받아 가볍게 분석한(plan_lr_duet) 뒤, 무거운 보컬 분리 전에 주의할 점을 확인한다.
    이유가 있으면 호스트에게 '그래도 하시겠습니까?' 를 묻고, 같은 작업이 그대로 기다린다
    (계속이면 받은 곡과 분석 결과로 바로 이어 간다). 취소·무응답·방 종료·새 만들기면 DuetCancelled."""
    from duet import duet_warnings
    reasons = duet_warnings(align, main["duration"], sub["duration"])
    print("DUET CHECK:", label, {**align, "main_sec": main["duration"], "sub_sec": sub["duration"]}, reasons)
    if not reasons:
        return
    entry = {"id": uuid.uuid4().hex[:10], "event": Event(), "proceed": False, "reason": "timeout"}
    cancel_duet_confirm(code)
    with ROOM_LOCK:
        DUET_CONFIRMS[code] = entry

    def ask(room):
        room["duet_confirm"] = {"id": entry["id"], "label": {"ONE BACKING": "반주 하나로"}.get(label, label), "reasons": reasons, "seconds": CONFIRM_TIMEOUT}
        room["duet_status"] = f"{label}: 주의 확인 기다리는 중"
        return {}
    if mutate_room(code, ask) is None:
        cancel_duet_confirm(code, "gone")
    deadline = time.time() + CONFIRM_TIMEOUT
    while not entry["event"].wait(1.0):
        with ROOM_LOCK:
            gone = code not in ROOMS
        if gone or time.time() >= deadline:
            entry["reason"] = "gone" if gone else "timeout"
            break
    with ROOM_LOCK:
        if DUET_CONFIRMS.get(code) is entry:
            del DUET_CONFIRMS[code]

    def clear(room):
        if (room.get("duet_confirm") or {}).get("id") == entry["id"]:
            room["duet_confirm"] = None
    mutate_room(code, clear)
    if entry["proceed"]:
        return
    if entry["reason"] == "superseded":
        raise DuetCancelled("새로 만들기를 시작해서 취소", superseded=True)
    raise DuetCancelled("답이 없어서 만들지 않았어요" if entry["reason"] == "timeout" else "만들지 않았어요")


def end_cancelled(code, label, error):
    """취소된 듀엣 작업 마무리: 재생목록에는 아무것도 넣지 않는다."""
    def fn(room):
        room["loading_count"] = max(0, room["loading_count"] - 1)
        if not error.superseded:
            room["duet_status"] = f"{label}취소: {error}"
    mutate_room(code, fn)


def duet_metadata(main, sub, method, duration):
    """method: 만든 방식 mix·one_backing·swap (화면의 스티커, 이름은 static/room.js METHOD_NAMES)"""
    artists = dict.fromkeys(a for a in (main["artist"], sub["artist"]) if a)
    return {"title": f"{main['title']} × {sub['title']}", "artist": " · ".join(artists),
            "duration": duration, "cover": main["cover"], "method": method}


def duet_worker(code, main_url, sub_url):
    """DUET MIX: 서버는 원곡 두 개를 받고 키/시간 차이 같은 설정값만 계산한다.
    실제로 섞는 일(키 맞춤·시간 정렬·좌우 배치)은 각 브라우저가 실시간으로 한다 (static/studio.js)."""
    tag = uuid.uuid4().hex[:8]
    prefix = f"duet_{tag}"
    room_dir = os.path.join(DATA_DIR, code)
    tmp_files = []
    try:
        set_duet_status(code, "메인 곡 다운로드 중")
        main_path, main = download_track(main_url, room_dir, f"{prefix}_main", attempts=3)
        tmp_files.append(main_path)
        if main["cover"]:
            tmp_files.append(main["cover"])
        set_duet_status(code, "서브 곡 다운로드 중")
        sub_path, sub = download_track(sub_url, room_dir, f"{prefix}_sub", artwork=False, attempts=3)
        tmp_files.append(sub_path)

        set_duet_status(code, "키·시간 분석 중")
        from duet import plan_lr_duet
        plan = plan_lr_duet(main_path, sub_path, progress=lambda m: set_duet_status(code, m))
        confirm_duet(code, "DUET MIX", plan["align"], main, sub)
        plan["title"] = f"{main['title']} × {sub['title']}"
        plan["stems"] = {"main": os.path.basename(main_path), "sub": os.path.basename(sub_path)}
        manifest_path = os.path.join(room_dir, f"{prefix}.duet")
        with open(manifest_path, "w", encoding="utf-8") as f:
            json.dump(plan, f, ensure_ascii=False)
        tmp_files.append(manifest_path)
        print("DUET:", {k: v for k, v in plan.items() if k != "time_map"})

        prefix_msg = "같은 노래가 아니라서 박자만 맞춤, " if plan["align"].get("auto_different_song") else ""
        if plan["pitch_shift"]:
            who = "메인" if plan["lower"] == "main" else "서브"
            key_msg = f"{prefix_msg}키 맞춤 시 {who} 곡 +{plan['pitch_shift']}반음"
        else:
            key_msg = f"{prefix_msg}키 동일"
        stems = {os.path.basename(main_path): main_path, os.path.basename(sub_path): sub_path}

        def fn(room):
            room["loading_count"] = max(0, room["loading_count"] - 1)
            room["stems"] = {**room.get("stems", {}), **stems}
            room["duet_status"] = f"완료: {key_msg} ({plan['main_key']} / {plan['sub_key']})"
            meta = duet_metadata(main, sub, "mix", plan["duration"])
            meta["songs"] = (song_key(main_url), song_key(sub_url))   # 나중에 보컬을 분석할 때 쓰는 캐시 이름
            return append_track(room, manifest_path, meta)
        mutate_room(code, fn)
        tmp_files.clear()      # 원곡 두 개가 곧 재생용 파일이라 지우지 않는다
    except DuetCancelled as e:
        end_cancelled(code, "", e)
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
# DUET MIX 보컬 분석: 소절 번갈아·높은 목소리·화음·성량 맞춤·코러스 메꾸기를 처음 켤 때 한 번
# 재생 중인 소리는 그대로 두고, 끝나면 각 브라우저가 분석값과 화음 트랙만 더 받아 붙인다.
# ============================

def duet_analyze_worker(code, path):
    prefix = os.path.splitext(path)[0]
    harmony, result = f"{prefix}_harmony.mp3", f"{prefix}_analysis.json"
    made = [harmony, result]

    def report(status, message, **stems):
        """곡의 분석 상태를 바꾼다. 그사이 곡이 지워졌거나 방이 끝났으면 DuetCancelled"""
        def fn(room):
            if path not in room["playlist"]:
                return None
            room["track_meta"][path]["analysis"] = {"status": status, "message": message}
            room["stems"].update(stems)
            return {}
        if mutate_room(code, fn) is None:
            raise DuetCancelled("곡이 없어졌어요")

    def progress(message):
        report("running", message)

    try:
        with open(path, encoding="utf-8") as f:
            plan = json.load(f)
        room = get_room(code)
        if not room or path not in room["track_meta"]:
            raise DuetCancelled("곡이 없어졌어요")
        songs = room["track_meta"][path]["songs"]
        import vocal_tools as vt          # torch/demucs 필요
        from duet_studio import analyze_duet
        stems = []
        with DUET_LOCK:                   # GPU 를 많이 써서 한 번에 하나씩
            for role, song, who in zip(("main", "sub"), songs, ("메인", "서브")):
                source = os.path.join(os.path.dirname(path), plan["stems"][role])
                stems.append(vt.separate_song(source, song, progress=progress, label=who))
                vt.require_vocals(stems[-1], who)
        analysis = analyze_duet(plan, stems[0]["vocals"], stems[1]["vocals"], harmony, progress=progress)
        with open(result, "w", encoding="utf-8") as f:
            json.dump(analysis, f, ensure_ascii=False)
        report("done", "", **{os.path.basename(p): p for p in made})
        made.clear()
    except DuetCancelled:
        pass
    except Exception as e:
        print("DUET ANALYZE ERROR:", repr(e))
        try:
            report("failed", str(e) or type(e).__name__)
        except DuetCancelled:
            pass
    finally:
        for f in made:
            try:
                os.remove(f)
            except OSError:
                pass


# ============================
# 보컬 분리 듀엣: VOCAL SWAP(메인 보컬 + 서브 반주) / ONE BACKING(메인 원곡 + 서브 보컬)
# 서버는 곡마다 한 번 보컬을 분리(캐시)하고 시간·키·음량 설정값만 계산한다.
# 섞는 일은 DUET MIX 처럼 각 브라우저가 실시간으로 한다 (static/studio.js).
# ============================

VOCAL_KINDS = {
    "swap": {"label": "VOCAL SWAP", "prefix": "vswap"},
    "one_backing": {"label": "ONE BACKING", "prefix": "oneback"},
}


def song_key(video_url):
    """youtube_video_url() 이 만든 표준 주소 → 영상 ID (보컬 분리 캐시 이름)"""
    return video_url.rsplit("v=", 1)[-1]


def _link_or_copy(src, dst):
    """캐시 파일을 방 폴더로. 방이 지워질 때 캐시는 남아야 하므로 하드링크(안 되면 복사)"""
    try:
        os.link(src, dst)
    except OSError:
        shutil.copyfile(src, dst)


def _signed(n):
    return f"{n:+d}" if n else "0"


def vocal_duet_message(kind, plan, cached):
    reuse = " · 저장해 둔 분리 결과 사용" if cached else ""
    if kind == "swap":
        if plan["same_song"]:
            how = "같은 노래 · 보컬로 싱크"
        else:
            bars = plan["suggested_shift"] / (4 * plan["beat"]) if plan["beat"] else 0
            how = f"다른 노래 · 박자 맞춤 · 후렴 위치 제안({bars:+.0f}마디)"
        key = f"보컬 {_signed(plan['vocal_shift'])}반음 ({plan['vocal_key']} → {plan['backing_key']})"
        return f"VOCAL SWAP 완료: {how}, {key}{reuse}"
    how = "같은 노래" if plan["same_song"] else "다른 노래 · 박자 맞춤"
    key = f"서브 보컬 {_signed(plan['vocal_shift'])}반음 ({plan['sub_key']} → {plan['main_key']})"
    return f"ONE BACKING 완료: {how}, {key}{reuse}"


def vocal_duet_worker(code, kind, main_url, sub_url):
    info = VOCAL_KINDS[kind]
    label = info["label"]
    prefix = f"{info['prefix']}_{uuid.uuid4().hex[:8]}"
    room_dir = os.path.join(DATA_DIR, code)
    sources, made = [], []

    def progress(msg):
        set_duet_status(code, f"{label}: {msg}")

    try:
        progress("메인 곡 다운로드 중")
        main_path, main = download_track(main_url, room_dir, f"{prefix}_srcmain", attempts=3)
        sources.append(main_path)
        progress("서브 곡 다운로드 중")
        sub_path, sub = download_track(sub_url, room_dir, f"{prefix}_srcsub", artwork=False, attempts=3)
        sources.append(sub_path)
        progress("두 곡 비교하는 중")
        from duet import plan_lr_duet
        base = {}                         # 비교에 쓴 분석을 아래 설정값 계산에 그대로 넘긴다
        try:
            base["plan"] = (plan_lr_duet(sub_path, main_path) if kind == "swap"
                            else plan_lr_duet(main_path, sub_path))
        except Exception as e:            # 비교를 못 하면 길이만 보고, 분석은 아래에서 다시 시도한다
            print(f"{label} CHECK ERROR:", repr(e))
        confirm_duet(code, label, base["plan"]["align"] if base else {}, main, sub)

        import vocal_tools as vt          # torch/demucs 필요
        progress("보컬 분리 차례 기다리는 중")
        with DUET_LOCK:                   # GPU 를 많이 써서 한 번에 하나씩
            ms = vt.separate_song(main_path, song_key(main_url), progress=progress, label="메인")
            ss = vt.separate_song(sub_path, song_key(sub_url), progress=progress, label="서브")
        if kind == "swap":
            plan = vt.plan_vocal_swap(main_path, sub_path, ms, ss, progress=progress, **base)
            files = {"backing": ss["accomp"], "vocal": ms["vocals"]}
        else:
            plan = vt.plan_one_backing(main_path, sub_path, ms, ss, progress=progress, **base)
            files = {"main_acc": ms["accomp"], "main_voc": ms["vocals"], "sub_voc": ss["vocals"]}

        stems, plan["stems"] = {}, {}
        for role, src in files.items():
            name = f"{prefix}_{role}.mp3"
            dst = os.path.join(room_dir, name)
            _link_or_copy(src, dst)
            made.append(dst)
            stems[name] = dst
            plan["stems"][role] = name
        plan["title"] = f"{main['title']} × {sub['title']}"
        manifest_path = os.path.join(room_dir, f"{prefix}.duet")
        with open(manifest_path, "w", encoding="utf-8") as f:
            json.dump(plan, f, ensure_ascii=False)
        made.append(manifest_path)
        print(label, {k: v for k, v in plan.items() if k not in ("time_map", "stems")})
        message = vocal_duet_message(kind, plan, ms["cached"] and ss["cached"])

        def fn(room):
            room["loading_count"] = max(0, room["loading_count"] - 1)
            room["stems"] = {**room.get("stems", {}), **stems}
            room["duet_status"] = message
            return append_track(room, manifest_path, duet_metadata(main, sub, kind, plan["duration"]))
        if mutate_room(code, fn) is not None:
            made.clear()
    except DuetCancelled as e:
        end_cancelled(code, f"{label} ", e)
    except Exception as e:
        print(f"{label} ERROR:", repr(e))
        reason = str(e) or type(e).__name__   # 보컬 없는 곡은 vocal_tools.NoVocalError 의 안내 문구

        def fn(room):
            room["loading_count"] = max(0, room["loading_count"] - 1)
            room["duet_status"] = f"{label} 실패: {reason}"
            return None
        mutate_room(code, fn)
    finally:
        for f in sources + made:          # 원곡은 분석에만 쓴다 (재생은 분리한 파일)
            try:
                os.remove(f)
            except OSError:
                pass


def _clean_studio_settings(data, cur):
    out = dict(cur)
    if data.get("mode") in STUDIO_MODES:
        out["mode"] = data["mode"]
    if data.get("key") in DUET_KEY_MODES:
        out["key"] = data["key"]
    for key, lo, hi in (("pan", 0.0, 1.0), ("sweep", 4.0, 60.0),
                        ("other_gain", 0.0, 1.0), ("harmony_gain", 0.0, 1.0)):
        if key in data:
            try:
                out[key] = float(min(hi, max(lo, float(data[key]))))
            except (TypeError, ValueError):
                pass
    for key in ("swap", "both", "loud", "chorus", "harmony"):
        if key in data:
            out[key] = bool(data[key])
    if data.get("place") in VOICE_PLACES:
        out["place"] = data["place"]
    if "vshift" in data:
        try:
            out["vshift"] = int(min(VSHIFT_LIMIT, max(-VSHIFT_LIMIT, round(float(data["vshift"])))))
        except (TypeError, ValueError, OverflowError):
            pass
    return out


# ============================
# ROUTES
# ============================

NOTICES = {
    "ended": "방이 종료되었어요.",
    "left": "방에서 나왔어요.",
}
MSG_OTHER_PAGE = "이 IP에서 이미 열려 있는 방 페이지가 있어요. 그 페이지를 쓰거나 '세션 종료/나가기' 후 다시 시도해 주세요."
MSG_ALREADY_HOSTING = "이 IP로 만든 방이 아직 남아 있어요. 그 방에서 '세션 종료'를 누르거나, 호스트 페이지를 닫고 30초 뒤에 다시 시도해 주세요."


def idle_message():
    return f"{IDLE_LIMIT / 60:g}분 동안 노래를 틀지 않아 방이 닫혔어요."


def ended_notice(code):
    reason = ENDED_REASONS.get(code, ("ended",))[0]
    return "idle" if reason == "idle" else "ended"


ROOM_CODE_RE = re.compile(r"(?<![0-9A-F])[0-9A-F]{6}(?![0-9A-F])")


def parse_room_code(text):
    """붙여 넣은 글에서 방 코드(16진수 6자리)만 뽑는다.
    '  ab12cd ', '방 코드: AB12CD', 'https://.../room/AB12CD' 모두 AB12CD."""
    text = (text or "").upper()
    m = ROOM_CODE_RE.findall(text)
    return m[-1] if m else text.strip()


def landing_error(message, status=409, code=""):
    return render_template("landing.html", join_error=message, entered_code=code), status


@app.route("/")
def landing():
    notice = request.args.get("notice")
    message = idle_message() if notice == "idle" else NOTICES.get(notice)
    # 방이 끝났다·나왔다는 안내는 오류가 아니라 알림으로 보여 준다
    return render_template("landing.html", notice=message)


def requested_name(source):
    """폼의 닉네임. 없으면 None (방 안에서 다시 묻는다), 잘못되면 ValueError"""
    raw = source.get("name")
    return None if raw is None else clean_name(raw)


def set_member_name(code, name, host):
    """방에 들어올 때 닉네임 등록 (이름이 없으면 기본 이름으로 자리만)"""
    mid, now = member_id(), time.time()
    with ROOM_LOCK:
        room = ROOMS.get(code)
        if room is not None:
            touch_member(room, mid, host, now, name)


@app.route("/host")
def host():
    ip, now = client_ip(), time.time()
    try:
        name = requested_name(request.args)
    except ValueError as e:
        return landing_error(str(e), status=400)
    if ONE_PAGE_PER_IP:
        with ROOM_LOCK:
            page = PAGES.get(ip)
            hosted = _hosted_room(ip)
        if _page_active(page, now):
            return landing_error(MSG_OTHER_PAGE)
        if hosted:
            # 호스트가 탭을 닫았다가 30초 안에 돌아온 경우: 새 방 대신 원래 방으로
            if is_host(hosted):
                if name is not None:
                    set_member_name(hosted, name, True)
                return redirect(url_for("room_page", code=hosted))
            return landing_error(MSG_ALREADY_HOSTING)
    room = create_room(host_ip=ip)
    session["role"] = "host"
    session["room"] = room
    set_member_name(room, name, True)
    return redirect(url_for("room_page", code=room))


@app.route("/join", methods=["POST"])
def join():
    code = parse_room_code(request.form.get("code", ""))
    if not get_room(code):
        if code in ENDED_REASONS:
            message = idle_message() if ENDED_REASONS[code][0] == "idle" else NOTICES["ended"]
        else:
            message = "방 코드를 다시 확인해 주세요."
        return render_template("landing.html", join_error=message, entered_code=code), 404
    try:
        name = requested_name(request.form)
    except ValueError as e:
        return landing_error(str(e), status=400, code=code)
    ip, now = client_ip(), time.time()
    if ONE_PAGE_PER_IP:
        with ROOM_LOCK:
            page = PAGES.get(ip)
            hosted = _hosted_room(ip)
            blocked = _page_active(page, now) or (hosted and hosted != code)
            if not blocked:
                PAGES[ip] = {"client": None, "room": code, "seen": now}
        if blocked:
            return landing_error(MSG_ALREADY_HOSTING if hosted and hosted != code else MSG_OTHER_PAGE, code=code)
    # 자기가 만든 방에 다시 들어오는 경우는 호스트 유지
    if not is_host(code):
        session["role"] = "guest"
        session["room"] = code
    set_member_name(code, name, is_host(code))
    return redirect(url_for("room_page", code=code))


@app.route("/room/<code>")
def room_page(code):
    if not get_room(code):
        return redirect(url_for("landing", notice=ended_notice(code)))
    if ONE_PAGE_PER_IP:
        ip, now = client_ip(), time.time()
        with ROOM_LOCK:
            page = PAGES.get(ip)
            hosted = _hosted_room(ip)
        # 다른 방 페이지가 열려 있거나, 이 IP 가 호스트인 다른 방이 살아 있으면 막는다.
        # (같은 방이면 새로고침일 수 있으니 페이지가 뜬 뒤 탭 ID 로 판단)
        if (_page_active(page, now) and page["room"] != code) or (hosted and hosted != code):
            return landing_error(MSG_OTHER_PAGE)
    member_id()        # 초대 링크로 바로 온 브라우저도 첫 상태 요청 전에 쿠키를 받게
    role = "host" if is_host(code) else "guest"
    return render_template("room.html", code=code, role=role)


# ============================
# 피드백
# ============================
# 방 정리(sweep)가 data/ 를 지우므로 피드백은 별도 폴더에 둔다.
FEEDBACK_DIR = os.path.join(BASE_DIR, "feedback")
FEEDBACK_FILE = os.path.join(FEEDBACK_DIR, "feedback.jsonl")
FEEDBACK_LOCK = Lock()
FEEDBACK_TYPES = {"bug": "버그", "idea": "기능 제안", "sound": "음질·싱크", "other": "기타"}
FEEDBACK_STATUS = {"new": "새 피드백", "done": "처리함"}
FEEDBACK_MAX_LEN = 2000
FEEDBACK_LIMIT = 5          # IP 당 FEEDBACK_WINDOW 초에 최대 개수 (도배 방지)
FEEDBACK_WINDOW = 600
FEEDBACK_RECENT = {}        # ip -> [보낸 시각...]


def _ip_hash(ip):
    """IP 를 그대로 저장하지 않고, 같은 사람인지 구분할 정도의 지문만 남긴다."""
    import hashlib
    return hashlib.sha256((app.secret_key + "|" + ip).encode()).hexdigest()[:12]


def _read_feedback():
    if not os.path.exists(FEEDBACK_FILE):
        return []
    items = []
    with open(FEEDBACK_FILE, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                try:
                    items.append(json.loads(line))
                except ValueError:
                    pass
    return items


def _write_feedback(items):
    os.makedirs(FEEDBACK_DIR, exist_ok=True)
    tmp = FEEDBACK_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        for it in items:
            f.write(json.dumps(it, ensure_ascii=False) + "\n")
    os.replace(tmp, FEEDBACK_FILE)


@app.route("/api/feedback", methods=["POST"])
def api_feedback():
    data = request.get_json(silent=True) or {}
    message = str(data.get("message") or "").strip()
    if not message:
        return jsonify({"error": "내용을 적어 주세요."}), 400
    if len(message) > FEEDBACK_MAX_LEN:
        return jsonify({"error": f"{FEEDBACK_MAX_LEN}자 이하로 적어 주세요."}), 400
    kind = data.get("type") if data.get("type") in FEEDBACK_TYPES else "other"
    contact = str(data.get("contact") or "").strip()[:100]

    ip, now = client_ip(), time.time()
    with FEEDBACK_LOCK:
        recent = [t for t in FEEDBACK_RECENT.get(ip, []) if now - t < FEEDBACK_WINDOW]
        if len(recent) >= FEEDBACK_LIMIT:
            return jsonify({"error": "잠시 후 다시 보내 주세요. (10분에 5개까지)"}), 429
        recent.append(now)
        FEEDBACK_RECENT[ip] = recent

        code = str(data.get("room") or "")[:6].upper()
        item = {
            "id": uuid.uuid4().hex[:10],
            "time": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)),
            "type": kind,
            "status": "new",
            "message": message,
            "contact": contact,
            "room": code,
            "role": "host" if code and is_host(code) else ("guest" if code else ""),
            "page": str(data.get("page") or "")[:200],
            "user_agent": request.headers.get("User-Agent", "")[:200],
            "sender": _ip_hash(ip),
        }
        os.makedirs(FEEDBACK_DIR, exist_ok=True)
        with open(FEEDBACK_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(item, ensure_ascii=False) + "\n")
    return jsonify({"ok": True, "id": item["id"]})


def _admin_ok():
    token = os.environ.get("MUSICSHARE_ADMIN_TOKEN")
    given = request.args.get("token") or request.headers.get("X-Admin-Token") or ""
    import hmac
    return bool(token) and hmac.compare_digest(token, given)


@app.route("/admin/feedback")
def admin_feedback():
    """피드백 모아보기 (MUSICSHARE_ADMIN_TOKEN 이 있어야 열림)"""
    if not _admin_ok():
        return "not found", 404
    with FEEDBACK_LOCK:
        items = _read_feedback()
    kind = request.args.get("type", "")
    status = request.args.get("status", "")
    counts = {k: sum(1 for it in items if it["type"] == k) for k in FEEDBACK_TYPES}
    new_count = sum(1 for it in items if it.get("status") == "new")
    shown = [it for it in reversed(items)
             if (not kind or it["type"] == kind) and (not status or it.get("status") == status)]
    return render_template("admin_feedback.html", items=shown, total=len(items), counts=counts,
                           new_count=new_count, types=FEEDBACK_TYPES, statuses=FEEDBACK_STATUS,
                           kind=kind, status=status, token=request.args.get("token", ""))


@app.route("/admin/feedback/<fid>/status", methods=["POST"])
def admin_feedback_status(fid):
    if not _admin_ok():
        return "not found", 404
    new = request.form.get("status") or (request.get_json(silent=True) or {}).get("status")
    if new not in FEEDBACK_STATUS:
        return jsonify({"error": "bad status"}), 400
    with FEEDBACK_LOCK:
        items = _read_feedback()
        for it in items:
            if it["id"] == fid:
                it["status"] = new
                break
        else:
            return jsonify({"error": "not found"}), 404
        _write_feedback(items)
    if request.form:
        return redirect(url_for("admin_feedback", token=request.args.get("token", ""),
                                type=request.args.get("type", ""), status=request.args.get("filter", "")))
    return jsonify({"ok": True})


@app.route("/admin/feedback.csv")
def admin_feedback_csv():
    if not _admin_ok():
        return "not found", 404
    import csv, io
    with FEEDBACK_LOCK:
        items = _read_feedback()
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["시간", "종류", "상태", "내용", "연락처", "방", "역할", "페이지", "보낸 사람(지문)", "브라우저"])
    for it in items:
        w.writerow([it["time"], FEEDBACK_TYPES.get(it["type"], it["type"]),
                    FEEDBACK_STATUS.get(it.get("status"), it.get("status")), it["message"], it["contact"],
                    it["room"], it["role"], it["page"], it["sender"], it["user_agent"]])
    # 엑셀에서 한글이 깨지지 않게 BOM
    return app.response_class("\ufeff" + buf.getvalue(), mimetype="text/csv",
                              headers={"Content-Disposition": "attachment; filename=feedback.csv"})


@app.route("/api/end/<code>", methods=["POST"])
def api_end(code):
    """호스트의 '세션 종료': 방과 파일을 바로 지운다. 게스트는 다음 상태 요청에서 종료 안내."""
    if not is_host(code):
        return jsonify({"error": "host only"}), 403
    delete_room(code)
    session.pop("room", None)
    session.pop("role", None)
    return jsonify({"ok": True})


@app.route("/api/leave/<code>", methods=["POST"])
def api_leave(code):
    """페이지 자리 반납. 탭을 닫을 때(sendBeacon)와 게스트 '나가기' 버튼에서 호출.
    호스트가 탭을 닫아도 방은 HOST_GRACE 동안 남는다 (새로고침이면 바로 다시 연결)."""
    ip = client_ip()
    client = request.args.get("client")
    exit_room = request.args.get("exit") == "1"
    with ROOM_LOCK:
        page = PAGES.get(ip)
        if page and page["room"] == code and page["client"] in (client, None):
            del PAGES[ip]
        room = ROOMS.get(code)
        mid = session.get("mid")
        if room is not None and mid in room.get("members", {}):
            if exit_room and not is_host(code):
                del room["members"][mid]                       # '나가기' → 목록에서 바로 빠짐
            else:
                # 탭 닫기·새로고침: 곧 돌아오지 않으면 '자리 비움' 으로 보이게
                room["members"][mid]["seen"] = min(room["members"][mid]["seen"], time.time() - AWAY_AFTER - 1)
    if exit_room and not is_host(code):
        session.pop("room", None)
        session.pop("role", None)
    return jsonify({"ok": True})


# ============================
# API – 상태
# ============================

@app.route("/api/state/<code>")
def api_state(code):
    ip, now = client_ip(), time.time()
    client = request.headers.get("X-Client-Id") or request.args.get("client")
    host = is_host(code)
    with ROOM_LOCK:
        live = ROOMS.get(code)
        if not live:
            reason = ENDED_REASONS.get(code, ("ended",))[0]
            message = idle_message() if reason == "idle" else "호스트가 세션을 종료해서 방이 사라졌어요."
            return jsonify({"error": "no room", "ended": True, "reason": reason, "message": message}), 404
        page = PAGES.get(ip)
        if (ONE_PAGE_PER_IP and client and _page_active(page, now)
                and page["client"] not in (client, None)):
            return jsonify({"error": "other_page", "message": MSG_OTHER_PAGE}), 409
        if client:
            PAGES[ip] = {"client": client, "room": code, "seen": now}
        if host:
            live["host_seen"] = now
        # 쿠키가 돌아온 브라우저만 참가자로 등록한다. 쿠키를 저장하지 않는 브라우저는 요청마다 새 사람으로
        # 보여서, 여기서 등록하면 참가자가 끝없이 늘어난다 (듣기는 되고 목록에만 나오지 않음).
        returning = "mid" in session
        mid = member_id()
        me = {"id": "", "name": "", "named": True, "host": False}
        if returning:
            m = touch_member(live, mid, host, now)
            me = {"id": m["pid"], "name": m["name"], "named": m["named"], "host": m["host"]}
        prune_members(live, now)
        members = members_view(live, mid, now)
        room = copy.deepcopy(live)
    view = client_view(room)
    view["members"] = members
    view["me"] = me
    return jsonify(view)


@app.route("/api/name/<code>", methods=["POST"])
def api_name(code):
    """방 안에서 닉네임 바꾸기 (자기 이름만)"""
    data = request.get_json(silent=True) or {}
    try:
        name = clean_name(data.get("name"))
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    mid = session.get("mid")
    with ROOM_LOCK:
        room = ROOMS.get(code)
        if room is None:
            return jsonify({"error": "no room"}), 404
        if mid not in room.get("members", {}):
            return jsonify({"error": "이 방 참가자만 이름을 바꿀 수 있어요"}), 403
        m = touch_member(room, mid, room["members"][mid]["host"], time.time(), name)
        return jsonify({"ok": True, "name": m["name"]})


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
            if path in room["playlist"]:
                changes["current_file"] = path
        return changes

    if mutate_room(code, fn) is None:
        return jsonify({"error": "no room"}), 404
    return jsonify({"ok": True})


# ============================
# 플레이리스트 순서 변경 (호스트)
# ============================

def reorder_playlist(room, new_pl):
    """ROOM_LOCK 안에서. new_pl 은 지금 플레이리스트의 순서만 바꾼 것.
    오토믹스 전환(A→B')은 B' 가 여전히 A 바로 뒤일 때만 유지하고, 끊어지면 B' 를 원곡 B 로 되돌린다.
    새로 이웃이 된 곡들은 (오토믹스가 켜져 있으면) 다시 믹스를 준비하고, 지금 곡의 다음 곡을 먼저 한다.
    반환: 더 이상 쓰지 않는 B' 파일 목록."""
    old = room["playlist"]
    old_pairs = set(zip(old, old[1:]))
    pl = list(new_pl)
    mix_map = dict(room.get("mix_map", {}))
    originals = room.setdefault("automix_original", {})
    cur = room["current_file"]
    stale = []
    changed = True
    while changed:                       # B' 를 되돌리면 B' 에서 출발하던 전환도 끊기므로 반복
        changed = False
        pairs = set(zip(pl, pl[1:]))
        for a, t in list(mix_map.items()):
            b = t.get("next")
            if a in pl and (a, b) in pairs:
                continue
            del mix_map[a]
            changed = True
            original = originals.get(b)
            if original and b in pl and b != cur:    # 재생 중인 B' 는 그대로 둔다
                del originals[b]
                pl[pl.index(b)] = original["path"]
                room["track_meta"][original["path"]] = original["meta"]
                room["track_meta"].pop(b, None)
                stale.append(b)
    room["playlist"] = pl
    room["mix_map"] = mix_map

    if room["automix_enabled"]:
        fresh = [b for a, b in zip(pl, pl[1:]) if (a, b) not in old_pairs and a not in mix_map]
        if cur in pl and pl.index(cur) + 1 < len(pl) and pl[pl.index(cur) + 1] in fresh:
            nxt = pl[pl.index(cur) + 1]
            fresh.remove(nxt)
            fresh.insert(0, nxt)
        if fresh:
            room["mix_queue"] = fresh + [x for x in room["mix_queue"] if x not in fresh]
            queue_mix(room, fresh[0])
    return stale


@app.route("/api/move/<code>", methods=["POST"])
def api_move(code):
    """곡 하나를 플레이리스트의 index 위치로 옮긴다 (드래그 앤 드롭, ▲▼ 버튼)."""
    if not is_host(code):
        return jsonify({"error": "host only"}), 403
    data = request.json or {}
    name = os.path.basename(str(data.get("path") or ""))
    try:
        index = int(data.get("index"))
    except (TypeError, ValueError):
        return jsonify({"error": "bad index"}), 400
    result = {"stale": []}

    def fn(room):
        pl = room["playlist"]
        src = next((p for p in pl if os.path.basename(p) == name), None)
        if src is None:
            result["error"] = "목록에 없는 곡입니다. 화면을 새로 고쳐 주세요."
            return {}
        new_pl = [p for p in pl if p != src]
        new_pl.insert(max(0, min(index, len(new_pl))), src)
        if new_pl != pl:
            result["stale"] = reorder_playlist(room, new_pl)
        return {"playlist": room["playlist"]}

    if mutate_room(code, fn) is None:
        return jsonify({"error": "no room"}), 404
    if result.get("error"):
        return jsonify({"error": result["error"]}), 409
    if result["stale"]:
        remove_files_later(result["stale"])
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

    found = youtube_playlist(url)
    if found and is_private_list(found["list"]):
        if not found["video"]:
            return jsonify({"error": PRIVATE_LIST_MESSAGE}), 400
        # 본인 목록에 딸린 곡 링크면 그 한 곡만 넣고 이유를 알려 준다
        update_room(code, playlist_status="본인 목록(로그인 필요)은 가져올 수 없어서 이 곡만 넣었어요")
        url, found = f"https://www.youtube.com/watch?v={found['video']}", None
    elif not found:
        url = youtube_video_url(url)
        if not url:
            return jsonify({"error": NOT_YOUTUBE_MESSAGE}), 400

    update_room(code, load_error=None)
    change_loading(code, +1)
    if found:
        run_async(playlist_worker, code, found["list"], found["video"])
    else:
        run_async(load_worker, code, url)

    return jsonify({"ok": True, "playlist": bool(found)})


@app.route("/api/remove_pending/<code>", methods=["POST"])
def api_remove_pending(code):
    """아직 받지 않은(또는 받는 중인) 플레이리스트 곡을 목록에서 뺀다."""
    if not is_host(code):
        return jsonify({"error": "host only"}), 403
    uid = str((request.json or {}).get("id") or "")

    def fn(room):
        room["pending"] = [t for t in room["pending"] if t["uid"] != uid]
        return {}

    if mutate_room(code, fn) is None:
        return jsonify({"error": "no room"}), 404
    return jsonify({"ok": True})


# ============================
# DUET MIX
# ============================

def duet_urls(data):
    """듀엣 요청의 메인/서브 링크 → (메인 주소, 서브 주소, 오류 메시지 또는 None)"""
    main_url = str(data.get("main_url") or "").strip()
    sub_url = str(data.get("sub_url") or "").strip()
    if not main_url or not sub_url:
        return None, None, "메인/서브 URL을 모두 입력하세요"
    main_url, sub_url = youtube_video_url(main_url), youtube_video_url(sub_url)
    if not main_url or not sub_url:
        return None, None, DUET_URL_MESSAGE
    return main_url, sub_url, None


@app.route("/api/duet/<code>", methods=["POST"])
def api_duet(code):
    if not is_host(code):
        return jsonify({"error": "host only"}), 403

    main_url, sub_url, error = duet_urls(request.json or {})
    if error:
        return jsonify({"error": error}), 400

    if not get_room(code):
        return jsonify({"error": "no room"}), 404

    cancel_duet_confirm(code)
    change_loading(code, +1)
    set_duet_status(code, "시작")
    run_async(duet_worker, code, main_url, sub_url)
    return jsonify({"ok": True})


@app.route("/api/duet_analyze/<code>", methods=["POST"])
def api_duet_analyze(code):
    """DUET MIX 곡 하나의 보컬 분석 시작: {"path"}. 이미 하는 중이거나 끝났으면 다시 하지 않는다."""
    if not is_host(code):
        return jsonify({"error": "host only"}), 403
    name = os.path.basename(str((request.json or {}).get("path") or ""))
    found = []

    def fn(room):
        path = next((p for p in room["playlist"] if os.path.basename(p) == name), None)
        meta = room["track_meta"].get(path) or {}
        if meta.get("method") != "mix":
            return None
        found.append(path)
        if (meta.get("analysis") or {}).get("status") not in ("running", "done"):
            meta["analysis"] = {"status": "running", "message": "차례를 기다리는 중"}
            found.append("start")
        return {}

    mutate_room(code, fn)
    if not found:
        return jsonify({"error": "재생목록에 있는 DUET MIX 곡만 분석할 수 있어요"}), 404
    if "start" in found:
        run_async(duet_analyze_worker, code, found[0])
    return jsonify({"ok": True})


def start_vocal_duet(code, kind):
    if not is_host(code):
        return jsonify({"error": "host only"}), 403
    main_url, sub_url, error = duet_urls(request.json or {})
    if error:
        return jsonify({"error": error}), 400
    if not get_room(code):
        return jsonify({"error": "no room"}), 404
    cancel_duet_confirm(code)
    change_loading(code, +1)
    set_duet_status(code, f"{VOCAL_KINDS[kind]['label']} 시작")
    run_async(vocal_duet_worker, code, kind, main_url, sub_url)
    return jsonify({"ok": True})


@app.route("/api/duet_confirm/<code>", methods=["POST"])
def api_duet_confirm(code):
    """만들기 전 주의에 대한 호스트의 답: {"id", "proceed": true(그래도 만들기) | false(취소)}"""
    if not is_host(code):
        return jsonify({"error": "host only"}), 403
    data = request.json or {}
    with ROOM_LOCK:
        entry = DUET_CONFIRMS.get(code)
        if not entry or entry["id"] != str(data.get("id") or ""):
            return jsonify({"error": "이미 끝난 확인이에요"}), 409
        del DUET_CONFIRMS[code]
        entry.update(proceed=data.get("proceed") is True, reason="answer")
        entry["event"].set()
    return jsonify({"ok": True})


@app.route("/api/vocalswap/<code>", methods=["POST"])
def api_vocalswap(code):
    """VOCAL SWAP: 메인 곡의 보컬만 + 서브 곡의 반주만"""
    return start_vocal_duet(code, "swap")


@app.route("/api/onebacking/<code>", methods=["POST"])
def api_onebacking(code):
    """ONE BACKING(반주 하나로): 메인 원곡 그대로 + 서브 곡의 보컬만"""
    return start_vocal_duet(code, "one_backing")


@app.route("/api/studio_settings/<code>", methods=["POST"])
def api_studio_settings(code):
    if not is_host(code):
        return jsonify({"error": "host only"}), 403
    data = request.json or {}
    result = {}

    def fn(room):
        room["studio"] = _clean_studio_settings(data, room.get("studio", STUDIO_DEFAULT))
        result["studio"] = dict(room["studio"])
        return {}

    if mutate_room(code, fn) is None:
        return jsonify({"error": "no room"}), 404
    return jsonify({"ok": True, "studio": result["studio"]})


@app.route("/api/duet_manifest/<code>")
def api_duet_manifest(code):
    room = get_room(code)
    if not room:
        return jsonify({"error": "no room"}), 404
    path = resolve_file(room, request.args.get("file"))
    if not path or not is_studio_file(path) or not os.path.exists(path):
        return jsonify({"error": "no manifest"}), 404
    with open(path, encoding="utf-8") as f:
        manifest = json.load(f)
    # 보컬 분석이 끝난 DUET MIX 는 분석값과 화음 트랙을 더해서 준다
    extra = room["stems"].get(os.path.splitext(os.path.basename(path))[0] + "_analysis.json")
    if extra:
        with open(extra, encoding="utf-8") as f:
            extra = json.load(f)
        for key in ("stems", "gain"):
            extra[key] = {**manifest[key], **extra[key]}
        manifest.update(extra)
    return jsonify(manifest)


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
        if (new_state and len(pl) >= 2 and pl[-2] not in room.get("mix_map", {})
                and not is_studio_file(pl[-2]) and not is_studio_file(pl[-1])):
            queue_mix(room, pl[-1])
        return {"automix_enabled": new_state}

    if mutate_room(code, fn) is None:
        return jsonify({"error": "no room"}), 404

    return jsonify({"automix_enabled": result["state"]})


# ============================
# 스트리밍
# ============================

@app.get("/artwork/<code>/<name>")
def artwork(code, name):
    room = get_room(code)
    path = resolve_file(room, name) if room else None
    cover = room["track_meta"].get(path, {}).get("cover") if path else None
    if not cover or not os.path.isfile(cover):
        return "", 404
    return send_file(cover, mimetype=COVER_TYPES[Path(cover).suffix.lower()], max_age=86400)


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

    if not path or is_studio_file(path) or not os.path.exists(path):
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
        if data.get("finished") and os.path.basename(room["current_file"] or "") != filename:
            return {}
        removed = [p for p in pl if os.path.basename(p) == filename]
        if not removed:
            return {}
        removed_paths.extend(removed)
        for p in removed:
            original = room.get("automix_original", {}).pop(p, None)
            if original:
                removed_paths.append(original["path"])
            meta = room["track_meta"].pop(p, {})
            if meta.get("cover"):
                removed_paths.append(meta["cover"])
            if is_studio_file(p):
                prefix = os.path.basename(p)[: -len(".duet")]
                stems = room["stems"]
                for name in [n for n in stems if n.startswith(prefix + "_")]:
                    removed_paths.append(stems.pop(name))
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

    if delete_file and removed_paths:
        remove_files_later(removed_paths)

    return jsonify({"ok": True, "removed": len(removed_paths)})


# ============================

if __name__ == "__main__":
    app.run(
        host="0.0.0.0",
        port=60000,
        debug=os.environ.get("FLASK_DEBUG") == "1",
    )
