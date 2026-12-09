"""닉네임 입력 · 같은 이름 구분 · 참가자 목록(호스트·나·자리 비움) · 이름 바꾸기"""
import tempfile
import unittest
from unittest.mock import patch

import app as music


def client_at(ip):
    c = music.app.test_client()
    c.environ_base["REMOTE_ADDR"] = ip
    return c


class NameRulesTest(unittest.TestCase):
    def test_clean_name(self):
        self.assertEqual(music.clean_name("  하지  "), "하지")
        self.assertEqual(music.clean_name("하지\n  뮤직\t짱"), "하지 뮤직 짱")
        self.assertEqual(music.clean_name("가​나\x07"), "가나")
        self.assertEqual(music.clean_name("가" * 16), "가" * 16)
        for bad in ("", "   ", "\n\t", None, "가" * 17, "​"):
            with self.assertRaises(ValueError):
                music.clean_name(bad)

    def test_same_name_gets_number(self):
        room = {"members": {"a": {"name": "하지"}, "b": {"name": "하지 (2)"}, "c": {"name": "Kim"}}}
        self.assertEqual(music.unique_name(room, "하지", "z"), "하지 (3)")
        self.assertEqual(music.unique_name(room, "kim", "z"), "kim (2)")      # 대소문자만 다른 것도 같은 이름
        self.assertEqual(music.unique_name(room, "하지", "a"), "하지")          # 자기 이름은 그대로
        self.assertEqual(music.unique_name(room, "새이름", "z"), "새이름")


class MembersTest(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.enterContext(patch.object(music, "DATA_DIR", d.name))
        self.enterContext(patch.object(music, "ROOMS", {}))
        self.enterContext(patch.object(music, "PAGES", {}))
        self.host = client_at("10.0.4.1")
        r = self.host.get("/host?name=" + "하지")
        self.code = r.location.rsplit("/", 1)[-1]

    def join(self, ip, name=None):
        c = client_at(ip)
        data = {"code": self.code}
        if name is not None:
            data["name"] = name
        return c, c.post("/join", data=data)

    def state(self, c):
        return c.get(f"/api/state/{self.code}").get_json()

    def names(self, c):
        return [(p["name"], p["host"], p["me"], p["away"]) for p in self.state(c)["members"]]

    def test_host_and_guests_with_same_names(self):
        g1, r = self.join("10.0.4.2", "하지")
        self.assertEqual(r.status_code, 302)
        g2, _ = self.join("10.0.4.3", " 하지 ")
        self.state(self.host)
        self.assertEqual(self.names(g1), [("하지", True, False, False), ("하지 (2)", False, True, False),
                                          ("하지 (3)", False, False, False)])
        me = self.state(g2)["me"]
        self.assertEqual((me["name"], me["named"], me["host"]), ("하지 (3)", True, False))
        # 화면에는 공개 id 만 (세션 비밀 id 는 보내지 않음)
        with self.host.session_transaction() as s:
            secret = s["mid"]
        self.assertNotIn(secret, str(self.state(g1)))

    def test_bad_name_is_rejected_on_landing(self):
        g, r = self.join("10.0.4.2", "   ")
        self.assertEqual(r.status_code, 400)
        self.assertIn("공백만은 안 돼요", r.get_data(as_text=True))
        _, r = self.join("10.0.4.3", "가" * 17)
        self.assertEqual(r.status_code, 400)
        self.assertIn("16자", r.get_data(as_text=True))
        r = client_at("10.0.4.9").get("/host?name=%20%20")
        self.assertEqual(r.status_code, 400)
        self.assertEqual(len(self.state(self.host)["members"]), 1)

    def test_invite_link_without_name_gets_default_and_can_set_it(self):
        g = client_at("10.0.4.5")
        g.get(f"/room/{self.code}")                    # 초대 링크로 바로
        me = self.state(g)["me"]
        self.assertEqual((me["name"], me["named"]), ("참가자 1", False))
        r = g.post(f"/api/name/{self.code}", json={"name": "<b>x</b>&\"'"})
        self.assertEqual(r.status_code, 200)
        # 이름은 글자 그대로 저장하고, 화면은 escHtml 로 글자로만 그린다
        self.assertEqual(self.state(g)["me"]["name"], "<b>x</b>&\"'")
        self.assertTrue(self.state(g)["me"]["named"])

    def test_rename_rules(self):
        g, _ = self.join("10.0.4.2", "민수")
        self.state(g)
        url = f"/api/name/{self.code}"
        self.assertEqual(g.post(url, json={"name": " "}).status_code, 400)
        self.assertEqual(g.post(url, json={"name": "가" * 17}).status_code, 400)
        self.assertEqual(g.post(url, json={"name": "하지"}).get_json()["name"], "하지 (2)")
        self.assertEqual(g.post(url, json={"name": "민수"}).get_json()["name"], "민수")
        outsider = client_at("10.0.4.8")
        self.assertEqual(outsider.post(url, json={"name": "몰래"}).status_code, 403)
        self.assertEqual(g.post("/api/name/ZZZZZZ", json={"name": "x"}).status_code, 404)

    def test_away_then_dropped_and_leave(self):
        g1, _ = self.join("10.0.4.2", "A")
        g2, _ = self.join("10.0.4.3", "B")
        now = music.time.time()
        with patch.object(music.time, "time", return_value=now + music.AWAY_AFTER + 1):
            self.state(self.host)
            self.state(g1)
            self.assertEqual(self.names(self.host), [("하지", True, True, False), ("A", False, False, False),
                                                     ("B", False, False, True)])        # B 응답 없음 → 자리 비움
        with patch.object(music.time, "time", return_value=now + music.MEMBER_DROP + 2):
            self.state(g1)
            self.assertEqual([n for n, *_ in self.names(self.host)], ["하지", "A"])  # B 목록에서 빠짐
            self.state(g2)                                                          # 돌아오면 다시
            self.assertEqual([n for n, *_ in self.names(self.host)], ["하지", "A", "B"])
        # 탭 닫기(새로고침일 수도) → 자리 비움, '나가기' → 바로 빠짐
        g1.post(f"/api/leave/{self.code}?client=x")
        self.assertIn(("A", False, False, True), self.names(self.host))
        g1.post(f"/api/leave/{self.code}?exit=1&client=x")
        self.assertNotIn("A", [n for n, *_ in self.names(self.host)])

    def test_host_returning_keeps_host_badge(self):
        with patch.object(music, "ONE_PAGE_PER_IP", True):
            self.host.post(f"/api/leave/{self.code}?client=x")
            r = self.host.get("/host?name=새이름")
            self.assertTrue(r.location.endswith(self.code))
        me = self.state(self.host)["me"]
        self.assertEqual((me["name"], me["host"]), ("새이름", True))
        self.assertEqual(len(self.state(self.host)["members"]), 1)

    def test_room_page_has_people_tab_and_landing_has_nickname(self):
        html = self.host.get(f"/room/{self.code}").get_data(as_text=True)
        for marker in ('id="tabPeople"', 'id="peopleList"', 'id="nameModal"', 'id="renameBtn"'):
            self.assertIn(marker, html)
        landing = client_at("10.0.4.7").get("/").get_data(as_text=True)
        self.assertIn('id="nickname"', landing)
        self.assertIn('maxlength="16"', landing)


if __name__ == "__main__":
    unittest.main()
