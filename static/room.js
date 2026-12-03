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

let lastServerPos   = 0;
let lastState       = null;
let lastVersion     = null;
let lastCurrentFile = null;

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
let ignoreEnded   = false;

let volumeValue = 1.0;
let muted       = false;

// === Dynamic gradient colors ===
let currentGradientColors = null;

// === ROLE-based UI ===
if (ROLE === "guest") {
    if (playPauseBtn) playPauseBtn.disabled = true;
    if (seekBar)      seekBar.disabled      = true;
    if (prevBtn)      prevBtn.disabled      = true;
    if (nextBtn)      nextBtn.disabled      = true;
}

// === AudioContext init ===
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

// Dismiss click hint and init audio
document.body.addEventListener("click", () => {
    ensureAudioContext();
    if (clickHint) clickHint.style.display = "none";
}, { once: true });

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
    if (!thumbnailUrl) {
        bgGradient.classList.remove("active");
        bgGradientNext.classList.remove("active");
        return;
    }

    // Use proxy to avoid CORS canvas tainting
    const proxyUrl = `/api/thumb_proxy?url=${encodeURIComponent(thumbnailUrl)}`;
    const result = await extractColorsFromImage(proxyUrl);
    if (!result) return;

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
        bgGradient.style.background = gradient;
        bgGradient.classList.add("active");
        bgGradientNext.classList.remove("active");
    }, 1600);
}

// === Playlist View ===
function updatePlaylistView(state) {
    if (!playlistEl || !state.playlist) return;
    playlistEl.innerHTML = "";

    const list    = state.playlist;
    const current = state.current_file;
    const meta    = state.track_meta || {};

    if (list.length === 0) {
        playlistEl.innerHTML = '<div class="playlist-empty">트랙이 없습니다. YouTube URL을 추가해보세요.</div>';
    }

    if (trackCountEl) {
        trackCountEl.textContent = `${list.length}곡`;
    }

    list.forEach((path, idx) => {
        const li = document.createElement("li");
        li.className = "playlist-item" + (current === path ? " is-current" : "");

        const m = meta[path] || {};
        const title    = m.title || path.split(/[\\/]/).pop().replace(/\.mp3$/i, "");
        const artist   = m.artist || "";
        const thumb    = m.thumbnail || "";
        const duration = m.duration || 0;

        li.innerHTML = `
            <span class="pl-index">${idx + 1}</span>
            <div class="pl-playing-bars">
                <div class="pl-bar"></div>
                <div class="pl-bar"></div>
                <div class="pl-bar"></div>
            </div>
            <div class="pl-thumb">
                ${thumb ? `<img src="${thumb}" alt="" loading="lazy">` : ""}
            </div>
            <div class="pl-info">
                <div class="pl-title">${escHtml(title)}</div>
                <div class="pl-artist">${escHtml(artist)}</div>
            </div>
            <span class="pl-duration">${duration ? formatTime(duration) : ""}</span>
            ${ROLE === "host" ? `<button class="pl-remove" data-path="${escAttr(path)}" title="제거">
                <svg viewBox="0 0 24 24" width="16" height="16" fill="currentColor"><path d="M19 6.41L17.59 5 12 10.59 6.41 5 5 6.41 10.59 12 5 17.59 6.41 19 12 13.41 17.59 19 19 17.59 13.41 12z"/></svg>
            </button>` : ""}
        `;

        // Click to play (host only)
        if (ROLE === "host") {
            li.addEventListener("click", (e) => {
                if (e.target.closest(".pl-remove")) return;
                setTrack(path, 0, true, true);
                sendState({ current_file: path, position: 0, is_playing: true });
            });
        }

        playlistEl.appendChild(li);
    });

    // Remove button handlers
    if (ROLE === "host") {
        playlistEl.querySelectorAll(".pl-remove").forEach(btn => {
            btn.addEventListener("click", (e) => {
                e.stopPropagation();
                removeFinishedTrack(btn.dataset.path);
            });
        });
    }

    // Update now-playing hero
    updateNowPlaying(state);
}

function escHtml(s) {
    const d = document.createElement("div");
    d.textContent = s;
    return d.innerHTML;
}
function escAttr(s) {
    return s.replace(/"/g, "&quot;").replace(/'/g, "&#39;");
}

function updateNowPlaying(state) {
    const current = state.current_file;
    const meta    = state.track_meta || {};

    if (!current) {
        trackTitleEl.textContent = "대기 중...";
        trackArtistEl.textContent = "트랙을 로드해주세요";
        albumArtEl.innerHTML = `<svg class="album-art-placeholder" viewBox="0 0 80 80" fill="none">
            <rect width="80" height="80" rx="8" fill="#282828"/>
            <path d="M40 20v24l16 8" stroke="#4d4d4d" stroke-width="2" stroke-linecap="round" fill="none"/>
            <circle cx="40" cy="44" r="8" stroke="#4d4d4d" stroke-width="2" fill="none"/>
        </svg>`;
        return;
    }

    const m = meta[current] || {};
    const title = m.title || current.split(/[\\/]/).pop().replace(/\.mp3$/i, "");
    const artist = m.artist || "";
    const thumb = m.thumbnail || "";

    trackTitleEl.textContent = title;
    trackArtistEl.textContent = artist;

    if (thumb) {
        albumArtEl.innerHTML = `<img src="${thumb}" alt="${escHtml(title)}">`;
        updateGradientBackground(thumb);
    }
}

// === Play icon state ===
function updatePlayIcon() {
    if (!iconPlay || !iconPause) return;
    if (isPlaying) {
        iconPlay.style.display = "none";
        iconPause.style.display = "";
    } else {
        iconPlay.style.display = "";
        iconPause.style.display = "none";
    }
}

// === Local current time ===
function getLocalCurrentTime() {
    if (!audioCtx || !currentBuffer) return 0;
    if (!isPlaying) return startOffset;
    const elapsed = audioCtx.currentTime - startTime;
    let t = startOffset + elapsed;
    if (t < 0) t = 0;
    if (t > currentBuffer.duration) t = currentBuffer.duration;
    return t;
}

// === AudioBuffer loading ===
async function loadBuffer(path) {
    if (!path) return null;
    if (bufferCache.has(path)) return bufferCache.get(path);
    ensureAudioContext();
    const url  = `/stream/${ROOM_CODE}?file=${encodeURIComponent(path)}`;
    const resp = await fetch(url, { credentials: "include" });
    const arrayBuf = await resp.arrayBuffer();
    const buf      = await audioCtx.decodeAudioData(arrayBuf);
    bufferCache.set(path, buf);
    return buf;
}

function stopCurrentSource() {
    if (currentSource) {
        ignoreEnded = true;
        try { currentSource.stop(); } catch (e) {}
        currentSource = null;
    }
}

function startSource(offset = 0) {
    if (!audioCtx || !currentBuffer) return;
    stopCurrentSource();

    const src = audioCtx.createBufferSource();
    src.buffer = currentBuffer;
    src.connect(masterGain);
    src.onended = () => {
        if (ignoreEnded) { ignoreEnded = false; return; }
        handleEnded();
    };

    startOffset = Math.max(0, Math.min(offset, currentBuffer.duration));
    startTime   = audioCtx.currentTime;
    src.start(startTime, startOffset);
    currentSource = src;
    isPlaying     = true;
    updatePlayIcon();
}

async function setTrack(path, position = 0, autoPlay = true, force = false) {
    if (!path) return;
    ensureAudioContext();
    stopCurrentSource();

    let buf = null;
    try { buf = await loadBuffer(path); } catch (e) { console.error("loadBuffer error:", e); return; }

    currentPath   = path;
    currentBuffer = buf;

    const clampedPos = Math.max(0, Math.min(position, currentBuffer.duration));

    if (autoPlay) {
        startSource(clampedPos);
    } else {
        startOffset = clampedPos;
        isPlaying   = false;
        updatePlayIcon();
    }
}

// === State sync ===
function sendState(obj) {
    if (ROLE !== "host") return;
    fetch(`/api/set_state/${ROOM_CODE}`, {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        credentials: "include",
        body: JSON.stringify(obj)
    }).catch(console.error);
}

function removeFinishedTrack(path) {
    fetch(`/api/remove_from_playlist/${ROOM_CODE}`, {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        credentials: "include",
        body: JSON.stringify({ path })
    }).catch(console.error);
}

async function handleEnded() {
    if (ROLE !== "host") return;
    if (!lastState || !lastState.playlist || !currentPath) return;

    const endedPath = currentPath;
    const list      = lastState.playlist;
    const idx       = list.indexOf(endedPath);
    if (idx < 0) return;

    const nextPath = list[idx + 1];
    removeFinishedTrack(endedPath);

    if (!nextPath) {
        isPlaying = false;
        updatePlayIcon();
        sendState({ position: currentBuffer ? currentBuffer.duration : 0, is_playing: false });
        return;
    }

    await setTrack(nextPath, 0, true, true);
    sendState({ current_file: nextPath, position: 0, is_playing: true });
}

// === State polling ===
async function refreshState() {
    let s = null;
    try {
        const r = await fetch(`/api/state/${ROOM_CODE}`, { credentials: "include" });
        s = await r.json();
        if (s.error) { console.error(s.error); setTimeout(refreshState, 800); return; }
        lastState = s;

        // Loading UI
        if (s.is_loading) {
            if (loadBtn)    loadBtn.disabled    = true;
            if (automixBtn) automixBtn.disabled = true;
            loadingOverlay.style.display = "flex";
        } else {
            if (loadBtn && ROLE === "host")    loadBtn.disabled    = false;
            if (automixBtn && ROLE === "host") automixBtn.disabled = false;
            loadingOverlay.style.display = "none";
        }

        // Playlist UI
        updatePlaylistView(s);

        // Automix button
        if (automixBtn && ROLE === "host") {
            const span = automixBtn.querySelector("span");
            if (s.automix_enabled) {
                span.textContent = "AUTOMIX ON";
                automixBtn.classList.remove("btn-pill-off");
                automixBtn.classList.add("btn-pill-on");
            } else {
                span.textContent = "AUTOMIX OFF";
                automixBtn.classList.remove("btn-pill-on");
                automixBtn.classList.add("btn-pill-off");
            }
        }

        // Track change detection (guest)
        if (s.current_file && s.current_file !== lastCurrentFile) {
            lastCurrentFile = s.current_file;
            if (ROLE === "guest") {
                await setTrack(s.current_file, s.position || 0, s.is_playing);
                lastServerPos = s.position || 0;
            }
        } else if (s.current_file && ROLE === "guest") {
            if (!currentBuffer) {
                await setTrack(s.current_file, s.position || 0, s.is_playing);
                lastServerPos = s.position || 0;
            } else {
                const serverPos = s.position || 0;
                const localPos  = getLocalCurrentTime();
                const posJump   = Math.abs(serverPos - lastServerPos);

                if (s.is_playing && !isPlaying) {
                    startSource(localPos);
                } else if (!s.is_playing && isPlaying) {
                    const pos = localPos;
                    stopCurrentSource();
                    startOffset = pos;
                    isPlaying   = false;
                    updatePlayIcon();
                } else if (posJump > 2.0) {
                    startSource(serverPos);
                }
                lastServerPos = serverPos;
            }
        }

        // Pre-decode next track
        if (s.playlist && s.current_file) {
            const idx  = s.playlist.indexOf(s.current_file);
            const next = s.playlist[idx + 1];
            if (next && !bufferCache.has(next)) {
                loadBuffer(next).catch(() => {});
            }
        }
    } catch (e) { console.error(e); }

    setTimeout(refreshState, 500);
}
refreshState();

// === UI loop ===
let lastSyncSent = 0;
function uiLoop() {
    const t   = getLocalCurrentTime();
    const dur = currentBuffer ? currentBuffer.duration : 0;

    if (!isNaN(dur)) {
        seekBar.max   = dur || 0;
        seekBar.value = Math.min(t, dur) || 0;
        // Update visual progress bar
        const pct = dur > 0 ? (Math.min(t, dur) / dur) * 100 : 0;
        progressFill.style.width = pct + "%";
    }
    currentTimeLabel.innerText = formatTime(t);
    durationLabel.innerText    = formatTime(dur);

    // Automix trigger (mix_map)
    if (ROLE === "host" && lastState && lastState.mix_map && currentPath) {
        const m = lastState.mix_map[currentPath];
        if (m && t >= m.t1) {
            const endedPath = currentPath;
            const nextFile  = m.next;
            const offset    = m.offset || 0;
            if (nextFile) {
                removeFinishedTrack(endedPath);
                setTrack(nextFile, offset, true, true);
                sendState({ current_file: nextFile, position: offset, is_playing: true });
            }
        }
    }

    // Host position sync
    if (ROLE === "host" && audioCtx && isPlaying && lastState) {
        const now = Date.now();
        if (now - lastSyncSent > 500) {
            lastSyncSent = now;
            sendState({ position: getLocalCurrentTime(), is_playing: true });
        }
    }

    requestAnimationFrame(uiLoop);
}
requestAnimationFrame(uiLoop);

// === Play/Pause ===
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
            sendState({ position: getLocalCurrentTime(), is_playing: true });
        } else {
            const pos = getLocalCurrentTime();
            stopCurrentSource();
            startOffset = pos;
            isPlaying   = false;
            updatePlayIcon();
            sendState({ position: pos, is_playing: false });
        }
    };
}

// === Prev / Next (host only) ===
if (prevBtn) {
    prevBtn.onclick = function() {
        if (ROLE !== "host" || !lastState || !lastState.playlist) return;
        const list = lastState.playlist;
        const idx = list.indexOf(currentPath);
        if (idx > 0) {
            const prev = list[idx - 1];
            setTrack(prev, 0, true, true);
            sendState({ current_file: prev, position: 0, is_playing: true });
        }
    };
}
if (nextBtn) {
    nextBtn.onclick = function() {
        if (ROLE !== "host" || !lastState || !lastState.playlist) return;
        const list = lastState.playlist;
        const idx = list.indexOf(currentPath);
        if (idx >= 0 && idx < list.length - 1) {
            const next = list[idx + 1];
            setTrack(next, 0, true, true);
            sendState({ current_file: next, position: 0, is_playing: true });
        }
    };
}

// === Seek ===
seekBar.oninput = function () {
    if (ROLE !== "host") return;
    if (!currentBuffer)  return;

    const t = Number(seekBar.value);
    const clamped = Math.max(0, Math.min(t, currentBuffer.duration));
    startOffset   = clamped;

    if (isPlaying) startSource(clamped);

    sendState({ position: clamped, is_playing: isPlaying });
};

// === Volume / Mute ===
volumeBar.oninput = function () {
    volumeValue = Number(volumeBar.value);
    if (masterGain) masterGain.gain.value = muted ? 0 : volumeValue;
    if (volumeValue === 0) {
        muted = true;
        iconVol.style.display = "none";
        iconMute.style.display = "";
    } else {
        muted = false;
        iconVol.style.display = "";
        iconMute.style.display = "none";
    }
};

muteBtn.onclick = function () {
    muted = !muted;
    if (masterGain) masterGain.gain.value = muted ? 0 : volumeValue;
    if (muted) {
        iconVol.style.display = "none";
        iconMute.style.display = "";
        volumeBar.value = 0;
    } else {
        iconVol.style.display = "";
        iconMute.style.display = "none";
        if (volumeValue === 0) {
            volumeValue = 0.5;
            volumeBar.value = 0.5;
            if (masterGain) masterGain.gain.value = volumeValue;
        } else {
            volumeBar.value = volumeValue;
        }
    }
};

// === LOAD button ===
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

        urlInput.value = "";
    };

    // Enter key to load
    const urlInput = document.getElementById("url");
    if (urlInput) {
        urlInput.addEventListener("keydown", (e) => {
            if (e.key === "Enter") {
                e.preventDefault();
                loadBtn.click();
            }
        });
    }
}

// === Automix toggle ===
if (automixBtn) {
    automixBtn.onclick = function () {
        if (ROLE !== "host") return;
        fetch(`/api/automix/${ROOM_CODE}`, {
            method: "POST",
            credentials: "include"
        })
        .then(r => r.json())
        .then(res => {
            const span = automixBtn.querySelector("span");
            if (res.automix_enabled) {
                span.textContent = "AUTOMIX ON";
                automixBtn.classList.remove("btn-pill-off");
                automixBtn.classList.add("btn-pill-on");
            } else {
                span.textContent = "AUTOMIX OFF";
                automixBtn.classList.remove("btn-pill-on");
                automixBtn.classList.add("btn-pill-off");
            }
        })
        .catch(console.error);
    };
}
