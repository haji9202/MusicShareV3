"""호스트가 플레이리스트 순서를 바꿀 때 (드래그·▲▼ 공통 /api/move) 재생·오토믹스가 꼬이지 않는지"""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import app as music


def client_at(ip):
    c = music.app.test_client()
    c.environ_base["REMOTE_ADDR"] = ip
    return c


class PlaylistOrderTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.enterContext(patch.object(music, "DATA_DIR", directory.name))
        self.enterContext(patch.object(music, "ROOMS", {}))
        self.enterContext(patch.object(music, "PAGES", {}))
        self.launched = []
        self.enterContext(patch.object(music, "run_async", lambda fn, *a: self.launched.append((fn, a))))
        self.removed = []
        self.enterContext(patch.object(music, "remove_files_later", lambda paths: self.removed.extend(paths)))
        self.host = client_at("10.0.0.1")
        self.code = self.host.get("/host").location.rsplit("/", 1)[-1]
        self.guest = client_at("10.0.0.2")
        self.guest.post("/join", data={"code": self.code})
        self.dir = Path(directory.name) / self.code
        self.dir.mkdir()

    @property
    def room(self):
        return music.ROOMS[self.code]

    def add(self, *names):
        for name in names:
            path = str(self.dir / name)
            Path(path).write_bytes(b"x")
            music.mutate_room(self.code, lambda room: music.append_track(
                room, path, {"title": name, "artist": "", "duration": 100, "cover": None}))

    def p(self, name):
        return str(self.dir / name)

    def automixed(self, a, b):
        """오토믹스가 a→b 를 b_auto 로 바꾼 상태를 만든다 (원곡 b 는 보관)."""
        room = self.room
        new = self.p(b.replace(".mp3", "_auto.mp3"))
        Path(new).write_bytes(b"mix")
        pl = room["playlist"]
        pl[pl.index(self.p(b))] = new
        meta = room["track_meta"].pop(self.p(b))
        room["automix_original"][new] = {"path": self.p(b), "meta": meta}
        room["track_meta"][new] = {**meta, "duration": 90}
        room["mix_map"][self.p(a) if not a.endswith("_auto.mp3") else self.p(a)] = {
            "t1": 80.0, "offset": 0.0, "next": new}
        return new

    def move(self, name, index, who=None):
        return (who or self.host).post(f"/api/move/{self.code}", json={"path": name, "index": index})

    def order(self):
        return self.guest.get(f"/api/state/{self.code}").get_json()["playlist"]

    def test_host_moves_and_guest_sees_new_order(self):
        self.add("a.mp3", "b.mp3", "c.mp3", "d.mp3")
        self.assertEqual(self.move("d.mp3", 0).status_code, 200)
        self.assertEqual(self.order(), ["d.mp3", "a.mp3", "b.mp3", "c.mp3"])
        self.move("d.mp3", 99)                               # 범위 밖은 끝으로
        self.assertEqual(self.order(), ["a.mp3", "b.mp3", "c.mp3", "d.mp3"])
        self.move("a.mp3", 1)                                # ▼ 한 칸
        self.assertEqual(self.order(), ["b.mp3", "a.mp3", "c.mp3", "d.mp3"])

    def test_guest_cannot_reorder_and_bad_requests_are_rejected(self):
        self.add("a.mp3", "b.mp3")
        self.assertEqual(self.move("b.mp3", 0, who=self.guest).status_code, 403)
        self.assertEqual(self.order(), ["a.mp3", "b.mp3"])
        self.assertEqual(self.move("b.mp3", "위").status_code, 400)
        self.assertEqual(self.move("../../app.py", 0).status_code, 409)
        self.assertEqual(self.move("없는곡.mp3", 0).status_code, 409)

    def test_current_song_keeps_playing_after_reorder(self):
        self.add("a.mp3", "b.mp3", "c.mp3")
        self.host.post(f"/api/set_state/{self.code}", json={"current_file": "b.mp3", "is_playing": True, "position": 42})
        version = self.room["version"]
        self.move("b.mp3", 2)
        self.move("c.mp3", 0)
        state = self.guest.get(f"/api/state/{self.code}").get_json()
        self.assertEqual(state["current_file"], "b.mp3")
        self.assertTrue(state["is_playing"])
        self.assertEqual(self.room["version"], version)     # 곡이 바뀐 게 아니라 처음부터 다시 틀지 않음
        self.assertEqual(state["playlist"], ["c.mp3", "a.mp3", "b.mp3"])
        # 지금 곡(b)이 끝나면 바뀐 순서 기준의 다음 곡으로: b 뒤에 아무것도 없으면 첫 곡에서 정지
        self.host.post(f"/api/remove_from_playlist/{self.code}", json={"path": "b.mp3", "finished": True})
        self.assertEqual(self.order(), ["c.mp3", "a.mp3"])

    def test_broken_automix_transition_restores_original_song(self):
        self.add("a.mp3", "b.mp3", "c.mp3")
        b_auto = self.automixed("a.mp3", "b.mp3")
        self.room["automix_enabled"] = True
        self.move("b_auto.mp3", 2)                          # B' 를 A 뒤가 아닌 곳으로
        state = self.guest.get(f"/api/state/{self.code}").get_json()
        self.assertEqual(state["playlist"], ["a.mp3", "c.mp3", "b.mp3"])   # A 끝부분이 섞인 B' 대신 원곡 B
        self.assertEqual(state["mix_map"], {})
        self.assertEqual(state["track_meta"]["b.mp3"]["duration"], 100)
        self.assertNotIn("b_auto.mp3", state["track_meta"])
        self.assertEqual(self.removed, [b_auto])
        # 새로 이웃이 된 곡끼리 다시 믹스 준비: 지금 곡(a)의 다음 곡(c)부터
        self.assertEqual(self.room["mix_queue"], [self.p("c.mp3"), self.p("b.mp3")])
        self.assertEqual([fn for fn, _ in self.launched], [music.process_mix_queue])

    def test_transition_kept_when_pair_stays_adjacent(self):
        self.add("a.mp3", "b.mp3", "c.mp3")
        self.automixed("a.mp3", "b.mp3")
        self.room["automix_enabled"] = True
        self.move("c.mp3", 0)                               # c, a, b' — a→b' 그대로
        self.assertEqual(self.order(), ["c.mp3", "a.mp3", "b_auto.mp3"])
        self.assertIn(self.p("a.mp3"), self.room["mix_map"])
        self.assertEqual(self.removed, [])
        self.assertEqual(self.room["mix_queue"], [self.p("a.mp3")])       # 새 이웃 c→a 만 준비

    def test_chained_transitions_unwind_together(self):
        self.add("a.mp3", "b.mp3", "c.mp3")
        b_auto = self.automixed("a.mp3", "b.mp3")
        c_auto = self.automixed("b_auto.mp3", "c.mp3")      # B'→C' (C' 는 B' 의 끝을 기준으로 만듦)
        self.move("a.mp3", 2)
        self.assertEqual(self.order(), ["b.mp3", "c.mp3", "a.mp3"])
        self.assertEqual(self.room["mix_map"], {})
        self.assertEqual(sorted(self.removed), sorted([b_auto, c_auto]))
        self.assertEqual(set(self.room["track_meta"]), {self.p(n) for n in ("a.mp3", "b.mp3", "c.mp3")})
        self.assertEqual(self.launched, [])                 # 오토믹스가 꺼져 있으면 다시 만들지 않음

    def test_playing_automix_track_is_not_swapped_mid_song(self):
        self.add("a.mp3", "b.mp3", "c.mp3")
        b_auto = self.automixed("a.mp3", "b.mp3")
        self.room.update(current_file=b_auto, is_playing=True)
        self.move("b_auto.mp3", 0)
        self.assertEqual(self.order(), ["b_auto.mp3", "a.mp3", "c.mp3"])
        self.assertEqual(self.room["current_file"], b_auto)
        self.assertEqual(self.room["mix_map"], {})
        self.assertEqual(self.removed, [])
        # 나중에 B' 를 지우면 보관해 둔 원곡도 함께 지운다
        self.host.post(f"/api/remove_from_playlist/{self.code}", json={"path": "b_auto.mp3", "delete_file": True})
        self.assertIn(self.p("b.mp3"), self.removed)

    def test_automix_keeps_original_for_later_reorder(self):
        self.add("a.mp3", "b.mp3")
        self.room["automix_enabled"] = True

        def render(a, b, room_dir, **kw):
            out = Path(b).with_stem(Path(b).stem + "_auto")
            out.write_bytes(b"mix")
            return {"newB": str(out), "t1": 80, "mix_offset": 0, "duration": 95}

        with patch.object(music, "automix_make_next_track", render):
            music.automix_replace_next(self.code, self.p("a.mp3"), self.p("b.mp3"))
        self.assertEqual(self.order(), ["a.mp3", "b_auto.mp3"])
        self.assertEqual(self.room["automix_original"][self.p("b_auto.mp3")]["path"], self.p("b.mp3"))
        self.assertEqual(self.removed, [])                  # 원곡은 지우지 않고 보관
        self.move("b_auto.mp3", 0)
        self.assertEqual(self.order(), ["b.mp3", "a.mp3"])


if __name__ == "__main__":
    unittest.main()
