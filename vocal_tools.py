"""
보컬 분리를 쓰는 듀엣 두 가지 (설정값만 계산, 실제로 섞는 일은 브라우저 static/studio.js)

VOCAL SWAP  : 메인 곡의 보컬만 + 서브 곡의 반주만.
              서브 반주가 시간 기준(가공 없음), 메인 보컬을 그 박자·키에 맞춰 얹는다.
ONE BACKING : 메인 곡은 원곡 그대로(가공 없음), 서브 곡의 보컬만 메인 타임라인·키에 맞춰 얹는다
              → 반주가 한 겹. 목소리 좌우 배치를 위해 메인도 보컬/반주로 나눠 둔다
              (반주 = 원곡 - 보컬 이라 둘을 더하면 원곡 그대로).

보컬 분리(Demucs)는 곡(유튜브 영상 ID)마다 한 번만 하고 결과를 캐시에 둔다.
효과(리버브 등)는 넣지 않는다. 음량은 LUFS 로만 맞춘다.
"""
import json
import os
import shutil
import threading
import time

import numpy as np
import librosa
import soundfile as sf
from scipy.signal import lfilter

import duet
from duet import SR, ANALYSIS_SR, HOP

MODEL_NAME = "htdemucs"
CACHE_DIR = os.environ.get("MUSICSHARE_STEM_CACHE") or os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "stem_cache")
CACHE_MAX_SONGS = int(os.environ.get("MUSICSHARE_STEM_CACHE_SONGS", "40"))
MAX_SHIFT = 6                 # 키 맞춤 최대 ±6반음
NO_VOCAL_LU = -20.0           # 보컬이 원곡보다 이만큼(LU) 이상 작으면 '보컬이 거의 없는 곡'
CHORUS_WINDOW = 30.0          # 후렴 맞춤으로 보컬을 옮기는 최대 거리 (반주 시각, 초)
_CACHE_LOCK = threading.Lock()


class NoVocalError(ValueError):
    """보컬이 거의 없는 곡 (반주만 있는 곡 등)"""


def _log(progress, msg):
    if progress:
        progress(msg)
    print("[vocal]", msg)


############################################################
# 음량 (ITU-R BS.1770 / EBU R128 통합 라우드니스)
############################################################

def _biquad(kind, fc, gain_db, q, rate):
    """BS.1770 K-가중 필터 계수 (libebur128 과 같은 식 → 48kHz 에서 표준 계수와 일치)"""
    k = np.tan(np.pi * fc / rate)
    a0 = 1 + k / q + k * k
    a = [1.0, 2 * (k * k - 1) / a0, (1 - k / q + k * k) / a0]
    if kind == "shelf":
        vh = 10 ** (gain_db / 20)
        vb = vh ** 0.4996667741545416
        b = [(vh + vb * k / q + k * k) / a0, 2 * (k * k - vh) / a0, (vh - vb * k / q + k * k) / a0]
    else:  # high pass
        b = [1.0, -2.0, 1.0]
    return np.array(b), np.array(a)


def lufs(y, rate=SR):
    """통합 라우드니스(LUFS). y: (n,) 또는 (채널, n). 소리가 없으면 -inf"""
    y = np.atleast_2d(np.asarray(y, dtype=np.float64))
    if y.shape[0] > y.shape[1]:
        y = y.T
    for kind, fc, g, q in (("shelf", 1681.974450955533, 3.999843853973347, 0.7071752369554196),
                           ("hp", 38.13547087602444, 0.0, 0.5003270373238773)):
        b, a = _biquad(kind, fc, g, q, rate)
        y = lfilter(b, a, y, axis=1)
    block, step = int(0.4 * rate), int(0.1 * rate)
    if y.shape[1] < block:
        return float("-inf")
    starts = np.arange(0, y.shape[1] - block + 1, step)
    csum = np.concatenate([np.zeros((y.shape[0], 1)), np.cumsum(y ** 2, axis=1)], axis=1)
    z = (csum[:, starts + block] - csum[:, starts]) / block      # (채널, 블록) 평균 제곱
    power = z.sum(axis=0)
    with np.errstate(divide="ignore"):
        loud = -0.691 + 10 * np.log10(power)
    keep = loud > -70
    if not keep.any():
        return float("-inf")
    rel = -0.691 + 10 * np.log10(power[keep].mean()) - 10
    keep &= loud > rel
    return float(-0.691 + 10 * np.log10(power[keep].mean()))


def db_gain(db):
    return float(10 ** (db / 20))


############################################################
# 보컬 분리 + 곡별 캐시
############################################################

def _cache_path(song_key):
    safe = "".join(ch for ch in str(song_key) if ch.isalnum() or ch in "-_")[:40] or "song"
    return os.path.join(CACHE_DIR, f"{MODEL_NAME}_{safe}")


def _prune_cache():
    try:
        dirs = [os.path.join(CACHE_DIR, d) for d in os.listdir(CACHE_DIR)]
    except OSError:
        return
    dirs = sorted((d for d in dirs if os.path.isdir(d)), key=os.path.getmtime, reverse=True)
    for d in dirs[CACHE_MAX_SONGS:]:
        shutil.rmtree(d, ignore_errors=True)


def separate_song(audio_path, song_key, *, device=None, progress=None, label="곡"):
    """곡 하나를 보컬 / 반주(= 원곡 - 보컬)로 나눈다. 같은 song_key 는 캐시를 쓴다.
    반환: {"vocals": 경로, "accomp": 경로, "vocal_lufs", "accomp_lufs", "mix_lufs", "duration", "cached"}"""
    folder = _cache_path(song_key)
    meta_path = os.path.join(folder, "meta.json")
    with _CACHE_LOCK:
        if os.path.exists(meta_path):
            try:
                with open(meta_path, encoding="utf-8") as f:
                    meta = json.load(f)
                if all(os.path.exists(os.path.join(folder, meta[k])) for k in ("vocals", "accomp")):
                    os.utime(folder)                      # 최근에 쓴 곡은 오래 남긴다
                    _log(progress, f"{label} 보컬: 저장해 둔 분리 결과 사용")
                    return {**meta, "vocals": os.path.join(folder, meta["vocals"]),
                            "accomp": os.path.join(folder, meta["accomp"]), "cached": True}
            except (OSError, ValueError, KeyError):
                pass

    _log(progress, f"{label} 보컬 분리 중 ({'GPU' if _device(device) == 'cuda' else 'CPU'})")
    y, _ = librosa.load(audio_path, sr=SR, mono=False)
    y = np.atleast_2d(y)
    if y.shape[0] == 1:
        y = np.vstack([y, y])
    vocals, _ = duet.separate(y, _device(device))
    vocals = vocals[:, :y.shape[1]]
    accomp = (y - vocals).astype(np.float32)       # 더하면 원곡 그대로
    meta = {"model": MODEL_NAME, "duration": round(y.shape[1] / SR, 3),
            "vocal_lufs": round(lufs(vocals), 2), "accomp_lufs": round(lufs(accomp), 2),
            "mix_lufs": round(lufs(y), 2), "vocals": "vocals.mp3", "accomp": "accomp.mp3",
            "created": int(time.time())}
    with _CACHE_LOCK:
        os.makedirs(folder, exist_ok=True)
        for name, data in (("vocals", vocals), ("accomp", accomp)):
            sf.write(os.path.join(folder, meta[name]), np.clip(data.T, -1, 1), SR,
                     format="MP3", compression_level=0.1)
        with open(meta_path, "w", encoding="utf-8") as f:
            json.dump(meta, f)
        _prune_cache()
    return {**meta, "vocals": os.path.join(folder, meta["vocals"]),
            "accomp": os.path.join(folder, meta["accomp"]), "cached": False}


def _device(device):
    if device:
        return device
    try:
        import torch
        return "cuda" if torch.cuda.is_available() else "cpu"
    except ImportError:
        return "cpu"


def has_vocals(stems):
    return np.isfinite(stems["vocal_lufs"]) and stems["vocal_lufs"] - stems["mix_lufs"] > NO_VOCAL_LU


def require_vocals(stems, who):
    if not has_vocals(stems):
        raise NoVocalError(f"{who} 곡에서 보컬을 거의 찾지 못했어요 (반주만 있는 곡 같아요). "
                           f"노래가 들어 있는 버전으로 다시 넣어 주세요.")


############################################################
# 정렬
############################################################

def nearest_shift(k):
    """'다른 쪽 키 - 이쪽 키' 반음 차이 → 이쪽을 옮길 반음 (-6 ~ +6, 가까운 쪽)"""
    s = int(k) % 12
    return s - 12 if s > MAX_SHIFT else s


def _load22(path):
    y, _ = librosa.load(path, sr=ANALYSIS_SR, mono=True)
    return y


def vocal_time_map(base_voc, other_voc, k, duration):
    """같은 노래: 보컬 멜로디 화성(chroma) DTW 로 시간 대응표 (기준 시각 -> 다른 곡 시각).
    duet.align_same_song_map 과 같은 판단(직선이면 직선 + 보컬 onset 미세 조정, 아니면 구간별)."""
    sr = ANALYSIS_SR
    cb = librosa.feature.chroma_cqt(y=base_voc, sr=sr, hop_length=HOP)
    co = librosa.feature.chroma_cqt(y=other_voc, sr=sr, hop_length=HOP)
    tm, ts = duet.align_path(cb, np.roll(co, -k, axis=0))
    a, b, resid, inlier = duet.fit_linear(tm, ts)
    g, o = duet.smooth_time_map(tm, ts, win_sec=21.0)
    share = float(np.mean(np.abs(o - (a * g + b - g)) <= 0.3))
    if share >= 0.5:
        if abs(a - 1) < 0.002:
            a = 1.0
        ea = librosa.onset.onset_strength(y=base_voc, sr=sr, hop_length=64)
        eb = librosa.onset.onset_strength(y=other_voc, sr=sr, hop_length=64)
        if a != 1.0:
            eb = np.interp(np.arange(0, len(eb) / a) * a, np.arange(len(eb)), eb)
        offset = duet._best_env_shift(ea, eb, b / a, sr / 64)
        knots = [[0.0, round(a * offset, 4)], [round(duration, 3), round(a * (duration + offset), 4)]]
        return knots, {"align_mode": "vocal-linear", "tempo_ratio": round(a, 5),
                       "offset_sec": round(offset, 3), "on_line_share": round(share, 2)}
    grid, off = duet.smooth_time_map(tm, ts)
    return duet._time_knots(grid, grid + off), {"align_mode": "vocal-piecewise",
                                                "on_line_share": round(share, 2)}


def _energy_curve(y22, sr, win_sec):
    hop = 1024
    rms = librosa.feature.rms(y=y22, frame_length=2048, hop_length=hop)[0]
    fps = sr / hop
    win = max(1, int(win_sec * fps))
    return np.convolve(rms, np.ones(win) / win, mode="same"), fps


def energy_sections(y22, sr=ANALYSIS_SR, win_sec=8.0, level=0.85):
    """크게 터지는 구간(후렴 후보)들의 시작 시각. 앞 10초·뒤 15초는 빼고 본다."""
    sm, fps = _energy_curve(y22, sr, win_sec)
    lo = int(10 * fps)
    hi = len(sm) - int(15 * fps)
    if hi - lo < 4:
        return [0.0]
    seg = sm[lo:hi]
    loud = seg >= level * seg.max()
    starts = [0] if loud[0] else []
    starts += [int(i) + 1 for i in np.flatnonzero(~loud[:-1] & loud[1:])]
    out = []
    for i in starts:
        t = max(0.0, (lo + i) / fps - win_sec / 2)
        if not out or t - out[-1] >= 8.0:          # 바로 붙은 후보는 하나로
            out.append(t)
    return out or [0.0]


def energy_section(y22, sr=ANALYSIS_SR, win_sec=8.0):
    """곡에서 처음으로 크게 터지는 구간(보통 첫 후렴)의 시작 시각"""
    return energy_sections(y22, sr, win_sec)[0]


def downbeat_index(y22, sr=ANALYSIS_SR):
    """박 위치와 '마디 첫 박'이 몇 번째 박인지(0~3). 저음(킥) onset 이 가장 센 자리를 첫 박으로 본다."""
    _, beats = librosa.beat.beat_track(y=y22, sr=sr, units="time")
    beats = np.asarray(beats, dtype=float)
    if len(beats) < 8:
        return beats, 0
    hop = 512
    env = librosa.onset.onset_strength(y=y22, sr=sr, hop_length=hop, fmax=250, n_mels=32)
    idx = np.clip((beats * sr / hop).astype(int), 0, len(env) - 1)
    strength = [float(env[idx[j::4]].mean()) for j in range(4)]
    return beats, int(np.argmax(strength))


def map_time(knots, t):
    """시간 대응표 꺾은선 보간 (마지막 구간은 그대로 연장) — studio.js mapTime 과 같다"""
    j = 0
    while j < len(knots) - 2 and knots[j + 1][0] <= t:
        j += 1
    (t0, s0), (t1, s1) = knots[j], knots[j + 1]
    return s0 + (t - t0) * (s1 - s0) / (t1 - t0)


def suggest_vocal_shift(base22, other22, knots, base_tempo, ratio):
    """다른 노래끼리: 보컬을 몇 초(다른 곡 시각) 옮겨 얹을지.
    서브 반주의 첫 후렴에 메인 곡의 첫 후렴이 오게 하고, 마디 첫 박끼리 맞춘다.
    반환: (제안 이동 초, 한 박 길이(다른 곡 시각), 정보)"""
    beat_base = 60.0 / base_tempo
    beat_other = beat_base * ratio
    t_v = energy_section(other22)
    # 보컬 곡 첫 후렴이 (옮기지 않으면) 반주의 어디에 오는지 → 그 근처의 반주 후렴 후보에 맞춘다
    kn = np.asarray(knots, dtype=float)
    natural = float(np.interp(t_v, kn[:, 1], kn[:, 0]))
    cands = energy_sections(base22)
    t_b = min(cands, key=lambda c: abs(c - natural))
    if abs(t_b - natural) > CHORUS_WINDOW:
        # 가까운 후렴이 없으면(편곡이 아주 다름) 크게 옮기지 않는다 — 보컬이 한참 늦게 나오는 것보다 낫다
        t_b = natural
    shift = t_v - map_time(knots, t_b)
    bar = 4 * beat_other
    shift = round(shift / bar) * bar
    info = {"chorus_backing_sec": round(t_b, 2), "chorus_vocal_sec": round(t_v, 2),
            "chorus_candidates": [round(c, 1) for c in cands]}
    # 마디 첫 박 맞춤: 반주의 첫 박이 보컬 곡의 첫 박 자리에 오도록 몇 박 더 옮긴다
    beats_b, db_b = downbeat_index(base22)
    beats_o, db_o = downbeat_index(other22)
    if len(beats_b) >= 8 and len(beats_o) >= 8:
        cand = beats_b[db_b::4]
        tb = float(cand[np.argmin(np.abs(cand - t_b))])
        x = map_time(knots, tb) + shift
        m = int(np.argmin(np.abs(beats_o - x)))
        d = (db_o - m) % 4
        d = d - 4 if d > 2 else d
        shift += d * beat_other
        info.update(downbeat_backing=db_b, downbeat_vocal=db_o, downbeat_fix_beats=int(d))
    return round(float(shift), 3), round(float(beat_other), 4), info


############################################################
# 설정값 만들기
############################################################

def plan_vocal_swap(main_path, sub_path, main_stems, sub_stems, *, progress=None, plan=None):
    """VOCAL SWAP: 서브 반주(시간 기준) + 메인 보컬(서브 반주의 박자·키로).
    반환 manifest 의 time_map 은 [반주 시각, 메인 보컬 시각] 꺾은선.
    plan: 이미 구해 둔 plan_lr_duet(sub_path, main_path) 결과 (있으면 다시 분석하지 않음)"""
    require_vocals(main_stems, "메인")
    _log(progress, "키·박자 분석 중")
    plan = plan or duet.plan_lr_duet(sub_path, main_path)       # 기준 = 서브, 다른 쪽 = 메인
    k = plan["sub_minus_main_semitones"]                  # (메인 키 - 서브 키)
    align = plan["align"]
    duration = plan["duration"]
    same = not align.get("auto_different_song")
    base22, other22 = _load22(sub_path), _load22(main_path)
    if same:
        _log(progress, "같은 노래: 보컬로 싱크 맞추는 중")
        knots, vinfo = vocal_time_map(_load22(sub_stems["vocals"]) if has_vocals(sub_stems) else base22,
                                      _load22(main_stems["vocals"]), k, duration)
        align = {**align, **vinfo}
        from duet_studio import precise_tempo
        beat = 60.0 / max(precise_tempo(base22), 1e-6) * float(vinfo.get("tempo_ratio", 1.0))
        shift = 0.0
    else:
        _log(progress, "다른 노래: 박자·후렴 위치 맞추는 중")
        knots = plan["time_map"]
        ratio = float(align.get("tempo_ratio", 1.0))
        shift, beat, sinfo = suggest_vocal_shift(base22, other22, knots, float(align["tempo_main"]), ratio)
        align = {**align, **sinfo}
    # 음량: 메인 보컬이 서브 원곡에서 보컬이 있던 크기(반주 대비)로 들리게
    ref = sub_stems if has_vocals(sub_stems) else main_stems
    balance = ref["vocal_lufs"] - ref["accomp_lufs"]
    vocal_gain = db_gain(sub_stems["accomp_lufs"] + balance - main_stems["vocal_lufs"])
    return {
        "version": 2,
        "kind": "swap",
        "duration": duration,
        "same_song": same,
        "backing_key": plan["main_key"],
        "vocal_key": plan["sub_key"],
        "vocal_shift": nearest_shift(-k),                 # 메인 보컬을 서브 반주 키로
        "time_map": knots,
        "suggested_shift": shift,                          # 보컬을 옮겨 얹을 초 (메인 곡 시각)
        "beat": beat,                                      # 한 박 (메인 곡 시각) — 슬라이더 한 칸
        "gain": {"backing": 1.0, "vocal": round(min(vocal_gain, 4.0), 4)},
        "align": align,
    }


def plan_one_backing(main_path, sub_path, main_stems, sub_stems, *, progress=None, plan=None):
    """ONE BACKING: 메인 원곡(반주+보컬, 가공 없음) + 서브 보컬(메인 타임라인·키로).
    시간 정렬은 DUET MIX(plan_lr_duet) 그대로, 같은 노래면 보컬 화성으로 한 번 더 다듬는다.
    plan: 이미 구해 둔 plan_lr_duet(main_path, sub_path) 결과 (있으면 다시 분석하지 않음)"""
    require_vocals(sub_stems, "서브")
    _log(progress, "키·시간 분석 중")
    plan = plan or duet.plan_lr_duet(main_path, sub_path)
    k = plan["sub_minus_main_semitones"]
    align = plan["align"]
    knots = plan["time_map"]
    if not align.get("auto_different_song") and has_vocals(main_stems):
        _log(progress, "같은 노래: 보컬로 싱크 다듬는 중")
        knots, vinfo = vocal_time_map(_load22(main_stems["vocals"]), _load22(sub_stems["vocals"]),
                                      k, plan["duration"])
        align = {**align, **vinfo}
    # 음량: 서브 보컬을 메인 보컬 크기로 (메인에 보컬이 없으면 원곡 전체보다 3dB 작게)
    target = main_stems["vocal_lufs"] if has_vocals(main_stems) else main_stems["mix_lufs"] - 3.0
    return {
        "version": 2,
        "kind": "one_backing",
        "duration": plan["duration"],
        "same_song": not align.get("auto_different_song"),
        "main_key": plan["main_key"],
        "sub_key": plan["sub_key"],
        "vocal_shift": nearest_shift(-k),                 # 서브 보컬을 메인 키로 (메인은 그대로)
        "time_map": knots,
        "main_has_vocals": has_vocals(main_stems),
        "gain": {"main_acc": 1.0, "main_voc": 1.0,
                 "sub_voc": round(min(db_gain(target - sub_stems["vocal_lufs"]), 4.0), 4)},
        "align": align,
    }
