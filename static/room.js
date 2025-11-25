const player = document.getElementById("player");
const seekBar = document.getElementById("seekBar");
const playPauseBtn = document.getElementById("playPauseBtn");
const muteBtn = document.getElementById("muteBtn");
const volumeBar = document.getElementById("volumeBar");
const loadBtn = document.getElementById("loadBtn");
const automixBtn = document.getElementById("automixBtn");
const playlistEl = document.getElementById("playlist");
const loadingLabel = document.getElementById("loadingLabel");

let lastState = null;
let lastVersion = null;

// 게스트는 UI 컨트롤 완전 비활성화
if (ROLE === "guest") {
    if (playPauseBtn) playPauseBtn.disabled = true;
    if (seekBar) seekBar.disabled = true;
}


// 게스트 autoplay 허용을 위한 클릭
document.body.addEventListener("click", () => {
    if (ROLE === "guest") {
        player.play().catch(() => {});
    }
}, { once: true });

function formatTime(t) {
    if (!t || isNaN(t)) t = 0;
    t = Math.floor(t);
    return `${Math.floor(t / 60)}:${("0" + (t % 60)).slice(-2)}`;
}

function updateTimeLabels() {
    document.getElementById("currentTimeLabel").innerText = formatTime(player.currentTime);
    document.getElementById("durationLabel").innerText = formatTime(player.duration);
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

function preloadNextFile(list, current) {
    if (!list || list.length === 0) return;
    const idx = list.indexOf(current);
    if (idx < 0) return;

    const next = list[idx + 1];
    if (!next) return;

    // 프리로드용 오디오 인스턴스
    preloadAudio = new Audio();
    preloadAudio.preload = "auto";
    preloadAudio.src = `/stream/${ROOM_CODE}?v=preload&file=${encodeURIComponent(next)}`;

    // 네트워크 부하 줄이기 위해 볼륨 0
    preloadAudio.volume = 0.0;

    // 일부 브라우저는 play() 해야 decode됨 → mute 후 1ms짜리 자동재생
    preloadAudio.muted = true;

    preloadAudio.play().then(() => {
        // decode 완료 → 바로 정지
        preloadAudio.pause();
        preloadAudio.currentTime = 0;
    }).catch(() => {
        // autoplay 정책 때문에 play가 막히면 그래도 자동 preload 는 실행됨
    });
}


async function refreshState() {
    try {
        const r = await fetch(`/api/state/${ROOM_CODE}`, { credentials: "include" });
        const s = await r.json();
        if (s.error) {
            console.error(s.error);
            setTimeout(refreshState, 800);
            return;
        }
        lastState = s;

        // 로딩 상태 UI
        if (s.is_loading) {
            if (loadBtn) loadBtn.disabled = true;
            if (automixBtn) automixBtn.disabled = true;
            loadingLabel.style.display = "block";
        } else {
            if (loadBtn && ROLE === "host") loadBtn.disabled = false;
            if (automixBtn && ROLE === "host") automixBtn.disabled = false;
            loadingLabel.style.display = "none";
        }

        // 파일 변경 감지 (version 사용)
        if (s.current_file && lastVersion !== s.version) {
            lastVersion = s.version;
            const src = `/stream/${ROOM_CODE}?v=${s.version}`;
            player.src = src;
            player.load();
            player.currentTime = 0;
            seekBar.value = 0;
            updateTimeLabels();

            // 상태 상 is_playing 이 true이고 호스트라면 자동 재생
            if (ROLE === "host" && s.is_playing) {
                player.play().catch(() => {});
            }
        }

        // 게스트: 재생/정지 따라가기
        if (ROLE === "guest" && s.current_file) {
            if (s.is_playing && player.paused) player.play().catch(() => {});
            if (!s.is_playing && !player.paused) player.pause();

            // 3초 이상 차이나면 동기화
            const diff = Math.abs((player.currentTime || 0) - (s.position || 0));
            if (diff > 3) {
                player.currentTime = s.position || 0;
            }
        }

        // 타임/슬라이더 UI
        if (!isNaN(player.duration) && player.duration > 0) {
            seekBar.max = player.duration;
        }
        seekBar.value = player.currentTime || 0;
        updateTimeLabels();

        // 플레이리스트 UI
        updatePlaylistView(s);

        // 오토믹스 버튼 표시
        if (automixBtn && ROLE === "host") {
            automixBtn.textContent = s.automix_enabled ? "AUTOMIX ON" : "AUTOMIX OFF";
        }

        if (s.current_file && s.playlist) {
        preloadNextFile(s.playlist, s.current_file);
        }

    } catch (e) {
        console.error(e);
    }



    setTimeout(refreshState, 500);
}
refreshState();

// 호스트 상태 전송
function sendState(obj) {
    if (ROLE !== "host") return;
    fetch(`/api/set_state/${ROOM_CODE}`, {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        credentials: "include",
        body: JSON.stringify(obj)
    }).catch(console.error);
}

// 재생 위치 업데이트 → 서버로 전송 (호스트만)
player.ontimeupdate = function () {
    if (ROLE !== "host") return;
    sendState({
        position: player.currentTime,
        is_playing: !player.paused
    });
};

player.onplay = function () {
    if (ROLE === "host") {
        sendState({
            position: player.currentTime,
            is_playing: true
        });
    }
};

player.onpause = function () {
    if (ROLE === "host") {
        sendState({
            position: player.currentTime,
            is_playing: false
        });
    }
};

// SEEK: 호스트만
seekBar.oninput = function () {
    if (ROLE !== "host") return;

    const t = Number(seekBar.value);
    player.currentTime = t;
    updateTimeLabels();
    sendState({
        position: t,
        is_playing: !player.paused
    });
};

// 플레이/정지 버튼
if (playPauseBtn) {
    playPauseBtn.onclick = function () {
        if (ROLE !== "host") return;

        if (player.paused) player.play().catch(() => {});
        else player.pause();
    };
}

// 볼륨/뮤트
player.volume = 1.0;

volumeBar.oninput = function () {
    player.volume = Number(volumeBar.value);
    if (player.volume === 0) {
        player.muted = true;
        muteBtn.textContent = "🔇";
    } else {
        player.muted = false;
        muteBtn.textContent = "🔊";
    }
};

muteBtn.onclick = function () {
    player.muted = !player.muted;
    if (player.muted) {
        muteBtn.textContent = "🔇";
        volumeBar.value = 0;
    } else {
        muteBtn.textContent = "🔊";
        if (player.volume === 0) {
            player.volume = 0.5;
            volumeBar.value = 0.5;
        }
    }
};

// LOAD 버튼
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

// 오토믹스 토글 버튼
if (automixBtn) {
    automixBtn.onclick = function () {
        if (ROLE !== "host") return;
        fetch(`/api/automix/${ROOM_CODE}`, {
            method: "POST",
            credentials: "include"
        })
            .then(r => r.json())
            .then(res => {
                if (res.automix_enabled) {
                    automixBtn.textContent = "AUTOMIX ON";
                } else {
                    automixBtn.textContent = "AUTOMIX OFF";
                }
            })
            .catch(console.error);
    };
}

// 트랙 끝났을 때 자동 다음 곡
player.onended = function () {
    if (ROLE !== "host") return;
    if (!lastState || !lastState.playlist) return;

    const list = lastState.playlist;
    const currentPath = lastState.current_file;
    const idx = list.indexOf(currentPath);
    if (idx < 0) return;

    const nextPath = list[idx + 1];
    if (!nextPath) return;

    const currentName = currentPath.split(/[\\/]/).pop();
    const nextName = nextPath.split(/[\\/]/).pop();

    const isCurrentTail = currentName.includes("_2_tail");   // tail 세그먼트
    const isCurrentOriginal = currentName.startsWith("track_"); // 원본(다운로드 그대로)
    const isNextOriginal = nextName.startsWith("track_");       // 다음이 진짜 “새 곡”인지

    if (lastState.automix_enabled && (isCurrentTail || isCurrentOriginal) && isNextOriginal) {
        // 이 경우에만 다음 곡과 자동 믹스
        fetch(`/api/automix_next/${ROOM_CODE}`, {
            method: "POST",
            credentials: "include",
            headers: {"Content-Type": "application/json"},
            body: JSON.stringify({ fileA: currentPath, fileB: nextPath })
        }).catch(console.error);
        return;
    }

    // 그 외(head / mix → tail, mix → tail 등)는 그냥 다음 트랙으로만 넘어감
    fetch(`/api/set_state/${ROOM_CODE}`, {
        method: "POST",
        credentials: "include",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({
            current_file: nextPath,
            position: 0,
            is_playing: true
        })
    }).catch(console.error);
};
