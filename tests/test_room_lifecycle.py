"""방 수명(호스트가 나가면 삭제)과 IP 당 방 페이지 1개 규칙"""
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import app as music


def client(ip):
    c = music.app.test_client()
    c.environ_base["REMOTE_ADDR"] = ip
    return c


class RoomLifecycleTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.data = Path(directory.name)
        self.enterContext(patch.object(music, "DATA_DIR", directory.name))
        self.enterContext(patch.object(music, "ROOMS", {}))
        self.enterContext(patch.object(music, "PAGES", {}))
        self.enterContext(patch.object(music, "ONE_PAGE_PER_IP", True))
        self.host = client("10.0.0.1")
        self.code = self.host.get("/host").location.rsplit("/", 1)[-1]
        self.room_dir = self.data / self.code
        self.room_dir.mkdir()
        (self.room_dir / "track.mp3").write_bytes(b"x")

    def poll(self, c, tab, code=None):
        return c.get(f"/api/state/{code or self.code}", headers={"X-Client-Id": tab})

    def wait_gone(self, path, timeout=3.0):
        end = time.time() + timeout
        while time.time() < end and path.exists():
            time.sleep(0.05)
        return not path.exists()

    # ---- 호스트가 나가면 방 삭제 ----
    def test_host_end_button_deletes_room_and_files(self):
        guest = client("10.0.0.2")
        guest.post("/join", data={"code": self.code})
        self.assertEqual(self.poll(guest, "g").status_code, 200)
        self.assertEqual(guest.post(f"/api/end/{self.code}").status_code, 403)   # 게스트는 못 끔

        self.assertEqual(self.host.post(f"/api/end/{self.code}").status_code, 200)
        self.assertNotIn(self.code, music.ROOMS)
        self.assertTrue(self.wait_gone(self.room_dir), "방 폴더가 지워져야 함")
        r = self.poll(guest, "g")
        self.assertEqual(r.status_code, 404)
        self.assertTrue(r.get_json()["ended"])
        # 방이 사라진 뒤 방 주소로 오면 처음 화면(종료 안내)
        page = guest.get(f"/room/{self.code}")
        self.assertEqual(page.status_code, 302)
        self.assertIn("notice=ended", page.location)

    def test_room_expires_when_host_stops_polling(self):
        self.assertEqual(self.poll(self.host, "h").status_code, 200)
        music.ROOMS[self.code]["host_seen"] = time.time() - music.HOST_GRACE - 1
        self.assertEqual(music.sweep_rooms(), [self.code])
        self.assertNotIn(self.code, music.ROOMS)
        self.assertTrue(self.wait_gone(self.room_dir))

    def test_polling_host_keeps_room_and_guest_polling_does_not(self):
        guest = client("10.0.0.2")
        guest.post("/join", data={"code": self.code})
        music.ROOMS[self.code]["host_seen"] = time.time() - music.HOST_GRACE + 2
        self.poll(guest, "g")                              # 게스트만 있어도 방은 유지되지 않음
        before = music.ROOMS[self.code]["host_seen"]
        self.poll(self.host, "h")                          # 호스트가 상태를 받으면 갱신
        self.assertGreater(music.ROOMS[self.code]["host_seen"], before)
        self.assertEqual(music.sweep_rooms(), [])

    def test_orphan_room_folder_is_removed(self):
        orphan = self.data / "DEAD01"
        orphan.mkdir()
        old = time.time() - music.ORPHAN_AGE - 5
        os.utime(orphan, (old, old))
        music.sweep_rooms()
        self.assertTrue(self.wait_gone(orphan))
        self.assertTrue(self.room_dir.exists(), "살아 있는 방 폴더는 남아야 함")

    # ---- IP 당 방 페이지 1개 ----
    def test_second_tab_from_same_ip_is_blocked_until_first_leaves(self):
        self.assertEqual(self.poll(self.host, "tab1").status_code, 200)
        self.assertEqual(self.poll(self.host, "tab1").status_code, 200)       # 새로고침(같은 탭)은 허용
        r = self.poll(self.host, "tab2")
        self.assertEqual(r.status_code, 409)
        self.assertEqual(r.get_json()["error"], "other_page")
        self.host.post(f"/api/leave/{self.code}?client=tab1")                # 탭 닫힘
        self.assertEqual(self.poll(self.host, "tab2").status_code, 200)

    def test_same_ip_cannot_create_second_room(self):
        self.poll(self.host, "tab1")
        other_browser = client("10.0.0.1")
        r = other_browser.get("/host")
        self.assertEqual(r.status_code, 409)
        self.assertEqual(len(music.ROOMS), 1)
        # 페이지를 닫았어도 그 IP 의 방이 살아 있으면 다른 브라우저로는 새 방 불가
        self.host.post(f"/api/leave/{self.code}?client=tab1")
        self.assertEqual(other_browser.get("/host").status_code, 409)
        # 원래 호스트(같은 브라우저 세션)가 돌아오면 원래 방으로
        back = self.host.get("/host")
        self.assertEqual(back.status_code, 302)
        self.assertTrue(back.location.endswith("/room/" + self.code))
        self.assertEqual(len(music.ROOMS), 1)

    def test_hosting_ip_cannot_join_another_room(self):
        other = client("10.0.0.9")
        other_code = other.get("/host").location.rsplit("/", 1)[-1]
        self.host.post(f"/api/leave/{self.code}")          # 페이지는 닫았지만 방은 살아 있음
        r = self.host.post("/join", data={"code": other_code})
        self.assertEqual(r.status_code, 409)
        self.assertEqual(self.host.get(f"/room/{other_code}").status_code, 409)

    def test_guest_ip_cannot_open_second_room_page_or_create_room(self):
        guest = client("10.0.0.2")
        guest.post("/join", data={"code": self.code})
        self.poll(guest, "g1")
        other = client("10.0.0.9")
        other_code = other.get("/host").location.rsplit("/", 1)[-1]
        self.assertEqual(guest.post("/join", data={"code": other_code}).status_code, 409)
        self.assertEqual(guest.get("/host").status_code, 409)

    def test_guest_leave_button_frees_ip_and_session(self):
        guest = client("10.0.0.2")
        guest.post("/join", data={"code": self.code})
        self.poll(guest, "g1")
        self.assertEqual(guest.post(f"/api/leave/{self.code}?exit=1&client=g1").status_code, 200)
        self.assertNotIn("10.0.0.2", music.PAGES)
        self.assertIn(self.code, music.ROOMS, "게스트가 나가도 방은 남아야 함")
        other = client("10.0.0.9")
        other_code = other.get("/host").location.rsplit("/", 1)[-1]
        self.assertEqual(guest.post("/join", data={"code": other_code}).status_code, 302)

    def test_limit_can_be_turned_off_for_local_testing(self):
        with patch.object(music, "ONE_PAGE_PER_IP", False):
            self.poll(self.host, "tab1")
            same_pc_guest = client("10.0.0.1")
            self.assertEqual(same_pc_guest.post("/join", data={"code": self.code}).status_code, 302)
            self.assertEqual(self.poll(same_pc_guest, "tab2").status_code, 200)


if __name__ == "__main__":
    unittest.main()
