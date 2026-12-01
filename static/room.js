// === 공용 DOM ===
const seekBar       = document.getElementById("seekBar");
const playPauseBtn  = document.getElementById("playPauseBtn");
const muteBtn       = document.getElementById("muteBtn");
const volumeBar     = document.getElementById("volumeBar");
const loadBtn       = document.getElementById("loadBtn");
const automixBtn    = document.getElementById("automixBtn");
const playlistEl    = document.getElementById("playlist");
const loadingLabel  = document.getElementById("loadingLabel");
const duetBtn       = document.getElementById("duetBtn");
const duetRawBtn    = document.getElementById("duetRawBtn");
const duetStatusEl  = document.getElementById("duetStatus");

const currentTimeLabel = document.getElementById("currentTimeLabel");
const durationLabel    = document.getElementById("durationLabel");

let lastState       = null;
let lastCurrentFile = null;

// 게스트 드리프트 허용치(초): 이보다 벌어지면 재동기화
const DRIFT_TOLERANCE = 1.0;

// === AudioContext 기반 재생 ===
let audioCtx    = null;
let masterGain  = null;

// 파일 이름 -> AudioBuffer
const bufferCache = new Map();

// 현재 재생 정보
let currentPath   = null;
let currentBuffer = null;
let currentSource = null;
let isPlaying     = false;
let startTime     = 0;      // audioCtx.currentTime 기준
let startOffset   = 0;      // 트랙 내 offset(초)

// 트랙 전환(오토믹스/자연 종료) 진행 중 여부: 중복 전환 방지
let switching = false;

// 볼륨/뮤트 상태
let volumeValue = 1.0;
let muted       = false;

// === ROLE별 UI 제어 ===
if (ROLE === "guest") {
    if (playPauseBtn) playPauseBtn.disabled = true;
    if (seekBar)      seekBar.disabled      = true;
}

// === AudioContext 초기화 (첫 클릭 시) ===
function ensureAudioContext() {
    if (!audioCtx) {
        const AC = window.AudioContext || window.webkitAudioContext;
        audioCtx = new AC();
        masterGain = audioCtx.createGain();
        masterGain.gain.value = volumeValue;
        masterGain.connect(audioCtx.destination);
    } else if (audioCtx.state === "suspended") {
        audioCtx.resume();
    }
}

// 한 번이라도 클릭해야 AudioContext 사용 가능 (호스트/게스트 공통)
document.body.addEventListener("click", () => {
    ensureAudioContext();
}, { once: true });

function formatTime(t) {
    if (!t || isNaN(t)) t = 0;
    t = Math.floor(t);
    return `${Math.floor(t / 60)}:${("0" + (t % 60)).slice(-2)}`;
}

let lastPlaylistKey = null;

function updatePlaylistView(state) {
    if (!playlistEl || !state.playlist) return;

    const list    = state.playlist;
    const current = state.current_file;

    // 0.5초마다 다시 그리면 삭제 버튼 클릭이 씹힐 수 있어 바뀌었을 때만 갱신
    const key = JSON.stringify([list, current]);
    if (key === lastPlaylistKey) return;
    lastPlaylistKey = key;

    playlistEl.innerHTML = "";
    list.forEach(path => {
        const li   = document.createElement("li");
        const name = path.split(/[\\/]/).pop();

        const label = document.createElement("span");
        label.className   = "track-name";
        label.textContent = Studio.isStudioPath(name) ? `🎧 ${name}` : name;
        li.appendChild(label);

        if (current && current === path) {
            li.classList.add("current");
        }

        if (ROLE === "host") {
            const del = document.createElement("button");
            del.className   = "track-delete";
            del.textContent = "✕";
            del.title       = "플레이리스트에서 삭제";
            del.onclick = (e) => {
                e.stopPropagation();
                deleteTrack(name, del);
            };
            li.appendChild(del);
        }
        playlistEl.appendChild(li);
    });
}

// === 플레이리스트 곡 삭제 (호스트만) ===
async function deleteTrack(name, btn) {
    if (ROLE !== "host") return;
    if (btn) btn.disabled = true;

    const wasCurrent = (name === currentPath);
    if (wasCurrent) {
        // 전환 중 표시: 오토믹스 전환/자연 종료 처리와 겹치지 않게
        switching = true;
        stopCurrentSource();
        isPlaying = false;
    }

    try {
        const r = await fetch(`/api/remove_from_playlist/${ROOM_CODE}`, {
            method: "POST",
            headers: {"Content-Type": "application/json"},
            credentials: "include",
            body: JSON.stringify({ path: name, delete_file: true })
        });
        const res = await r.json();
        if (res.error) {
            console.error(res.error);
            if (btn) btn.disabled = false;
            return;
        }
        bufferCache.delete(name);

        if (wasCurrent) {
            // 서버가 정한 다음 곡(없으면 첫 곡에서 정지)으로 이동
            const s = await (await fetch(`/api/state/${ROOM_CODE}`, { credentials: "include" })).json();
            lastState = s;
            if (s.current_file) {
                await setTrack(s.current_file, 0, s.is_playing);
                sendState({ current_file: s.current_file, position: 0, is_playing: s.is_playing });
            } else {
                currentPath   = null;
                currentBuffer = null;
                startOffset   = 0;
            }
        }
    } catch (e) {
        console.error(e);
        if (btn) btn.disabled = false;
    } finally {
        if (wasCurrent) switching = false;
    }
}

// 서버 상태로부터 현재 호스트 재생 위치 추정
function estimateServerPos(s) {
    let pos = s.position || 0;
    if (s.is_playing && s.server_time && s.position_time) {
        pos += Math.max(0, s.server_time - s.position_time);
    }
    return pos;
}

// 현재 로컬 재생 위치(초)
function getLocalCurrentTime() {
    if (!audioCtx || !currentBuffer) return 0;
    if (!isPlaying) return startOffset;

    const elapsed = audioCtx.currentTime - startTime;
    let t = startOffset + elapsed;
    if (t < 0) t = 0;
    if (t > currentBuffer.duration) t = currentBuffer.duration;
    return t;
}

// AudioBuffer 로드
async function loadBuffer(path) {
    if (!path) return null;
    if (bufferCache.has(path)) {
        return bufferCache.get(path);
    }
    ensureAudioContext();
    if (Studio.isStudioPath(path)) {
        const track = await Studio.load(path);   // { isDuet, duration, buffers, manifest }
        bufferCache.set(path, track);
        return track;
    }
    const url  = `/stream/${ROOM_CODE}?file=${encodeURIComponent(path)}`;
    const resp = await fetch(url, { credentials: "include" });
    const arrayBuf = await resp.arrayBuffer();
    const buf      = await audioCtx.decodeAudioData(arrayBuf);
    bufferCache.set(path, buf);
    return buf;
}

// 현재 소스 정지
function stopCurrentSource() {
    Studio.stop();
    if (currentSource) {
        const src = currentSource;
        currentSource = null;   // onended 핸들러가 "이미 교체된 소스"로 인식하게 먼저 비움
        try {
            src.stop();
        } catch (e) {}
    }
}

// 새 소스 시작
function startSource(offset = 0) {
    if (!audioCtx || !currentBuffer) return;
    stopCurrentSource();

    startOffset = Math.max(0, Math.min(offset, currentBuffer.duration));
    startTime   = audioCtx.currentTime;

    let src;
    if (currentBuffer.isDuet) {
        src = Studio.start(currentBuffer, startTime, startOffset);
    } else {
        src = audioCtx.createBufferSource();
        src.buffer = currentBuffer;
        src.connect(masterGain);
        src.start(startTime, startOffset);
    }
    src.onended = () => {
        // 수동 정지/교체된 소스의 ended 이벤트는 무시 (현재 소스만 자연 종료로 처리)
        if (src !== currentSource) return;
        currentSource = null;
        handleEnded();
    };

    currentSource = src;
    isPlaying     = true;
}

// 트랙 변경 (서버 state를 따라감)
async function setTrack(path, position = 0, autoPlay = true, force = false) {
    if (!path) return;
    ensureAudioContext();

    // 기존 소스 반드시 정지
    stopCurrentSource();

    let buf = null;

    try {
        buf = await loadBuffer(path);
    } catch (e) {
        console.error("loadBuffer error:", e);
        return;
    }

    currentPath   = path;
    currentBuffer = buf;

    const clampedPos = Math.max(0, Math.min(position, currentBuffer.duration));

    if (autoPlay) {
        startSource(clampedPos);
    } else {
        startOffset = clampedPos;
        isPlaying   = false;
    }
}

// 호스트 → 서버로 상태 전송
function sendState(obj) {
    if (ROLE !== "host") return;
    fetch(`/api/set_state/${ROOM_CODE}`, {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        credentials: "include",
        body: JSON.stringify(obj)
    }).catch(console.error);
}

// === 플레이리스트에서 곡 제거 (서버 호출) ===
function removeFinishedTrack(path) {
    fetch(`/api/remove_from_playlist/${ROOM_CODE}`, {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        credentials: "include",
        body: JSON.stringify({ path })
    }).catch(console.error);
}

// === 자연 종료 시 처리 ===
async function handleEnded() {
    if (ROLE !== "host") {
        isPlaying = false;
        return;
    }
    if (!lastState || !lastState.playlist || !currentPath) return;
    if (switching) return;

    const endedPath = currentPath;
    const list      = lastState.playlist;

    const idx = list.indexOf(endedPath);
    if (idx < 0) return;

    const nextPath = list[idx + 1];

    // 먼저 endedPath 삭제
    removeFinishedTrack(endedPath);

    if (!nextPath) {
        // 마지막 곡
        isPlaying = false;
        sendState({
            position: currentBuffer ? currentBuffer.duration : 0,
            is_playing: false
        });
        return;
    }

    // 다음곡 재생
    switching = true;
    try {
        await setTrack(nextPath, 0, true, true);
        sendState({
            current_file: nextPath,
            position: 0,
            is_playing: true
        });
    } finally {
        switching = false;
    }
}

// === 상태 폴링 ===
async function refreshState() {
    let s = null;
    try {
        const r = await fetch(`/api/state/${ROOM_CODE}`, { credentials: "include" });
        s = await r.json();
        if (s.error) {
            console.error(s.error);
            setTimeout(refreshState, 800);
            return;
        }
        lastState = s;

        // 로딩 UI
        if (s.is_loading) {
            if (loadBtn)    loadBtn.disabled    = true;
            if (automixBtn) automixBtn.disabled = true;
            loadingLabel.style.display = "block";
        } else {
            if (loadBtn && ROLE === "host")    loadBtn.disabled    = false;
            if (automixBtn && ROLE === "host") automixBtn.disabled = false;
            loadingLabel.style.display = "none";
        }

        // 듀엣 스튜디오 설정 (게스트도 같은 설정으로 믹스)
        Studio.onState(s);
        if (ROLE === "host") Studio.setBusy(!!s.is_loading);

        // 듀엣 믹스 UI
        if (duetBtn && ROLE === "host") {
            duetBtn.disabled = !!s.is_loading;
            if (duetRawBtn) duetRawBtn.disabled = !!s.is_loading;
            duetStatusEl.textContent = s.duet_status || "";
        }

        // 플레이리스트 UI
        updatePlaylistView(s);

        // 오토믹스 버튼
        if (automixBtn && ROLE === "host") {
            automixBtn.textContent = s.automix_enabled ? "AUTOMIX ON" : "AUTOMIX OFF";
        }

        // 호스트가 마지막으로 보고한 위치 + 그 뒤 경과 시간 = 지금 호스트 위치 추정치
        const expectedPos = estimateServerPos(s);

        // 트랙 변경 감지 (게스트)
        if (s.current_file && s.current_file !== lastCurrentFile) {
            lastCurrentFile = s.current_file;

            if (ROLE === "guest") {
                await setTrack(s.current_file, expectedPos, s.is_playing);
            }
        } else if (s.current_file && ROLE === "guest") {
            if (!currentBuffer || currentPath !== s.current_file) {
                await setTrack(s.current_file, expectedPos, s.is_playing);
            } else {
                const localPos = getLocalCurrentTime();

                if (s.is_playing && !isPlaying) {
                    startSource(expectedPos);
                } else if (!s.is_playing && isPlaying) {
                    stopCurrentSource();
                    startOffset = s.position || 0;
                    isPlaying   = false;
                } else if (s.is_playing && Math.abs(localPos - expectedPos) > DRIFT_TOLERANCE) {
                    // seek 또는 누적 드리프트
                    startSource(expectedPos);
                } else if (!s.is_playing && Math.abs(startOffset - (s.position || 0)) > 0.05) {
                    // 일시정지 중 seek
                    startOffset = s.position || 0;
                }
            }
        } else if (!s.current_file && ROLE === "guest" && currentBuffer) {
            // 플레이리스트가 비었음
            stopCurrentSource();
            isPlaying       = false;
            lastCurrentFile = null;
            currentPath     = null;
            currentBuffer   = null;
            startOffset     = 0;
        }

        // 다음 트랙 미리 디코드 (1곡 ahead)
        if (s.playlist && s.current_file) {
            const idx  = s.playlist.indexOf(s.current_file);
            const next = s.playlist[idx + 1];
            if (next && !bufferCache.has(next)) {
                loadBuffer(next).catch(() => {});
            }
        }
    } catch (e) {
        console.error(e);
    }

    setTimeout(refreshState, 500);
}
refreshState();

// === 시간/시크 UI & 호스트 위치 전송 ===
let lastSyncSent = 0;
function uiLoop() {
    const t   = getLocalCurrentTime();
    const dur = currentBuffer ? currentBuffer.duration : 0;

    if (!isNaN(dur)) {
        seekBar.max   = dur || 0;
        seekBar.value = Math.min(t, dur) || 0;
    }
    currentTimeLabel.innerText = formatTime(t);
    durationLabel.innerText    = formatTime(dur);

    // 스튜디오 듀엣: 현재 위치·설정에 맞춰 좌우/볼륨 갱신 (호스트·게스트 동일 계산)
    if (currentBuffer && currentBuffer.isDuet && lastState && lastState.current_file) {
        Studio.tick(currentBuffer, t, isPlaying);
    } else {
        Studio.hideMeter();
    }

    // 1) 파일별 오토믹스 자동 전환 (mix_map 사용)
    if (ROLE === "host" && lastState && lastState.mix_map && currentPath) {
        const m = lastState.mix_map[currentPath];
        if (m && m.next && isPlaying && !switching && t >= m.t1) {
            const endedPath = currentPath;
            const nextFile  = m.next;
            const offset    = m.offset || 0;

            // 매 프레임 다시 들어오지 않도록 잠금
            switching = true;

            // 지난 곡 제거
            removeFinishedTrack(endedPath);

            // 다음 믹스된 곡으로 전환 후 서버 상태 업데이트
            setTrack(nextFile, offset, true, true)
                .then(() => sendState({
                    current_file: nextFile,
                    position: offset,
                    is_playing: true
                }))
                .finally(() => { switching = false; });
        }
    }

    // 2) 호스트 위치 동기화 (서버로 position 전송)
    if (ROLE === "host" && audioCtx && isPlaying && lastState && !switching) {
        const now = Date.now();
        if (now - lastSyncSent > 500) {
            lastSyncSent = now;
            sendState({
                position: getLocalCurrentTime(),
                is_playing: true
            });
        }
    }

    requestAnimationFrame(uiLoop);
}
requestAnimationFrame(uiLoop);

// === 재생/일시정지 버튼 (호스트만) ===
if (playPauseBtn) {
    playPauseBtn.onclick = async function () {
        if (ROLE !== "host") return;
        ensureAudioContext();
        if (!lastState || !lastState.current_file) return;

        if (!currentBuffer) {
            await setTrack(lastState.current_file, lastState.position || 0, false);
        }

        if (!isPlaying) {
            startSource(startOffset);
            sendState({
                position: getLocalCurrentTime(),
                is_playing: true
            });
        } else {
            const pos = getLocalCurrentTime();
            stopCurrentSource();
            startOffset = pos;
            isPlaying   = false;
            sendState({
                position: pos,
                is_playing: false
            });
        }
    };
}

// === SEEK (호스트만) ===
seekBar.oninput = function () {
    if (ROLE !== "host") return;
    if (!currentBuffer)  return;

    const t = Number(seekBar.value);
    const clamped = Math.max(0, Math.min(t, currentBuffer.duration));
    startOffset   = clamped;

    if (isPlaying) {
        startSource(clamped);
    }

    sendState({
        position: clamped,
        is_playing: isPlaying
    });
};

// === 볼륨/뮤트 (호스트/게스트 공통, 로컬 볼륨) ===
volumeBar.oninput = function () {
    volumeValue = Number(volumeBar.value);
    if (masterGain) {
        masterGain.gain.value = muted ? 0 : volumeValue;
    }
    if (volumeValue === 0) {
        muted = true;
        muteBtn.textContent = "🔇";
    } else {
        muted = false;
        muteBtn.textContent = "🔊";
    }
};

muteBtn.onclick = function () {
    muted = !muted;
    if (masterGain) {
        masterGain.gain.value = muted ? 0 : volumeValue;
    }
    if (muted) {
        muteBtn.textContent = "🔇";
        volumeBar.value     = 0;
    } else {
        muteBtn.textContent = "🔊";
        if (volumeValue === 0) {
            volumeValue      = 0.5;
            volumeBar.value  = 0.5;
            if (masterGain) masterGain.gain.value = volumeValue;
        } else {
            volumeBar.value = volumeValue;
        }
    }
};

// === LOAD 버튼 (호스트만) ===
if (loadBtn) {
    loadBtn.onclick = function () {
        if (ROLE !== "host") return;
        const urlInput = document.getElementById("url");
        if (!urlInput) return;
        const url = urlInput.value.trim();
        if (!url) return;

        fetch(`/api/load/${ROOM_CODE}`, {
            method: "POST",
            headers: {"Content-Type": "application/json"},
            credentials: "include",
            body: JSON.stringify({ url })
        }).catch(console.error);
    };
}

// === 오토믹스 토글 버튼 (호스트만) ===
if (automixBtn) {
    automixBtn.onclick = function () {
        if (ROLE !== "host") return;
        fetch(`/api/automix/${ROOM_CODE}`, {
            method: "POST",
            credentials: "include"
        })
            .then(r => r.json())
            .then(res => {
                automixBtn.textContent = res.automix_enabled ? "AUTOMIX ON" : "AUTOMIX OFF";
            })
            .catch(console.error);
    };
}

// === 듀엣 믹스 버튼 (호스트만) ===
// 키 맞춤: 낮은 곡을 높은 곡 키로 / 원키: 두 곡 원래 키 그대로 (가사 타이밍 정렬은 둘 다 동일)
function setDuetButtonsDisabled(v) {
    if (duetBtn)    duetBtn.disabled    = v;
    if (duetRawBtn) duetRawBtn.disabled = v;
}

function requestDuet(matchKey) {
    if (ROLE !== "host") return;
    const mainUrl = document.getElementById("duetMainUrl").value.trim();
    const subUrl  = document.getElementById("duetSubUrl").value.trim();
    if (!mainUrl || !subUrl) {
        duetStatusEl.textContent = "메인/서브 URL을 모두 입력하세요";
        return;
    }
    setDuetButtonsDisabled(true);
    duetStatusEl.textContent = "요청 중...";
    fetch(`/api/duet/${ROOM_CODE}`, {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        credentials: "include",
        body: JSON.stringify({ main_url: mainUrl, sub_url: subUrl, match_key: matchKey })
    })
        .then(r => r.json())
        .then(res => {
            if (res.error) {
                duetStatusEl.textContent = res.error;
                setDuetButtonsDisabled(false);
            }
        })
        .catch(e => {
            console.error(e);
            setDuetButtonsDisabled(false);
        });
}

if (duetBtn)    duetBtn.onclick    = () => requestDuet(true);
if (duetRawBtn) duetRawBtn.onclick = () => requestDuet(false);
