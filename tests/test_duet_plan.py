"""plan_lr_duet: 보컬 분리 없이 키 차이·시간 차이·음량 배율만 계산하는지 (합성 음원)"""
import os
import tempfile
import unittest
import unittest.mock

import numpy as np

try:
    import librosa  # noqa: F401
    import soundfile as sf
    import duet
except ImportError:  # 분석 의존성이 없는 환경
    duet = None

SR = 22050


def chord_song(seconds, semitones=0.0, seed=0):
    """무작위 화음 진행 + 타악 클릭 (박자 0.5초)"""
    rng = np.random.default_rng(seed)
    roots = rng.choice([0, 2, 4, 5, 7, 9], size=int(seconds / 2) + 1)
    t = np.arange(int(seconds * SR)) / SR
    y = np.zeros_like(t)
    for i, r in enumerate(roots):
        sel = (t >= i * 2) & (t < (i + 1) * 2)
        for iv in (0, 4, 7):
            f = 261.63 * 2 ** ((r + iv + semitones) / 12)
            y[sel] += np.sin(2 * np.pi * f * t[sel])
    clicks = np.zeros_like(t)
    for b in np.arange(0, seconds, 0.5):
        i = int(b * SR)
        clicks[i:i + 200] += np.hanning(200)
    return (0.15 * y + 0.5 * clicks).astype(np.float32)


@unittest.skipIf(duet is None, "librosa/soundfile 필요")
class PlanLrDuetTest(unittest.TestCase):
    def test_key_offset_and_gain(self):
        main = chord_song(60)
        # 서브 = 메인을 +2반음 올려 부르고 1.5초 늦게 시작, 소리는 절반 크기
        sub = 0.5 * np.concatenate([np.zeros(int(1.5 * SR), np.float32), chord_song(60, semitones=2)])
        with tempfile.TemporaryDirectory() as d:
            pm, ps = os.path.join(d, "m.wav"), os.path.join(d, "s.wav")
            sf.write(pm, main, SR)
            sf.write(ps, sub, SR)
            with unittest.mock.patch.object(duet, "separate", side_effect=AssertionError("분리 금지")):
                plan = duet.plan_lr_duet(pm, ps)
        self.assertEqual(plan["kind"], "lr")
        self.assertEqual(plan["sub_minus_main_semitones"], 2)
        self.assertEqual((plan["lower"], plan["pitch_shift"]), ("main", 2))
        self.assertEqual(plan["align"]["align_mode"], "linear")
        # out(t) = sub(t + 1.5)
        (t0, s0), (t1, s1) = plan["time_map"][0], plan["time_map"][-1]
        self.assertAlmostEqual(s0 - t0, 1.5, delta=0.02)
        self.assertAlmostEqual((s1 - s0) / (t1 - t0), 1.0, delta=0.002)
        self.assertAlmostEqual(plan["gain"]["sub"] / plan["gain"]["main"], 2.0, delta=0.15)

    def test_time_knots_keep_only_slope_changes(self):
        g = np.arange(0, 10.5, 0.5)
        s = np.where(g < 5, g + 1.0, g + 3.0)     # 5초에서 2초 건너뜀
        knots = duet._time_knots(g, s)
        self.assertEqual(knots[0], [0.0, 1.0])
        self.assertEqual(knots[-1], [10.0, 13.0])
        self.assertLessEqual(len(knots), 4)
        self.assertEqual(np.interp(7.0, [k[0] for k in knots], [k[1] for k in knots]), 10.0)


if __name__ == "__main__":
    unittest.main()
