//-----------------------------------------------------
// 전역 변수
//-----------------------------------------------------
const player = document.getElementById("player");
const seekBar = document.getElementById("seekBar");
const playPauseBtn = document.getElementById("playPauseBtn");

let lastState = null;
let lastFileVersion = null;
let lastSeekVersion = null;

// 게스트 자동재생 해결: 클릭 한 번으로 play 허용
document.body.addEventListener("click", () => {
    if (ROLE === "guest") {
        player.play().catch(() => {});
    }
}, { once: true });


//-----------------------------------------------------
// fetch wrapper (호스트만 Authorization 포함)
//-----------------------------------------------------
function authFetch(url, opt = {}) {
    opt.headers = opt.headers || {};
    if (ROLE === "host" && HOST_TOKEN) {
        opt.headers["Authorization"] = "Bearer " + HOST_TOKEN;
    }
    opt.credentials = "include";
    return fetch(url, opt);
}


//-----------------------------------------------------
// UI 업데이트
//-----------------------------------------------------
function format(t) {
    if (!t) t = 0;
    t = Math.floor(t);
    return `${Math.floor(t / 60)}:${("0" + (t % 60)).slice(-2)}`;
}

function updateTimeLabels() {
    document.getElementById("currentTimeLabel").innerText = format(player.currentTime);
    document.getElementById("durationLabel").innerText = format(player.duration);
}


//-----------------------------------------------------
// 주기적 상태 폴링
//-----------------------------------------------------
async function refreshState() {
    try {
        const r = await fetch(`/api/state/${ROOM_CODE}`, {
            credentials: "include"
        });
        const s = await r.json();
        lastState = s;

        //-------------------------------------------------
        // 1) 파일 변경 감지
        //-------------------------------------------------
        if (s.current_file && lastFileVersion !== s.version) {
            lastFileVersion = s.version;
            const src = `/stream/${ROOM_CODE}?v=${s.version}`;
            player.src = src;
            player.load();

            if (ROLE === "guest") {
                player.currentTime = s.position || 0;
                s.is_playing ? player.play() : player.pause();
            }
        }

        //-------------------------------------------------
        // 2) 재생/정지 동기화
        //-------------------------------------------------
        if (ROLE === "guest") {
            if (s.is_playing && player.paused) player.play();
            if (!s.is_playing && !player.paused) player.pause();
        }

        //-------------------------------------------------
        // 3) SEEK 동기화 (seek_version 변화 시)
        //-------------------------------------------------
        if (lastSeekVersion !== s.seek_version) {
            lastSeekVersion = s.seek_version;
            if (ROLE === "guest") {
                player.currentTime = s.position || 0;
                s.is_playing ? player.play() : player.pause();
            }
        }

        //-------------------------------------------------
        // 4) 3초 이상 차이나면 자동 동기화
        //-------------------------------------------------
        if (ROLE === "guest") {
            const diff = Math.abs((player.currentTime || 0) - (s.position || 0));
            if (diff > 3) {
                player.currentTime = s.position || 0;
            }
        }

        //-------------------------------------------------
        // 5) duration/seekBar UI 갱신
        //-------------------------------------------------
        if (!isNaN(player.duration) && player.duration > 0) {
            seekBar.max = player.duration;
        }
        seekBar.value = player.currentTime;
        updateTimeLabels();

    } catch (e) {
        console.error(e);
    }

    setTimeout(refreshState, 500);
}
refreshState();


//-----------------------------------------------------
// 호스트 동작: 상태 전송
//-----------------------------------------------------
function sendState(obj) {
    if (ROLE !== "host") return;

    authFetch(`/api/set_state/${ROOM_CODE}`, {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify(obj)
    }).catch(console.error);
}

player.ontimeupdate = function () {
    if (ROLE !== "host") return;
    sendState({ position: player.currentTime, is_playing: !player.paused });
};

player.onplay = function () {
    if (ROLE === "host") sendState({ position: player.currentTime, is_playing: true });
};

player.onpause = function () {
    if (ROLE === "host") sendState({ position: player.currentTime, is_playing: false });
};

player.onseeked = function () {
    if (ROLE === "host") {
        sendState({ position: player.currentTime, is_playing: !player.paused, seek: true });
    }
};


//-----------------------------------------------------
// UI 버튼 동작
//-----------------------------------------------------
playPauseBtn.onclick = function () {
    if (ROLE === "guest") return;

    if (player.paused) player.play();
    else player.pause();
};

seekBar.oninput = function () {
    if (ROLE === "guest") return;
    player.currentTime = Number(seekBar.value);
    updateTimeLabels();
};


//-----------------------------------------------------
// LOAD / AUTOMIX 버튼
//-----------------------------------------------------
function loadSongUI() {
    if (ROLE !== "host") return;
    const url = document.getElementById("url").value.trim();
    if (!url) return;

    authFetch(`/api/load/${ROOM_CODE}`, {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({ url })
    });
}

function autoMixUI() {
    if (ROLE !== "host") return;
    const url = document.getElementById("url2").value.trim();
    if (!url) return;

    authFetch(`/api/automix/${ROOM_CODE}`, {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify({ url })
    });
}

//-----------------------------------------------------
// 🔊 Volume & Mute Controls (Host + Guest 모두 가능)
//-----------------------------------------------------
const volumeBar = document.getElementById("volumeBar");
const muteBtn   = document.getElementById("muteBtn");

// 초기 설정
player.volume = 1.0;

// 볼륨 슬라이더 변경
volumeBar.oninput = function () {
    player.volume = Number(volumeBar.value);
    if (player.volume === 0) {
        player.muted = true;
        muteBtn.innerText = "🔇";
    } else {
        player.muted = false;
        muteBtn.innerText = "🔊";
    }
};

// 음소거 토글
muteBtn.onclick = function () {
    player.muted = !player.muted;

    if (player.muted) {
        muteBtn.innerText = "🔇";
        volumeBar.value = 0;
    } else {
        muteBtn.innerText = "🔊";
        if (player.volume === 0) {
            player.volume = 0.5;
            volumeBar.value = 0.5;
        }
    }
};
