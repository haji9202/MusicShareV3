"""유튜브 플레이리스트 링크를 곡 추가 칸에 넣으면 목록으로 들어가는지"""
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import app as music
import audio_download


def client_at(ip):
    c = music.app.test_client()
    c.environ_base["REMOTE_ADDR"] = ip
    return c


def vid(n):
    return f"video{n:06d}"          # 11자리 영상 ID


class PlaylistIdTest(unittest.TestCase):
    V = "dQw4w9WgXcQ"

    def found(self, url):
        return music.youtube_playlist(url)

    def test_playlist_links_are_recognized(self):
        pid, v = "PLabcDEF123_-xyz", self.V
        for url, video in [
            (f"https://www.youtube.com/playlist?list={pid}", None),
            (f"https://youtube.com/playlist?list={pid}&si=share", None),
            (f"https://www.youtube.com/watch?v={v}&list={pid}&index=3", v),     # 둘 다 있으면 목록 우선
            (f"https://m.youtube.com/watch?v={v}&list={pid}", v),
            (f"https://music.youtube.com/playlist?list={pid}", None),
            (f"https://music.youtube.com/watch?v={v}&list={pid}", v),
            (f"https://youtu.be/{v}?list={pid}", v),
            (f"  https://www.youtube.com/playlist?list={pid}  ", None),
        ]:
            self.assertEqual(self.found(url), {"list": pid, "video": video}, url)

    def test_recommended_mixes_are_playlists_too(self):
        v = self.V
        for url, expected in [
            (f"https://www.youtube.com/watch?v={v}&list=RD{v}&start_radio=1", {"list": f"RD{v}", "video": v}),
            (f"https://www.youtube.com/playlist?list=RD{v}", {"list": f"RD{v}", "video": None}),
            (f"https://music.youtube.com/watch?v={v}&list=RDAMVM{v}", {"list": f"RDAMVM{v}", "video": v}),
            ("https://music.youtube.com/playlist?list=RDCLAK5uy_abcdefghijklmnop", {"list": "RDCLAK5uy_abcdefghijklmnop", "video": None}),
        ]:
            self.assertEqual(self.found(url), expected, url)

    def test_mix_is_opened_with_its_seed_video(self):
        v = self.V
        # 유튜브는 믹스를 playlist?list= 로 열면 거부 → 시작 영상과 함께 연다
        self.assertEqual(music.playlist_sources(f"RD{v}")[0], f"https://www.youtube.com/watch?v={v}&list=RD{v}")
        self.assertEqual(music.playlist_sources(f"RDAMVM{v}")[0], f"https://www.youtube.com/watch?v={v}&list=RDAMVM{v}")
        self.assertEqual(music.playlist_sources("RDCLAK5uy_abc", v)[0],
                         f"https://www.youtube.com/watch?v={v}&list=RDCLAK5uy_abc")
        self.assertEqual(music.playlist_sources("RDCLAK5uy_abc"), ["https://www.youtube.com/playlist?list=RDCLAK5uy_abc"])
        self.assertEqual(music.playlist_sources("PLx", v), ["https://www.youtube.com/playlist?list=PLx"])

    def test_private_lists_are_identified(self):
        for pid in ("WL", "LL", "LM", "RDMM", f"RDMM{self.V}"):
            self.assertTrue(music.is_private_list(pid), pid)
        for pid in ("PLx", f"RD{self.V}", "RDCLAK5uy_abc", "OLAK5uy_abc"):
            self.assertFalse(music.is_private_list(pid), pid)

    def test_non_playlist_links(self):
        for url in [
            f"https://www.youtube.com/watch?v={self.V}",
            f"https://youtu.be/{self.V}",
            "https://example.com/playlist?list=PLabcDEF123",          # 유튜브가 아님
            "https://www.youtube.com/playlist?list=PL<script>",        # 이상한 ID
            "javascript:alert(1)?list=PLabc",
            "",
        ]:
            self.assertIsNone(self.found(url), url)
        self.assertIsNone(self.found(f"https://www.youtube.com/watch?v=bad&list=PLx")["video"])   # 이상한 영상 ID 는 무시


class ListPlaylistTest(unittest.TestCase):
    def fake_ydl(self, info, seen):
        class FakeYDL:
            def __init__(self, opts):
                seen.update(opts)

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def extract_info(self, url, download):
                seen["url"], seen["download"] = url, download
                return info
        return FakeYDL

    def test_skips_private_deleted_live_and_long_videos_and_caps(self):
        entries = [
            {"id": vid(1), "title": "첫 곡", "duration": 200},
            {"id": vid(2), "title": "[Private video]", "duration": None},
            {"id": vid(3), "title": "[Deleted video]"},
            {"id": vid(4), "title": "생방송", "live_status": "is_live"},
            {"id": vid(5), "title": "3시간 방송 다시보기", "duration": 3 * 3600},
            {"id": vid(6), "title": "멤버십", "availability": "subscriber_only", "duration": 100},
            None,
            {"id": vid(7), "title": "둘째 곡", "duration": 180},
            {"id": vid(8), "title": "셋째 곡", "duration": 0},
            {"id": vid(9), "title": "넷째 곡(상한 밖)", "duration": 100},
        ]
        seen = {}
        info = {"_type": "playlist", "title": "내 목록", "entries": entries, "playlist_count": 120}
        with patch.object(audio_download, "YoutubeDL", self.fake_ydl(info, seen)):
            title, tracks, skipped, total = audio_download.list_playlist("https://x/playlist?list=PL1", 3)
        self.assertEqual(title, "내 목록")
        self.assertEqual([t["id"] for t in tracks], [vid(1), vid(7), vid(8)])
        self.assertEqual(skipped, 5)
        self.assertEqual(total, 120)
        self.assertEqual(seen["extract_flat"], "in_playlist")     # 영상은 받지 않고 목록만
        self.assertFalse(seen["download"])

    def test_duplicate_songs_are_listed_once(self):
        entries = [{"id": vid(1), "title": "a", "duration": 1}, {"id": vid(2), "title": "b", "duration": 1},
                   {"id": vid(1), "title": "a", "duration": 1}, {"id": vid(3), "title": "c", "duration": 1}]
        info = {"_type": "playlist", "title": "Mix - a", "entries": entries}
        with patch.object(audio_download, "YoutubeDL", self.fake_ydl(info, {})):
            _, tracks, skipped, _ = audio_download.list_playlist("https://x", 50)
        self.assertEqual([t["id"] for t in tracks], [vid(1), vid(2), vid(3)])
        self.assertEqual(skipped, 0)

    def test_non_playlist_result_is_an_error(self):
        with patch.object(audio_download, "YoutubeDL", self.fake_ydl({"_type": "video"}, {})):
            with self.assertRaises(ValueError):
                audio_download.list_playlist("https://x", 50)


class PlaylistLoadTest(unittest.TestCase):
    PL_URL = "https://www.youtube.com/watch?v=dQw4w9WgXcQ&list=PLtest123"

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.enterContext(patch.object(music, "DATA_DIR", directory.name))
        self.enterContext(patch.object(music, "ROOMS", {}))
        self.enterContext(patch.object(music, "PAGES", {}))
        self.host = client_at("10.0.0.1")
        self.code = self.host.get("/host").location.rsplit("/", 1)[-1]
        self.guest = client_at("10.0.0.2")
        self.guest.post("/join", data={"code": self.code})
        self.downloaded = []
        self.launched = []
        self.enterContext(patch.object(music, "run_async", lambda fn, *a: self.launched.append((fn, a))))
        self.enterContext(patch.object(music, "download_track", self.fake_download))

    def fake_download(self, url, directory, name, **kw):
        os.makedirs(directory, exist_ok=True)
        if url.endswith(vid(99)):
            raise RuntimeError("비공개로 바뀐 영상")
        path = os.path.join(directory, name + ".mp3")
        Path(path).write_bytes(b"mp3")
        self.downloaded.append(url)
        return path, {"title": "받은 " + url[-11:], "artist": "a", "duration": 10, "cover": None}

    def run_jobs(self):
        while self.launched:
            fn, args = self.launched.pop(0)
            fn(*args)

    def state(self):
        return self.guest.get(f"/api/state/{self.code}").get_json()

    def load(self, url, listing):
        with patch.object(music, "list_playlist", return_value=listing) as lister:
            r = self.host.post(f"/api/load/{self.code}", json={"url": url})
            fn, args = self.launched.pop(0)
            if fn is music.playlist_worker:
                # 목록만 받은 직후(다운로드 전)의 상태를 확인할 수 있게 워커를 나눠 실행
                with patch.object(music, "pending_worker", lambda code: self.launched.append(
                        (music.pending_worker, (code,)))):
                    fn(*args)
            else:
                fn(*args)
        return r, lister

    def test_playlist_titles_show_first_then_songs_download_in_order(self):
        tracks = [{"id": vid(i), "title": f"곡 {i}", "duration": 100 + i} for i in (1, 2, 3)]
        r, lister = self.load(self.PL_URL, ("내 목록", tracks, 2, 5))
        self.assertTrue(r.get_json()["playlist"])
        lister.assert_called_once()
        self.assertEqual(lister.call_args.args, ("https://www.youtube.com/playlist?list=PLtest123", 50))

        state = self.state()                       # 게스트도 제목 목록을 먼저 본다
        self.assertEqual([t["title"] for t in state["pending"]], ["곡 1", "곡 2", "곡 3"])
        self.assertEqual(state["playlist"], [])
        self.assertFalse(state["is_loading"])      # 목록을 받는 동안 '추가' 버튼이 잠기지 않게
        self.assertIn("3곡을 목록에 넣었어요", state["playlist_status"])
        self.assertIn("2곡 건너뜀", state["playlist_status"])
        self.assertEqual(self.downloaded, [])

        self.run_jobs()
        state = self.state()
        self.assertEqual(self.downloaded, [f"https://www.youtube.com/watch?v={vid(i)}" for i in (1, 2, 3)])
        self.assertEqual([state["track_meta"][p]["title"] for p in state["playlist"]],
                         [f"받은 {vid(i)}" for i in (1, 2, 3)])
        self.assertEqual(state["current_file"], state["playlist"][0])
        self.assertEqual(state["pending"], [])
        self.assertIn("다 받았어요", state["playlist_status"])
        self.assertIn("2곡 건너뜀", state["playlist_status"])
        self.assertFalse(music.ROOMS[self.code]["pending_worker"])

    def test_long_playlist_is_capped_and_failed_songs_are_skipped(self):
        tracks = [{"id": vid(1), "title": "a", "duration": 1}, {"id": vid(99), "title": "b", "duration": 1},
                  {"id": vid(3), "title": "c", "duration": 1}]
        with patch.object(music, "PLAYLIST_LIMIT", 3):
            self.load("https://www.youtube.com/playlist?list=PLbig", ("큰 목록", tracks, 0, 300))
        self.assertIn("전체 300곡 중 앞에서부터 3곡까지만", self.state()["playlist_status"])
        self.run_jobs()
        state = self.state()
        self.assertEqual(len(state["playlist"]), 2)
        self.assertIn("받지 못한 곡 1곡", state["playlist_status"])

    def test_pending_song_can_be_removed_by_host_only(self):
        tracks = [{"id": vid(i), "title": f"곡 {i}", "duration": 1} for i in (1, 2)]
        self.load(self.PL_URL, ("목록", tracks, 0, 2))
        first = self.state()["pending"][0]["id"]
        url = f"/api/remove_pending/{self.code}"
        self.assertEqual(self.guest.post(url, json={"id": first}).status_code, 403)
        self.assertEqual(self.host.post(url, json={"id": first}).status_code, 200)
        self.run_jobs()
        self.assertEqual(self.downloaded, [f"https://www.youtube.com/watch?v={vid(2)}"])

    def test_song_removed_while_downloading_is_discarded(self):
        self.load(self.PL_URL, ("목록", [{"id": vid(1), "title": "a", "duration": 1}], 0, 1))
        real = self.fake_download

        def download_then_host_removes(url, directory, name, **kw):
            result = real(url, directory, name)
            uid = music.ROOMS[self.code]["pending"][0]["uid"]
            self.assertTrue(music.ROOMS[self.code]["pending"][0]["downloading"])
            self.host.post(f"/api/remove_pending/{self.code}", json={"id": uid})
            return result

        with patch.object(music, "download_track", download_then_host_removes), \
                patch.object(music, "remove_files_later") as remove:
            self.run_jobs()
        self.assertEqual(self.state()["playlist"], [])
        remove.assert_called_once()

    def test_guest_cannot_add_playlist_and_private_list_reports_error(self):
        r = self.guest.post(f"/api/load/{self.code}", json={"url": self.PL_URL})
        self.assertEqual(r.status_code, 403)
        with patch.object(music, "list_playlist", side_effect=RuntimeError("private")):
            self.host.post(f"/api/load/{self.code}", json={"url": self.PL_URL})
            self.run_jobs()
        state = self.state()
        self.assertIn("플레이리스트를 가져오지 못했습니다", state["load_error"])
        self.assertFalse(state["is_loading"])

    def test_single_song_link_still_uses_single_download(self):
        r = self.host.post(f"/api/load/{self.code}", json={"url": "https://youtu.be/dQw4w9WgXcQ?si=x"})
        self.assertFalse(r.get_json()["playlist"])
        self.assertIs(self.launched[0][0], music.load_worker)

    def test_recommended_mix_link_adds_the_whole_mix(self):
        v = "dQw4w9WgXcQ"
        tracks = [{"id": vid(i), "title": f"곡 {i}", "duration": 100} for i in range(1, 51)]
        r, lister = self.load(f"https://www.youtube.com/watch?v={v}&list=RD{v}&start_radio=1",
                              ("Mix - 어떤 곡", tracks, 0, 100))
        self.assertTrue(r.get_json()["playlist"])
        self.assertEqual(lister.call_args.args[0], f"https://www.youtube.com/watch?v={v}&list=RD{v}")
        state = self.state()
        self.assertEqual(len(state["pending"]), 50)
        self.assertIn("추천 믹스 'Mix - 어떤 곡' 50곡", state["playlist_status"])
        self.assertIn("추천 믹스는 앞에서부터 50곡까지만", state["playlist_status"])
        self.assertNotIn("전체", state["playlist_status"])

    def test_mix_falls_back_to_playlist_address(self):
        calls = []

        def lister(url, limit):
            calls.append(url)
            if "watch" in url:
                raise RuntimeError("unviewable")
            return ("라디오", [{"id": vid(1), "title": "a", "duration": 1}], 0, 1)

        with patch.object(music, "list_playlist", lister):
            self.host.post(f"/api/load/{self.code}", json={"url": "https://www.youtube.com/playlist?list=RDdQw4w9WgXcQ"})
            fn, args = self.launched.pop(0)
            with patch.object(music, "pending_worker", lambda code: None):
                fn(*args)
        self.assertEqual(calls, ["https://www.youtube.com/watch?v=dQw4w9WgXcQ&list=RDdQw4w9WgXcQ",
                                 "https://www.youtube.com/playlist?list=RDdQw4w9WgXcQ"])
        self.assertEqual(len(self.state()["pending"]), 1)

    def test_mix_failure_has_its_own_message(self):
        with patch.object(music, "list_playlist", side_effect=RuntimeError("unviewable")):
            self.host.post(f"/api/load/{self.code}", json={"url": "https://www.youtube.com/playlist?list=RDdQw4w9WgXcQ"})
            self.run_jobs()
        self.assertIn("추천 믹스를 가져오지 못했습니다", self.state()["load_error"])

    def test_private_lists_explain_login_is_needed(self):
        for url in ["https://www.youtube.com/playlist?list=WL", "https://www.youtube.com/playlist?list=LL",
                    "https://music.youtube.com/playlist?list=LM"]:
            r = self.host.post(f"/api/load/{self.code}", json={"url": url})
            self.assertEqual(r.status_code, 400, url)
            self.assertIn("로그인이 필요", r.get_json()["error"])
        self.assertEqual(self.launched, [])
        self.assertFalse(self.state()["is_loading"])
        # 곡 링크에 본인 목록이 딸려 있으면 그 곡만 넣고 이유를 보여 준다
        r = self.host.post(f"/api/load/{self.code}",
                           json={"url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ&list=WL&index=2"})
        self.assertFalse(r.get_json()["playlist"])
        fn, args = self.launched[0]
        self.assertIs(fn, music.load_worker)
        self.assertEqual(args[1], "https://www.youtube.com/watch?v=dQw4w9WgXcQ")
        self.assertIn("이 곡만 넣었어요", self.state()["playlist_status"])

    def test_room_with_pending_songs_is_not_idle(self):
        self.load(self.PL_URL, ("목록", [{"id": vid(1), "title": "a", "duration": 1}], 0, 1))
        music.ROOMS[self.code]["last_active"] = 0
        music.ROOMS[self.code]["host_seen"] = 9e18
        self.assertEqual(music.sweep_rooms(), [])

    def test_worker_stops_when_room_is_deleted(self):
        self.load(self.PL_URL, ("목록", [{"id": vid(i), "title": "a", "duration": 1} for i in (1, 2)], 0, 2))
        real = self.fake_download

        def download_then_room_closes(url, directory, name, **kw):
            result = real(url, directory, name)
            music.delete_room(self.code)
            return result

        with patch.object(music, "download_track", download_then_room_closes):
            self.run_jobs()
        self.assertEqual(len(self.downloaded), 1)


if __name__ == "__main__":
    unittest.main()
