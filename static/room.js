// === DOM ===
const seekBar          = document.getElementById("seekBar");
const progressFill     = document.getElementById("progressFill");
const playPauseBtn     = document.getElementById("playPauseBtn");
const iconPlay         = document.getElementById("iconPlay");
const iconPause        = document.getElementById("iconPause");
const prevBtn          = document.getElementById("prevBtn");
const nextBtn          = document.getElementById("nextBtn");
const muteBtn          = document.getElementById("muteBtn");
const iconVol          = document.getElementById("iconVol");
const iconMute         = document.getElementById("iconMute");
const volumeBar        = document.getElementById("volumeBar");
const loadBtn          = document.getElementById("loadBtn");
const automixBtn       = document.getElementById("automixBtn");
const playlistEl       = document.getElementById("playlist");
const playlistStatusEl = document.getElementById("playlistStatus");
const trackCountEl     = document.getElementById("trackCount");
const loadingOverlay   = document.getElementById("loadingOverlay");
const clickHint        = document.getElementById("clickHint");

const albumArtEl       = document.getElementById("albumArt");
const trackTitleEl     = document.getElementById("trackTitle");
const trackArtistEl    = document.getElementById("trackArtist");
const currentTimeLabel = document.getElementById("currentTimeLabel");
const durationLabel    = document.getElementById("durationLabel");

const bgGradient       = document.getElementById("bgGradient");
const bgGradientNext   = document.getElementById("bgGradientNext");

let lastState       = null;
let readVersion     = 0;
let changingPlayback = false;
let seeking = false;
let lastPositionTime = null;
const DRIFT_TOLERANCE = 0.8;
const loadError = document.getElementById("loadError");
const duetStatus = document.getElementById("duetStatus");

// === AudioContext-based playback ===
let audioCtx    = null;
let masterGain  = null;

const bufferCache = new Map();

let currentPath   = null;
let currentBuffer = null;
let currentSource = null;
let isPlaying     = false;
let startTime     = 0;
let startOffset   = 0;

let volumeValue = 1.0;
let muted       = false;

// === Dynamic gradient colors ===
let currentArtwork = null;
let lastPlaylistKey = null;
let playlistDrag = null;   // 드래그 중에는 폴링으로 목록을 다시 그리지 않는다
const placeholder = albumArtEl.firstElementChild.cloneNode(true);

// === ROLE-based UI ===
if (ROLE === "guest") {
    if (playPauseBtn) playPauseBtn.disabled = true;
    if (seekBar)      seekBar.disabled      = true;
    if (prevBtn)      prevBtn.disabled      = true;
    if (nextBtn)      nextBtn.disabled      = true;
}

// === AudioContext init ===
async function enableAudio() {
    if (!audioCtx) {
        const AC = window.AudioContext || window.webkitAudioContext;
        audioCtx = new AC();
        masterGain = audioCtx.createGain();
        masterGain.gain.value = muted ? 0 : volumeValue;
        masterGain.connect(audioCtx.destination);
    }
    if (audioCtx.state === "suspended") await audioCtx.resume();
    clickHint.style.display = "none";
    await refreshState();
}

// Dismiss click hint and init audio
clickHint.addEventListener("click", () => enableAudio().catch(showError));

function formatTime(t) {
    if (!t || isNaN(t)) t = 0;
    t = Math.floor(t);
    return `${Math.floor(t / 60)}:${("0" + (t % 60)).slice(-2)}`;
}

// === Thumbnail-based dynamic gradient ===
function extractColorsFromImage(imgSrc) {
    return new Promise((resolve) => {
        const img = new Image();
        img.crossOrigin = "anonymous";
        img.onload = () => {
            const canvas = document.createElement("canvas");
            const size = 64;
            canvas.width = size;
            canvas.height = size;
            const ctx = canvas.getContext("2d");
            ctx.drawImage(img, 0, 0, size, size);

            try {
                const data = ctx.getImageData(0, 0, size, size).data;
                // Sample colors from different regions
                const regions = [
                    { x: 0, y: 0, w: size/2, h: size/2 },        // top-left
                    { x: size/2, y: 0, w: size/2, h: size/2 },    // top-right
                    { x: 0, y: size/2, w: size/2, h: size/2 },    // bottom-left
                    { x: size/2, y: size/2, w: size/2, h: size/2 } // bottom-right
                ];

                const colors = regions.map(r => {
                    let rr = 0, gg = 0, bb = 0, count = 0;
                    for (let y = r.y; y < r.y + r.h; y++) {
                        for (let x = r.x; x < r.x + r.w; x++) {
                            const i = (y * size + x) * 4;
                            rr += data[i];
                            gg += data[i+1];
                            bb += data[i+2];
                            count++;
                        }
                    }
                    return {
                        r: Math.round(rr / count),
                        g: Math.round(gg / count),
                        b: Math.round(bb / count)
                    };
                });

                // Find the most saturated / vibrant color
                const dominant = colors.reduce((best, c) => {
                    const sat = Math.max(c.r, c.g, c.b) - Math.min(c.r, c.g, c.b);
                    const bestSat = Math.max(best.r, best.g, best.b) - Math.min(best.r, best.g, best.b);
                    return sat > bestSat ? c : best;
                }, colors[0]);

                resolve({
                    colors,
                    dominant
                });
            } catch (e) {
                resolve(null);
            }
        };
        img.onerror = () => resolve(null);
        img.src = imgSrc;
    });
}

async function updateGradientBackground(thumbnailUrl) {
    if (currentArtwork === thumbnailUrl) return;
    currentArtwork = thumbnailUrl;
    if (!thumbnailUrl) {
        bgGradient.classList.remove("active");
        bgGradientNext.classList.remove("active");
        return;
    }

    const result = await extractColorsFromImage(thumbnailUrl);
    if (!result || currentArtwork !== thumbnailUrl) return;

    const { colors, dominant } = result;

    // Darken colors significantly for Spotify-like feel
    const darken = (c, factor) => ({
        r: Math.round(c.r * factor),
        g: Math.round(c.g * factor),
        b: Math.round(c.b * factor)
    });

    const c1 = darken(colors[0], 0.35);
    const c2 = darken(dominant, 0.25);
    const c3 = darken(colors[2], 0.15);

    const gradient = `
        radial-gradient(ellipse at 20% 0%, rgba(${c1.r},${c1.g},${c1.b},0.6) 0%, transparent 60%),
        radial-gradient(ellipse at 80% 20%, rgba(${c2.r},${c2.g},${c2.b},0.4) 0%, transparent 50%),
        radial-gradient(ellipse at 40% 100%, rgba(${c3.r},${c3.g},${c3.b},0.3) 0%, transparent 60%),
        linear-gradient(180deg, #121212 0%, #121212 100%)
    `;

    // Cross-fade: set next, swap
    bgGradientNext.style.background = gradient;
    bgGradientNext.classList.add("active");

    setTimeout(() => {
        if (currentArtwork !== thumbnailUrl) return;
        bgGradient.style.background = gradient;
        bgGradient.classList.add("active");
        bgGradientNext.classList.remove("active");
    }, 1600);
}

// === Playlist View ===
function updatePlaylistView(state) {
    if (!playlistEl || !state.playlist || playlistDrag) return;
    const pending = state.pending || [];
    if (playlistStatusEl) playlistStatusEl.textContent = state.playlist_status || "";
    const key = JSON.stringify([state.playlist, state.current_file, state.track_meta, pending]);
    if (key === lastPlaylistKey) return;
    lastPlaylistKey = key;
    playlistEl.innerHTML = "";

    const list    = state.playlist;
    const current = state.current_file;
    const meta    = state.track_meta || {};

    if (list.length === 0 && pending.length === 0) {
        const empty = document.createElement("li");
        empty.className = "playlist-empty";
        empty.textContent = ROLE === "host" ? "트랙이 없습니다. YouTube URL을 추가해보세요." : "호스트가 곡을 추가하면 이곳에 표시됩니다.";
        playlistEl.appendChild(empty);
    }

    if (trackCountEl) {
        trackCountEl.textContent = `${list.length}곡` + (pending.length ? ` · 대기 ${pending.length}곡` : "");
    }

    list.forEach((path, idx) => {
        const li = document.createElement("li");
        li.className = "playlist-item" + (current === path ? " is-current" : "");

        const m = meta[path] || {};
        const title    = m.title || path.split(/[\\/]/).pop().replace(/\.mp3$/i, "");
        const artist   = m.artist || "";
        const thumb    = m.thumbnail || "";
        const duration = m.duration || 0;

        li.dataset.path = path;
        li.innerHTML = `
            ${ROLE === "host" ? `<button class="pl-handle" aria-label="${escAttr(title)} 순서 끌어서 바꾸기" title="끌어서 순서 바꾸기" tabindex="-1"><svg viewBox="0 0 24 24" width="16" height="16" fill="currentColor"><path d="M9 4a2 2 0 1 1 0 4 2 2 0 0 1 0-4zm6 0a2 2 0 1 1 0 4 2 2 0 0 1 0-4zM9 10a2 2 0 1 1 0 4 2 2 0 0 1 0-4zm6 0a2 2 0 1 1 0 4 2 2 0 0 1 0-4zM9 16a2 2 0 1 1 0 4 2 2 0 0 1 0-4zm6 0a2 2 0 1 1 0 4 2 2 0 0 1 0-4z"/></svg></button>` : ""}
            <span class="pl-index">${idx + 1}</span>
            <div class="pl-playing-bars">
                <div class="pl-bar"></div>
                <div class="pl-bar"></div>
                <div class="pl-bar"></div>
            </div>
            <div class="pl-thumb">
                ${thumb ? `<img src="${escAttr(thumb)}" alt="" loading="lazy">` : ""}
            </div>
            <div class="pl-info">
                <div class="pl-title">${escHtml(title)}</div>
                <div class="pl-artist">${escHtml(artist)}</div>
            </div>
            <span class="pl-duration">${duration ? formatTime(duration) : ""}</span>
            ${ROLE === "host" ? `<span class="pl-order">
                <button class="pl-up" aria-label="${escAttr(title)} 위로" title="위로" ${idx === 0 ? "disabled" : ""}><svg viewBox="0 0 24 24" width="14" height="14" fill="currentColor"><path d="M7.41 15.41 12 10.83l4.59 4.58L18 14l-6-6-6 6z"/></svg></button>
                <button class="pl-down" aria-label="${escAttr(title)} 아래로" title="아래로" ${idx === list.length - 1 ? "disabled" : ""}><svg viewBox="0 0 24 24" width="14" height="14" fill="currentColor"><path d="M7.41 8.59 12 13.17l4.59-4.58L18 10l-6 6-6-6z"/></svg></button>
            </span>` : ""}
            ${ROLE === "host" ? `<button class="pl-remove" title="곡 삭제">
                <svg viewBox="0 0 24 24" width="16" height="16" fill="currentColor"><path d="M19 6.41L17.59 5 12 10.59 6.41 5 5 6.41 10.59 12 5 17.59 6.41 19 12 13.41 17.59 19 19 17.59 13.41 12z"/></svg>
            </button>` : ""}
        `;

        // Click to play (host only)
        if (ROLE === "host") {
            li.tabIndex = 0;
            const select = () => playbackCommand("set_state", {current_file: path, position: 0, is_playing: true});
            li.addEventListener("click", (e) => {
                if (e.target.closest(".pl-remove, .pl-order, .pl-handle")) return;
                select();
            });
            li.addEventListener("keydown", e => {
                if (e.target === li && (e.key === "Enter" || e.key === " ")) {
                    e.preventDefault();
                    select();
                }
            });
            li.querySelector(".pl-up").addEventListener("click", () => moveTrack(path, idx - 1));
            li.querySelector(".pl-down").addEventListener("click", () => moveTrack(path, idx + 1));
            li.querySelector(".pl-handle").addEventListener("pointerdown", e => startPlaylistDrag(e, li, path));
            li.querySelector(".pl-remove").addEventListener("click", (e) => {
                e.stopPropagation();
                playbackCommand("remove_from_playlist", {path, delete_file: true});
            });
        }

        playlistEl.appendChild(li);
    });

    // 플레이리스트 링크에서 온, 아직 받지 않은 곡 (제목만 먼저 보임)
    pending.forEach((t, i) => {
        const li = document.createElement("li");
        li.className = "playlist-item is-pending" + (t.downloading ? " is-downloading" : "");
        li.innerHTML = `
            <span class="pl-index">${list.length + i + 1}</span>
            <div class="pl-thumb"></div>
            <div class="pl-info">
                <div class="pl-title">${escHtml(t.title)}</div>
                <div class="pl-artist">${t.downloading ? "받는 중…" : "대기"}</div>
            </div>
            <span class="pl-duration">${t.duration ? formatTime(t.duration) : ""}</span>
            ${ROLE === "host" ? `<button class="pl-remove" title="목록에서 빼기" aria-label="${escAttr(t.title)} 목록에서 빼기">
                <svg viewBox="0 0 24 24" width="16" height="16" fill="currentColor"><path d="M19 6.41L17.59 5 12 10.59 6.41 5 5 6.41 10.59 12 5 17.59 6.41 19 12 13.41 17.59 19 19 17.59 13.41 12z"/></svg>
            </button>` : ""}
        `;
        if (ROLE === "host") {
            li.querySelector(".pl-remove").addEventListener("click", () =>
                postRoom("remove_pending", {id: t.id}).then(refreshState).catch(showError));
        }
        playlistEl.appendChild(li);
    });

    // Update now-playing hero
    updateNowPlaying(state);
}

// === 플레이리스트 순서 바꾸기 (호스트) ===
function moveTrack(path, index) {
    lastPlaylistKey = null;          // 서버 결과로 다시 그리기
    return playbackCommand("move", {path, index});
}

// 손잡이를 끌어 순서 변경. 포인터 이벤트라 마우스·터치·펜 모두 같은 코드로 동작한다.
// 끄는 동안 줄(li)을 실제로 옮기므로 포인터 캡처 대신 document 에서 이동·놓기를 받는다
// (요소를 옮기면 캡처가 풀려 놓기 이벤트를 놓친다).
function startPlaylistDrag(e, li, path) {
    if (e.button > 0 || playlistDrag) return;
    e.preventDefault();
    const rows = () => [...playlistEl.querySelectorAll(".playlist-item:not(.is-pending)")];
    const scroller = playlistEl.closest(".main-content") || document.scrollingElement;
    const from = rows().indexOf(li);
    const pointerId = e.pointerId;
    let lastY = e.clientY;
    playlistDrag = {path};
    li.classList.add("is-dragging");

    const place = () => {
        for (const other of rows()) {
            if (other === li) continue;
            const r = other.getBoundingClientRect();
            if (lastY >= r.top && lastY <= r.bottom) {
                if (lastY < r.top + r.height / 2) other.before(li);
                else other.after(li);
                break;
            }
        }
    };
    // 스크롤 영역 위·아래 끝 근처로 끌면 스크롤
    const autoScroll = () => {
        const box = scroller.getBoundingClientRect();
        const top = Math.max(box.top, 0), bottom = Math.min(box.bottom, window.innerHeight);
        const dy = lastY < top + 48 ? -12 : lastY > bottom - 48 ? 12 : 0;
        if (dy) { scroller.scrollBy(0, dy); place(); }
    };
    const scrollTimer = setInterval(autoScroll, 30);
    const onMove = ev => {
        if (ev.pointerId !== pointerId) return;
        ev.preventDefault();
        lastY = ev.clientY;
        place();
    };
    const finish = ev => {
        if (ev.pointerId !== pointerId) return;
        document.removeEventListener("pointermove", onMove);
        document.removeEventListener("pointerup", finish);
        document.removeEventListener("pointercancel", finish);
        clearInterval(scrollTimer);
        li.classList.remove("is-dragging");
        playlistDrag = null;
        const to = rows().indexOf(li);
        if (ev.type === "pointerup" && to !== from) moveTrack(path, to);
        else { lastPlaylistKey = null; if (lastState) updatePlaylistView(lastState); }   // 취소면 원래대로
    };
    document.addEventListener("pointermove", onMove, {passive: false});
    document.addEventListener("pointerup", finish);
    document.addEventListener("pointercancel", finish);
}

function escHtml(s) {
    const d = document.createElement("div");
    d.textContent = s;
    return d.innerHTML;
}
function escAttr(s) {
    return escHtml(s).replace(/"/g, "&quot;").replace(/'/g, "&#39;");
}

function updateNowPlaying(state) {
    const path = state.current_file;
    const meta = (state.track_meta || {})[path] || {};
    trackTitleEl.textContent = meta.title || path || "대기 중...";
    trackArtistEl.textContent = meta.artist || (path ? "" : "트랙을 로드해주세요");
    const thumb = meta.thumbnail || "";
    if (thumb === currentArtwork) return;
    if (thumb) {
        const img = new Image();
        img.alt = meta.title || "";
        img.src = thumb;
        albumArtEl.replaceChildren(img);
    } else {
        albumArtEl.replaceChildren(placeholder.cloneNode(true));
    }
    updateGradientBackground(thumb);
}

function showError(error) {
    loadError.textContent = error.message || "요청을 완료할 수 없습니다.";
}

async function postRoom(action, data = {}) {
    const response = await fetch("/api/" + action + "/" + ROOM_CODE, {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify(data),
    });
    const result = await response.json();
    if (!response.ok || result.error) throw new Error(result.error || "요청에 실패했습니다.");
    return result;
}

function getLocalCurrentTime() {
    if (!currentBuffer) return 0;
    const elapsed = isPlaying ? audioCtx.currentTime - startTime : 0;
    return Math.min(currentBuffer.duration, Math.max(0, startOffset + elapsed));
}

async function decodeTrack(path) {
    if (Studio.isStudioPath(path)) return Studio.load(path);
    const response = await fetch("/stream/" + ROOM_CODE + "?file=" + encodeURIComponent(path));
    if (!response.ok) throw new Error("오디오 파일을 가져올 수 없습니다.");
    return audioCtx.decodeAudioData(await response.arrayBuffer());
}

function loadBuffer(path) {
    if (!bufferCache.has(path)) {
        const pending = decodeTrack(path).catch(error => {
            if (bufferCache.get(path) === pending) bufferCache.delete(path);
            throw error;
        });
        bufferCache.set(path, pending);
    }
    return bufferCache.get(path);
}

// 캐시에서 뺀 곡의 키 맞춤 노드(원곡 사본을 들고 있음)도 정리
function dropCached(path) {
    const pending = bufferCache.get(path);
    bufferCache.delete(path);
    pending?.then(track => track?.dispose?.()).catch(() => {});
}

function stopCurrentSource() {
    if (currentSource) {
        currentSource.onended = null;
        if (currentBuffer.isDuet) Studio.stop();
        else currentSource.stop();
        currentSource = null;
    }
    isPlaying = false;
}

function startSource(offset) {
    stopCurrentSource();
    // DUET MIX(브라우저 믹스)는 키 맞춤 노드 지연 보정을 위해 조금 앞서 예약한다.
    // 그만큼 앞 위치부터 시작해 호스트/게스트 타임라인은 그대로 유지
    const lead = currentBuffer.startLead || 0;
    startOffset = offset + lead;
    startTime = audioCtx.currentTime + lead;
    if (currentBuffer.isDuet) {
        currentSource = Studio.start(currentBuffer, startTime, startOffset);
    } else {
        currentSource = audioCtx.createBufferSource();
        currentSource.buffer = currentBuffer;
        currentSource.connect(masterGain);
        currentSource.start(startTime, startOffset);
    }
    const source = currentSource;
    source.onended = () => {
        if (currentSource !== source) return;
        if (currentBuffer.isDuet) Studio.stop();
        currentSource = null;
        startOffset = currentBuffer.duration;
        isPlaying = false;
        if (ROLE === "host") finishCurrentTrack();
    };
    isPlaying = true;
}

function finishCurrentTrack() {
    if (currentPath && currentPath === lastState?.current_file) {
        return playbackCommand("remove_from_playlist", {path: currentPath, finished: true});
    }
}

async function syncPlayer(state, receivedAt, version) {
    const path = state.current_file;
    if (!path) {
        stopCurrentSource();
        currentPath = currentBuffer = null;
        startOffset = 0;
        for (const cached of [...bufferCache.keys()]) dropCached(cached);
        return;
    }
    if (!audioCtx || audioCtx.state !== "running") return;

    const next = state.playlist[state.playlist.indexOf(path) + 1];
    for (const cached of bufferCache.keys()) {
        if (cached !== path && cached !== next) dropCached(cached);
    }
    const buffer = await loadBuffer(path);
    if (version !== readVersion || changingPlayback) return;

    // Use the server's clock difference, then include the time spent decoding locally.
    const elapsed = state.is_playing ? Math.max(0, state.server_time - state.position_time)
        + (performance.now() - receivedAt) / 1000 : 0;
    const position = Math.min(buffer.duration, state.position + elapsed);
    const anchorChanged = state.position_time !== lastPositionTime;
    lastPositionTime = state.position_time;
    if (currentPath !== path) {
        stopCurrentSource();
        currentPath = path;
        currentBuffer = buffer;
        startOffset = position;
    }
    if (!state.is_playing) {
        stopCurrentSource();
        startOffset = position;
    } else if (position >= buffer.duration) {
        if (ROLE === "host") await finishCurrentTrack();
    } else if (!isPlaying || Math.abs(getLocalCurrentTime() - position) > (anchorChanged ? 0.05 : DRIFT_TOLERANCE)) {
        startSource(position);
    }

    if (next && !bufferCache.has(next)) loadBuffer(next).catch(() => {});
}

function renderState(state, previous) {
    updatePlaylistView(state);
    Studio.onState(state);
    Studio.setBusy(state.is_loading);
    loadingOverlay.style.display = state.is_loading ? "flex" : "none";
    if (duetStatus && state.duet_status && state.duet_status !== previous?.duet_status) {
        duetStatus.textContent = state.duet_status;
    }
    if (state.load_error !== previous?.load_error) loadError.textContent = state.load_error || "";
    if (ROLE === "host") {
        const idx = state.playlist.indexOf(state.current_file);
        playPauseBtn.disabled = idx < 0;
        seekBar.disabled = idx < 0;
        prevBtn.disabled = idx <= 0;
        nextBtn.disabled = idx < 0 || idx === state.playlist.length - 1;
        loadBtn.disabled = automixBtn.disabled = state.is_loading;
        automixBtn.querySelector("span").textContent = state.automix_enabled ? "AUTOMIX ON" : "AUTOMIX OFF";
        automixBtn.classList.toggle("btn-pill-on", state.automix_enabled);
        automixBtn.classList.toggle("btn-pill-off", !state.automix_enabled);
        automixBtn.setAttribute("aria-pressed", String(state.automix_enabled));
    }
}

// === 세션 (탭 ID, 방 종료, IP 당 페이지 1개) ===
// 탭마다 다른 ID. 새로고침해도 같은 탭이면 유지된다 (sessionStorage).
const CLIENT_ID = (() => {
    const key = "msv3_client_id";
    let id = sessionStorage.getItem(key);
    if (!id) {
        id = (crypto.randomUUID ? crypto.randomUUID() : String(Math.random()).slice(2) + Date.now());
        sessionStorage.setItem(key, id);
    }
    return id;
})();
let sessionClosed = false;

function closeSession(message) {
    if (sessionClosed) return;
    sessionClosed = true;
    try { stopCurrentSource(); } catch (e) {}
    document.getElementById("sessionNoticeText").textContent = message;
    document.getElementById("sessionNotice").hidden = false;
}

// 탭을 닫거나 다른 곳으로 이동하면 페이지 자리를 바로 반납 (같은 IP 로 곧바로 다시 들어올 수 있게)
window.addEventListener("pagehide", () => {
    if (!sessionClosed) {
        navigator.sendBeacon("/api/leave/" + ROOM_CODE + "?client=" + encodeURIComponent(CLIENT_ID));
    }
});

const endSessionBtn = document.getElementById("endSessionBtn");
if (endSessionBtn) {
    const endConfirm = document.getElementById("endConfirm");
    // 호스트는 페이지 안 확인 상자를 거친다 (재생·동기화는 계속 진행)
    endSessionBtn.onclick = () => {
        if (ROLE === "host") endConfirm.hidden = false;
        else endSession();
    };
    document.getElementById("endConfirmNo").onclick = () => { endConfirm.hidden = true; };
    document.getElementById("endConfirmYes").onclick = () => endSession();

    async function endSession() {
        endSessionBtn.disabled = true;
        sessionClosed = true;
        try { stopCurrentSource(); } catch (e) {}
        const url = ROLE === "host"
            ? "/api/end/" + ROOM_CODE
            : "/api/leave/" + ROOM_CODE + "?exit=1&client=" + encodeURIComponent(CLIENT_ID);
        try {
            await fetch(url, {method: "POST"});
        } finally {
            location.href = ROLE === "host" ? "/?notice=ended" : "/?notice=left";
        }
    }
}

async function refreshState() {
    if (changingPlayback || sessionClosed) return;
    const version = ++readVersion;
    try {
        const response = await fetch("/api/state/" + ROOM_CODE,
                                     {cache: "no-store", headers: {"X-Client-Id": CLIENT_ID}});
        if (response.status === 404) {
            const info = await response.json().catch(() => ({}));
            closeSession(info.message || "호스트가 세션을 종료해서 방이 사라졌어요.");
            return;
        }
        if (response.status === 409) {
            const info = await response.json().catch(() => ({}));
            closeSession(info.message || "이 IP에서 이미 다른 방 페이지가 열려 있어요.");
            return;
        }
        if (!response.ok) throw new Error("방 상태를 가져올 수 없습니다.");
        const state = await response.json();
        if (version !== readVersion) return;
        const previous = lastState;
        lastState = state;
        const receivedAt = performance.now();
        renderState(state, previous);
        await syncPlayer(state, receivedAt, version);
    } catch (error) {
        if (version === readVersion) showError(error);
    }
}

async function poll() {
    await refreshState();
    if (!sessionClosed) setTimeout(poll, 500);
}

async function playbackCommand(action, data) {
    if (ROLE !== "host" || changingPlayback) return;
    // Invalidate a read or decode that started before this command.
    changingPlayback = true;
    readVersion++;
    try {
        await postRoom(action, data);
    } catch (error) {
        showError(error);
    } finally {
        changingPlayback = false;
    }
    await refreshState();
}

function uiLoop() {
    const time = getLocalCurrentTime();
    const duration = currentBuffer?.duration || 0;
    if (!seeking) {
        seekBar.max = duration;
        seekBar.value = time;
    }
    const shown = seeking ? Number(seekBar.value) : time;
    progressFill.style.width = (duration ? shown / duration * 100 : 0) + "%";
    currentTimeLabel.textContent = formatTime(shown);
    durationLabel.textContent = formatTime(duration);
    iconPlay.style.display = isPlaying ? "none" : "";
    iconPause.style.display = isPlaying ? "" : "none";
    if (currentBuffer?.isDuet) Studio.tick(currentBuffer, time, isPlaying);
    else Studio.hideMeter();

    const transition = lastState?.mix_map[currentPath];
    if (ROLE === "host" && isPlaying && !changingPlayback && lastState.automix_enabled
        && transition && time >= transition.t1) finishCurrentTrack();
    requestAnimationFrame(uiLoop);
}

if (ROLE === "host") {
    playPauseBtn.onclick = () => {
        if (!currentBuffer) return;
        playbackCommand("set_state", {position: getLocalCurrentTime(), is_playing: !lastState.is_playing});
    };
    const skip = delta => {
        const index = lastState.playlist.indexOf(lastState.current_file);
        const path = lastState.playlist[index + delta];
        if (path) playbackCommand("set_state", {current_file: path, position: 0, is_playing: true});
    };
    prevBtn.onclick = () => skip(-1);
    nextBtn.onclick = () => skip(1);
    seekBar.oninput = () => { seeking = true; };
    seekBar.onchange = () => {
        const position = Number(seekBar.value);
        seeking = false;
        // Apply even a short seek on the host; peers correct against the same server anchor.
        if (currentBuffer) {
            if (isPlaying) startSource(position);
            else startOffset = position;
        }
        playbackCommand("set_state", {position, is_playing: lastState.is_playing});
    };
    seekBar.onblur = () => { seeking = false; };

    const urlInput = document.getElementById("url");
    loadBtn.onclick = async () => {
        const url = urlInput.value.trim();
        if (!url) { urlInput.focus(); return; }
        loadBtn.disabled = true;
        loadError.textContent = "";
        try {
            await postRoom("load", {url});
            urlInput.value = "";
            await refreshState();
        } catch (error) {
            showError(error);
            loadBtn.disabled = false;
        }
    };
    urlInput.addEventListener("keydown", e => { if (e.key === "Enter") loadBtn.click(); });
    automixBtn.onclick = async () => {
        automixBtn.disabled = true;
        try { await postRoom("automix"); }
        catch (error) { showError(error); }
        await refreshState();
    };
}

function updateVolume() {
    const level = muted ? 0 : volumeValue;
    if (masterGain) masterGain.gain.value = level;
    volumeBar.value = level;
    iconVol.style.display = level ? "" : "none";
    iconMute.style.display = level ? "none" : "";
    muteBtn.setAttribute("aria-pressed", String(!level));
}
volumeBar.oninput = () => {
    volumeValue = Number(volumeBar.value);
    muted = volumeValue === 0;
    updateVolume();
};
muteBtn.onclick = () => {
    muted = !muted;
    if (!muted && volumeValue === 0) volumeValue = 0.5;
    updateVolume();
};

poll();
requestAnimationFrame(uiLoop);

// === 방 코드 복사 ===
// 상단 방 코드를 누르면 클립보드로 복사. http(같은 공유기 주소 등)에서는 clipboard API 가 막혀 있어 예비 방법 사용
(() => {
    const btn = document.getElementById("roomCodeBtn");
    if (!btn) return;
    const label = btn.querySelector(".room-code-text");
    let timer = null;
    async function copyText(text) {
        try {
            await navigator.clipboard.writeText(text);
            return true;
        } catch (e) {
            const ta = document.createElement("textarea");
            ta.value = text;
            ta.setAttribute("readonly", "");
            ta.style.position = "fixed";
            ta.style.opacity = "0";
            document.body.appendChild(ta);
            ta.select();
            let ok = false;
            try { ok = document.execCommand("copy"); } catch (e2) {}
            ta.remove();
            return ok;
        }
    }
    btn.addEventListener("click", async () => {
        const ok = await copyText(ROOM_CODE);
        btn.classList.toggle("copied", ok);
        label.textContent = ok ? "복사됨!" : ROOM_CODE;
        btn.title = ok ? "방 코드를 복사했어요" : "복사하지 못했어요. 코드를 길게 눌러 직접 복사해 주세요";
        clearTimeout(timer);
        timer = setTimeout(() => {
            label.textContent = ROOM_CODE;
            btn.classList.remove("copied");
            btn.title = "눌러서 방 코드 복사";
        }, 1500);
    });
})();
