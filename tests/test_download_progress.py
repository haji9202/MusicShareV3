"""곡 받기 진행률(원형 진행 표시)과 듀엣 만들기 전 주의. 실제 유튜브·네트워크는 부르지 않는다."""
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import app as music
import audio_download
import duet


def client_at(ip):
    c = music.app.test_client()
    c.environ_base["REMOTE_ADDR"] = ip
    return c


def vid(n):
    return f"video{n:06d}"


class ProgressHookTest(unittest.TestCase):
    def setUp(self):
        self.calls = []
        hooks = audio_download._progress_hooks(lambda phase, pct: self.calls.append((phase, pct)))
        self.on_download = hooks["progress_hooks"][0]
        self.on_post = hooks["postprocessor_hooks"][0]

    def test_bytes_become_percent_and_never_show_100_before_conversion(self):
        self.on_download({"status": "downloading", "downloaded_bytes": 0, "total_bytes": 200})
        self.on_download({"status": "downloading", "downloaded_bytes": 75, "total_bytes": 200})
        self.on_download({"status": "downloading", "downloaded_bytes": 120, "total_bytes_estimate": 200})
        self.on_download({"status": "downloading", "downloaded_bytes": 200, "total_bytes": 200})
        self.on_download({"status": "finished"})
        self.on_post({"status": "started", "postprocessor": "ExtractAudio"})
        self.assertEqual(self.calls, [("download", 0), ("download", 37), ("download", 60), ("download", 99),
                                      ("convert", None), ("convert", None)])

    def test_unknown_size_uses_fragments_or_reports_unknown(self):
        self.on_download({"status": "downloading", "downloaded_bytes": 10, "fragment_index": 3, "fragment_count": 10})
        self.on_download({"status": "downloading", "downloaded_bytes": 10})
        self.assertEqual(self.calls, [("download", 30), ("download", None)])

    def test_download_track_hands_hooks_to_yt_dlp(self):
        seen = {}

        class FakeYDL:
            def __init__(self, opts):
                seen.update(opts)

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def extract_info(self, url, download):
                for d in ({"status": "downloading", "downloaded_bytes": 5, "total_bytes": 10}, {"status": "finished"}):
                    for hook in seen["progress_hooks"]:
                        hook(d)
                Path(seen["outtmpl"].replace("%(ext)s", "mp3")).write_bytes(b"ID3")
                return {"title": "곡", "duration": 10}

        calls = []
        with tempfile.TemporaryDirectory() as d, patch.object(audio_download, "YoutubeDL", FakeYDL):
            path, meta = audio_download.download_track("https://www.youtube.com/watch?v=abcdefghijk", d, "t",
                                                       artwork=False, progress=lambda *a: calls.append(a))
            self.assertTrue(os.path.isfile(path))
        self.assertEqual(calls, [("download", 50), ("convert", None)])
        self.assertEqual(meta["title"], "곡")

    def test_without_progress_no_hooks_are_added(self):
        captured = {}

        class FakeYDL:
            def __init__(self, opts):
                captured.update(opts)
                raise audio_download.DownloadError("stop")

        with tempfile.TemporaryDirectory() as d, patch.object(audio_download, "YoutubeDL", FakeYDL):
            with self.assertRaises(audio_download.DownloadError):
                audio_download.download_track("https://www.youtube.com/watch?v=abcdefghijk", d, "t")
        self.assertNotIn("progress_hooks", captured)


class RoomProgressTest(unittest.TestCase):
    """받는 동안의 진행값이 방 상태로 공유되고(게스트 포함), 끝나거나 실패하면 남지 않는지"""

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.enterContext(patch.object(music, "DATA_DIR", directory.name))
        self.enterContext(patch.object(music, "ROOMS", {}))
        self.enterContext(patch.object(music, "PAGES", {}))
        self.host = client_at("10.0.0.1")
        self.code = self.host.get("/host").location.rsplit("/", 1)[-1]
        self.guest = client_at("10.0.0.2")
        self.guest.post("/join", data={"code": self.code})
        self.launched = []
        self.enterContext(patch.object(music, "run_async", lambda fn, *a: self.launched.append((fn, a))))
        self.seen = []

    def state(self):
        return self.guest.get(f"/api/state/{self.code}").get_json()

    def run_jobs(self):
        while self.launched:
            fn, args = self.launched.pop(0)
            fn(*args)

    def downloader(self, fail=False):
        def download(url, directory, name, progress=None, **kw):
            for phase, pct in (("download", None), ("download", 42), ("download", 42), ("convert", None)):
                progress(phase, pct)
                self.seen.append(self.state())
            if fail:
                raise audio_download.TrackFailed("유튜브가 서버 접속을 막았어요. 잠시 뒤 다시 해 보세요.")
            os.makedirs(directory, exist_ok=True)
            path = os.path.join(directory, name + ".mp3")
            Path(path).write_bytes(b"ID3")
            return path, {"title": "곡 " + url[-11:], "artist": "a", "duration": 10, "cover": None}
        return download

    def test_single_link_progress_is_shared_then_cleared(self):
        with patch.object(music, "download_track", self.downloader()):
            self.host.post(f"/api/load/{self.code}", json={"url": f"https://youtu.be/{vid(1)}"})
            self.run_jobs()
        shown = [s["downloads"][0] for s in self.seen]
        self.assertEqual([(d["phase"], d["percent"]) for d in shown],
                         [("download", None), ("download", 42), ("download", 42), ("convert", None)])
        state = self.state()
        self.assertEqual(state["downloads"], [])
        self.assertEqual(len(state["playlist"]), 1)
        self.assertFalse(state["is_loading"])

    def test_failed_download_leaves_no_progress(self):
        with patch.object(music, "download_track", self.downloader(fail=True)):
            self.host.post(f"/api/load/{self.code}", json={"url": f"https://youtu.be/{vid(1)}"})
            self.run_jobs()
        state = self.state()
        self.assertEqual(state["downloads"], [])
        self.assertEqual(state["playlist"], [])
        self.assertFalse(state["is_loading"])
        self.assertIn("막았어요", state["load_error"])

    def test_playlist_songs_show_progress_one_at_a_time(self):
        tracks = [{"id": vid(i), "title": f"곡 {i}", "duration": 100} for i in (1, 2)]
        with patch.object(music, "download_track", self.downloader()), \
                patch.object(music, "list_playlist", return_value=("목록", tracks, 0, 2)):
            self.host.post(f"/api/load/{self.code}", json={"url": "https://www.youtube.com/playlist?list=PLtest123"})
            self.run_jobs()
        first = self.seen[1]["pending"]
        self.assertEqual((first[0]["phase"], first[0]["percent"]), ("download", 42))
        self.assertTrue(first[0]["downloading"])
        self.assertFalse(first[1]["downloading"])
        self.assertIsNone(first[1]["percent"])          # 차례를 기다리는 곡은 진행값 없음
        self.assertEqual(self.seen[3]["pending"][0]["phase"], "convert")
        state = self.state()
        self.assertEqual(state["pending"], [])
        self.assertEqual(len(state["playlist"]), 2)

    def test_failed_playlist_song_leaves_no_progress(self):
        tracks = [{"id": vid(1), "title": "곡 1", "duration": 100}]
        with patch.object(music, "download_track", self.downloader(fail=True)), \
                patch.object(music, "list_playlist", return_value=("목록", tracks, 0, 1)):
            self.host.post(f"/api/load/{self.code}", json={"url": "https://www.youtube.com/playlist?list=PLtest123"})
            self.run_jobs()
        state = self.state()
        self.assertEqual(state["pending"], [])
        self.assertEqual(state["playlist"], [])
        self.assertIn("받지 못한 곡 1곡", state["playlist_status"])


class DuetWarningsTest(unittest.TestCase):
    """주의 이유와 기준값"""

    def test_matching_songs_have_no_reasons(self):
        self.assertEqual(duet.duet_warnings({"auto_different_song": False, "tempo_ratio": 1.0}, 200, 229), [])
        self.assertEqual(duet.duet_warnings({}, 200, 0), [])           # 길이를 모르면 묻지 않음

    def test_all_three_reasons_in_the_requested_order(self):
        self.assertEqual(duet.duet_warnings({"auto_different_song": True, "tempo_ratio": 1.28}, 200, 245),
                         ["서로 노래 가사가 달라요", "박자가 안 맞아요 (빠르기 28% 차이)",
                          "노래 시간이 너무 차이 나요 (45초 차이)"])

    def test_thresholds(self):
        for align, count in (({"tempo_ratio": 1.04}, 0), ({"tempo_ratio": 1.0529}, 1), ({"tempo_ratio": 0.9498}, 1),
                             ({"path_slope": 1.2}, 1)):
            self.assertEqual(len(duet.duet_warnings(align, 200, 200)), count, align)
        self.assertEqual(len(duet.duet_warnings({}, 230, 200)), 1)     # 30초부터


class DuetConfirmTest(unittest.TestCase):
    """주의가 있으면 무거운 작업 전에 멈춰 묻고, 계속이면 받은 곡으로 이어 가고, 취소면 아무것도 넣지 않는다"""
    MAIN = "https://www.youtube.com/watch?v=MainSong001"
    SUB = "https://www.youtube.com/watch?v=CoverSong01"
    REASONS = ["서로 노래 가사가 달라요", "노래 시간이 너무 차이 나요 (45초 차이)"]

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.enterContext(patch.object(music, "DATA_DIR", directory.name))
        self.enterContext(patch.object(music, "ROOMS", {}))
        self.enterContext(patch.object(music, "PAGES", {}))
        self.enterContext(patch.object(music, "DUET_CONFIRMS", {}))
        self.enterContext(patch.object(music, "ONE_PAGE_PER_IP", False))
        self.host = client_at("10.0.4.1")
        self.code = self.host.get("/host").location.rsplit("/", 1)[-1]
        self.guest = client_at("10.0.4.2")
        self.guest.post("/join", data={"code": self.code})
        self.downloads, self.plans, self.threads = [], [], []
        self.enterContext(patch.object(music, "download_track", self.source))
        self.enterContext(patch("duet.plan_lr_duet", self.plan))
        self.enterContext(patch.object(music, "run_async", self.start_thread))
        self.align = {"align_mode": "beat(auto)", "auto_different_song": True, "tempo_ratio": 1.0}

    def start_thread(self, fn, *args):
        t = threading.Thread(target=fn, args=args, daemon=True)
        t.start()
        self.threads.append(t)

    def source(self, url, directory, name, **kw):
        self.downloads.append(url)
        os.makedirs(directory, exist_ok=True)
        path = Path(directory) / (name + ".mp3")
        path.write_bytes(b"ID3")
        return str(path), {"title": url[-11:], "artist": "a", "cover": None,
                           "duration": 200 if url == self.MAIN else 245}

    def plan(self, main, sub, *, progress=None):
        self.plans.append((main, sub))
        return {"version": 1, "kind": "lr", "duration": 200.0, "main_key": "C major", "sub_key": "C major",
                "lower": "main", "pitch_shift": 0, "time_map": [[0.0, 0.0], [200.0, 200.0]],
                "gain": {"main": 1.0, "sub": 1.0}, "align": self.align}

    def state(self, who=None):
        return (who or self.guest).get(f"/api/state/{self.code}").get_json()

    def start(self):
        r = self.host.post(f"/api/duet/{self.code}", json={"main_url": self.MAIN, "sub_url": self.SUB})
        self.assertEqual(r.status_code, 200)

    def wait_for(self, cond, timeout=5.0):
        end = time.time() + timeout
        while time.time() < end:
            state = self.state()
            if cond(state):
                return state
            time.sleep(0.05)
        self.fail("상태가 바뀌지 않음")

    def finish(self):
        for t in self.threads:
            t.join(5)
            self.assertFalse(t.is_alive())

    def test_no_reasons_means_no_question(self):
        self.align = {"align_mode": "linear", "auto_different_song": False, "tempo_ratio": 1.0}
        with patch("duet.DURATION_GAP_SEC", 60):
            self.start()
            self.finish()
        state = self.state()
        self.assertIsNone(state["duet_confirm"])
        self.assertEqual(len(state["playlist"]), 1)

    def test_continue_resumes_without_downloading_again(self):
        self.start()
        state = self.wait_for(lambda s: s["duet_confirm"])
        confirm = state["duet_confirm"]
        self.assertEqual(confirm["reasons"], self.REASONS)
        self.assertEqual(confirm["label"], "DUET MIX")
        self.assertEqual(len(self.downloads), 2)
        # 게스트는 답할 수 없다
        self.assertEqual(self.guest.post(f"/api/duet_confirm/{self.code}",
                                         json={"id": confirm["id"], "proceed": True}).status_code, 403)
        r = self.host.post(f"/api/duet_confirm/{self.code}", json={"id": confirm["id"], "proceed": True})
        self.assertEqual(r.status_code, 200)
        self.finish()
        state = self.state()
        self.assertEqual(len(state["playlist"]), 1)
        self.assertEqual(len(self.downloads), 2)           # 다시 받지 않음
        self.assertEqual(len(self.plans), 1)               # 다시 분석하지 않음
        self.assertIsNone(state["duet_confirm"])
        self.assertTrue(state["duet_status"].startswith("완료"))
        # 이미 끝난 확인에 다시 답하면 거절
        self.assertEqual(self.host.post(f"/api/duet_confirm/{self.code}",
                                        json={"id": confirm["id"], "proceed": True}).status_code, 409)

    def test_cancel_adds_nothing(self):
        self.start()
        confirm = self.wait_for(lambda s: s["duet_confirm"])["duet_confirm"]
        self.host.post(f"/api/duet_confirm/{self.code}", json={"id": confirm["id"], "proceed": False})
        self.finish()
        state = self.state()
        self.assertEqual(state["playlist"], [])
        self.assertFalse(state["is_loading"])
        self.assertTrue(state["duet_status"].startswith("취소"))
        self.assertEqual(os.listdir(Path(music.DATA_DIR) / self.code), [])   # 받은 원곡도 정리

    def test_no_answer_times_out_and_cancels(self):
        with patch.object(music, "CONFIRM_TIMEOUT", 1.2):
            self.start()
            self.wait_for(lambda s: s["duet_confirm"])
            self.finish()
        state = self.state()
        self.assertIsNone(state["duet_confirm"])
        self.assertEqual(state["playlist"], [])
        self.assertIn("답이 없어서", state["duet_status"])
        self.assertEqual(music.DUET_CONFIRMS, {})

    def test_new_request_replaces_the_waiting_one(self):
        self.start()
        first = self.wait_for(lambda s: s["duet_confirm"])["duet_confirm"]
        self.start()
        self.threads[0].join(5)
        self.assertFalse(self.threads[0].is_alive())       # 앞의 작업은 기다리지 않고 끝남
        second = self.wait_for(lambda s: s["duet_confirm"] and s["duet_confirm"]["id"] != first["id"])
        self.assertNotIn("취소", second["duet_status"])    # 새 작업의 상태 줄을 덮어쓰지 않음
        self.host.post(f"/api/duet_confirm/{self.code}", json={"id": second["duet_confirm"]["id"], "proceed": True})
        self.finish()
        state = self.state()
        self.assertEqual(len(state["playlist"]), 1)
        self.assertFalse(state["is_loading"])

    def test_vocal_modes_ask_before_separation(self):
        import vocal_tools as vt
        with patch.object(vt, "separate_song", side_effect=AssertionError("분리 전에 물어야 함")):
            r = self.host.post(f"/api/onebacking/{self.code}", json={"main_url": self.MAIN, "sub_url": self.SUB})
            self.assertEqual(r.status_code, 200)
            confirm = self.wait_for(lambda s: s["duet_confirm"])["duet_confirm"]
            self.assertEqual(confirm["label"], "반주 하나로")
            self.host.post(f"/api/duet_confirm/{self.code}", json={"id": confirm["id"], "proceed": False})
            self.finish()
        state = self.state()
        self.assertTrue(state["duet_status"].startswith("ONE BACKING 취소"))
        self.assertEqual(state["playlist"], [])

    def test_vocal_mode_reuses_the_comparison_after_continue(self):
        import vocal_tools as vt
        got = {}

        def separated(path, key, **kw):
            out = Path(music.DATA_DIR) / f"{key}.mp3"
            out.write_bytes(b"ID3")
            return {"vocals": str(out), "accomp": str(out), "cached": False}

        def swap(main_path, sub_path, ms, ss, *, progress=None, plan=None):
            got["plan"] = plan
            return {"version": 2, "kind": "swap", "duration": 200.0, "same_song": True, "backing_key": "C major",
                    "vocal_key": "C major", "vocal_shift": 0}
        with patch.object(vt, "separate_song", separated), patch.object(vt, "plan_vocal_swap", swap):
            self.host.post(f"/api/vocalswap/{self.code}", json={"main_url": self.MAIN, "sub_url": self.SUB})
            confirm = self.wait_for(lambda s: s["duet_confirm"])["duet_confirm"]
            self.host.post(f"/api/duet_confirm/{self.code}", json={"id": confirm["id"], "proceed": True})
            self.finish()
        self.assertEqual(len(self.state()["playlist"]), 1)
        self.assertEqual(got["plan"]["align"], self.align)
        self.assertEqual(len(self.plans), 1)
        self.assertIn("srcsub", self.plans[0][0])          # VOCAL SWAP 은 서브 반주가 기준

    def test_room_closed_while_waiting_ends_the_job(self):
        self.start()
        self.wait_for(lambda s: s["duet_confirm"])
        music.delete_room(self.code)
        self.finish()
        self.assertEqual(music.DUET_CONFIRMS, {})


if __name__ == "__main__":
    unittest.main()
