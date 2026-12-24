"""곡 추가·듀엣에는 유튜브 영상 링크만 받고, 너무 긴 영상과 생방송은 받지 않는지"""
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import app as music
import audio_download

V = "dQw4w9WgXcQ"
STANDARD = f"https://www.youtube.com/watch?v={V}"


def client_at(ip):
    c = music.app.test_client()
    c.environ_base["REMOTE_ADDR"] = ip
    return c


class VideoLinkTest(unittest.TestCase):
    def test_youtube_video_links_become_the_standard_address(self):
        for url in [
            f"https://www.youtube.com/watch?v={V}",
            f"https://youtube.com/watch?v={V}&t=30s",
            f"http://m.youtube.com/watch?v={V}",
            f"https://music.youtube.com/watch?v={V}&si=x",
            f"https://www.youtube.com/watch?v={V}&list=RD{V}",
            f"https://youtu.be/{V}?si=share",
            f"https://www.youtube.com/shorts/{V}",
            f"https://www.youtube.com/live/{V}?feature=share",
            f"https://www.youtube.com/embed/{V}",
            f"youtu.be/{V}",                                  # https:// 없이 붙여 넣음
            f"  www.youtube.com/watch?v={V}  ",
        ]:
            self.assertEqual(music.youtube_video_url(url), STANDARD, url)

    def test_other_addresses_are_rejected(self):
        for url in [
            "http://127.0.0.1:60000/admin/feedback",
            "http://169.254.169.254/latest/meta-data/",
            "https://example.com/song.mp3",
            "file:///C:/Windows/win.ini",
            f"https://www.youtube.com.example.com/watch?v={V}",
            f"https://www.youtube.com@example.com/watch?v={V}",   # 실제 호스트는 example.com
            f"https://example.com/?u=https://www.youtube.com/watch?v={V}",
            "https://www.youtube.com/redirect?q=http://10.0.0.5/",
            "https://www.youtube.com/watch?v=bad",
            "https://www.youtube.com/playlist?list=PLabc",          # 곡 하나가 아님
            f"https://youtu.be/{V}/extra",
            f"ftp://youtu.be/{V}",
            "",
            None,
        ]:
            self.assertIsNone(music.youtube_video_url(url), url)

    def test_playlist_links_without_scheme_are_recognized(self):
        self.assertEqual(music.youtube_playlist("www.youtube.com/playlist?list=PLabc123"),
                         {"list": "PLabc123", "video": None})


class TrackRejectionTest(unittest.TestCase):
    def test_long_and_live_videos_are_rejected(self):
        self.assertIn("20분", audio_download.track_rejection({"duration": 20 * 60 + 1}))
        self.assertIn("생방송", audio_download.track_rejection({"live_status": "is_live"}))
        self.assertIn("생방송", audio_download.track_rejection({"live_status": "is_upcoming"}))
        self.assertIn("생방송", audio_download.track_rejection({"is_live": True, "duration": 60}))
        for ok in ({"duration": 20 * 60}, {"duration": 240, "live_status": "was_live"}, {"duration": None}, {}):
            self.assertIsNone(audio_download.track_rejection(ok), ok)

    def fake_ydl(self, info):
        class FakeYDL:
            """yt-dlp 처럼 받기 전에 match_filter 를 부르고, 이유를 돌려받으면 받지 않고 넘어간다"""
            def __init__(self, opts):
                self.opts = opts

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def extract_info(self, url, download):
                if self.opts["match_filter"](info, incomplete=False) is None:
                    Path(self.opts["outtmpl"].replace("%(ext)s", "mp3")).write_bytes(b"mp3")
                return info
        return FakeYDL

    def download(self, info):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        with patch.object(audio_download, "YoutubeDL", self.fake_ydl(info)):
            return audio_download.download_track(STANDARD, directory.name, "t", artwork=False), directory.name

    def test_download_stops_before_long_or_live_video(self):
        for info, words in (({"title": "3시간 방송", "duration": 3 * 3600}, "20분"),
                            ({"title": "생방송", "live_status": "is_live"}, "생방송")):
            with self.assertRaises(audio_download.TrackRejected) as caught:
                self.download(info)
            self.assertIn(words, str(caught.exception))

    def test_normal_song_downloads(self):
        (path, meta), directory = self.download({"title": "노래", "duration": 240})
        self.assertEqual(path, os.path.join(directory, "t.mp3"))
        self.assertEqual(meta["duration"], 240)


class DownloadFailureTest(unittest.TestCase):
    """유튜브가 받기를 막을 때(403 등) 사용자에게는 짧은 이유를, 관리자에게는 점검 정보를"""
    RAW_403 = "\x1b[0;31mERROR:\x1b[0m unable to download video data: HTTP Error 403: Forbidden"

    def test_messages_are_short_and_without_color_codes(self):
        message = audio_download.failure_message(audio_download.DownloadError(self.RAW_403))
        self.assertIn("403", message)
        self.assertNotIn("\x1b", message)
        self.assertIn("서버 접속", audio_download.failure_message(
            "ERROR: [youtube] x: Sign in to confirm you’re not a bot"))
        self.assertIn("볼 수 없는", audio_download.failure_message("ERROR: [youtube] x: Video unavailable"))
        self.assertIn("가져오지 못했어요", audio_download.failure_message("ERROR: Requested format is not available"))

    def test_download_error_becomes_track_failed(self):
        raw = self.RAW_403

        class BlockedYDL:
            def __init__(self, opts):
                self.opts = opts

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def extract_info(self, url, download):
                raise audio_download.DownloadError(raw)

        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        with patch.object(audio_download, "YoutubeDL", BlockedYDL), patch("builtins.print") as log:
            with self.assertRaises(audio_download.TrackFailed) as caught:
                audio_download.download_track(STANDARD, directory.name, "t", artwork=False)
        self.assertIn("403", str(caught.exception))
        self.assertIn("yt-dlp", str(log.call_args))         # 서버 로그에 버전·JS 실행기 점검 정보

    def test_js_runtime_can_be_set_by_path(self):
        found = {"/opt/deno/bin/deno": "/opt/deno/bin/deno", "node": "/usr/bin/node"}
        with patch.object(audio_download.shutil, "which", lambda name, **kw: found.get(name)):
            with patch.dict(os.environ, {"MUSICSHARE_JS_RUNTIME": "/opt/deno/bin/deno"}):
                self.assertEqual(audio_download.js_runtime(), {"deno": {"path": "/opt/deno/bin/deno"}})
            with patch.dict(os.environ, {"MUSICSHARE_JS_RUNTIME": ""}):
                self.assertEqual(audio_download.js_runtime(), {"node": {"path": "/usr/bin/node"}})
                self.assertEqual(audio_download._ydl_options()["js_runtimes"], {"node": {"path": "/usr/bin/node"}})
        with patch.object(audio_download.shutil, "which", lambda name, **kw: None):
            self.assertIsNone(audio_download.js_runtime())
            self.assertNotIn("js_runtimes", audio_download._ydl_options())
            self.assertIn("Node.js", audio_download.environment_report())


class RoomLinkTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.enterContext(patch.object(music, "DATA_DIR", directory.name))
        self.enterContext(patch.object(music, "ROOMS", {}))
        self.enterContext(patch.object(music, "PAGES", {}))
        self.host = client_at("10.0.0.1")
        self.code = self.host.get("/host").location.rsplit("/", 1)[-1]
        self.launched = []
        self.enterContext(patch.object(music, "run_async", lambda fn, *a: self.launched.append((fn, a))))

    def state(self):
        return self.host.get(f"/api/state/{self.code}").get_json()

    def test_load_accepts_only_youtube_links(self):
        for url in ["http://127.0.0.1:60000/", "https://example.com/song.mp3", "file:///C:/Windows/win.ini",
                    "https://www.youtube.com/redirect?q=http://10.0.0.5/"]:
            r = self.host.post(f"/api/load/{self.code}", json={"url": url})
            self.assertEqual(r.status_code, 400, url)
            self.assertIn("유튜브", r.get_json()["error"])
        self.assertEqual(self.launched, [])
        self.assertFalse(self.state()["is_loading"])

        r = self.host.post(f"/api/load/{self.code}", json={"url": f"https://youtu.be/{V}?si=x&t=30"})
        self.assertEqual(r.status_code, 200)
        fn, args = self.launched[0]
        self.assertIs(fn, music.load_worker)
        self.assertEqual(args[1], STANDARD)             # yt-dlp 에는 다시 만든 표준 주소만 넘어간다

    def test_duet_accepts_only_youtube_links(self):
        for api in ("duet", "vocalswap", "onebacking"):
            for main, sub in ((f"https://youtu.be/{V}", "http://169.254.169.254/latest/meta-data/"),
                              ("https://example.com/a.mp3", STANDARD)):
                r = self.host.post(f"/api/{api}/{self.code}", json={"main_url": main, "sub_url": sub})
                self.assertEqual(r.status_code, 400, (api, main, sub))
                self.assertIn("유튜브", r.get_json()["error"])
        self.assertEqual(self.launched, [])
        self.assertFalse(self.state()["is_loading"])

        self.host.post(f"/api/duet/{self.code}",
                       json={"main_url": f"https://www.youtube.com/shorts/{V}", "sub_url": f"youtu.be/{V}"})
        fn, args = self.launched[0]
        self.assertIs(fn, music.duet_worker)
        self.assertEqual(args[1:3], (STANDARD, STANDARD))

    def test_too_long_video_explains_why(self):
        reason = "20분이 넘는 영상은 넣을 수 없어요."
        with patch.object(music, "download_track", side_effect=audio_download.TrackRejected(reason)):
            self.host.post(f"/api/load/{self.code}", json={"url": STANDARD})
            fn, args = self.launched.pop(0)
            fn(*args)
        state = self.state()
        self.assertEqual(state["load_error"], reason)
        self.assertFalse(state["is_loading"])
        self.assertEqual(state["playlist"], [])

    def test_blocked_download_explains_why(self):
        reason = audio_download.failure_message("HTTP Error 403: Forbidden")
        with patch.object(music, "download_track", side_effect=audio_download.TrackFailed(reason)):
            self.host.post(f"/api/load/{self.code}", json={"url": STANDARD})
            fn, args = self.launched.pop(0)
            fn(*args)
        self.assertEqual(self.state()["load_error"], reason)
        self.assertFalse(self.state()["is_loading"])


if __name__ == "__main__":
    unittest.main()
