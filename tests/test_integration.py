import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import app as music


def client_at(ip):
    c = music.app.test_client()
    c.environ_base["REMOTE_ADDR"] = ip   # 사람마다 다른 IP (IP 당 방 페이지 1개 규칙)
    return c


class RoomIntegrationTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.enterContext(patch.object(music, "DATA_DIR", directory.name))
        self.enterContext(patch.object(music, "ROOMS", {}))
        self.enterContext(patch.object(music, "PAGES", {}))
        # 사람마다 다른 IP (IP 당 방 페이지 1개 규칙)
        self.host = client_at("10.0.0.1")
        self.code = self.host.get("/host").location.rsplit("/", 1)[-1]
        self.room_dir = self.root / self.code
        self.room_dir.mkdir()
        self.guest = client_at("10.0.0.2")
        self.guest.post("/join", data={"code": self.code.lower()})

    def state(self):
        return self.guest.get(f"/api/state/{self.code}").get_json()

    def add_track(self, name, cover=None):
        path = self.room_dir / name
        path.touch()
        meta = {"title": name, "artist": "테스트", "duration": 30, "cover": cover}
        music.mutate_room(self.code, lambda room: music.append_track(room, str(path), meta))
        return str(path)

    def test_host_and_guest_share_metadata_and_artwork(self):
        cover = self.room_dir / "cover.webp"
        cover.write_bytes(b"artwork fixture")
        path = self.add_track("first.mp3", str(cover))
        state = self.state()
        self.assertEqual(state["current_file"], os.path.basename(path))
        self.assertEqual(state["track_meta"]["first.mp3"]["artist"], "테스트")
        with self.guest.get(state["track_meta"]["first.mp3"]["thumbnail"]) as response:
            self.assertEqual(response.mimetype, "image/webp")
            self.assertEqual(response.data, cover.read_bytes())
        # 오른쪽 '듀엣' 탭: 듀엣 만들기는 호스트만, 듣는 방식(좌우 표시)은 둘 다
        host_page = self.host.get(f"/room/{self.code}").data
        guest_page = self.guest.get(f"/room/{self.code}").data
        self.assertIn(b'id="duetBtn"', host_page)
        self.assertNotIn(b'id="duetBtn"', guest_page)
        for page in (host_page, guest_page):
            self.assertIn(b'id="duetJump"', page)
            self.assertIn(b'id="duetCard"', page)
            self.assertIn(b'id="studioMeter"', page)

    def test_playback_authority_and_studio_settings_are_room_scoped(self):
        self.add_track("first.mp3")
        settings = {"mode": "alternate", "swap": True, "pan": 0.6, "harmony_gain": 0.25}
        url = f"/api/studio_settings/{self.code}"
        self.assertEqual(self.guest.post(url, json=settings).status_code, 403)
        other_host = client_at("10.0.0.3")
        other_host.get("/host")
        self.assertEqual(other_host.post(url, json=settings).status_code, 403)
        self.assertEqual(self.host.post(url, json=settings).status_code, 200)
        self.assertEqual({k: self.state()["studio"][k] for k in settings}, settings)
        command = {"is_playing": True, "position": 8}
        self.assertEqual(self.guest.post(f"/api/set_state/{self.code}", json=command).status_code, 403)
        self.host.post(f"/api/set_state/{self.code}", json=command)
        self.assertEqual(self.state()["position"], 8)
        self.assertTrue(self.state()["is_playing"])

    def test_automix_queue_preserves_metadata_and_chains_replacements(self):
        first = self.add_track("first.mp3")
        second = self.add_track("second.mp3")
        third = self.add_track("third.mp3")
        calls = []

        def render(a, b, *args, **kwargs):
            result = Path(b).with_stem(Path(b).stem + "_auto")
            result.touch()
            calls.append((Path(a).name, Path(b).name))
            return {"newB": str(result), "duration": 24, "t1": 6, "mix_offset": 0}

        def queue(room):
            music.queue_mix(room, second)
            music.queue_mix(room, third)
            music.queue_mix(room, third)
            return {"automix_enabled": True}

        with patch.object(music, "run_async") as launch, patch.object(music, "automix_make_next_track", render), \
                patch.object(music, "remove_files_later"):
            music.mutate_room(self.code, queue)
            launch.assert_called_once()
            self.assertTrue(self.state()["is_loading"])
            music.process_mix_queue(self.code)

        self.assertEqual(calls, [(Path(first).name, "second.mp3"), ("second_auto.mp3", "third.mp3")])
        state = self.state()
        self.assertFalse(state["is_loading"])
        self.assertEqual(state["mix_map"]["second_auto.mp3"]["next"], "third_auto.mp3")
        self.assertEqual(state["track_meta"]["third_auto.mp3"]["title"], "third.mp3")
        self.assertEqual(state["track_meta"]["third_auto.mp3"]["duration"], 24)
        self.assertEqual(set(state["playlist"]), set(state["track_meta"]))

    def test_finishing_studio_track_advances_once_and_detaches_stems(self):
        self.add_track("studio_test.duet")
        stem = str(self.room_dir / "studio_test_main.mp3")
        music.update_room(self.code, stems={Path(stem).name: stem}, is_playing=True)
        self.add_track("next.mp3")
        api = f"/api/remove_from_playlist/{self.code}"
        for _ in range(2):
            self.host.post(api, json={"path": "studio_test.duet", "finished": True})
        state = self.state()
        self.assertEqual(state["playlist"], ["next.mp3"])
        self.assertEqual(state["current_file"], "next.mp3")
        self.assertTrue(state["is_playing"])
        self.assertFalse(music.get_room(self.code)["stems"])
        with patch.object(music, "remove_files_later") as remove:
            self.host.post(api, json={"path": "next.mp3", "delete_file": True})
            remove.assert_called_once_with([str(self.room_dir / "next.mp3")])
        self.assertFalse(self.state()["is_playing"])
        self.assertIsNone(self.state()["current_file"])

    def test_duet_mix_publishes_browser_mix_manifest_and_sources(self):
        """DUET MIX 는 서버에서 섞지 않고 원곡 두 개 + 설정 파일(.duet)을 올린다"""
        # 서버는 링크에서 영상 ID 만 남긴 표준 주소로 받는다 (다른 주소면 KeyError 로 실패)
        titles = {"https://www.youtube.com/watch?v=MainSong001": "Main",
                  "https://www.youtube.com/watch?v=CoverSong01": "Cover"}

        def source(url, directory, name, **options):
            title = titles[url]
            path = Path(directory) / (name + ".mp3")
            path.write_bytes(b"ID3" + title.encode())
            return str(path), {"title": title, "artist": "테스트", "duration": 16, "cover": None}

        def plan(main, sub, *, progress):
            return {"version": 1, "kind": "lr", "duration": 16.0, "main_key": "C major",
                    "sub_key": "D# major", "lower": "main", "pitch_shift": 3,
                    "time_map": [[0.0, 1.5], [16.0, 17.5]], "gain": {"main": 1.0, "sub": 1.2},
                    "align": {"align_mode": "linear"}}

        with patch.object(music, "download_track", source), patch("duet.plan_lr_duet", plan),                 patch("duet.make_lr_duet", side_effect=AssertionError("서버 믹스 금지")),                 patch.object(music, "run_async", lambda fn, *args: fn(*args)):
            result = self.host.post(f"/api/duet/{self.code}", json={
                "main_url": "https://youtu.be/MainSong001?si=share",
                "sub_url": "https://music.youtube.com/watch?v=CoverSong01&list=RDAMVMCoverSong01"})
            self.assertEqual(result.status_code, 200)
        state = self.state()
        self.assertFalse(state["is_loading"])
        [name] = state["playlist"]
        self.assertTrue(name.endswith(".duet"))
        meta = state["track_meta"][name]
        self.assertEqual(meta["title"], "Main × Cover")
        self.assertEqual((meta["method"], meta["artist"]), ("mix", "테스트"))
        self.assertIn("+3반음", state["duet_status"])

        r = self.guest.get(f"/api/duet_manifest/{self.code}?file={name}")
        manifest = r.get_json()
        r.close()
        self.assertEqual(manifest["kind"], "lr")
        self.assertEqual(manifest["time_map"], [[0.0, 1.5], [16.0, 17.5]])
        # 게스트도 원곡 두 개를 받을 수 있다 (각 브라우저가 직접 섞음)
        for key, url in (("main", b"Main"), ("sub", b"Cover")):
            r = self.guest.get(f"/stream/{self.code}?file={manifest['stems'][key]}")
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.data, b"ID3" + url)
            r.close()
        # 설정 파일 자체는 오디오로 스트리밍하지 않는다
        self.assertEqual(self.guest.get(f"/stream/{self.code}?file={name}").status_code, 404)

        # 곡을 지우면 원곡 두 개도 같이 정리된다
        with patch.object(music, "remove_files_later") as remove:
            self.host.post(f"/api/remove_from_playlist/{self.code}", json={"path": name, "delete_file": True})
        removed = {os.path.basename(p) for p in remove.call_args[0][0]}
        self.assertEqual(removed, {name, *manifest["stems"].values()})
        self.assertEqual(self.guest.get(f"/stream/{self.code}?file={manifest['stems']['sub']}").status_code, 404)

    def test_both_ears_button_is_a_shared_live_setting(self):
        """동시 음향: 호스트가 켜면 게스트 상태에도 반영, 게스트는 못 바꿈"""
        url = f"/api/studio_settings/{self.code}"
        self.assertFalse(self.state()["studio"]["both"])
        self.assertEqual(self.guest.post(url, json={"both": True}).status_code, 403)
        self.host.post(url, json={"both": True})
        self.assertTrue(self.state()["studio"]["both"])
        self.host.post(url, json={"both": False})
        self.assertFalse(self.state()["studio"]["both"])

    def test_duet_key_mode_is_a_shared_live_setting(self):
        url = f"/api/studio_settings/{self.code}"
        self.assertEqual(self.state()["studio"]["key"], "normal")
        self.assertEqual(self.guest.post(url, json={"key": "off"}).status_code, 403)
        self.host.post(url, json={"key": "formant"})
        self.assertEqual(self.state()["studio"]["key"], "formant")
        self.host.post(url, json={"key": "엉뚱한 값"})
        self.assertEqual(self.state()["studio"]["key"], "formant")
