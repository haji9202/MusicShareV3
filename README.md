# MusicShareV3
다른 사람과 유튜브 음악을 공유해서 들을 수 있는 웹 프로젝트

호스트가 곡을 추가하면 같은 방의 게스트가 재생 위치와 플레이리스트를 공유합니다. 호스트 화면의 **듀엣** 탭에서 같은 노래의 두 버전을 왼쪽/오른쪽으로 듣는 듀엣을 만들 수 있습니다.

- **DUET MIX**: 서버는 원곡 두 개를 받고 키 차이·시간 차이만 계산합니다(4분 곡 기준 몇 초, 보컬 분리 없음). 키 맞춤·시간 정렬·좌우 배치는 각 브라우저가 실시간으로 하므로 서버가 CPU뿐이어도 부담이 적습니다. 키 맞춤(끔 / 일반 / 목소리 톤 유지)은 재생 중에 바꿀 수 있고 게스트도 같이 바뀝니다. **DUET MIX 파일로 저장**은 브라우저에서 WAV 파일을 만듭니다.
- **DUET MIX 보컬 분석**: 소절 번갈아, 높은 목소리, 화음, 성량 맞춤, 코러스 메꾸기는 보컬을 나눠 봐야 하는 기능입니다. DUET MIX를 재생하는 중에 호스트가 하나라도 처음 켜면 서버가 그 곡을 한 번 분석하고(GPU가 있으면 GPU), 그동안 음악은 계속 나옵니다. 끝나면 재생 위치 그대로 적용되고 게스트에게도 같이 적용됩니다. 켜지 않으면 분석하지 않습니다.

브라우저 키 맞춤에는 [Signalsmith Stretch](https://signalsmith-audio.co.uk/code/stretch/) (MIT, `static/vendor/`)를 사용합니다. 여러 구간 예약이 되도록 작은 수정이 들어 있습니다(`static/vendor/SignalsmithStretch.LICENSE.txt` 참고).

## 로컬 실행

Python 3.12 환경에서 `requirements.txt`와 `requirements-duet.txt`를 설치합니다. YouTube 오디오 변환에는 FFmpeg와 ffprobe를 사용합니다. Windows에서는 두 실행 파일을 PATH 또는 가상 환경의 `Scripts` 폴더에 둘 수 있습니다. YouTube용 JavaScript 런타임으로 Node.js 또는 Deno를 사용합니다.

프로젝트 폴더에서 다음 명령으로 로컬 서버를 시작합니다.

```powershell
.\.venv\Scripts\python.exe -m flask --app app run --host 127.0.0.1 --port 60000
```

[로컬 플레이어 열기](http://127.0.0.1:60000). 같은 컴퓨터에서 게스트를 확인하려면 시크릿 창에 방 코드를 입력합니다. 방 상태는 서버를 실행하는 동안 유지됩니다.

테스트:

```powershell
$env:PYTHONPATH='.'; .\.venv\Scripts\python.exe -m unittest discover -s tests
```
