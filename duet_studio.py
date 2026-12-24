"""
DUET MIX 보컬 분석 + 박자 맞춤 도구

analyze_duet: 이미 만든 DUET MIX 에 보컬 분석이 필요한 듣는 방식(소절 번갈아, 높은 목소리, 화음,
성량 맞춤, 코러스 메꾸기)을 쓸 수 있게 분석값과 화음 트랙을 더한다. 재생하는 소리와 시간 대응표
(time_map)는 그대로 두고, 서브의 값을 time_map 으로 메인 시각에 옮겨 적는다 (0.1초 단위).
  vm / vs : 메인 / 서브 보컬 크기(dB, 두 곡 음량 배율 적용)
  am / as : 메인 / 서브 보컬이 나오는 중인지 (0/1)
  high    : 더 높게 부르는 쪽 (0=메인, 1=서브), 1.5초 이상 유지돼야 바뀜. high_off 는 '원키'일 때
  phrases : 소절(가사 줄) 경계 시각 목록
박자 맞춤(beat_plan 등)은 다른 노래끼리 맞출 때 duet.py 가 쓴다.
"""
import os

import numpy as np
import librosa
import soundfile as sf

import duet
from duet import SR, KEY_NAMES

FPS = 10                       # 분석 데이터 해상도 (초당 프레임)
_SCALE = {"major": [0, 2, 4, 5, 7, 9, 11], "minor": [0, 2, 3, 5, 7, 8, 10]}


def _log(progress, msg):
    if progress:
        progress(msg)
    print("[studio]", msg)


def _shift_pitch(y, semitones, preserve_formants=True):
    """pedalboard(Rubber Band) 피치시프트. preserve_formants=True 면 목소리 톤(포먼트)을 유지"""
    if not np.any(semitones):
        return y
    from pedalboard import time_stretch
    out = time_stretch(y.astype(np.float32), SR, stretch_factor=1.0,
                       pitch_shift_in_semitones=semitones,
                       preserve_formants=preserve_formants,
                       # 고품질(R3) 모드는 긴 곡에서 지연이 30→130ms로 점점 늘어나 좌우 타이밍이 어긋난다.
                       # 표준(R2) 모드는 지연이 일정(-3ms)해서 정렬이 유지된다.
                       high_quality=False)
    out = np.asarray(out).reshape(-1)
    # Rubber Band 출력에는 약 30ms 지연이 생긴다 → 측정해서 앞으로 당김
    lag = _latency(y, out)
    if lag > 0:
        out = out[lag:]
    elif lag < 0:
        out = np.pad(out, (-lag, 0))
    return _fit(out, len(y))


def _latency(ref, out, max_ms=150):
    """out 이 ref 보다 몇 샘플 늦는지 (onset envelope 상호상관, 약 1.5ms 해상도)"""
    hop = 64
    seg = min(len(ref), len(out), 60 * SR)
    a = librosa.onset.onset_strength(y=ref[:seg], sr=SR, hop_length=hop)
    b = librosa.onset.onset_strength(y=out[:seg], sr=SR, hop_length=hop)
    n = min(len(a), len(b))
    a, b = a[:n] - a[:n].mean(), b[:n] - b[:n].mean()
    mx = int(max_ms / 1000 * SR / hop)
    cs = [float(np.dot(a[max(0, -l):n - max(0, l)], b[max(0, l):n - max(0, -l)]))
          for l in range(-mx, mx + 1)]
    return (int(np.argmax(cs)) - mx) * hop


def _fit(y, n):
    return y[:n] if len(y) >= n else np.pad(y, (0, n - len(y)))


############################################################
# 정렬
############################################################

def precise_tempo(y22):
    """librosa 템포는 거칠게 반올림된다(예: 실제 100.0 → 99.4). 박 위치의 기울기로 정밀하게 구한다.
    박을 놓치거나 더 잡은 경우를 대비해 박 번호를 간격 중앙값으로 다시 매긴 뒤 직선 맞춤."""
    t0, beats = librosa.beat.beat_track(y=y22, sr=22050, units="time")
    if len(beats) < 8:
        return float(np.atleast_1d(t0)[0])
    d = np.diff(beats)
    p0 = float(np.median(d))
    # 이웃한 박 사이는 보통 1박, 박을 놓친 곳만 2박 이상으로 센다 (누적 오차 없음)
    idx = np.concatenate([[0], np.cumsum(np.maximum(1, np.round(d / p0)))])
    slope = float(np.polyfit(idx, beats, 1)[0])
    return 60.0 / slope


def _track_offsets(a22, b22, period, init_offset, beats_per_win=8, step_beats=4):
    """
    전체 템포를 맞춘 뒤 남는 어긋남(템포 추정 오차로 인한 누적, 곡 중간 미세한 템포 변화)을
    8박 창마다 onset 상호상관으로 추적한다. 바로 이전 값에서 ±1/4박 안에서만 찾아
    옆 박으로 튀지 않게 한다. 반환: (메인 시각 배열, 그 시각의 offset 배열)
    out(t) = sub(t + offset(t))
    """
    hop = 128
    fr = 22050 / hop
    ea = librosa.onset.onset_strength(y=a22, sr=22050, hop_length=hop)
    eb = librosa.onset.onset_strength(y=b22, sr=22050, hop_length=hop)
    n = min(len(ea), len(eb))
    win = int(beats_per_win * period * fr)
    step = int(step_beats * period * fr)
    search = int(period / 4 * fr)
    cur = init_offset
    times, offs = [], []
    for st in range(0, n - win, step):
        x = ea[st:st + win]
        if x.std() < 1e-6:
            continue
        x = x - x.mean()
        best, best_off, scores = -np.inf, cur, []
        c0 = int(round(cur * fr))
        for l in range(c0 - search, c0 + search + 1):
            a0, a1 = st + l, st + l + win
            if a0 < 0 or a1 > len(eb):
                continue
            z = eb[a0:a1]
            if z.std() < 1e-6:
                continue
            c = float(np.dot(x, z - z.mean()) / (np.linalg.norm(x) * np.linalg.norm(z - z.mean()) + 1e-9))
            scores.append(c)
            if c > best:
                best, best_off = c, l / fr
        # 상관이 약하면(한쪽이 조용한 구간 등) 이전 값 유지
        if scores and best > 0.15:
            cur = best_off
        times.append((st + win / 2) / fr)
        offs.append(cur)
    if not times:
        return np.array([0.0, 1.0]), np.array([init_offset, init_offset])
    from scipy.signal import medfilt
    offs = np.array(offs)
    if len(offs) >= 5:
        offs = medfilt(offs, 5)
    return np.array(times), offs


def _tempo_ratio(a22, b22):
    """(메인 템포, 서브 템포, 서브를 메인에 맞추는 배율, fold). 두 배/절반 박자로 잡힌 경우 접는다
    (fold +1 이면 서브가 2배 빠른 박)"""
    tmain = precise_tempo(a22)
    tsub = precise_tempo(b22)
    if not all(np.isfinite(t) and t > 0 for t in (tmain, tsub)):
        raise ValueError("두 곡에서 박자를 찾을 수 없습니다.")
    ratio = tmain / max(tsub, 1e-6)
    fold = 0
    while ratio > 1.414:
        ratio /= 2
        fold -= 1
    while ratio < 0.707:
        ratio *= 2
        fold += 1
    return tmain, tsub, ratio, fold


def _cmp_period(tmain, fold):
    period = 60.0 / tmain
    return period / (2 ** fold) if fold > 0 else period


def _beat_phase_offset(a22, ys22, cmp_period, hop=128, bins=60):
    """박자 위치: 두 곡의 onset 세기를 '박 간격' 주기로 접어서(한 박 안의 리듬 모양) 위상을 맞춘다.
    librosa 박 위치는 실제 타격 지점과 어긋나는 경우가 많아 onset 패턴끼리 직접 비교한다.
    반환: out(t) = sub(t + offset) 의 offset (템포를 맞춘 서브 기준)"""
    def folded(y):
        e = librosa.onset.onset_strength(y=y, sr=22050, hop_length=hop)
        t = np.arange(len(e)) * hop / 22050
        sel = (t > 10) & (t < t[-1] - 10)
        ph = ((t[sel] % cmp_period) / cmp_period * bins).astype(int) % bins
        h = np.bincount(ph, weights=e[sel], minlength=bins)
        return h - h.mean()

    fa, fb = folded(a22), folded(ys22)
    cc = [float(np.dot(fa, np.roll(fb, k))) for k in range(bins)]
    k = int(np.argmax(cc))
    if k > bins / 2:
        k -= bins
    # roll(fb, k) 가 fa 와 맞음 = 서브가 k 칸 만큼 일찍 나옴 → 그만큼 늦춘다
    return -k / bins * cmp_period


def _key_diff_different_song(cm, cs):
    """다른 노래는 화성 진행이 달라 평균 chroma 비교가 5·7반음(4도·5도) 관계 키와 헷갈린다.
    각 곡의 키를 따로 찾아 그 차이를 쓴다 (나란한 장조/단조는 같은 키로 봄)."""
    km, ks = duet.detect_key(cm), duet.detect_key(cs)
    rel = lambda key: key["tonic"] if key["mode"] == "major" else (key["tonic"] + 3) % 12
    return (rel(ks) - rel(km)) % 12, ks


def beat_plan(a22, b22):
    """
    align_different_song 의 '설정값만' 버전 (브라우저 믹스용, 22050Hz 모노 입력, 오디오를 만들지 않음).
    반환: (time_map 꺾은선 [[메인 시각, 서브 시각], ...], 키 차이 k, 정보)
    """
    tmain, tsub, ratio, fold = _tempo_ratio(a22, b22)
    if abs(ratio - 1) <= 0.002:
        ratio = 1.0
        ys22 = b22
    else:
        # 재생 속도만 바꾼 것(음높이도 바뀜)이지만 onset 위치는 템포를 맞춘 서브와 같다
        ys22 = librosa.resample(b22, orig_sr=22050, target_sr=22050 / ratio)
    cmp_period = _cmp_period(tmain, fold)
    offset = _beat_phase_offset(a22, ys22, cmp_period)
    tt, oo = _track_offsets(a22, ys22, cmp_period, offset)
    grid = np.arange(0, len(a22) / 22050 + 1.0, 0.5)
    off_grid = np.interp(grid, tt, oo)
    # out(t) = sub(ratio * (t + offset(t)))
    knots = duet._time_knots(grid, ratio * (grid + off_grid))
    cm = librosa.feature.chroma_cqt(y=a22, sr=22050, hop_length=duet.HOP)
    cs = librosa.feature.chroma_cqt(y=b22, sr=22050, hop_length=duet.HOP)
    k, ks = _key_diff_different_song(cm, cs)
    return knots, k, {"fold": fold, "sub_key_detected": ks["name"],
                      "offset_range_ms": round(float(np.ptp(oo)) * 1000),
                      "tempo_main": round(tmain, 2), "tempo_sub": round(tsub, 2),
                      "tempo_ratio": round(ratio, 5), "offset_sec": round(float(np.median(oo)), 3)}


def align_different_song(ym, ys):
    """다른 노래: 템포를 메인에 맞추고 박자 위치(한 마디 안)만 맞춘다"""
    a22 = librosa.resample(ym, orig_sr=SR, target_sr=22050)
    b22 = librosa.resample(ys, orig_sr=SR, target_sr=22050)
    tmain, tsub, ratio, fold = _tempo_ratio(a22, b22)

    if abs(ratio - 1) > 0.002:
        from pedalboard import time_stretch
        ys = np.asarray(time_stretch(ys.astype(np.float32), SR, stretch_factor=ratio)).reshape(-1)

    # 박자 위치 (서브가 2배 빠른 박이면 서브 박 간격(메인의 절반)으로 비교)
    ys22 = librosa.resample(ys, orig_sr=SR, target_sr=22050)
    cmp_period = _cmp_period(tmain, fold)
    offset = _beat_phase_offset(a22, ys22, cmp_period)

    # 구간별 미세 보정: 템포 추정 오차가 쌓이거나 곡 중간 템포가 조금 변해도 박이 맞도록
    tt, oo = _track_offsets(a22, ys22, cmp_period, offset)
    grid = np.arange(0, len(ym) / SR + 1.0, 0.5)
    off_grid = np.interp(grid, tt, oo)
    if np.ptp(off_grid) < 0.004:
        ys = duet._shift(ys, float(off_grid[0]), len(ym))
    else:
        ys = duet.warp_piecewise(ys, grid, grid + off_grid, len(ym))
    offset = float(np.median(oo))
    cm, cs = duet._chroma(ym), duet._chroma(ys)
    k, ks = _key_diff_different_song(cm, cs)
    return ys, k, cm, {"align_mode": "beat", "fold": fold,
                       "sub_key_detected": ks["name"],
                       "offset_range_ms": round(float(np.ptp(oo)) * 1000),
                       "tempo_main": round(tmain, 2),
                       "tempo_sub": round(tsub, 2), "tempo_ratio": round(ratio, 5),
                       "offset_sec": round(offset, 3)}


############################################################
# 분석
############################################################

def _frames(x, n_frames, hop):
    x = _fit(x, n_frames * hop)
    return x.reshape(n_frames, hop)


def vocal_features(vocal, n_frames):
    hop = SR // FPS
    fr = _frames(vocal, n_frames, hop)
    rms = np.sqrt(np.mean(fr ** 2, axis=1)) + 1e-9
    db = 20 * np.log10(rms)
    db = np.convolve(db, np.ones(3) / 3, mode="same")          # 0.3초 평활
    loud = db[db > -60]
    thr = (float(np.median(loud)) - 12.0) if len(loud) else -45.0
    active = (db > thr).astype(np.int8)
    # 짧은 깜빡임 제거
    active = (np.convolve(active, np.ones(3), mode="same") >= 2).astype(np.int8)

    # 음높이: 32ms 간격 pyin → 0.1초 단위로 (절반 이상 유성음이면 중앙값)
    y16 = librosa.resample(vocal, orig_sr=SR, target_sr=16000)
    f0, voiced, _ = librosa.pyin(y16, fmin=70, fmax=1100, sr=16000,
                                 frame_length=2048, hop_length=512)
    midi_f = np.where(voiced, librosa.hz_to_midi(f0), np.nan)
    t_f = np.arange(len(midi_f)) * 512 / 16000
    idx = np.minimum((t_f * FPS).astype(int), n_frames - 1)
    midi = np.full(n_frames, np.nan)
    for i in range(n_frames):
        vals = midi_f[idx == i]
        if len(vals) and np.mean(~np.isnan(vals)) >= 0.5:
            midi[i] = np.nanmedian(vals)
    midi[active == 0] = np.nan
    return db, active, midi


def high_side(pm, ps, default=0, hold_frames=15):
    """
    더 높게 부르는 쪽. 바뀐 상태가 hold_frames 이상 이어져야 전환 (깜빡임 방지).
    키를 맞춰 두 사람이 같은 음을 부르면 차이가 없으므로 default(원래 키가 높은 쪽)를 유지하고,
    한쪽이 확실히 높게 부르는 구간(애드리브, 화음)에서만 넘어간다.
    """
    n = len(pm)
    out = np.zeros(n, np.int8)
    cur, cand, run = default, None, 0
    for i in range(n):
        want = cur
        if not np.isnan(pm[i]) and not np.isnan(ps[i]):
            if ps[i] > pm[i] + 0.5:
                want = 1
            elif pm[i] > ps[i] + 0.5:
                want = 0
            else:
                want = default
        if want != cur:
            run = run + 1 if cand == want else 1
            cand = want
            if run >= hold_frames:
                cur, run = want, 0
        else:
            run = 0
        out[i] = cur
    return out


PHRASE_RATE = 20               # 소절 경계를 찾는 해상도 (초당 프레임)


def _power(vocal):
    """소리 크기(제곱 평균)를 PHRASE_RATE 단위로"""
    hop = SR // PHRASE_RATE
    n = len(vocal) // hop
    return np.mean(vocal[: n * hop].reshape(n, hop) ** 2, axis=1)


def phrase_boundaries(power, duration, prominence=6.0, min_len=2.5, max_len=10.0):
    """
    소절(가사 한 줄) 경계: 두 보컬을 합친 소리 크기(power)가 잠깐 '푹 꺼지는' 지점.
    보컬 분리 결과에는 잔향이 남아 완전한 무음이 거의 없어서, 절대 크기 대신 상대적인 골을 찾는다.
    min_len 보다 짧은 소절은 만들지 않고, max_len 보다 긴 구간은 가장 깊은 골(없으면 가운데)에서 나눈다.
    """
    from scipy.signal import find_peaks
    rate = PHRASE_RATE
    db = 20 * np.log10(np.sqrt(power) + 1e-9)
    db = np.convolve(db, np.ones(3) / 3, mode="same")
    pk, _ = find_peaks(-db, prominence=prominence, distance=int(min_len * rate))
    bounds = list(pk / rate)

    out = []
    edges = [0.0] + bounds + [duration]
    for a, b in zip(edges[:-1], edges[1:]):
        while b - a > max_len:
            lo, hi = int((a + min_len) * rate), int((b - min_len) * rate)
            if hi <= lo:
                break
            sub = -db[lo:hi]
            cand, props = find_peaks(sub, prominence=2.0)
            cut = (lo + cand[np.argmax(props["prominences"])]) / rate if len(cand) else (a + max_len / 2)
            cut = min(cut, a + max_len)
            out.append(round(cut, 2))
            a = cut
        if b < duration:
            out.append(round(b, 2))
    return sorted(set(out))


############################################################
# 화음 (3도 위, 키에 맞춰 음마다 3/4반음)
############################################################

def harmony_track(vocal, tonic, mode):
    scale = _SCALE.get(mode, _SCALE["major"])
    hop = 1024
    n = len(vocal)
    f0 = librosa.yin(vocal, fmin=80, fmax=1100, sr=SR, frame_length=4096, hop_length=hop)
    rms = librosa.feature.rms(y=vocal, frame_length=4096, hop_length=hop)[0]
    m = min(len(f0), len(rms))
    f0, rms = f0[:m], rms[:m]
    voiced = rms > max(1e-4, np.percentile(rms, 95) * 0.08)
    midi = librosa.hz_to_midi(f0)

    shifts = np.zeros(m)
    last = 4.0
    for i in range(m):
        if not voiced[i] or not np.isfinite(midi[i]):
            shifts[i] = last
            continue
        note = int(round(midi[i]))
        pc = (note - tonic) % 12
        # 가장 가까운 음계 음
        deg = min(range(7), key=lambda d: min(abs(scale[d] - pc), 12 - abs(scale[d] - pc)))
        target = scale[(deg + 2) % 7] + (12 if deg + 2 >= 7 else 0)
        s = target - pc
        last = float(np.clip(s, 2, 5))
        shifts[i] = last
    # 음 사이 떨림 방지: 중앙값 필터 (약 0.12초)
    from scipy.signal import medfilt
    shifts = medfilt(shifts, 5)
    per_sample = np.repeat(shifts, hop)
    per_sample = _fit(per_sample, n).astype(np.float64)
    harm = _shift_pitch(vocal, per_sample, preserve_formants=True)

    # 목소리가 있는 곳만 남김 (부드러운 게이트)
    gate = np.repeat(voiced.astype(np.float32), hop)
    gate = np.convolve(_fit(gate, n), np.ones(2048) / 2048, mode="same")
    return (harm * gate).astype(np.float32)


############################################################
# DUET MIX 에 분석값 더하기
############################################################

def sub_times(knots, t):
    """메인 시각 t(배열) → 그때 들리는 서브 시각. studio.js scheduleStretch 와 같은 규칙
    (거의 수직인 구간은 정상 속도로 재생하다가 다음 점에서 건너뛴다)"""
    k = np.asarray(knots, dtype=float)
    j = np.clip(np.searchsorted(k[:, 0], t, side="right") - 1, 0, len(k) - 2)
    slope = (k[j + 1, 1] - k[j, 1]) / (k[j + 1, 0] - k[j, 0])
    slope = np.where((slope > 0.25) & (slope < 4), slope, 1.0)
    return k[j, 1] + (t - k[j, 0]) * slope


def _on_main_time(values, knots, n, rate, fill):
    """서브 시각 기준 값(초당 rate 개)을 메인 시각 n 칸으로. 서브가 없는 곳은 fill"""
    i = np.floor(sub_times(knots, (np.arange(n) + 0.5) / rate) * rate).astype(int)
    ok = (i >= 0) & (i < len(values))
    return np.where(ok, np.asarray(values)[np.clip(i, 0, len(values) - 1)], fill)


def analyze_duet(plan, main_vocals, sub_vocals, harmony_path, *, progress=None):
    """
    plan: plan_lr_duet 이 만든 DUET MIX 설정값, main_vocals·sub_vocals: 분리해 둔 보컬 파일.
    harmony_path 에 화음 트랙(메인 원곡의 시각·키)을 쓴다. 재생할 때 메인과 같은 반음만큼 올리면
    키 맞춤·톤 유지·원키 어느 쪽이든 메인과 어긋나지 않는다.
    반환: DUET MIX manifest 에 더할 분석값
    """
    knots, gain, shift = plan["time_map"], plan["gain"], plan["pitch_shift"]
    n = int(np.ceil(plan["duration"] * FPS))
    vm, _ = librosa.load(main_vocals, sr=SR, mono=True)
    vs, _ = librosa.load(sub_vocals, sr=SR, mono=True)

    _log(progress, "목소리 크기·높이 분석 중")
    dbm, am, pm = vocal_features(vm, n)
    dbs, as_, ps = vocal_features(vs, int(np.ceil(len(vs) / (SR // FPS))))
    dbs = _on_main_time(dbs, knots, n, FPS, -120.0)
    as_ = _on_main_time(as_, knots, n, FPS, 0)
    ps = _on_main_time(ps, knots, n, FPS, np.nan)
    dbm, dbs = dbm + 20 * np.log10(gain["main"]), dbs + 20 * np.log10(gain["sub"])

    main_is_lower = plan["lower"] == "main"
    default = 1 if main_is_lower else 0             # 같은 음이면 원래 키가 높은 쪽
    high_off = high_side(pm, ps, default)
    high = high_side(pm + (shift if main_is_lower else 0), ps + (0 if main_is_lower else shift), default)

    n20 = int(plan["duration"] * PHRASE_RATE)
    power = _fit(_power(vm), n20) * gain["main"] ** 2
    power = power + _on_main_time(_power(vs), knots, n20, PHRASE_RATE, 0.0) * gain["sub"] ** 2
    phrases = phrase_boundaries(power, plan["duration"])

    _log(progress, "화음 트랙 만드는 중")
    tonic, mode = plan["main_key"].split()
    harm = harmony_track(vm, KEY_NAMES.index(tonic), mode)
    if np.any(harm):                                # 메인 보컬과 같은 크기로
        harm = harm * (np.sqrt(np.mean(vm ** 2)) / np.sqrt(np.mean(harm[harm != 0] ** 2)))
    sf.write(harmony_path, np.clip(harm, -0.98, 0.98), SR)

    return {
        "fps": FPS,
        "phrases": phrases,
        "frames": {
            "vm": [round(float(v), 1) for v in dbm], "vs": [round(float(v), 1) for v in dbs],
            "am": am.astype(int).tolist(), "as": as_.astype(int).tolist(),
            "high": high.astype(int).tolist(), "high_off": high_off.astype(int).tolist(),
        },
        "stems": {"harmony": os.path.basename(harmony_path)},
        "gain": {"harmony": gain["main"]},
    }
