// === 공용 DOM ===
const seekBar = document.getElementById("seekBar");
const playPauseBtn = document.getElementById("playPauseBtn");
const muteBtn = document.getElementById("muteBtn");
const volumeBar = document.getElementById("volumeBar");
const loadBtn = document.getElementById("loadBtn");
const automixBtn = document.getElementById("automixBtn");
const playlistEl = document.getElementById("playlist");
const loadingLabel = document.getElementById("loadingLabel");

const currentTimeLabel = document.getElementById("currentTimeLabel");
const durationLabel = document.getElementById("durationLabel");

let lastState = null;
let lastVersion = null;
let lastCurrentFile = null;

// === AudioContext 기반 재생 ===
let audioCtx = null;
let masterGain = null;

// path(서버 파일 경로) -> AudioBuffer
const bufferCache = new Map();

// 현재 재생 정보
let currentPath = null;
let currentBuffer = null;
let currentSource = null;
let isPlaying = false;
let startTime = 0;      // audioCtx.currentTime 기준
let startOffset = 0;    // 트랙 내 offset(초)

let ignoreEnded = false;

// 볼륨/뮤트 상태
let volumeValue = 1.0;
let muted = false;

// === ROLE별 UI 제어 ===
if (ROLE === "guest") {
    if (playPauseBtn) playPauseBtn.disabled = true;
    if (seekBar) seekBar.disabled = true;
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

function updatePlaylistView(state) {
    if (!playlistEl || !state.playlist) return;
    playlistEl.innerHTML = "";

    const list = state.playlist;
    const current = state.current_file;

    list.forEach(path => {
        const li = document.createElement("li");
        const name = path.split(/[\\/]/).pop();
        li.textContent = name;
        if (current && current === path) {
            li.classList.add("current");
        }
        playlistEl.appendChild(li);
    });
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
    const url = `/stream/${ROOM_CODE}?file=${encodeURIComponent(path)}`;
    const resp = await fetch(url, { credentials: "include" });
    const arrayBuf = await resp.arrayBuffer();
    const buf = await audioCtx.decodeAudioData(arrayBuf);
    bufferCache.set(path, buf);
    return buf;
}

// 현재 소스 정지
function stopCurrentSource() {
    if (currentSource) {
        ignoreEnded = true;
        try {
            currentSource.stop();
        } catch (e) {}
        currentSource = null;
    }
}

// 새 소스 시작
function startSource(offset = 0) {
    if (!audioCtx || !currentBuffer) return;
    stopCurrentSource();

    const src = audioCtx.createBufferSource();
    src.buffer = currentBuffer;
    src.connect(masterGain);
    src.onended = () => {
        if (ignoreEnded) {
            ignoreEnded = false;
            return;
        }
        handleEnded();
    };

    startOffset = Math.max(0, Math.min(offset, currentBuffer.duration));
    startTime = audioCtx.currentTime;
    src.start(startTime, startOffset);
    currentSource = src;
    isPlaying = true;
}

// // 트랙 변경 (서버 state를 따라감)
// async function setTrack(path, position = 0, autoPlay = true, force = false) {
//     if (!path) return;
//     ensureAudioContext();
//
//     let buf = null;
//
//     try {
//         buf = await loadBuffer(path);
//     } catch (e) {
//         console.error("loadBuffer error:", e);
//         return;
//     }
//
//     // 경합 조건 방지:
//     // force=false이면 기존 로직 적용,
//     // force=true이면 lastState와 무관하게 무조건 로딩
//     if (!force && lastState && lastState.current_file !== path) {
//         // 로딩 도중 서버 state가 바뀐 경우 -> skip
//         return;
//     }
//
//     // 실제 트랙 교체 수행
//     currentPath = path;
//     currentBuffer = buf;
//
//     // 재생 여부에 따라 동작
//     const clampedPos = Math.max(0, Math.min(position, currentBuffer.duration));
//
//     if (autoPlay) {
//         // 기존 소스 정지 후 새로 시작
//         startSource(clampedPos);
//     } else {
//         // 재생하지 않고 위치만 설정
//         stopCurrentSource();
//         startOffset = clampedPos;
//         isPlaying = false;
//     }
// }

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

    currentPath = path;
    currentBuffer = buf;

    const clampedPos = Math.max(0, Math.min(position, currentBuffer.duration));

    if (autoPlay) {
        startSource(clampedPos);
    } else {
        startOffset = clampedPos;
        isPlaying = false;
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
            if (loadBtn) loadBtn.disabled = true;
            if (automixBtn) automixBtn.disabled = true;
            loadingLabel.style.display = "block";
        } else {
            if (loadBtn && ROLE === "host") loadBtn.disabled = false;
            if (automixBtn && ROLE === "host") automixBtn.disabled = false;
            loadingLabel.style.display = "none";
        }

        // 플레이리스트 UI
        updatePlaylistView(s);

        // 오토믹스 버튼
        if (automixBtn && ROLE === "host") {
            automixBtn.textContent = s.automix_enabled ? "AUTOMIX ON" : "AUTOMIX OFF";
        }

        // 트랙 변경 감지
        if (s.current_file && s.current_file !== lastCurrentFile) {
            lastCurrentFile = s.current_file;

            // ★ 게스트만 서버 state를 그대로 따른다.
            if (ROLE === "guest") {
                await setTrack(s.current_file, s.position || 0, s.is_playing);
            }
        } else if (s.current_file && ROLE === "guest") {
            // 게스트: 같은 트랙이면 위치/재생 상태를 따라감
            if (!currentBuffer) {
                await setTrack(s.current_file, s.position || 0, s.is_playing);
            } else {
                const serverPos = s.position || 0;
                const localPos = getLocalCurrentTime();
                const diff = Math.abs(localPos - serverPos);

                if (s.is_playing && !isPlaying) {
                    startSource(serverPos);
                } else if (!s.is_playing && isPlaying) {
                    const pos = getLocalCurrentTime();
                    stopCurrentSource();
                    startOffset = pos;
                    isPlaying = false;
                } else if (diff > 0.5) {
                    startSource(serverPos);
                }
            }
        }


        // 다음 트랙 미리 디코드 (1곡 ahead)
        if (s.playlist && s.current_file) {
            const idx = s.playlist.indexOf(s.current_file);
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
    const t = getLocalCurrentTime();
    const dur = currentBuffer ? currentBuffer.duration : 0;

    if (!isNaN(dur)) {
        seekBar.max = dur || 0;
        seekBar.value = Math.min(t, dur) || 0;
    }
    currentTimeLabel.innerText = formatTime(t);
    durationLabel.innerText = formatTime(dur);

    //
    // ================================================
    // 1) 원본 → MIX 자동 전환 (t >= mix_trigger_time)
    // ================================================
    //
    if (
        ROLE === "host" &&
        lastState &&
        lastState.pending_mix &&
        lastState.pending_from &&
        typeof lastState.mix_trigger_time === "number"
    ) {
        if (
            currentPath === lastState.pending_from &&
            t >= lastState.mix_trigger_time
        ) {
            const mixPath = lastState.pending_mix;

            setTrack(mixPath, 0, true, true);

            sendState({
                current_file: mixPath,
                position: 0,
                is_playing: true,
                // pending 유지 (mix → 원본2 단계에서 사용)
            });
        }
    }

    //
    // ================================================
    // 2) MIX → 원본2(t2+overlap) 자동 전환
    // ================================================
    //
    if (
        ROLE === "host" &&
        lastState &&
        lastState.pending_mix &&
        lastState.pending_tail_target &&
        typeof lastState.pending_tail_offset === "number"
    ) {
        if (currentPath === lastState.pending_mix && currentBuffer) {

            const mixDuration = currentBuffer.duration;
            const tNow = t;

            if (tNow >= mixDuration * 0.95) {

                const nextFile = lastState.pending_tail_target;
                const offset   = lastState.pending_tail_offset;

                setTrack(nextFile, offset, true, true);

                sendState({
                    current_file: nextFile,
                    position: offset,
                    is_playing: true,
                    pending_mix: null,
                    pending_from: null,
                    mix_trigger_time: null,
                    pending_tail_target: null,
                    pending_tail_offset: null
                });
            }
        }
    }

    //
    // ================================================
    // 3) 호스트 위치 동기화 (서버로 position 전송)
    // ================================================
    //
    if (ROLE === "host" && audioCtx && isPlaying && lastState) {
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
            isPlaying = false;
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
    if (!currentBuffer) return;

    const t = Number(seekBar.value);
    const clamped = Math.max(0, Math.min(t, currentBuffer.duration));
    startOffset = clamped;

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
        volumeBar.value = 0;
    } else {
        muteBtn.textContent = "🔊";
        if (volumeValue === 0) {
            volumeValue = 0.5;
            volumeBar.value = 0.5;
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

async function handleEnded() {
    if (ROLE !== "host") return;
    if (!lastState || !lastState.playlist || !currentPath) return;

    const list = lastState.playlist;
    const idx = list.indexOf(currentPath);
    if (idx < 0) return;

    const nextPath = list[idx + 1];
    if (!nextPath) {
        isPlaying = false;
        sendState({
            position: currentBuffer ? currentBuffer.duration : 0,
            is_playing: false
        });
        return;
    }

    await setTrack(nextPath, 0, true, true);
    sendState({
        current_file: nextPath,
        position: 0,
        is_playing: true
    });
}

