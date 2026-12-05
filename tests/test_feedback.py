"""피드백 보내기 / 도배 방지 / 관리자 모아보기"""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import app as music


def client(ip):
    c = music.app.test_client()
    c.environ_base["REMOTE_ADDR"] = ip
    return c


class FeedbackTest(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.file = Path(d.name) / "feedback.jsonl"
        self.enterContext(patch.object(music, "FEEDBACK_DIR", d.name))
        self.enterContext(patch.object(music, "FEEDBACK_FILE", str(self.file)))
        self.enterContext(patch.object(music, "FEEDBACK_RECENT", {}))
        self.enterContext(patch.object(music, "ROOMS", {}))
        self.enterContext(patch.object(music, "PAGES", {}))
        self.enterContext(patch.dict(os.environ, {"MUSICSHARE_ADMIN_TOKEN": "secret-token"}))

    def send(self, c, **kw):
        body = {"type": "bug", "message": "재생이 멈춰요", "page": "/room/ABC"} | kw
        return c.post("/api/feedback", json=body)

    def saved(self):
        return [json.loads(l) for l in self.file.read_text(encoding="utf-8").splitlines() if l.strip()]

    def test_send_feedback_from_room_records_context(self):
        host = client("10.0.0.1")
        code = host.get("/host").location.rsplit("/", 1)[-1]
        r = self.send(host, room=code, contact="discord: haji")
        self.assertEqual(r.status_code, 200)
        it = self.saved()[0]
        self.assertEqual((it["type"], it["status"], it["room"], it["role"]), ("bug", "new", code, "host"))
        self.assertEqual(it["contact"], "discord: haji")
        self.assertNotIn("10.0.0.1", json.dumps(it), "IP 는 그대로 저장하지 않음")

    def test_validation(self):
        c = client("10.0.0.2")
        self.assertEqual(self.send(c, message="   ").status_code, 400)
        self.assertEqual(self.send(c, message="x" * 2001).status_code, 400)
        self.assertEqual(self.send(c, type="hack").status_code, 200)
        self.assertEqual(self.saved()[0]["type"], "other", "모르는 종류는 기타로")

    def test_rate_limit_per_ip(self):
        c = client("10.0.0.3")
        for _ in range(5):
            self.assertEqual(self.send(c).status_code, 200)
        self.assertEqual(self.send(c).status_code, 429)
        self.assertEqual(self.send(client("10.0.0.4")).status_code, 200, "다른 사람은 보낼 수 있음")

    def test_admin_page_needs_token(self):
        self.send(client("10.0.0.5"), message="소리가 작아요", type="sound")
        c = client("10.0.0.9")
        self.assertEqual(c.get("/admin/feedback").status_code, 404)
        self.assertEqual(c.get("/admin/feedback?token=wrong").status_code, 404)
        with patch.dict(os.environ, {"MUSICSHARE_ADMIN_TOKEN": ""}):
            self.assertEqual(c.get("/admin/feedback?token=").status_code, 404, "토큰을 안 정하면 꺼짐")
        page = c.get("/admin/feedback?token=secret-token")
        self.assertEqual(page.status_code, 200)
        self.assertIn("소리가 작아요", page.get_data(as_text=True))

    def test_mark_done_filter_and_csv(self):
        self.send(client("10.0.0.6"), message="첫 번째")
        self.send(client("10.0.0.7"), message="두 번째", type="idea")
        fid = self.saved()[0]["id"]
        c = client("10.0.0.9")
        r = c.post(f"/admin/feedback/{fid}/status?token=secret-token", json={"status": "done"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.saved()[0]["status"], "done")
        new_only = c.get("/admin/feedback?token=secret-token&status=new").get_data(as_text=True)
        self.assertIn("두 번째", new_only)
        self.assertNotIn("첫 번째", new_only)
        csv = c.get("/admin/feedback.csv?token=secret-token")
        self.assertEqual(csv.status_code, 200)
        text = csv.get_data(as_text=True)
        self.assertTrue(text.startswith("﻿"), "엑셀 한글용 BOM")
        self.assertIn("기능 제안", text)
        self.assertEqual(c.get("/admin/feedback.csv").status_code, 404)

    def test_feedback_survives_room_cleanup(self):
        self.send(client("10.0.0.8"))
        self.assertFalse(str(self.file).startswith(music.DATA_DIR), "방 정리 대상 폴더에 두지 않음")
        music.sweep_rooms()
        self.assertTrue(self.file.exists())


if __name__ == "__main__":
    unittest.main()
