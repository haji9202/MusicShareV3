import sys
import numpy as np
import librosa
import soundfile as sf


############################################################
# 1. 고급 하이라이트 탐지 (지금은 안 써도 되지만 남겨둠)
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

def analyze_track(path, target_sr=44100, min_highlight_time=20.0):
    y, sr = librosa.load(path, sr=target_sr, mono=True)
    duration = librosa.get_duration(y=y, sr=sr)

    tempo, beat_frames = librosa.beat.beat_track(y=y, sr=sr)
    # tempo가 np.ndarray인 경우 대비
    if not np.isscalar(tempo):
        tempo = float(tempo[0])
    tempo = float(tempo)

    beat_times = librosa.frames_to_time(beat_frames, sr=sr)

    # 하이라이트는 지금은 사용 안 하지만 나중 확장 고려해서 유지
    highlight_time = detect_highlight_advanced(
        y, sr,
        min_time=min_highlight_time,
        window_beats=8,
        tempo=tempo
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
    """
    특정 시간 구간의 특성 벡터 (RMS + Onset) 추출.
    길이를 target_len으로 리샘플해서 고정 크기 벡터로 만듦.
    """
    start_sample = int(start_sec * sr)
    end_sample = int((start_sec + length_sec) * sr)
    end_sample = min(end_sample, len(y))
    if end_sample <= start_sample + 1:
        # 너무 짧으면 0 벡터
        return np.zeros(target_len * 2, dtype=np.float32)

    y_seg = y[start_sample:end_sample]

    # RMS
    rms = librosa.feature.rms(
        y=y_seg,
        frame_length=frame_length,
        hop_length=hop_length
    )[0]

    # Onset strength
    onset_env = librosa.onset.onset_strength(
        y=y_seg, sr=sr, hop_length=hop_length
    )

    # 시간축을 0~1로 보고, 정해진 길이로 보간
    def to_fixed(vec, length):
        if len(vec) < 2:
            return np.zeros(length, dtype=np.float32)
        x_old = np.linspace(0.0, 1.0, num=len(vec))
        x_new = np.linspace(0.0, 1.0, num=length)
        return np.interp(x_new, x_old, vec).astype(np.float32)

    rms_f = to_fixed(rms, target_len)
    onset_f = to_fixed(onset_env, target_len)

    # 간단 정규화 (최대값 기준)
    def norm(v):
        m = np.max(np.abs(v))
        if m > 1e-6:
            return v / m
        return v

    rms_f = norm(rms_f)
    onset_f = norm(onset_f)

    return np.concatenate([rms_f, onset_f], axis=0)


############################################################
# 4. 믹스 포인트 결정:
#    1번 곡: 뒤 60초 안
#    2번 곡: 앞 60초 안
#    두 구간 패턴이 가장 비슷한 쌍 찾기
############################################################

def choose_mix_points_back_front(track1, track2,
                                 overlap_sec=12.0,
                                 search_window_sec=60.0,
                                 step_sec=1.0):
    """
    1번: 끝에서 search_window_sec(기본 60초) 안에서 후보
    2번: 처음부터 search_window_sec(기본 60초) 안에서 후보
    두 곡의 패턴이 가장 잘 맞는 구간 쌍을 선택.
    """

    y1 = track1["y"]; sr1 = track1["sr"]
    y2 = track2["y"]; sr2 = track2["sr"]

    assert sr1 == sr2, "두 트랙의 sr가 다릅니다. analyze_track에서 target_sr를 맞추세요."
    sr = sr1

    dur1 = track1["duration"]
    dur2 = track2["duration"]

    # 1번 곡: 끝쪽 search_window_sec
    search_start_1 = max(dur1 - search_window_sec, 0.0)
    search_end_1 = max(dur1 - overlap_sec, search_start_1 + 1.0)

    # 2번 곡: 앞쪽 search_window_sec (인트로/앞부분)
    search_start_2 = 0.0
    search_end_2 = min(search_window_sec, max(dur2 - overlap_sec, 0.0))

    # 1번 후보들
    cand1_feats = []
    cand1_times = []
    t = search_start_1
    while t <= search_end_1:
        cand1_feats.append(extract_segment_feature(y1, sr, t, overlap_sec))
        cand1_times.append(t)
        t += step_sec

    # 2번 후보들
    cand2_feats = []
    cand2_times = []
    t = search_start_2
    while t <= search_end_2:
        cand2_feats.append(extract_segment_feature(y2, sr, t, overlap_sec))
        cand2_times.append(t)
        t += step_sec

    cand1_feats = np.array(cand1_feats)
    cand2_feats = np.array(cand2_feats)

    best_dist = None
    best_t1 = cand1_times[0]
    best_t2 = cand2_times[0]

    for i in range(len(cand1_feats)):
        f1 = cand1_feats[i]
        diffs = cand2_feats - f1  # (N2, D)
        dists = np.linalg.norm(diffs, axis=1)
        j = int(np.argmin(dists))
        d = float(dists[j])

        if (best_dist is None) or (d < best_dist):
            best_dist = d
            best_t1 = cand1_times[i]
            best_t2 = cand2_times[j]

    # 실제 가능한 오버랩 길이 안전 계산
    max_overlap1 = dur1 - best_t1
    max_overlap2 = dur2 - best_t2
    eff_overlap = min(overlap_sec, max_overlap1, max_overlap2)
    eff_overlap = max(eff_overlap, 1.0)

    return best_t1, best_t2, eff_overlap


############################################################
# 5. BPM 변화 제한 (자동)
############################################################

def limit_rate(raw_rate, tempo1, tempo2):
    bpm_diff = abs(tempo1 - tempo2)

    if bpm_diff <= 4:
        max_change = 0.05   # ±5%
    elif bpm_diff <= 10:
        max_change = 0.15   # ±15%
    else:
        max_change = 0.25   # ±25%

    lo = 1.0 - max_change
    hi = 1.0 + max_change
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
# 7. 오토믹스 엔진
############################################################

def build_automix(track1, track2,
                  t1_mix_start, t2_mix_start, overlap_sec,
                  fade_mode="equal_power",
                  fade_shape=1.2,
                  output_path="output_mix.wav"):

    y1 = track1["y"]
    y2 = track2["y"]
    sr = track1["sr"]

    L = int(overlap_sec * sr)
    s1 = int(t1_mix_start * sr)
    s2 = int(t2_mix_start * sr)

    if s1 + L > len(y1):
        L = len(y1) - s1
    if s2 + L > len(y2):
        L = min(L, len(y2) - s2)
    L = max(L, 1)

    seg1 = y1[s1:s1 + L]

    # BPM 매칭 (2번 곡을 1번 곡에 맞춰 타임스트레칭)
    tempo1 = track1["tempo"]
    tempo2 = track2["tempo"]
    if tempo2 <= 0:
        tempo2 = tempo1

    raw_rate = tempo1 / tempo2
    rate = limit_rate(raw_rate, tempo1, tempo2)

    orig_len = int(L * rate)
    orig_len = max(1, min(orig_len, len(y2) - s2))

    seg2_src = y2[s2:s2 + orig_len]

    if len(seg2_src) < 2:
        seg2 = np.zeros(L, dtype=np.float32)
    else:
        try:
            seg2_stretch = librosa.effects.time_stretch(y=seg2_src, rate=rate)
            if len(seg2_stretch) > L:
                seg2 = seg2_stretch[:L]
            else:
                seg2 = np.pad(seg2_stretch, (0, L - len(seg2_stretch)))
        except Exception as e:
            print("time_stretch 실패, 원본 사용:", e)
            seg2 = np.pad(seg2_src, (0, max(0, L - len(seg2_src))))[:L]

    fade_in, fade_out = build_fade_curves(L, mode=fade_mode, shape=fade_shape)

    # 첫 곡을 더 길고 부드럽게 사라지게 (지수 0.3 → 더 천천히 감소)
    fast_decay = 0.5
    fade_out = fade_out ** fast_decay

    mix_region = seg1 * fade_out + seg2 * fade_in

    pre1 = y1[:s1]
    tail2_start = s2 + orig_len
    tail2 = y2[tail2_start:]

    mixed = np.concatenate([pre1, mix_region, tail2])
    sf.write(output_path, mixed, sr)
    print(f"Saved mix to: {output_path}")


############################################################
# 8. 실행부
############################################################

def main():
    if len(sys.argv) < 3:
        print("사용법: python automix_cli.py first_track.mp3 second_track.mp3 [output.wav]")
        sys.exit(1)

    path1 = sys.argv[1]
    path2 = sys.argv[2]
    output_path = sys.argv[3] if len(sys.argv) >= 4 else "output_mix.wav"

    print("Track1 분석 중...")
    track1 = analyze_track(path1)

    print("Track2 분석 중...")
    track2 = analyze_track(path2, target_sr=track1["sr"])

    overlap_sec = 15.0

    # 1번: 뒤 60초 / 2번: 앞 60초 안에서 최적 매칭
    t1, t2, eff = choose_mix_points_back_front(
        track1, track2,
        overlap_sec=overlap_sec,
        search_window_sec=60.0,
        step_sec=1.0
    )

    print(f"Track1 mix start: {t1:.2f} s (1번 곡 끝 60초 안)")
    print(f"Track2 mix start: {t2:.2f} s (2번 곡 앞 60초 안)")
    print(f"Overlap (effective): {eff:.2f} s")

    build_automix(
        track1, track2,
        t1_mix_start=t1,
        t2_mix_start=t2,
        overlap_sec=eff,
        fade_mode="equal_power",
        fade_shape=1.2,
        output_path=output_path
    )


if __name__ == "__main__":
    main()
