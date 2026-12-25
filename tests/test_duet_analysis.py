"""DUET MIX 보컬 분석: 처음 켤 때 한 번만, 실패·삭제·방 종료 처리, 시간 대응표·키와 맞는 분석값
(실제 다운로드·보컬 분리·GPU 는 쓰지 않는다)"""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import librosa
import numpy as np
import soundfile as sf

import app as music
import duet
import duet_studio as ds
import vocal_tools as vt

PLAN = {"version": 1, "kind": "lr", "duration": 16.0, "main_key": "C major", "sub_key": "D# major",
        "lower": "main", "pitch_shift": 3, "time_map": [[0.0, 1.5], [16.0, 17.5]],
        "gain": {"main": 1.0, "sub": 1.2}, "align": {"align_mode": "linear"}}


def client_at(ip):
    c = music.app.test_client()
    c.environ_base["REMOTE_ADDR"] = ip
    return c


class AnalyzeRequestTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.enterContext(patch.object(music, "DATA_DIR", directory.name))
        self.enterContext(patch.object(music, "ROOMS", {}))
        self.enterContext(patch.object(music, "PAGES", {}))
        self.host, self.guest = client_at("10.0.7.1"), client_at("10.0.7.2")
        self.code = self.host.get("/host").location.rsplit("/", 1)[-1]
        self.guest.post("/join", data={"code": self.code})
        self.room_dir = Path(directory.name) / self.code
        self.room_dir.mkdir(exist_ok=True)
        self.jobs, self.separated = [], []
        self.during = lambda: None                  # 분석하는 사이에 일어나는 일
        for p in (patch.object(music, "run_async", lambda fn, *a: self.jobs.append((fn, a))),
                  patch.object(music, "download_track", self.download),
                  patch.object(music, "remove_files_later"),
                  patch.object(duet, "separate", side_effect=AssertionError("실제 분리 금지")),
                  patch("duet.plan_lr_duet", lambda *a, **k: json.loads(json.dumps(PLAN))),
                  patch.object(vt, "separate_song", self.separate),
                  patch.object(ds, "analyze_duet", self.analyze)):
            self.enterContext(p)
        self.host.post(f"/api/duet/{self.code}", json={"main_url": "https://youtu.be/MainSong001",
                                                       "sub_url": "https://youtu.be/CoverSong01"})
        self.run_jobs()
        [self.name] = self.state()["playlist"]

    def download(self, url, directory, name, **options):
        path = Path(directory) / (name + ".mp3")
        path.write_bytes(b"ID3")
        return str(path), {"title": "곡", "artist": "가수", "duration": 16, "cover": None}

    def separate(self, path, key, *, progress, label):
        self.assertTrue(Path(path).is_file())
        progress(f"{label} 보컬 분리 중")
        self.separated.append(key)
        return {"vocals": "v.mp3", "accomp": "a.mp3", "vocal_lufs": -20.0, "mix_lufs": -14.0, "cached": False}

    def analyze(self, plan, main, sub, harmony_path, *, progress):
        self.assertEqual(plan["time_map"], PLAN["time_map"])
        self.during()
        progress("화음 트랙 만드는 중")
        Path(harmony_path).write_bytes(b"ID3harmony")
        return {"fps": 10, "phrases": [4.0], "frames": {"am": [1]}, "gain": {"harmony": 1.0},
                "stems": {"harmony": Path(harmony_path).name}}

    def run_jobs(self):
        while self.jobs:
            fn, args = self.jobs.pop(0)
            fn(*args)

    def state(self):
        return self.guest.get(f"/api/state/{self.code}").get_json()

    def status(self):
        return self.state()["duet_analysis"].get(self.name)

    def request(self, who=None, name=None):
        return (who or self.host).post(f"/api/duet_analyze/{self.code}", json={"path": name or self.name})

    def manifest(self):
        return self.guest.get(f"/api/duet_manifest/{self.code}?file={self.name}").get_json()

    def files(self):
        return {p.name for p in self.room_dir.iterdir()}

    def test_making_or_choosing_settings_never_separates(self):
        self.host.post(f"/api/studio_settings/{self.code}", json={"mode": "alternate", "harmony": True})
        self.assertEqual((self.jobs, self.separated, self.state()["duet_analysis"]), ([], [], {}))
        self.assertTrue(self.state()["studio"]["harmony"])
        self.assertNotIn("frames", self.manifest())

    def test_only_host_and_only_duet_mix_tracks(self):
        self.assertEqual(self.request(self.guest).status_code, 403)
        self.assertEqual(self.request(name="other.duet").status_code, 404)
        self.assertEqual(self.request(name="../" + "x.mp3").status_code, 404)
        self.assertEqual(self.jobs, [])

    def test_runs_once_and_reaches_the_guest_without_touching_playback(self):
        music.update_room(self.code, is_playing=True, position=7.0)
        before = self.state()
        self.assertEqual(self.request().status_code, 200)
        self.assertEqual(self.request().status_code, 200)          # 누르는 중 또 눌러도
        self.assertEqual(len(self.jobs), 1)
        self.assertEqual(self.status()["status"], "running")
        seen = []
        self.during = lambda: seen.append(self.status())
        self.run_jobs()
        self.assertEqual(seen[0]["status"], "running")
        self.assertEqual(self.separated, ["MainSong001", "CoverSong01"])   # 곡별 캐시 이름
        after = self.state()
        self.assertEqual(self.status()["status"], "done")
        for key in ("version", "current_file", "position", "position_time", "is_playing", "duet_status",
                    "loading_count", "track_meta"):
            self.assertEqual(after[key], before[key], key)
        manifest = self.manifest()
        self.assertEqual(manifest["time_map"], PLAN["time_map"])
        self.assertEqual(set(manifest["stems"]), {"main", "sub", "harmony"})
        self.assertEqual(manifest["gain"], {"main": 1.0, "sub": 1.2, "harmony": 1.0})
        r = self.guest.get(f"/stream/{self.code}?file={manifest['stems']['harmony']}")
        self.assertEqual(r.data, b"ID3harmony")
        r.close()
        self.request()                                              # 끝난 곡은 다시 분석하지 않는다
        self.assertEqual(self.jobs, [])
        with patch.object(music, "remove_files_later") as remove:   # 곡을 지우면 분석 파일도 같이
            self.host.post(f"/api/remove_from_playlist/{self.code}", json={"path": self.name, "delete_file": True})
        self.assertEqual({Path(p).name for p in remove.call_args[0][0]}, self.files())

    def test_failure_is_explained_and_can_be_retried(self):
        quiet = {"vocals": "v", "accomp": "a", "vocal_lufs": -60.0, "mix_lufs": -14.0}
        before = self.files()
        with patch.object(vt, "separate_song", lambda *a, **k: quiet):
            self.request()
            self.run_jobs()
        self.assertEqual(self.status()["status"], "failed")
        self.assertIn("메인 곡에서 보컬을 거의 찾지 못했어요", self.status()["message"])
        self.assertEqual(self.files(), before)
        self.assertNotIn("frames", self.manifest())
        self.request()
        self.run_jobs()
        self.assertEqual(self.status()["status"], "done")

    def test_track_removed_or_room_ended_while_analyzing(self):
        for leave in (lambda: self.host.post(f"/api/remove_from_playlist/{self.code}", json={"path": self.name}),
                      lambda: self.host.post(f"/api/end/{self.code}")):
            self.during = leave
            if self.name not in self.state()["playlist"]:
                self.host.post(f"/api/duet/{self.code}", json={"main_url": "https://youtu.be/MainSong001",
                                                               "sub_url": "https://youtu.be/CoverSong01"})
                self.run_jobs()
                [self.name] = self.state()["playlist"]
            self.request()
            self.run_jobs()
            left = {p.name for p in self.room_dir.iterdir()} if self.room_dir.exists() else set()
            self.assertFalse([n for n in left if n.endswith(("_harmony.mp3", "_analysis.json"))])
        self.assertFalse(music.DUET_LOCK.locked())

    def test_skipping_to_another_track_keeps_the_result(self):
        def skip():
            music.mutate_room(self.code, lambda room: {**music.append_track(
                room, "next.mp3", {"title": "n", "artist": "", "duration": 1, "cover": None}),
                "current_file": "next.mp3"})
        self.during = skip
        self.request()
        self.run_jobs()
        self.assertEqual(self.state()["current_file"], "next.mp3")
        self.assertEqual(self.status()["status"], "done")


class AnalysisValuesTest(unittest.TestCase):
    """합성 목소리로 분석값이 메인 시각·키 기준인지"""
    def tone(self, notes, seconds=2.0, gap=0.4):
        t = np.arange(int(seconds * ds.SR)) / ds.SR
        out = []
        for midi, loud in notes:
            f = 440 * 2 ** ((midi - 69) / 12)
            y = sum(np.sin(2 * np.pi * f * h * t) / h for h in range(1, 6))
            y[t > seconds - gap] = 0
            out.append(loud * y)
        return np.concatenate(out).astype(np.float32)

    def run_analysis(self, main, sub, **plan):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        d = Path(directory.name)
        sf.write(d / "m.wav", main, ds.SR)
        sf.write(d / "s.wav", sub, ds.SR)
        plan = {**PLAN, "duration": len(main) / ds.SR, "gain": {"main": 1.0, "sub": 1.0}, **plan}
        out = ds.analyze_duet(plan, d / "m.wav", d / "s.wav", str(d / "h.wav"))
        return out, librosa.load(d / "h.wav", sr=ds.SR)[0]

    def test_sub_values_follow_the_time_map(self):
        main = self.tone([(60, 0.2)] * 8)
        voice = self.tone([(60, 0.2)] * 4)
        sub = np.concatenate([np.zeros(3 * ds.SR, np.float32), voice])       # 서브 노래는 3~11초
        out, _ = self.run_analysis(main, sub, time_map=[[0.0, 1.0], [16.0, 17.0]], pitch_shift=0)
        f = out["frames"]
        self.assertEqual({len(v) for v in f.values()}, {160})
        on = [i / 10 for i, v in enumerate(f["as"]) if v]
        self.assertAlmostEqual(on[0], 2.0, delta=0.3)                          # 메인 시각으로는 2~10초
        self.assertAlmostEqual(on[-1], 9.6, delta=0.3)
        self.assertLess(f["vs"][150], -100)                                    # 서브가 끝난 뒤

    def test_steep_segments_jump_like_the_browser(self):
        knots = [[0.0, 0.0], [5.0, 5.0], [5.5, 25.5], [10.0, 30.0]]           # 5초에서 20초 건너뜀
        got = ds.sub_times(knots, np.array([2.0, 5.2, 6.0, 12.0]))
        np.testing.assert_allclose(got, [2.0, 5.2, 26.0, 32.0])

    def test_high_side_depends_on_key_matching(self):
        # 메인 60, 서브 62: 원키면 서브가 높고, 메인을 +3 올리면 메인(63)이 높다
        main, sub = self.tone([(60, 0.2)] * 8, gap=0), self.tone([(62, 0.2)] * 8, gap=0)
        out, _ = self.run_analysis(main, sub, time_map=[[0.0, 0.0], [16.0, 16.0]])
        f = out["frames"]
        self.assertEqual((f["high"][80], f["high_off"][80]), (0, 1))

    def test_harmony_is_a_third_above_in_the_original_key_and_on_time(self):
        notes = [(60, 0.2), (62, 0.2), (64, 0.2), (65, 0.2)] * 2              # C D E F → E F G A
        main = self.tone(notes)
        _, harm = self.run_analysis(main, main, time_map=[[0.0, 0.0], [16.0, 16.0]])
        self.assertEqual(len(harm), len(main))
        for i, want in enumerate([64, 65, 67, 69] * 2):
            seg = harm[int((i * 2 + 0.5) * ds.SR):int((i * 2 + 1.3) * ds.SR)]
            f0 = np.median(librosa.yin(seg, fmin=100, fmax=1000, sr=ds.SR))
            self.assertAlmostEqual(librosa.hz_to_midi(f0), want, delta=0.3)
        rms = lambda y: librosa.feature.rms(y=y, hop_length=441)[0]
        a, b = rms(main), rms(harm)
        lag = np.argmax(np.correlate(b - b.mean(), a - a.mean(), "full")) - (len(a) - 1)
        self.assertLessEqual(abs(lag), 4)                                     # 40ms 안


if __name__ == "__main__":
    unittest.main()
