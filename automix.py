import os

import numpy as np
import librosa
import soundfile as sf


############################################################
# 1. 고급 하이라이트 탐지
############################################################

def detect_highlight_advanced(y, sr, min_time=20.0, window_beats=8, tempo=None):
    onset_env = librosa.onset.onset_strength(y=y, sr=sr)
    onset_times = librosa.times_like(onset_env, sr=sr)

    hop_length = 512
    frame_length = 2048
    rms = librosa.feature.rms(
        y=y, frame_length=frame_length, hop_length=hop_length
    )[0]

    rms_times = librosa.frames_to_time(
        np.arange(len(rms)), sr=sr, hop_length=hop_length
    )

    rms_interp = np.interp(onset_times, rms_times, rms)

    def norm(x):
        if np.max(x) <= 0:
            return x
        return x / np.max(x)

    onset_norm = norm(onset_env)
    rms_norm = norm(rms_interp)

    score = 0.6 * onset_norm + 0.4 * rms_norm

    if tempo is None or tempo <= 0:
        tempo = 120.0
    sec_per_beat = 60.0 / tempo
    win_sec = window_beats * sec_per_beat

    mask = onset_times > min_time
    if not np.any(mask):
        return librosa.get_duration(y=y, sr=sr) * 0.5

    t = onset_times[mask]
    s = score[mask]

    if len(t) < 2:
        return librosa.get_duration(y=y, sr=sr) * 0.5

    dt = float(np.mean(np.diff(t)))
    win_len = max(int(win_sec / dt), 1)

    smooth = np.convolve(s, np.ones(win_len) / win_len, mode="valid")
    idx = int(np.argmax(smooth))
    highlight_time = float(t[idx] + (win_len // 2) * dt)
    return highlight_time


############################################################
# 2. 트랙 분석
############################################################

def analyze_track(path, target_sr=44100):
    y, sr = librosa.load(path, sr=target_sr, mono=True)
    duration = librosa.get_duration(y=y, sr=sr)

    tempo, beat_frames = librosa.beat.beat_track(y=y, sr=sr)
    if not np.isscalar(tempo):
        tempo = float(tempo[0])
    tempo = float(tempo)

    beat_times = librosa.frames_to_time(beat_frames, sr=sr)

    highlight_time = detect_highlight_advanced(
        y, sr, min_time=20.0, window_beats=8, tempo=tempo
    )

    return {
        "path": path,
        "y": y,
        "sr": sr,
        "tempo": tempo,
        "beat_times": beat_times,
        "highlight_time": highlight_time,
        "duration": duration,
    }


############################################################
# 3. 구간 에너지/리듬 특성 벡터 추출
############################################################

def extract_segment_feature(y, sr, start_sec, length_sec,
                            frame_length=2048, hop_length=512,
                            target_len=128):

    start_sample = int(start_sec * sr)
    end_sample = int((start_sec + length_sec) * sr)
    end_sample = min(end_sample, len(y))
    if end_sample <= start_sample + 1:
        return np.zeros(target_len * 2, dtype=np.float32)

    y_seg = y[start_sample:end_sample]

    rms = librosa.feature.rms(
        y=y_seg, frame_length=frame_length, hop_length=hop_length
    )[0]

    onset_env = librosa.onset.onset_strength(
        y=y_seg, sr=sr, hop_length=hop_length
    )

    def to_fixed(vec, length):
        if len(vec) < 2:
            return np.zeros(length, dtype=np.float32)
        x_old = np.linspace(0.0, 1.0, num=len(vec))
        x_new = np.linspace(0.0, 1.0, num=length)
        return np.interp(x_new, x_old, vec).astype(np.float32)

    rms_f = to_fixed(rms, target_len)
    onset_f = to_fixed(onset_env, target_len)

    def norm(v):
        m = np.max(np.abs(v))
        return v / m if m > 1e-6 else v

    rms_f = norm(rms_f)
    onset_f = norm(onset_f)

    return np.concatenate([rms_f, onset_f], axis=0)


############################################################
# 4. 믹스 포인트 결정 (뒤 60초 vs 앞 60초)
############################################################

def choose_mix_points_back_front(track1, track2,
                                 overlap_sec=15.0,
                                 search_window_sec=30.0,
                                 step_sec=1.0):

    y1 = track1["y"]; sr1 = track1["sr"]
    y2 = track2["y"]; sr2 = track2["sr"]
    assert sr1 == sr2
    sr = sr1

    d1 = track1["duration"]
    d2 = track2["duration"]

    # 1번 곡 뒤 60초
    start1 = max(d1 - search_window_sec, 0.0)
    end1 = max(d1 - overlap_sec, start1 + 1.0)

    # 2번 곡 앞 60초
    start2 = 0.0
    end2 = min(search_window_sec, max(d2 - overlap_sec, 0.0))

    c1, t1_list = [], []
    t = start1
    while t <= end1:
        c1.append(extract_segment_feature(y1, sr, t, overlap_sec))
        t1_list.append(t)
        t += step_sec

    c2, t2_list = [], []
    t = start2
    while t <= end2:
        c2.append(extract_segment_feature(y2, sr, t, overlap_sec))
        t2_list.append(t)
        t += step_sec

    c1 = np.array(c1)
    c2 = np.array(c2)

    best_d = None
    best_t1 = t1_list[0]
    best_t2 = t2_list[0]

    for i in range(len(c1)):
        diff = c2 - c1[i]
        dists = np.linalg.norm(diff, axis=1)
        j = int(np.argmin(dists))
        d = float(dists[j])
        if best_d is None or d < best_d:
            best_d = d
            best_t1 = t1_list[i]
            best_t2 = t2_list[j]

    max_overlap1 = d1 - best_t1
    max_overlap2 = d2 - best_t2
    eff = min(overlap_sec, max_overlap1, max_overlap2)
    eff = max(eff, 1.0)

    return best_t1, best_t2, eff


############################################################
# 5. BPM 제한
############################################################

def limit_rate(raw_rate, tempo1, tempo2):
    bpm_diff = abs(tempo1 - tempo2)

    if bpm_diff <= 4:
        max_change = 0.05
    elif bpm_diff <= 10:
        max_change = 0.15
    else:
        max_change = 0.25

    lo, hi = 1.0 - max_change, 1.0 + max_change
    return float(np.clip(raw_rate, lo, hi))


############################################################
# 6. 페이드 커브
############################################################

def build_fade_curves(L, mode="equal_power", shape=1.0):
    x = np.linspace(0.0, 1.0, L)

    if mode == "linear":
        fade_in = x
        fade_out = 1.0 - x
    elif mode == "exp":
        shape = max(shape, 0.1)
        fade_in = x ** shape
        fade_out = (1.0 - x) ** shape
    else:
        fade_in = np.sin(x * np.pi / 2.0) ** 2
        fade_out = np.cos(x * np.pi / 2.0) ** 2

    return fade_in.astype(np.float32), fade_out.astype(np.float32)


############################################################
# 7. A→B 오토믹스가 포함된 "새로운 B 파일" 생성
############################################################

def automix_make_next_track(
    pathA,
    pathB,
    output_dir,
    overlap_sec=15.0,
    search_window_sec=30.0,
    step_sec=1.0,
):
    """
    반환: A의 끝부분과 B의 앞부분이 crossfade 된 새 B 파일 경로
    최종 파형:
        [ A_tail + B_head mix_segment ] + [ B 나머지 전체 ]
    """
    # 1) 트랙 분석
    trackA = analyze_track(pathA)
    trackB = analyze_track(pathB, target_sr=trackA["sr"])

    yA = trackA["y"]; yB = trackB["y"]; sr = trackA["sr"]
    tempoA = trackA["tempo"]; tempoB = trackB["tempo"]

    # 2) 믹스 포인트 탐색
    t1, t2, eff = choose_mix_points_back_front(
        trackA, trackB,
        overlap_sec=overlap_sec,
        search_window_sec=search_window_sec,
        step_sec=step_sec
    )

    overlap = eff
    L = int(overlap * sr)

    s1 = int(t1 * sr)
    s2 = int(t2 * sr)

    # 경계 보정
    if s1 + L > len(yA):
        L = len(yA) - s1
    if s2 + L > len(yB):
        L = min(L, len(yB) - s2)
    L = max(1, L)

    # 3) B head
    segB = yB[s2:s2 + L]
    if len(segB) < L:
        segB = np.pad(segB, (0, L - len(segB)))

    # 4) A BPM → B BPM으로 stretch
    raw_rate = tempoB / max(tempoA, 1e-6)
    rate = limit_rate(raw_rate, tempoA, tempoB)

    # 5) A tail: stretch 후 길이가 L이 되도록 원본은 L*rate 만큼 가져온다
    src_len = max(1, min(int(L * rate), len(yA) - s1))
    segA = yA[s1:s1 + src_len]

    try:
        # librosa >= 0.10 은 키워드 인자만 허용
        segA_stretch = librosa.effects.time_stretch(y=segA, rate=rate)
    except Exception as e:
        print("time_stretch 실패, 원본 사용:", e)
        segA_stretch = segA

    if len(segA_stretch) > L:
        segA_adj = segA_stretch[:L]
    else:
        segA_adj = np.pad(segA_stretch, (0, L - len(segA_stretch)))

    # 6) crossfade
    fade_in, fade_out = build_fade_curves(L, mode="equal_power", shape=1.2)
    fade_out = fade_out ** 0.5

    mix_segment = segA_adj * fade_out + segB * fade_in

    # 7) B 나머지 전체 붙이기
    tail_start = s2 + L
    tailB = yB[tail_start:]
    newB = np.concatenate([mix_segment, tailB])

    # 8) Normalize
    peak = np.max(np.abs(newB)) + 1e-8
    newB = newB / peak * 0.98

    # 9) 저장 (원본 B 이름 기반)
    os.makedirs(output_dir, exist_ok=True)
    base = os.path.basename(pathB)
    name, ext = os.path.splitext(base)
    if ext == "":
        ext = ".mp3"
    newB_name = f"{name}_auto{ext}"
    newB_path = os.path.join(output_dir, newB_name)

    sf.write(newB_path, newB, sr)

    return {
        "newB": newB_path,
        "duration": len(newB) / sr,
        "t1": float(t1),
        "overlap": float(overlap),
        "mix_offset": 0.0  # ★ B′ 파일은 항상 처음부터 재생해야 함
    }

