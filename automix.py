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
                                 overlap_sec=12.0,
                                 search_window_sec=60.0,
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

def automix_split_files(path1, path2, output_dir, prefix="mix"):
    track1 = analyze_track(path1)
    track2 = analyze_track(path2, target_sr=track1["sr"])

    overlap = 12.0
    t1, t2, eff = choose_mix_points_back_front(
        track1, track2,
        overlap_sec=overlap,
        search_window_sec=60.0,
        step_sec=1.0
    )

    # ===== 실제 믹싱 =====
    y1 = track1["y"]; y2 = track2["y"]; sr = track1["sr"]

    L = int(eff * sr)
    s1 = int(t1 * sr)
    s2 = int(t2 * sr)

    if s1 + L > len(y1): L = len(y1) - s1
    if s2 + L > len(y2): L = min(L, len(y2) - s2)
    L = max(1, L)

    seg1 = y1[s1:s1 + L]

    tempo1 = track1["tempo"]
    tempo2 = track2["tempo"]
    raw_rate = tempo1 / tempo2 if tempo2 > 0 else 1
    rate = limit_rate(raw_rate, tempo1, tempo2)

    orig_len = int(L * rate)
    orig_len = max(1, min(orig_len, len(y2) - s2))
    seg2_src = y2[s2:s2 + orig_len]

    try:
        seg2_stretch = librosa.effects.time_stretch(y=seg2_src, rate=rate)
        if len(seg2_stretch) > L:
            seg2 = seg2_stretch[:L]
        else:
            seg2 = np.pad(seg2_stretch, (0, L - len(seg2_stretch)))
    except Exception:
        seg2 = np.pad(seg2_src, (0, max(0, L - len(seg2_src))))[:L]

    fade_in, fade_out = build_fade_curves(L, mode="equal_power", shape=1.2)
    fade_out = fade_out ** 0.5

    mix_segment = seg1 * fade_out + seg2 * fade_in

    # ===== 여기서 하나의 파일로 합치지 않고 나눔 =====

    # 1) 1번 곡 앞부분
    head1 = y1[:s1]

    # 2) 믹스 구간(M)
    mix_seg = mix_segment

    # 3) 2번 곡 뒷부분
    tail2 = y2[s2 + orig_len:]

    # 파일 저장
    head_path = os.path.join(output_dir, f"{prefix}_1_head.mp3")
    mix_path  = os.path.join(output_dir, f"{prefix}_mix.mp3")
    tail_path = os.path.join(output_dir, f"{prefix}_2_tail.mp3")

    sf.write(head_path, head1, sr)
    sf.write(mix_path, mix_seg, sr)
    sf.write(tail_path, tail2, sr)

    return {
        "head": head_path,
        "mix": mix_path,
        "tail": tail_path,
        "t1": t1,
        "t2": t2,
        "overlap": eff
    }

############################################################
# 7. 자동믹스 실행 함수 (Flask에서 사용)
############################################################

def automix_two_files(path1, path2, output_path):
    """ Flask에서 호출하는 유일한 공개 함수 """

    track1 = analyze_track(path1)
    track2 = analyze_track(path2, target_sr=track1["sr"])

    overlap = 12.0
    t1, t2, eff = choose_mix_points_back_front(
        track1, track2,
        overlap_sec=overlap,
        search_window_sec=60.0,
        step_sec=1.0
    )

    # ===== 실제 믹싱 =====
    y1 = track1["y"]; y2 = track2["y"]; sr = track1["sr"]

    L = int(eff * sr)
    s1 = int(t1 * sr)
    s2 = int(t2 * sr)

    if s1 + L > len(y1): L = len(y1) - s1
    if s2 + L > len(y2): L = min(L, len(y2) - s2)
    L = max(1, L)

    seg1 = y1[s1:s1 + L]

    tempo1 = track1["tempo"]
    tempo2 = track2["tempo"]
    raw_rate = tempo1 / tempo2 if tempo2 > 0 else 1
    rate = limit_rate(raw_rate, tempo1, tempo2)

    orig_len = int(L * rate)
    orig_len = max(1, min(orig_len, len(y2) - s2))
    seg2_src = y2[s2:s2 + orig_len]

    try:
        seg2_stretch = librosa.effects.time_stretch(y=seg2_src, rate=rate)
        if len(seg2_stretch) > L:
            seg2 = seg2_stretch[:L]
        else:
            seg2 = np.pad(seg2_stretch, (0, L - len(seg2_stretch)))
    except Exception:
        seg2 = np.pad(seg2_src, (0, max(0, L - len(seg2_src))))[:L]

    fade_in, fade_out = build_fade_curves(L, mode="equal_power", shape=1.2)

    # 첫 곡만 더 천천히 사라지게
    fade_out = fade_out ** 0.5

    mix = seg1 * fade_out + seg2 * fade_in

    result = np.concatenate([y1[:s1], mix, y2[s2 + orig_len:]])
    sf.write(output_path, result, sr)

    return output_path
