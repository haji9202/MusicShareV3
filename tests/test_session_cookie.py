"""세션 쿠키: 같은 PC 의 다른 포트 서버와 섞이지 않고, 쿠키가 없는 브라우저가 참가자를 늘리지 않는지"""
import tempfile
import unittest
from unittest.mock import patch

from flask.testing import FlaskClient

import app as music


class PortClient(FlaskClient):
    """쿠키 저장소 하나로 여러 포트에 요청하는 브라우저"""
    port = 60002

    def open(self, *args, **kw):
        kw.setdefault("base_url", f"http://localhost:{self.port}")
        return super().open(*args, **kw)


class SessionCookieTest(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.enterContext(patch.object(music, "DATA_DIR", d.name))
        self.enterContext(patch.object(music, "ROOMS", {}))
        self.enterContext(patch.object(music, "PAGES", {}))
        self.enterContext(patch.object(music, "ONE_PAGE_PER_IP", False))

    def browser(self, cookies=True):
        c = PortClient(music.app, music.app.response_class, use_cookies=cookies)
        c.environ_base["REMOTE_ADDR"] = "10.0.6.1"
        return c

    def state(self, c, code):
        return c.get(f"/api/state/{code}").get_json()

    def host(self, c, name="하지"):
        return c.get("/host?name=" + name).location.rsplit("/", 1)[-1]

    def test_two_servers_in_one_browser_do_not_overwrite_each_other(self):
        c = self.browser()                              # 쿠키 저장소 하나, 포트만 바꿔 가며 요청
        first = self.host(c)
        c.port = 60003
        second = self.host(c, "둘째")
        for _ in range(10):
            for port, code, name in ((60002, first, "하지"), (60003, second, "둘째")):
                c.port = port
                state = self.state(c, code)
                self.assertEqual([(m["name"], m["host"]) for m in state["members"]], [(name, True)])
        for port, code in ((60002, first), (60003, second)):
            c.port = port
            self.assertEqual(c.post(f"/api/end/{code}").status_code, 200)

    def test_browser_without_cookies_never_grows_the_list(self):
        host = self.browser()
        code = self.host(host)
        guest = self.browser(cookies=False)
        self.assertEqual(guest.get(f"/room/{code}").status_code, 200)
        for _ in range(10):
            state = self.state(guest, code)
            self.assertEqual(len(state["members"]), 1)  # 호스트만
            self.assertFalse(state["me"]["host"])
            self.assertTrue(state["me"]["named"])       # 저장할 수 없는 이름을 계속 묻지 않게
        self.assertEqual(guest.post(f"/api/end/{code}").status_code, 403)

    def test_client_values_do_not_grant_identity(self):
        host = self.browser()
        code = self.host(host)
        pid = self.state(host, code)["me"]["id"]
        self.assertNotIn(host.get_cookie("session_60002").value, str(self.state(host, code)))
        mid = next(iter(music.ROOMS[code]["members"]))
        self.assertNotIn(mid, str(self.state(host, code)))          # 비밀 mid 는 나가지 않는다
        thief = self.browser(cookies=False)
        for value in (pid, mid):
            state = thief.get(f"/api/state/{code}?client={value}&mid={value}",
                              headers={"X-Client-Id": value, "Cookie": f"session_60002={value}"}).get_json()
            self.assertEqual((state["me"]["id"], state["me"]["host"]), ("", False))
        self.assertEqual(len(music.ROOMS[code]["members"]), 1)

    def test_invite_link_refresh_and_rejoin_keep_one_seat_and_name(self):
        host = self.browser()
        code = self.host(host)
        guest = self.browser()
        guest.get(f"/room/{code}")                       # 초대 링크로 바로
        me = self.state(guest, code)["me"]
        self.assertFalse(me["named"])
        self.assertEqual(guest.post(f"/api/name/{code}", json={"name": "친구"}).status_code, 200)
        guest.post(f"/api/leave/{code}?client=x")        # 새로고침
        guest.get(f"/room/{code}")
        again = self.state(guest, code)
        self.assertEqual((again["me"]["id"], again["me"]["name"]), (me["id"], "친구"))
        self.assertEqual(len(again["members"]), 2)
        guest.post(f"/api/leave/{code}?exit=1")          # 나갔다가 다시
        self.assertEqual(len(self.state(host, code)["members"]), 1)
        guest.post("/join", data={"code": code})
        self.assertEqual(self.state(guest, code)["me"]["name"], "친구")
        self.assertEqual(len(self.state(host, code)["members"]), 2)

    def test_cleared_cookie_comes_back_as_one_member(self):
        host = self.browser()
        code = self.host(host)
        guest = self.browser()
        guest.get(f"/room/{code}")
        self.state(guest, code)
        guest.delete_cookie("session_60002")
        counts = [len(self.state(guest, code)["members"]) for _ in range(5)]
        self.assertEqual(counts, [2, 3, 3, 3, 3])        # 새 자리 하나만, 옛 자리는 시간이 지나 빠진다


if __name__ == "__main__":
    unittest.main()
