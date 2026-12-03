# MusicShareV3
다른 사람과 유튜브 음악을 공유해서 들을 수 있는 웹 프로젝트

호스트가 곡을 추가하면 같은 방의 게스트가 재생 위치와 플레이리스트를 공유합니다. 호스트 화면의 **듀엣 스튜디오**에서 좌우 스테레오 MP3를 만들거나, 두 트랙과 화음을 재생하면서 실시간으로 믹스할 수 있습니다.

## 로컬 실행

Python 3.12 환경에서 `requirements.txt`와 `requirements-duet.txt`를 설치합니다. YouTube 오디오 변환에는 FFmpeg와 ffprobe를 사용합니다. Windows에서는 두 실행 파일을 PATH 또는 가상 환경의 `Scripts` 폴더에 둘 수 있습니다. YouTube용 JavaScript 런타임으로 Node.js 또는 Deno를 사용합니다.

프로젝트 폴더에서 다음 명령으로 로컬 서버를 시작합니다.

```powershell
.\.venv\Scripts\python.exe -m flask --app app run --host 127.0.0.1 --port 60000
```

[로컬 플레이어 열기](http://127.0.0.1:60000). 같은 컴퓨터에서 게스트를 확인하려면 시크릿 창에 방 코드를 입력합니다. 방 상태는 서버를 실행하는 동안 유지됩니다.
