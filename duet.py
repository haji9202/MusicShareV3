"""
듀엣 믹스 엔진

같은 노래의 두 버전(메인/서브)을 받아:
  1. Demucs로 각 버전을 보컬 / 반주로 분리
  2. 반주의 화성(chroma)으로 두 버전의 키 차이를 구하고
  3. 보컬 음높이(f0)로 "목소리가 낮은 쪽"을 판별
  4. 낮은 쪽 보컬(+줄인 반주)을 높은 쪽 키로 피치시프트하고 리버브(에코)를 더함
  5. 서브를 메인 타임라인에 맞춰 시간 정렬(DTW)
  6. 메인은 왼쪽, 서브는 오른쪽으로 패닝한 스테레오 파일로 저장

무거운 의존성(torch, demucs)은 함수 안에서 import 해서,
이 모듈을 쓰지 않으면 앱이 torch 없이도 동작한다.
"""
import os
import threading

import numpy as np
import librosa
import soundfile as sf
from scipy.signal import fftconvolve

SR = 44100            # 출력/분리 샘플레이트 (htdemucs 기본값)
ANALYSIS_SR = 22050   # 키/정렬 분석용
HOP = 2048            # 정렬용 chroma hop (약 93ms)

KEY_NAMES = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"]
_KS_MAJ = np.array([6.35, 2.23, 3.48, 2.33, 4.38, 4.09, 2.52, 5.19, 2.39, 3.66, 2.29, 2.88])
_KS_MIN = np.array([6.33, 2.68, 3.52, 5.38, 2.60, 3.53, 2.54, 4.75, 3.98, 2.69, 3.34, 3.17])

_MODEL = None
_MODEL_LOCK = threading.Lock()


def _log(progress, msg):
    if progress:
        progress(msg)
    print("[duet]", msg)


############################################################
# 1. 음원 분리 (Demucs)
############################################################

def _get_model(device):
    global _MODEL
    with _MODEL_LOCK:
        if _MODEL is None:
            from demucs.pretrained import get_model
            m = get_model("htdemucs")
            m.eval()
            _MODEL = m
        _MODEL.to(device)
        return _MODEL


def separate(y_stereo, device):
    """y_stereo: (2, n) float32 @ SR -> (vocals(2,n), accompaniment(2,n))"""
    import torch
    from demucs.apply import apply_model

    model = _get_model(device)
    wav = torch.from_numpy(np.ascontiguousarray(y_stereo, dtype=np.float32))
    ref = wav.mean(0)
    mean, std = ref.mean(), ref.std() + 1e-8
    with torch.no_grad():
        out = apply_model(model, ((wav - mean) / std)[None], device=device,
                          shifts=1, split=True, overlap=0.25, progress=False)[0]
    out = (out * std + mean).cpu().numpy()
    vi = model.sources.index("vocals")
    vocals = out[vi]
    accomp = out.sum(axis=0) - vocals
    return vocals.astype(np.float32), accomp.astype(np.float32)


############################################################
# 2. 키 / 음높이 분석
############################################################

def _chroma(y_mono):
    y = librosa.resample(y_mono, orig_sr=SR, target_sr=ANALYSIS_SR)
    return librosa.feature.chroma_cqt(y=y, sr=ANALYSIS_SR, hop_length=HOP)


def detect_key(chroma):
    v = chroma.mean(axis=1)
    best = None
    for mode, prof in (("major", _KS_MAJ), ("minor", _KS_MIN)):
        for k in range(12):
            r = float(np.corrcoef(v, np.roll(prof, k))[0, 1])
            if best is None or r > best[0]:
                best = (r, k, mode)
    return {"tonic": best[1], "mode": best[2], "name": f"{KEY_NAMES[best[1]]} {best[2]}",
            "confidence": best[0]}


def key_offset(chroma_main, chroma_sub):
    """서브가 메인보다 몇 반음(0~11) 위의 키인지. np.roll(chroma_sub, -k) ≈ chroma_main"""
    m, s = chroma_main.mean(axis=1), chroma_sub.mean(axis=1)
    scores = [float(np.corrcoef(m, np.roll(s, -k))[0, 1]) for k in range(12)]
    return int(np.argmax(scores)), scores


def vocal_pitch_midi(vocals_mono, max_seconds=60.0):
    """보컬이 큰 구간 위주로 최대 max_seconds 만큼 pyin -> 유성음 f0 중앙값(MIDI)"""
    sr = 16000
    y = librosa.resample(vocals_mono, orig_sr=SR, target_sr=sr)
    seg = 5 * sr
    n = len(y) // seg
    if n == 0:
        chunks = [y]
    else:
        rms = [float(np.sqrt(np.mean(y[i * seg:(i + 1) * seg] ** 2))) for i in range(n)]
        top = sorted(np.argsort(rms)[::-1][:max(1, int(max_seconds // 5))])
        chunks = [y[i * seg:(i + 1) * seg] for i in top]
    f0, voiced, _ = librosa.pyin(np.concatenate(chunks), fmin=70, fmax=1100, sr=sr,
                                 frame_length=2048, hop_length=512)
    f0 = f0[voiced & ~np.isnan(f0)]
    if len(f0) == 0:
        return None
    return float(np.median(librosa.hz_to_midi(f0)))


############################################################
# 3. 시간 정렬 (서브 -> 메인 타임라인)
############################################################

def align_path(chroma_main, chroma_sub_rolled):
    """DTW 경로를 (메인 시간, 서브 시간) 초 단위 배열로"""
    # 완전 무음 프레임은 chroma가 0벡터라 cosine 거리가 NaN이 된다 (예: 곡 끝 무음).
    # 아주 작은 값을 더해 무음끼리는 같은 '무음' 벡터로 취급되게 한다.
    eps = 1e-6
    _, wp = librosa.sequence.dtw(X=chroma_main + eps, Y=chroma_sub_rolled + eps, metric="cosine")
    wp = wp[::-1]
    t = HOP / ANALYSIS_SR
    return wp[:, 0] * t, wp[:, 1] * t


def choose_key_and_align(chroma_main, chroma_sub, n_candidates=4):
    """
    평균 chroma만으로 고른 키 차이는 장/단조가 섞이면 틀리기 쉽다.
    상위 후보 몇 개로 실제 DTW 정렬을 해 보고, 가장 잘 맞는 키 차이를 고른다.
      1순위: 직선 정렬이 되는 후보(같은 편곡) 중 경로 유사도가 가장 높은 것
      2순위: 경로 유사도가 가장 높은 것
    반환: (k, tm, ts, (a, b, resid, inlier))
    """
    _, scores = key_offset(chroma_main, chroma_sub)
    cands = sorted(range(12), key=lambda i: -scores[i])[:n_candidates]
    a_eps = chroma_main + 1e-6
    best = None
    for k in cands:
        rolled = np.roll(chroma_sub, -k, axis=0)
        tm, ts = align_path(chroma_main, rolled)
        fit = fit_linear(tm, ts)
        i = np.clip((tm * ANALYSIS_SR / HOP).astype(int), 0, chroma_main.shape[1] - 1)
        j = np.clip((ts * ANALYSIS_SR / HOP).astype(int), 0, rolled.shape[1] - 1)
        A, B = a_eps[:, i], rolled[:, j] + 1e-6
        sim = float(((A * B).sum(0) / (np.linalg.norm(A, axis=0) * np.linalg.norm(B, axis=0))).mean())
        linear_ok = fit[2] < 0.08 and fit[3] >= 0.5
        rank = (linear_ok, sim)
        if best is None or rank > best[0]:
            best = (rank, k, tm, ts, fit)
    _, k, tm, ts, fit = best
    return k, tm, ts, fit


def path_consistency(tm, ts, win=10.0):
    """DTW 경로를 10초 창으로 나눠 기울기를 구하고, 중앙값 ±10% 안에 드는 창의 비율.
    같은 노래(구간이 더해지거나 빠진 편곡, 느린 커버 포함)는 0.8 이상,
    서로 다른 노래는 0.15 이하로 나온다."""
    slopes = []
    for s in np.arange(tm.min(), tm.max() - win, win / 2):
        sl = (np.interp(s + win, tm, ts) - np.interp(s, tm, ts)) / win
        slopes.append(sl)
    slopes = np.array(slopes)
    if len(slopes) < 4:
        return 1.0, 1.0
    med = float(np.median(slopes))
    if med <= 0.05:
        return 0.0, med
    return float(np.mean(np.abs(slopes / med - 1) < 0.1)), med


def smooth_time_map(tm, ts, win_sec=41.0, step=0.5):
    """
    DTW 경로는 편곡이 다른 구간(신스·악기 차이)에서 몇 초씩 엉뚱한 곳으로 튀었다 돌아온다
    (예: 원곡 vs 편곡 커버에서 1:35 부근 +8.8초). 그대로 따라 늘이면 그 구간 싱크가 확 밀린다.
    경로의 '어긋난 시간(ts - tm)'을 win_sec 이동 중앙값으로 다듬어 짧게 튄 것은 버리고,
    구간이 실제로 더해지거나 빠진 곳(계속 유지되는 계단)만 남긴다.
    반환: (메인 시각 grid, 그 시각의 어긋난 시간 offset)  →  sub_time = grid + offset
    """
    from scipy.ndimage import median_filter
    order = np.argsort(tm)
    tm, ts = tm[order], ts[order]
    grid = np.arange(0.0, float(tm.max()) + step, step)
    off = np.interp(grid, tm, ts - tm)
    size = max(3, int(win_sec / step) | 1)
    return grid, median_filter(off, size=size, mode="nearest")


def vocals_for_alignment(y_mono):
    """정렬용 보컬 (Demucs). torch/demucs 가 없으면 None → 반주+보컬 전체로 정렬"""
    try:
        import torch
        dev = "cuda" if torch.cuda.is_available() else "cpu"
        v, _ = separate(np.stack([y_mono, y_mono]), dev)
        return v.mean(0)
    except Exception as e:   # ImportError 등
        print("[duet] 보컬 분리 없이 정렬:", repr(e))
        return None


def align_same_song_map(ym, ys, tm, ts, k=0, vm=None, vs=None):
    """
    같은 노래 정렬.
    - 보컬(vm, vs)이 있으면 보컬 멜로디 화성(chroma)으로 경로를 다시 구한다. 편곡 버전은 반주(신스·악기)가
      달라 반주 기준 경로가 몇 초씩 튀고 템포도 잘못 잡히지만, 같은 가사를 부르는 보컬은 안정적이다.
      (원곡 vs 편곡 커버: 반주 기준 최대 +2.7초 흔들림 / 보컬 기준 +0.74초로 일정)
    - 다듬은 경로의 절반 이상이 직선(±0.3초) 위에 있으면 '일정한 어긋남 + 작은 템포 차'로 직선 정렬.
      템포 차 0.2% 미만은 같은 템포로 보고, 마지막 어긋남은 보컬 onset 으로 미세 조정.
    - 아니면(구간 추가/삭제) 이동 중앙값으로 다듬은 경로를 따라 구간별로 맞춘다.
    반환: (정렬된 ys, mode, tempo_ratio, offset, 직선 위 비율)
    """
    n = len(ym)
    if vm is not None and vs is not None:
        cvm, cvs = _chroma(vm), _chroma(vs)
        tm, ts = align_path(cvm, np.roll(cvs, -k, axis=0))
    a, b, resid, inlier = fit_linear(tm, ts)
    # 경로를 21초 이동 중앙값으로 다듬은 뒤 직선(±0.3초) 위에 있는 비율.
    # 같은 흐름(편곡 차이만): 0.8 이상 / 구간이 더해지거나 빠진 경우: 0.1 이하
    g, o = smooth_time_map(tm, ts, win_sec=21.0)
    share = float(np.mean(np.abs(o - (a * g + b - g)) <= 0.3))
    if share >= 0.5:
        if abs(a - 1) < 0.002:
            a = 1.0
        ref_m = vm if vm is not None else ym
        ref_s = vs if vs is not None else ys
        if a != 1.0:
            from pedalboard import time_stretch as _ts
            stretch = lambda y: np.asarray(_ts(y.astype(np.float32), SR, stretch_factor=a,
                                               high_quality=False)).reshape(-1)
            ys, ref_s = stretch(ys), stretch(ref_s)
            offset = b / a
        else:
            offset = b
        offset = refine_offset(ref_m, ref_s, offset)
        return _shift(ys, offset, n), "linear", a, offset, share
    grid, off = smooth_time_map(tm, ts)
    ys = warp_piecewise(ys, grid, grid + off, n)
    return ys, "piecewise", 1.0, None, share


def looks_like_same_song(tm, ts, resid):
    """'같은 노래'로 정렬해도 되는지. 아니면 박자만 맞추는 방식으로 바꾼다."""
    if resid < 0.5:
        return True, 1.0
    share, _ = path_consistency(tm, ts)
    return share >= 0.5, share


def fit_linear(tm, ts):
    """ts ≈ a*tm + b 를 이상치 제거하며 추정. (a, b, 잔차 중앙값)"""
    mask = np.ones(len(tm), bool)
    for _ in range(3):
        a, b = np.polyfit(tm[mask], ts[mask], 1)
        res = np.abs(ts - (a * tm + b))
        thr = max(0.25, 3 * float(np.median(res[mask])))
        mask = res < thr
    a, b = np.polyfit(tm[mask], ts[mask], 1)
    res = np.abs(ts - (a * tm + b))
    return float(a), float(b), float(np.median(res[mask])), float(mask.mean())


def refine_offset(ref_mono, y_mono, approx_shift, search=0.3):
    """onset envelope 상호상관으로 approx_shift(초) 주변을 정밀 탐색"""
    hop = 64
    sr = ANALYSIS_SR
    a = librosa.onset.onset_strength(y=librosa.resample(ref_mono, orig_sr=SR, target_sr=sr), sr=sr, hop_length=hop)
    b = librosa.onset.onset_strength(y=librosa.resample(y_mono, orig_sr=SR, target_sr=sr), sr=sr, hop_length=hop)
    return _best_env_shift(a, b, approx_shift, sr / hop, search)


def _best_env_shift(a, b, approx_shift, fr, search=0.3):
    """onset envelope a(기준), b 사이에서 b(t + s) ≈ a(t) 인 s 를 approx_shift ± search 안에서 찾는다"""
    best, best_s = -np.inf, approx_shift
    for s in np.arange(approx_shift - search, approx_shift + search, 1 / fr):
        k = int(round(s * fr))
        if k >= 0:
            x, z = a[:len(b) - k] if len(b) - k > 0 else a[:0], b[k:]
        else:
            x, z = a[-k:], b
        n = min(len(x), len(z))
        if n < fr * 10:
            continue
        c = float(np.dot(x[:n] - x[:n].mean(), z[:n] - z[:n].mean()))
        if c > best:
            best, best_s = c, s
    return float(best_s)


def _shift(y, offset_sec, length):
    """out(t) = y(t + offset_sec), 길이 length 로 맞춤 (multi-channel 지원)"""
    k = int(round(offset_sec * SR))
    if k >= 0:
        y = y[..., k:]
    else:
        pad = [(0, 0)] * (y.ndim - 1) + [(-k, 0)]
        y = np.pad(y, pad)
    if y.shape[-1] >= length:
        return y[..., :length]
    pad = [(0, 0)] * (y.ndim - 1) + [(0, length - y.shape[-1])]
    return np.pad(y, pad)


def warp_piecewise(y, tm, ts, length, seg_sec=2.0, xfade=1024):
    """DTW 경로를 따라 구간별로 time-stretch (편곡/템포가 달라 선형 정렬이 안 될 때)"""
    order = np.argsort(tm)
    tm, ts = tm[order], np.maximum.accumulate(ts[order])
    out = np.zeros(length, np.float32)
    seg = int(seg_sec * SR)
    win_in = np.linspace(0, 1, xfade, dtype=np.float32)
    for start in range(0, length, seg):
        end = min(start + seg, length)
        s0 = float(np.interp(start / SR, tm, ts)) * SR
        s1 = float(np.interp(end / SR, tm, ts)) * SR
        src = y[int(s0):int(s1) + xfade]
        tgt_len = end - start + xfade
        if len(src) < 64:
            continue
        rate = len(src) / tgt_len
        piece = librosa.effects.time_stretch(y=src, rate=rate) if abs(rate - 1) > 0.01 else src
        piece = np.pad(piece, (0, max(0, tgt_len - len(piece))))[:tgt_len].astype(np.float32)
        if start > 0:
            # 곡 끝의 마지막 조각은 크로스페이드 길이보다 짧을 수 있다
            xf = min(xfade, length - start)
            piece[:xf] *= win_in[:xf]
            out[start:start + xf] *= win_in[::-1][:xf]
        stop = min(start + tgt_len, length)
        out[start:stop] += piece[:stop - start]
    return out


############################################################
# 4. 효과 (피치시프트 / 리버브 / 패닝)
############################################################

def pitch_shift(y, n_steps):
    if n_steps == 0:
        return y
    try:
        from pedalboard import Pedalboard, PitchShift   # Rubber Band 기반, 보컬 음질이 더 좋음
        return Pedalboard([PitchShift(semitones=float(n_steps))])(y.astype(np.float32), SR)
    except ImportError:
        return librosa.effects.pitch_shift(y=y, sr=SR, n_steps=float(n_steps))


def add_reverb(y, wet=0.25, decay_sec=1.8, seed=0):
    """지수 감쇠 노이즈 임펄스로 만든 간단한 홀 리버브"""
    if wet <= 0:
        return y
    rng = np.random.default_rng(seed)
    n = int(decay_sec * SR)
    t = np.arange(n) / SR
    ir = rng.standard_normal(n) * np.exp(-6.9 * t / decay_sec)   # -60dB @ decay_sec
    ir[: int(0.02 * SR)] = 0                                    # 20ms pre-delay
    ir /= np.sqrt(np.sum(ir ** 2)) + 1e-9
    tail = fftconvolve(y, ir)[: len(y)].astype(np.float32)
    tail *= np.sqrt(np.mean(y ** 2)) / (np.sqrt(np.mean(tail ** 2)) + 1e-9)
    return (1 - wet) * y + wet * tail


def pan(mono, position):
    """position: -1(왼쪽) ~ +1(오른쪽), constant-power"""
    theta = (position + 1) * np.pi / 4
    return np.stack([mono * np.cos(theta), mono * np.sin(theta)])


def _rms(x):
    return float(np.sqrt(np.mean(np.square(x)))) + 1e-9


############################################################
# 5. 전체 파이프라인
############################################################

def make_duet(main_path, sub_path, out_path, *, pan_amount=0.8, low_inst_db=-18.0,
              reverb_wet=0.25, device=None, progress=None):
    """
    main_path: 메인(왼쪽, 기준 타임라인), sub_path: 서브(오른쪽)
    반환: 처리 결과 정보 dict
    """
    import torch
    if device is None:
        device = "cuda" if torch.cuda.is_available() else "cpu"

    _log(progress, "곡 불러오는 중")
    ym, _ = librosa.load(main_path, sr=SR, mono=False)
    ys, _ = librosa.load(sub_path, sr=SR, mono=False)
    ym = np.atleast_2d(ym); ys = np.atleast_2d(ys)
    if ym.shape[0] == 1: ym = np.repeat(ym, 2, 0)
    if ys.shape[0] == 1: ys = np.repeat(ys, 2, 0)

    _log(progress, f"보컬/반주 분리 중 ({device})")
    vm, am = separate(ym, device)
    vs, as_ = separate(ys, device)
    vm1, am1, vs1, as1 = vm.mean(0), am.mean(0), vs.mean(0), as_.mean(0)

    _log(progress, "키 분석 중")
    cm, cs = _chroma(am1), _chroma(as1)
    # 서브 = 메인 + k 반음 (mod 12). 정렬이 가장 잘 되는 키 차이를 고른다
    k, tm, ts, (a, b, resid, inlier) = choose_key_and_align(cm, cs)
    key_m = detect_key(cm)
    key_s = {"name": f"{KEY_NAMES[(key_m['tonic'] + k) % 12]} {key_m['mode']}"}
    pm, ps = vocal_pitch_midi(vm1), vocal_pitch_midi(vs1)
    if pm is None or ps is None:
        raise RuntimeError("보컬 음높이를 찾지 못했습니다")
    main_is_lower = pm <= ps
    # 낮은 쪽을 높은 쪽 키로 '올리는' 반음 수
    shift = k if main_is_lower else (12 - k) % 12

    _log(progress, "시간 정렬 중")
    length = ym.shape[1]
    # 반주 stem은 인트로/아웃트로의 무음 구간 때문에 DTW 경로 일부가 흔들리므로
    # 절반 이상이 직선 위에 정확히 있으면 같은 편곡(템포 일정)으로 본다
    if resid < 0.08 and inlier >= 0.5:
        mode = "linear"
        if abs(a - 1) > 0.003:
            vs1 = librosa.effects.time_stretch(y=vs1, rate=a)
            as1 = librosa.effects.time_stretch(y=as1, rate=a)
            sub_full = librosa.effects.time_stretch(y=ys.mean(0), rate=a)
            offset = b / a
        else:
            sub_full = ys.mean(0)
            offset = b
        offset = refine_offset(am1, as1, offset)
        vs1, as1, sub_full = (_shift(x, offset, length) for x in (vs1, as1, sub_full))
    else:
        mode = "piecewise"
        offset = None
        vs1 = warp_piecewise(vs1, tm, ts, length)
        as1 = warp_piecewise(as1, tm, ts, length)
        sub_full = vs1 + as1

    _log(progress, f"{'메인' if main_is_lower else '서브'} 보컬 +{shift}반음 피치시프트 / 리버브")
    inst_gain = 10 ** (low_inst_db / 20)
    if main_is_lower:
        low_v, low_a, high_v, high_full = vm1, am1, vs1, sub_full
    else:
        low_v, low_a, high_v, high_full = vs1, as1, vm1, ym.mean(0)

    low_v = pitch_shift(low_v, shift)
    low_a = pitch_shift(low_a, shift) * inst_gain if inst_gain > 1e-3 else np.zeros_like(low_v)
    # 낮은 쪽 보컬 크기를 높은 쪽 보컬 크기에 맞춤
    low_v = low_v * (_rms(high_v) / _rms(low_v))
    low_v = add_reverb(low_v, wet=reverb_wet)
    m = min(len(low_v), len(low_a))
    low_side = low_v[:m] + low_a[:m]

    main_side, sub_side = (low_side, high_full) if main_is_lower else (high_full, low_side)
    n = min(length, len(main_side), len(sub_side))
    mix = pan(main_side[:n], -pan_amount) + pan(sub_side[:n], +pan_amount)
    mix *= 0.98 / (np.max(np.abs(mix)) + 1e-9)

    _log(progress, "저장 중")
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    sf.write(out_path, mix.T, SR)

    return {
        "out": out_path,
        "device": device,
        "main_key": key_m["name"],
        "sub_key": key_s["name"],
        "sub_minus_main_semitones": k,
        "main_vocal_midi": round(pm, 1),
        "sub_vocal_midi": round(ps, 1),
        "lower": "main" if main_is_lower else "sub",
        "pitch_shift": shift,
        "align_mode": mode,
        "tempo_ratio": round(a, 4),
        "offset_sec": None if offset is None else round(offset, 3),
        "align_residual_sec": round(resid, 3),
        "align_inlier_ratio": round(inlier, 2),
        "duration_sec": round(n / SR, 1),
    }


############################################################
# 6. 좌우음향 모드 (원곡 보존): 각 곡을 그대로 한쪽 귀에
############################################################

def make_lr_duet(main_path, sub_path, out_path, *, match_key=True, pan_amount=1.0,
                 progress=None):
    """
    레퍼런스 '좌우음향' 영상 방식.
      - 메인 원곡 전체 = 왼쪽, 서브 원곡 전체 = 오른쪽 (분리/반주감쇠/리버브 없음)
      - 서브를 메인 타임라인에 맞춰 정렬하고, 두 쪽 음량을 맞춤
      - match_key=True 이면 키가 낮은 쪽 곡 전체를 높은 쪽 키로 피치시프트
        (가까운 음정 방향으로 판단: 차이가 6반음 이하인 쪽을 '위'로 본다)
    torch/demucs 없이 동작한다.
    """
    _log(progress, "곡 불러오는 중")
    ym, _ = librosa.load(main_path, sr=SR, mono=True)
    ys, _ = librosa.load(sub_path, sr=SR, mono=True)

    _log(progress, "키 분석 / 시간 정렬 중")
    cm, cs = _chroma(ym), _chroma(ys)
    # 서브 = 메인 + k 반음 (mod 12). 정렬이 가장 잘 되는 키 차이를 고른다
    k, tm, ts, (a, b, resid, inlier) = choose_key_and_align(cm, cs)
    same, consistency = looks_like_same_song(tm, ts, resid)
    auto_beat = None
    if not same:
        # 같은 노래가 아님 (템포·구조가 다름) → 가사 정렬 대신 박자만 맞춘다
        _log(progress, "같은 노래가 아닌 것 같아 박자만 맞추는 중")
        from duet_studio import align_different_song
        ys, k, cm, auto_beat = align_different_song(ym, ys)
    key_m = detect_key(cm)
    # 표시용 서브 키는 메인 키에서 k 만큼 옮긴 값으로 (따로 추정하면 장/단조가 엇갈려 헷갈림)
    key_s = {"name": f"{KEY_NAMES[(key_m['tonic'] + k) % 12]} {key_m['mode']}"}
    main_is_lower = k <= 6
    shift = (k if main_is_lower else 12 - k) % 12
    length = len(ym)
    if auto_beat is not None:
        mode = "beat(auto)"
        a = auto_beat["tempo_ratio"]
        offset = auto_beat["offset_sec"]
        ys = _shift(ys, 0.0, length)
    else:
        _log(progress, "보컬 기준으로 가사 맞추는 중")
        vm_, vs_ = vocals_for_alignment(ym), vocals_for_alignment(ys)
        ys, mode, a, offset, _ = align_same_song_map(ym, ys, tm, ts, k=k, vm=vm_, vs=vs_)

    if match_key and shift:
        _log(progress, f"{'메인' if main_is_lower else '서브'} 곡 +{shift}반음 키 맞춤")
        if main_is_lower:
            ym = pitch_shift(ym, shift)[:length]
        else:
            ys = pitch_shift(ys, shift)[:length]

    # 음량 맞춤: 소리가 나는 구간의 RMS 기준
    def active_rms(x):
        fr = librosa.feature.rms(y=x, frame_length=4096, hop_length=2048)[0]
        fr = fr[fr >= np.percentile(fr, 30)]
        return float(np.sqrt(np.mean(fr ** 2))) + 1e-9
    target = max(active_rms(ym), active_rms(ys))
    ym = ym * (target / active_rms(ym))
    ys = ys * (target / active_rms(ys))

    n = min(len(ym), len(ys))
    mix = pan(ym[:n], -pan_amount) + pan(ys[:n], +pan_amount)
    peak = np.max(np.abs(mix))
    if peak > 0.98:
        mix *= 0.98 / peak

    _log(progress, "저장 중")
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    sf.write(out_path, mix.T, SR)

    return {
        "out": out_path,
        "mode": "lr",
        "main_key": key_m["name"],
        "sub_key": key_s["name"],
        "sub_minus_main_semitones": k,
        "lower": "main" if main_is_lower else "sub",
        "pitch_shift": shift if match_key else 0,
        "align_mode": mode,
        "tempo_ratio": round(a, 4),
        "offset_sec": None if offset is None else round(offset, 3),
        "align_residual_sec": round(resid, 3),
        "path_consistency": round(consistency, 2),
        "auto_different_song": auto_beat is not None,
        "duration_sec": round(n / SR, 1),
    }


############################################################
# 7. 브라우저 믹스용 설정값 (보컬 분리·오디오 처리 없음)
############################################################

def _time_knots(grid, sub_t, tol=1e-3):
    """(메인 시각, 서브 시각) 꺾은선에서 기울기가 바뀌는 점만 남긴다"""
    keep = [0]
    for i in range(1, len(grid) - 1):
        d0 = (sub_t[i] - sub_t[i - 1]) / (grid[i] - grid[i - 1])
        d1 = (sub_t[i + 1] - sub_t[i]) / (grid[i + 1] - grid[i])
        if abs(d1 - d0) > tol:
            keep.append(i)
    keep.append(len(grid) - 1)
    return [[round(float(grid[i]), 3), round(float(sub_t[i]), 3)] for i in keep]


def _active_rms(x, frame=2048):
    fr = librosa.feature.rms(y=x, frame_length=frame, hop_length=frame // 2)[0]
    fr = fr[fr >= np.percentile(fr, 30)]
    return float(np.sqrt(np.mean(fr ** 2))) + 1e-9


def plan_lr_duet(main_path, sub_path, *, progress=None):
    """
    좌우음향 듀엣을 '브라우저에서' 섞기 위한 설정값만 계산한다 (make_lr_duet 의 분석 부분).
      - 키 차이 / 키가 낮은 쪽 / 올릴 반음 수
      - 시간 대응표 time_map: [[메인 시각, 서브 시각], ...] 꺾은선 (사이 값은 직선 보간)
      - 두 곡 음량을 맞추는 배율
    보컬 분리를 하지 않고(반주 포함 전체 화성 + onset 으로 정렬), 출력 파일도 만들지 않는다.
    4분 곡 두 개 기준 CPU 로 몇 초면 끝난다.
    """
    sr = ANALYSIS_SR
    _log(progress, "곡 불러오는 중")
    ym, _ = librosa.load(main_path, sr=sr, mono=True)
    ys, _ = librosa.load(sub_path, sr=sr, mono=True)
    dur = len(ym) / sr

    _log(progress, "키 분석 / 시간 정렬 중")
    cm = librosa.feature.chroma_cqt(y=ym, sr=sr, hop_length=HOP)
    cs = librosa.feature.chroma_cqt(y=ys, sr=sr, hop_length=HOP)
    k, tm, ts, (a, b, resid, inlier) = choose_key_and_align(cm, cs)
    same, consistency = looks_like_same_song(tm, ts, resid)
    align = {"align_residual_sec": round(resid, 3), "path_consistency": round(consistency, 2),
             "auto_different_song": not same}
    key_m = detect_key(cm)
    if not same:
        _log(progress, "같은 노래가 아닌 것 같아 박자만 맞추는 중")
        from duet_studio import beat_plan
        knots, k, info = beat_plan(ym, ys)
        align.update(info, align_mode="beat(auto)")
    else:
        g, o = smooth_time_map(tm, ts, win_sec=21.0)
        share = float(np.mean(np.abs(o - (a * g + b - g)) <= 0.3))
        align["on_line_share"] = round(share, 2)
        if share >= 0.5:
            if abs(a - 1) < 0.002:
                a = 1.0
            ea = librosa.onset.onset_strength(y=ym, sr=sr, hop_length=64)
            eb = librosa.onset.onset_strength(y=ys, sr=sr, hop_length=64)
            if a != 1.0:   # 서브를 메인 템포로 늘인 것과 같은 envelope
                eb = np.interp(np.arange(0, len(eb) / a) * a, np.arange(len(eb)), eb)
            offset = _best_env_shift(ea, eb, b / a, sr / 64)
            # out(t) = sub(a * (t + offset))
            knots = [[0.0, round(a * offset, 4)], [round(dur, 3), round(a * (dur + offset), 4)]]
            align.update(align_mode="linear", tempo_ratio=round(a, 5), offset_sec=round(offset, 3))
        else:
            grid, off = smooth_time_map(tm, ts)
            knots = _time_knots(grid, grid + off)
            align.update(align_mode="piecewise")

    main_is_lower = k <= 6
    shift = (k if main_is_lower else 12 - k) % 12
    rm, rs = _active_rms(ym), _active_rms(ys)
    target = max(rm, rs)
    return {
        "version": 1,
        "kind": "lr",
        "duration": round(dur, 3),
        "main_key": key_m["name"],
        "sub_key": f"{KEY_NAMES[(key_m['tonic'] + k) % 12]} {key_m['mode']}",
        "sub_minus_main_semitones": int(k),
        "lower": "main" if main_is_lower else "sub",
        "pitch_shift": int(shift),
        "time_map": knots,
        "gain": {"main": round(target / rm, 4), "sub": round(target / rs, 4)},
        "align": align,
    }


############################################################
# 만들기 전 주의: 두 곡이 듀엣으로 잘 안 맞을 이유 (호스트에게 '그래도 하시겠습니까?' 를 묻는다)
############################################################

DURATION_GAP_SEC = 30.0   # 두 곡 길이 차이가 이 이상이면 주의
TEMPO_GAP = 0.08          # 두 배/절반 박자를 접은 뒤에도 템포가 8% 넘게 다르면 주의 (늘이거나 줄이면 소리가 뭉개지기 시작)


def duet_warnings(main_path, sub_path, main_duration=0, sub_duration=0):
    """반환: (사용자에게 보여 줄 이유 목록, 측정값 dict).
    가사는 직접 읽을 수 없어서 '같은 노래' 판별(looks_like_same_song)로 대신하고,
    박자는 듀엣 스튜디오의 템포 추정(_tempo_ratio, 두 배/절반 박자 보정)을 쓴다.
    분석하지 못하면(디코딩 실패 등) 그 항목은 묻지 않는다."""
    measured = {}
    same = tempo_ok = True
    try:
        sr = ANALYSIS_SR
        ym, _ = librosa.load(main_path, sr=sr, mono=True)
        ys, _ = librosa.load(sub_path, sr=sr, mono=True)
        main_duration = main_duration or len(ym) / sr
        sub_duration = sub_duration or len(ys) / sr
        cm = librosa.feature.chroma_cqt(y=ym, sr=sr, hop_length=HOP)
        cs = librosa.feature.chroma_cqt(y=ys, sr=sr, hop_length=HOP)
        _, tm, ts, (_, _, resid, _) = choose_key_and_align(cm, cs)
        same, consistency = looks_like_same_song(tm, ts, resid)
        measured.update(same_song=bool(same), path_consistency=round(float(consistency), 3),
                        align_residual_sec=round(float(resid), 3))
        from duet_studio import _tempo_ratio
        tmain, tsub, ratio, fold = _tempo_ratio(ym, ys)
        tempo_ok = round(abs(ratio - 1), 4) <= TEMPO_GAP
        measured.update(tempo_main=round(tmain, 1), tempo_sub=round(tsub, 1),
                        tempo_ratio=round(float(ratio), 4), tempo_fold=int(fold))
    except Exception as e:   # 분석 실패는 주의 이유로 삼지 않는다
        measured["analysis_error"] = repr(e)
    gap = abs(float(main_duration or 0) - float(sub_duration or 0))
    measured.update(main_duration=round(float(main_duration or 0), 1),
                    sub_duration=round(float(sub_duration or 0), 1), duration_gap=round(gap, 1))

    reasons = []
    if not same:
        reasons.append("서로 노래 가사가 달라요")
    if not tempo_ok:
        reasons.append(f"박자가 안 맞아요 (메인 {measured['tempo_main']:.0f} BPM · 서브 {measured['tempo_sub']:.0f} BPM)")
    if gap >= DURATION_GAP_SEC:
        reasons.append(f"노래 시간이 너무 차이 나요 ({gap:.0f}초 차이)")
    return reasons, measured
