"""듀엣 곡을 만든 방식 스티커: 곡 정보의 method 값 (실제 다운로드·분리·분석은 하지 않는다)"""
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import app as music
import vocal_tools as vt

ROOT = Path(__file__).resolve().parent.parent
MAIN, SUB = "https://youtu.be/MainSong001", "https://youtu.be/CoverSong01"
EXPECTED = {"duet": "mix", "onebacking": "one_backing", "vocalswap": "swap", "studio": "studio"}


def client_at(ip):
    c = music.app.test_client()
    c.environ_base["REMOTE_ADDR"] = ip
    return c


class MethodBadgeTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.enterContext(patch.object(music, "DATA_DIR", directory.name))
        self.enterContext(patch.object(music, "ROOMS", {}))
        self.enterContext(patch.object(music, "PAGES", {}))
        self.host, self.guest = client_at("10.0.5.1"), client_at("10.0.5.2")
        self.code = self.host.get("/host").location.rsplit("/", 1)[-1]
        self.guest.post("/join", data={"code": self.code})
        self.room_dir = Path(directory.name) / self.code
        self.room_dir.mkdir(exist_ok=True)

        lr = {"kind": "lr", "duration": 200.0, "main_key": "C major", "sub_key": "C major", "lower": "main",
              "pitch_shift": 0, "align": {}}
        vocal = {"duration": 200.0, "same_song": True, "vocal_shift": 0, "main_key": "C major",
                 "sub_key": "C major", "backing_key": "C major", "vocal_key": "C major"}
        studio = {"stems": {}, "pitch_shift": 0, "align": {}, "n_phrases": 3, "duration": 200.0}
        for p in (patch.object(music, "run_async", lambda fn, *a: fn(*a)),
                  patch.object(music, "download_track", self.download),
                  patch.object(music, "remove_files_later"),
                  patch("duet.plan_lr_duet", lambda *a, **k: dict(lr)),
                  patch("duet_studio.build_studio", lambda *a, **k: dict(studio)),
                  patch.object(vt, "separate_song", self.separate),
                  patch.object(vt, "plan_vocal_swap", lambda *a, **k: dict(vocal)),
                  patch.object(vt, "plan_one_backing", lambda *a, **k: dict(vocal))):
            self.enterContext(p)

    def download(self, url, directory, name, **options):
        path = Path(directory) / (name + ".mp3")
        path.write_bytes(b"ID3")
        # 제목에 다른 방식 이름이 들어 있어도 스티커는 제목으로 추측하지 않는다
        return str(path), {"title": "VOCAL SWAP 듀엣 믹스", "artist": "가수 " + url[-2:], "duration": 200, "cover": None}

    def separate(self, *args, **kw):
        stem = self.room_dir / "stem.mp3"
        stem.write_bytes(b"ID3")
        return {"vocals": str(stem), "accomp": str(stem), "cached": False}

    def state(self, who=None):
        return (who or self.guest).get(f"/api/state/{self.code}").get_json()

    def make(self, endpoint):
        before = set(self.state()["playlist"])
        r = self.host.post(f"/api/{endpoint}/{self.code}", json={"main_url": MAIN, "sub_url": SUB})
        self.assertEqual(r.status_code, 200)
        [name] = set(self.state()["playlist"]) - before
        return name

    def song(self):
        before = set(self.state()["playlist"])
        self.host.post(f"/api/load/{self.code}", json={"url": MAIN})
        [name] = set(self.state()["playlist"]) - before
        return name

    def test_each_method_is_shared_and_kept_out_of_the_artist_line(self):
        made = {self.make(endpoint): method for endpoint, method in EXPECTED.items()}
        made[self.song()] = None                                 # 일반 곡에는 없음
        for who in (self.host, self.guest):
            meta = self.state(who)["track_meta"]
            self.assertEqual({name: meta[name]["method"] for name in meta}, made)
        for name, method in made.items():
            self.assertEqual(meta[name]["artist"], "가수 01")     # 방식 이름은 스티커에만

    def test_method_survives_reorder_and_automix(self):
        self.song(), self.song()
        made = {self.make(endpoint): method for endpoint, method in EXPECTED.items()}

        def render(a, b, *args, **kwargs):
            out = Path(b).with_stem(Path(b).stem + "_auto")
            out.touch()
            return {"newB": str(out), "duration": 24, "t1": 6, "mix_offset": 0}

        def check():
            meta = self.state()["track_meta"]
            self.assertEqual({n: m["method"] for n, m in meta.items() if m["method"]}, made)
            self.assertEqual(len(meta), 6)
        # 믹스 작업은 방 잠금 안에서 예약되므로 여기서는 예약만 하고 잠금 밖에서 돌린다
        with patch.object(music, "automix_make_next_track", render), patch.object(music, "run_async"):
            def queue(room):
                music.queue_mix(room, room["playlist"][1])
                return {"automix_enabled": True}
            music.mutate_room(self.code, queue)
            music.process_mix_queue(self.code)
            self.assertTrue(any(n.endswith("_auto.mp3") for n in self.state()["playlist"]))
            check()
            for _ in range(5):                                   # 첫 곡을 끝으로, 나머지도 한 바퀴
                name = self.state()["playlist"][0]
                r = self.host.post(f"/api/move/{self.code}", json={"path": name, "index": 5})
                self.assertEqual(r.status_code, 200)
                check()
        self.assertFalse(any(n.endswith("_auto.mp3") for n in self.state()["playlist"]))

    def test_names_match_the_make_screen(self):
        script = (ROOT / "static" / "room.js").read_text(encoding="utf-8")
        names = dict(re.findall(r'(\w+): "([^"]+)"', re.search(r"METHOD_NAMES = \{(.+?)\}", script)[1]))
        self.assertEqual(set(names), set(EXPECTED.values()))
        panel = (ROOT / "templates" / "duet_panel.html").read_text(encoding="utf-8")
        self.assertEqual(set(names.values()), set(re.findall(r'make-head"><strong>([^<]+)', panel)))


if __name__ == "__main__":
    unittest.main()
