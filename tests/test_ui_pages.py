"""새 화면(처음 화면·방 화면)이 서버에서 받는 값과 안내 방식"""
import tempfile
import unittest
from unittest.mock import patch

import app as music


def client(ip):
    c = music.app.test_client()
    c.environ_base["REMOTE_ADDR"] = ip
    return c


class UiPagesTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.enterContext(patch.object(music, "DATA_DIR", directory.name))
        self.enterContext(patch.object(music, "ROOMS", {}))
        self.enterContext(patch.object(music, "PAGES", {}))
        self.enterContext(patch.object(music, "ONE_PAGE_PER_IP", False))
        self.host = client("10.0.1.1")
        self.code = self.host.get("/host").location.rsplit("/", 1)[-1]

    def test_ended_notice_is_info_not_error(self):
        html = client("10.0.1.2").get("/?notice=ended").get_data(as_text=True)
        self.assertIn("방이 종료되었어요.", html)
        self.assertIn("alert-info", html)
        self.assertNotIn("alert-error", html)

    def test_wrong_code_is_error(self):
        r = client("10.0.1.3").post("/join", data={"code": "ZZZZZZ"})
        self.assertEqual(r.status_code, 404)
        html = r.get_data(as_text=True)
        self.assertIn("alert-error", html)
        self.assertIn('aria-invalid="true"', html)

    def test_state_tells_downloads_from_automix_work(self):
        state = self.host.get(f"/api/state/{self.code}").get_json()
        self.assertEqual(state["loading_count"], 0)
        self.assertFalse(state["mixing"])
        with music.ROOM_LOCK:
            music.ROOMS[self.code]["loading_count"] = 2
            music.ROOMS[self.code]["mix_worker_active"] = True
        state = self.host.get(f"/api/state/{self.code}").get_json()
        self.assertTrue(state["is_loading"])
        self.assertEqual(state["loading_count"], 2)
        self.assertTrue(state["mixing"])

    def test_room_pages_share_base_assets(self):
        guest = client("10.0.1.4")
        guest.post("/join", data={"code": self.code})
        host_html = self.host.get(f"/room/{self.code}").get_data(as_text=True)
        guest_html = guest.get(f"/room/{self.code}").get_data(as_text=True)
        for html in (host_html, guest_html):
            self.assertIn("base.css", html)
            self.assertIn('id="i-play"', html, "아이콘 모음")
            self.assertIn('id="toasts"', html)
        # 호스트만 곡 추가·듀엣 만들기
        self.assertIn('id="addForm"', host_html)
        self.assertIn('id="extraPanel"', host_html)
        self.assertNotIn('id="addForm"', guest_html)
        self.assertNotIn('id="extraPanel"', guest_html)
        self.assertIn('id="syncState"', guest_html)
        self.assertNotIn('id="playPauseBtn"', guest_html)

    def test_make_options_start_closed_and_unfocusable(self):
        html = self.host.get(f"/room/{self.code}").get_data(as_text=True)
        self.assertIn('aria-expanded="false" aria-controls="makeOptions"', html)
        self.assertIn('<div id="makeOptions" class="make-options" inert>', html)   # 접힌 동안 초점·클릭 불가

    def test_host_and_guest_both_get_left_right_volume(self):
        guest = client("10.0.1.5")
        guest.post("/join", data={"code": self.code})
        for who in (self.host, guest):
            html = who.get(f"/room/{self.code}").get_data(as_text=True)
            for element in ("volBox", "volumeBar", "earBtn", "earPanel", "earLeft", "earRight"):
                self.assertIn(f'id="{element}"', html)


if __name__ == "__main__":
    unittest.main()
