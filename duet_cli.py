"""
듀엣 믹스 실험용 CLI

사용법:
  python duet_cli.py 메인.mp3 서브.mp3 [-o duet.mp3] [--pan 0.8] [--inst-db -18] [--reverb 0.25] [--cpu]

  메인/서브 자리에 유튜브 URL을 넣으면 먼저 다운로드한다.
  메인 = 왼쪽(기준 타임라인), 서브 = 오른쪽.
  목소리가 낮은 쪽은 반주를 --inst-db 만큼 줄이고, 높은 쪽 키로 올린 뒤 리버브를 더한다.
"""
import argparse
import json
import os
import tempfile
import time

from duet import make_duet


def fetch(src, workdir, name):
    if os.path.exists(src):
        return src
    from yt_dlp import YoutubeDL
    opts = {
        "format": "bestaudio/best",
        "outtmpl": os.path.join(workdir, f"{name}.%(ext)s"),
        "quiet": True,
        "noplaylist": True,
        "postprocessors": [{"key": "FFmpegExtractAudio", "preferredcodec": "mp3",
                            "preferredquality": "192"}],
    }
    last = None
    for attempt in range(3):           # 유튜브 403이 간헐적으로 나서 재시도
        try:
            with YoutubeDL(opts) as ydl:
                ydl.extract_info(src, download=True)
            return os.path.join(workdir, f"{name}.mp3")
        except Exception as e:
            last = e
            time.sleep(2)
    raise last


def main():
    p = argparse.ArgumentParser(description="같은 노래 두 버전으로 좌우 듀엣 믹스 만들기")
    p.add_argument("main", help="메인 곡 파일 또는 유튜브 URL (왼쪽)")
    p.add_argument("sub", help="서브 곡 파일 또는 유튜브 URL (오른쪽)")
    p.add_argument("-o", "--out", default="duet.mp3")
    p.add_argument("--pan", type=float, default=0.8, help="좌우 벌림 0~1 (1=완전 분리)")
    p.add_argument("--inst-db", type=float, default=-18.0, help="낮은 쪽 반주 볼륨(dB). -60 이하면 제거")
    p.add_argument("--reverb", type=float, default=0.25, help="낮은 쪽 보컬 리버브 양 0~1")
    p.add_argument("--cpu", action="store_true", help="GPU 대신 CPU 사용")
    args = p.parse_args()

    work = tempfile.mkdtemp(prefix="duet_")
    t0 = time.time()
    main_path = fetch(args.main, work, "main")
    sub_path = fetch(args.sub, work, "sub")
    info = make_duet(main_path, sub_path, args.out, pan_amount=args.pan,
                     low_inst_db=args.inst_db, reverb_wet=args.reverb,
                     device="cpu" if args.cpu else None)
    info["elapsed_sec"] = round(time.time() - t0, 1)
    print(json.dumps(info, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
