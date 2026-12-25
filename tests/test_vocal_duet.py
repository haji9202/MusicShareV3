"""VOCAL SWAP / 반주 하나로(ONE BACKING): 보컬 분리 캐시, 분석 보조 함수, 호스트 권한, 방에 올라가는 결과"""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
import soundfile as sf

import app as music
import vocal_tools as vt


def client_at(ip):
    c = music.app.test_client()
    c.environ_base["REMOTE_ADDR"] = ip
    return c


class LoudnessAndShiftTest(unittest.TestCase):
    def test_lufs_matches_bs1770_reference_tone(self):
        # 997 Hz 사인파: 최대 크기 1.0 → 약 -3 LUFS, 20dB 줄이면 약 -23 LUFS (모노 기준)
        t = np.arange(int(vt.SR * 5)) / vt.SR
        tone = np.sin(2 * np.pi * 997 * t)
        self.assertAlmostEqual(vt.lufs(tone), -3.01, delta=0.15)
        self.assertAlmostEqual(vt.lufs(0.1 * tone), -23.01, delta=0.15)
        self.assertEqual(vt.lufs(np.zeros(vt.SR * 2)), float("-inf"))
        self.assertAlmostEqual(vt.db_gain(-6.0206), 0.5, places=3)

    def test_key_shift_stays_within_half_octave(self):
        self.assertEqual(vt.nearest_shift(0), 0)
        self.assertEqual(vt.nearest_shift(5), 5)
        self.assertEqual(vt.nearest_shift(6), 6)
        self.assertEqual(vt.nearest_shift(7), -5)
        self.assertEqual(vt.nearest_shift(-7), 5)
        self.assertEqual(vt.nearest_shift(11), -1)
        for k in range(-24, 25):
            self.assertLessEqual(abs(vt.nearest_shift(k)), vt.MAX_SHIFT)

    def test_loud_sections_are_found_as_chorus_candidates(self):
        sr = vt.ANALYSIS_SR
        y = np.full(sr * 150, 0.05, dtype=np.float32)
        noise = np.random.default_rng(0).standard_normal(len(y)).astype(np.float32)
        for a, b in ((40, 60), (100, 120)):              # 크게 터지는 두 구간
            y[a * sr:b * sr] = 0.5
        y *= noise
        cands = vt.energy_sections(y)
        self.assertEqual(len(cands), 2)
        self.assertAlmostEqual(cands[0], 40 - 4, delta=3)
        self.assertAlmostEqual(cands[1], 100 - 4, delta=3)
        self.assertEqual(vt.energy_section(y), cands[0])

    def test_map_time_extends_last_segment(self):
        knots = [[0.0, 1.0], [10.0, 21.0], [20.0, 31.0]]
        self.assertAlmostEqual(vt.map_time(knots, 5.0), 11.0)
        self.assertAlmostEqual(vt.map_time(knots, 15.0), 26.0)
        self.assertAlmostEqual(vt.map_time(knots, 30.0), 41.0)


class StemCacheTest(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.dir = Path(d.name)
        self.enterContext(patch.object(vt, "CACHE_DIR", str(self.dir / "cache")))
        sr = vt.SR
        t = np.arange(sr * 3) / sr
        self.song = self.dir / "song.wav"
        sf.write(self.song, np.stack([0.3 * np.sin(2 * np.pi * 220 * t)] * 2, axis=1), sr)

    def fake_separate(self, voice_share):
        def separate(y, device):
            return (voice_share * y).astype(np.float32), ((1 - voice_share) * y).astype(np.float32)
        return separate

    def test_song_is_separated_once_then_reused(self):
        with patch("duet.separate", side_effect=self.fake_separate(0.5)) as sep:
            first = vt.separate_song(str(self.song), "abcDEF12345", device="cpu")
            second = vt.separate_song(str(self.song), "abcDEF12345", device="cpu")
        self.assertEqual(sep.call_count, 1)
        self.assertFalse(first["cached"])
        self.assertTrue(second["cached"])
        self.assertEqual(first["vocals"], second["vocals"])
        self.assertTrue(os.path.exists(first["vocals"]) and os.path.exists(first["accomp"]))
        self.assertTrue(vt.has_vocals(second))
        vt.require_vocals(second, "메인")                # 보컬이 있으면 그냥 지나간다

    def test_song_without_vocals_gets_clear_guidance(self):
        with patch("duet.separate", side_effect=self.fake_separate(0.001)):
            stems = vt.separate_song(str(self.song), "instrumental1", device="cpu")
        self.assertFalse(vt.has_vocals(stems))
        with self.assertRaises(vt.NoVocalError) as e:
            vt.require_vocals(stems, "서브")
        self.assertIn("서브 곡에서 보컬을 거의 찾지 못했어요", str(e.exception))

    def test_cache_keeps_only_recent_songs(self):
        with patch.object(vt, "CACHE_MAX_SONGS", 2), patch("duet.separate", side_effect=self.fake_separate(0.5)):
            for i, key in enumerate(("song1", "song2", "song3")):
                vt.separate_song(str(self.song), key, device="cpu")
                folder = vt._cache_path(key)
                os.utime(folder, (1000 + i, 1000 + i))
            vt._prune_cache()
        left = sorted(os.listdir(self.dir / "cache"))
        self.assertEqual(left, [f"{vt.MODEL_NAME}_song2", f"{vt.MODEL_NAME}_song3"])


class VocalDuetRoomTest(unittest.TestCase):
    MAIN = "https://www.youtube.com/watch?v=MainSong001"
    SUB = "https://www.youtube.com/watch?v=CoverSong01"

    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.tmp = Path(d.name)
        self.enterContext(patch.object(music, "DATA_DIR", str(self.tmp / "rooms")))
        self.enterContext(patch.object(music, "ROOMS", {}))
        self.enterContext(patch.object(music, "PAGES", {}))
        self.enterContext(patch.object(music, "ONE_PAGE_PER_IP", False))
        self.host = client_at("10.0.3.1")
        self.code = self.host.get("/host").location.rsplit("/", 1)[-1]
        self.guest = client_at("10.0.3.2")
        self.guest.post("/join", data={"code": self.code})
        (self.tmp / "rooms" / self.code).mkdir(parents=True, exist_ok=True)
        self.cache = self.tmp / "cache"
        self.cache.mkdir()

    def state(self, who=None):
        return (who or self.guest).get(f"/api/state/{self.code}").get_json()

    def manifest(self, name):
        r = self.guest.get(f"/api/duet_manifest/{self.code}?file={name}")
        data = r.get_json()
        r.close()
        return data

    def source(self, url, directory, name, **options):
        title = {self.MAIN: "Main", self.SUB: "Cover"}[url]
        path = Path(directory) / (name + ".mp3")
        path.write_bytes(b"ID3" + title.encode())
        return str(path), {"title": title, "artist": "테스트", "duration": 200, "cover": None}

    def separated(self, audio_path, song_key, **kw):
        folder = self.cache / song_key
        folder.mkdir(exist_ok=True)
        for part in ("vocals", "accomp"):
            (folder / f"{part}.mp3").write_bytes(f"{song_key}-{part}".encode())
        return {"vocals": str(folder / "vocals.mp3"), "accomp": str(folder / "accomp.mp3"),
                "vocal_lufs": -12.0, "accomp_lufs": -11.0, "mix_lufs": -8.0, "duration": 200.0,
                "cached": False}

    def swap_plan(self, main_path, sub_path, ms, ss, *, progress=None):
        return {"version": 2, "kind": "swap", "duration": 200.0, "same_song": False,
                "backing_key": "D major", "vocal_key": "B major", "vocal_shift": 3,
                "time_map": [[0.0, 0.0], [200.0, 160.0]], "suggested_shift": 21.6, "beat": 0.48,
                "gain": {"backing": 1.0, "vocal": 1.1}, "align": {"align_mode": "beat(auto)"}}

    def run_kind(self, endpoint, **patches):
        with patch.object(music, "download_track", self.source), \
                patch.object(vt, "separate_song", self.separated), \
                patch.object(music, "run_async", lambda fn, *args: fn(*args)), \
                patch.multiple(vt, **patches):
            return self.host.post(f"/api/{endpoint}/{self.code}", json={
                "main_url": "https://youtu.be/MainSong001?si=share",
                "sub_url": "https://music.youtube.com/watch?v=CoverSong01&list=RDAMVMCoverSong01"})

    def test_only_host_with_two_song_links_can_start(self):
        for endpoint in ("vocalswap", "onebacking"):
            r = self.guest.post(f"/api/{endpoint}/{self.code}", json={"main_url": self.MAIN, "sub_url": self.SUB})
            self.assertEqual(r.status_code, 403)
            r = self.host.post(f"/api/{endpoint}/{self.code}", json={"main_url": self.MAIN, "sub_url": "아무 글자"})
            self.assertEqual(r.status_code, 400)
            r = self.host.post(f"/api/{endpoint}/{self.code}", json={"main_url": self.MAIN})
            self.assertEqual(r.status_code, 400)
        self.assertIsNone(self.state()["duet_status"])

    def test_vocal_swap_publishes_stems_and_manifest_to_the_room(self):
        r = self.run_kind("vocalswap", plan_vocal_swap=self.swap_plan)
        self.assertEqual(r.status_code, 200)
        state = self.state()
        self.assertFalse(state["is_loading"])
        self.assertTrue(state["duet_status"].startswith("VOCAL SWAP 완료"))
        self.assertIn("보컬 +3반음", state["duet_status"])
        self.assertIn("+11마디", state["duet_status"])              # 21.6초 / (4 × 0.48초)
        [name] = state["playlist"]
        self.assertTrue(name.endswith(".duet"))
        self.assertEqual(state["track_meta"][name]["title"], "Main × Cover")
        self.assertEqual(state["track_meta"][name]["method"], "swap")
        self.assertEqual(state["track_meta"][name]["artist"], "테스트")

        manifest = self.manifest(name)
        self.assertEqual(manifest["kind"], "swap")
        self.assertEqual(set(manifest["stems"]), {"backing", "vocal"})
        # 반주는 서브 곡, 보컬은 메인 곡 (게스트도 받아서 직접 섞는다)
        for role, body in (("backing", b"CoverSong01-accomp"), ("vocal", b"MainSong001-vocals")):
            r = self.guest.get(f"/stream/{self.code}?file={manifest['stems'][role]}")
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.data, body)
            r.close()
        # 원곡 다운로드는 분석 뒤 지우고, 곡별 분리 결과(캐시)는 남긴다
        room_files = sorted(os.listdir(self.tmp / "rooms" / self.code))
        self.assertFalse([f for f in room_files if "_src" in f])
        self.assertTrue((self.cache / "MainSong001" / "vocals.mp3").exists())

        # 곡을 지워도 캐시는 그대로, 방 안의 파일만 정리
        with patch.object(music, "remove_files_later") as remove:
            self.host.post(f"/api/remove_from_playlist/{self.code}", json={"path": name, "delete_file": True})
        removed = {os.path.basename(p) for p in remove.call_args[0][0]}
        self.assertEqual(removed, {name, *manifest["stems"].values()})

    def test_one_backing_keeps_main_song_and_adds_sub_vocal(self):
        def plan(main_path, sub_path, ms, ss, *, progress=None):
            return {"version": 2, "kind": "one_backing", "duration": 200.0, "same_song": True,
                    "main_key": "C major", "sub_key": "D major", "vocal_shift": -2,
                    "time_map": [[0.0, 0.7], [200.0, 200.7]], "main_has_vocals": True,
                    "gain": {"main_acc": 1.0, "main_voc": 1.0, "sub_voc": 0.8}, "align": {}}
        self.assertEqual(self.run_kind("onebacking", plan_one_backing=plan).status_code, 200)
        state = self.state()
        self.assertTrue(state["duet_status"].startswith("ONE BACKING 완료"))
        self.assertIn("서브 보컬 -2반음", state["duet_status"])
        [name] = state["playlist"]
        manifest = self.manifest(name)
        self.assertEqual(manifest["kind"], "one_backing")
        self.assertEqual(state["track_meta"][name]["method"], "one_backing")
        bodies = {}
        for role, file in manifest["stems"].items():
            r = self.guest.get(f"/stream/{self.code}?file={file}")
            bodies[role] = r.data
            r.close()
        self.assertEqual(bodies, {"main_acc": b"MainSong001-accomp", "main_voc": b"MainSong001-vocals",
                                  "sub_voc": b"CoverSong01-vocals"})

    def test_song_without_vocals_fails_with_guidance_and_leaves_nothing(self):
        def plan(main_path, sub_path, ms, ss, *, progress=None):
            raise vt.NoVocalError("메인 곡에서 보컬을 거의 찾지 못했어요 (반주만 있는 곡 같아요). "
                                  "노래가 들어 있는 버전으로 다시 넣어 주세요.")
        self.assertEqual(self.run_kind("vocalswap", plan_vocal_swap=plan).status_code, 200)
        state = self.state()
        self.assertEqual(state["playlist"], [])
        self.assertFalse(state["is_loading"])
        self.assertTrue(state["duet_status"].startswith("VOCAL SWAP 실패: 메인 곡에서 보컬을"))
        self.assertEqual(os.listdir(self.tmp / "rooms" / self.code), [])

    def test_voice_place_and_vocal_position_are_shared_host_settings(self):
        url = f"/api/studio_settings/{self.code}"
        studio = self.state()["studio"]
        self.assertEqual((studio["place"], studio["vshift"]), ("lr", 0))
        self.assertEqual(self.guest.post(url, json={"place": "center"}).status_code, 403)
        self.host.post(url, json={"place": "center", "vshift": 6})
        self.assertEqual((self.state()["studio"]["place"], self.state()["studio"]["vshift"]), ("center", 6))
        self.host.post(url, json={"place": "위", "vshift": 99999})
        self.assertEqual((self.state()["studio"]["place"], self.state()["studio"]["vshift"]),
                         ("center", music.VSHIFT_LIMIT))
        self.host.post(url, json={"vshift": "abc"})
        self.assertEqual(self.state()["studio"]["vshift"], music.VSHIFT_LIMIT)
        self.host.post(url, json={"vshift": -3.4})
        self.assertEqual(self.state()["studio"]["vshift"], -3)

    def test_duet_tab_shows_new_buttons_to_host_only(self):
        host_html = self.host.get(f"/room/{self.code}").get_data(as_text=True)
        for marker in ('id="vswapBtn"', 'id="obBtn"', 'id="studioPlace"', 'id="studioVshift"'):
            self.assertIn(marker, host_html)
        guest_html = self.guest.get(f"/room/{self.code}").get_data(as_text=True)
        for marker in ('id="vswapBtn"', 'id="obBtn"', 'id="studioPlace"', 'id="studioVshift"'):
            self.assertNotIn(marker, guest_html)


if __name__ == "__main__":
    unittest.main()
