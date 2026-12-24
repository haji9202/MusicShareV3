// === 방 화면 ===
// 0.5초마다 서버 상태(/api/state)를 읽어 재생 위치를 맞추고(Web Audio), 화면을 다시 그린다.
// 호스트만 조작할 수 있고, 게스트는 같은 위치를 따라 듣는다.
// studio.js 가 쓰는 전역: audioCtx, masterGain, currentBuffer, postRoom, refreshState, toast

const byId = id => document.getElementById(id);
const IS_HOST = ROLE === "host";

// === DOM ===
const topbar           = byId("topbar");
const netBanner        = byId("netBanner");
const nowSection       = byId("nowSection");
const playerBg         = nowSection.querySelector(".player-bg");
const albumArtEl       = byId("albumArt");
const nowEyebrowText   = byId("nowEyebrowText");
const nowMethodEl      = byId("nowMethod");
const miniMethodEl     = byId("miniMethod");
const trackTitleEl     = byId("trackTitle");
const trackArtistEl    = byId("trackArtist");
const progressEl       = byId("progress");
const seekBar          = byId("seekBar");
const currentTimeLabel = byId("currentTimeLabel");
const durationLabel    = byId("durationLabel");
const playPauseBtn     = byId("playPauseBtn");
const prevBtn          = byId("prevBtn");
const nextBtn          = byId("nextBtn");
const muteBtn          = byId("muteBtn");
const iconVol          = byId("iconVol");
const iconMute         = byId("iconMute");
const volumeBar        = byId("volumeBar");
const syncStateEl      = byId("syncState");
const upNextEl         = byId("upNext");
const automixChip      = byId("automixChip");

const addForm          = byId("addForm");
const urlInput         = byId("url");
const pasteBtn         = byId("pasteBtn");
const loadBtn          = byId("loadBtn");
const urlHint          = byId("urlHint");
const loadError        = byId("loadError");
const automixBtn       = byId("automixBtn");
const taskChip         = byId("taskChip");
const duetStatus       = byId("duetStatus");

const playlistEl       = byId("playlist");
const playlistStatusEl = byId("playlistStatus");
const trackCountEl     = byId("trackCount");
const tabCount         = byId("tabCount");
const queueScroll      = byId("queueScroll");

const miniPlayer       = byId("miniPlayer");
const miniFill         = byId("miniFill");
const miniArt          = byId("miniArt");
const miniTitle        = byId("miniTitle");
const miniArtist       = byId("miniArtist");
const miniPlay         = byId("miniPlay");
const miniMute         = byId("miniMute");

const trackMenu        = byId("trackMenu");
const menuBackdrop     = byId("menuBackdrop");
const welcome          = byId("clickHint");
const bgGradient       = byId("bgGradient");
const bgGradientNext   = byId("bgGradientNext");

const DEFAULT_TITLE = document.title;
const EMPTY_TITLE = "아직 재생 중인 곡이 없어요";
const EMPTY_ARTIST = IS_HOST ? "YouTube 링크를 추가해 첫 곡을 틀어 보세요" : "호스트가 곡을 고르는 중이에요";
const DEFAULT_HINT = urlHint ? urlHint.textContent : "";

// === 재생 상태 ===
let lastState        = null;
let lastReceivedAt   = 0;
let readVersion      = 0;
let changingPlayback = false;
let seeking          = false;
let lastPositionTime = null;
const DRIFT_TOLERANCE = 0.8;

let audioCtx   = null;
let masterGain = null;
let audioEnabled = false;
const bufferCache = new Map();

let currentPath   = null;
let currentBuffer = null;
let currentSource = null;
let isPlaying     = false;     // 이 브라우저에서 실제로 소리가 나고 있는지
let startTime     = 0;
let startOffset   = 0;

// 음량은 기기마다 기억
let volumeValue = 1.0;
let muted       = false;
let earLevels   = {left: 1, right: 1};      // 왼쪽·오른쪽 귀 음량 (전체 음량에 곱해진다, 나에게만)
let earGains    = null;
try {
    const saved = JSON.parse(localStorage.getItem("msv3_audio") || "{}");
    if (typeof saved.volume === "number") volumeValue = Math.min(1, Math.max(0, saved.volume));
    muted = !!saved.muted;
    for (const ear of ["left", "right"]) {
        if (typeof saved[ear] === "number") earLevels[ear] = Math.min(1, Math.max(0, saved[ear]));
    }
} catch (e) {}

// === 작은 도구 ===
function formatTime(t) {
    if (!t || isNaN(t)) t = 0;
    t = Math.floor(t);
    return `${Math.floor(t / 60)}:${String(t % 60).padStart(2, "0")}`;
}

function formatTotal(sec) {
    const min = Math.round(sec / 60);
    if (min < 60) return `${min}분`;
    return `${Math.floor(min / 60)}시간 ${min % 60}분`;
}

function escHtml(s) {
    return String(s ?? "").replace(/[&<>"']/g, c => ({
        "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
    })[c]);
}

const icon = (name, cls = "icon") => `<svg class="${cls}" aria-hidden="true"><use href="#i-${name}"/></svg>`;

function isTyping(el) {
    if (!el) return false;
    if (el.isContentEditable) return true;
    if (el.tagName === "TEXTAREA" || el.tagName === "SELECT") return true;
    return el.tagName === "INPUT" && !["range", "checkbox", "radio", "button", "submit"].includes(el.type);
}

async function copyText(text) {
    try {
        await navigator.clipboard.writeText(text);
        return true;
    } catch (e) {
        // http(같은 공유기 주소 등)에서는 clipboard API 가 막혀 있어 예비 방법
        const ta = document.createElement("textarea");
        ta.value = text;
        ta.setAttribute("readonly", "");
        ta.style.cssText = "position:fixed;opacity:0;top:0;left:0";
        document.body.appendChild(ta);
        ta.select();
        let ok = false;
        try { ok = document.execCommand("copy"); } catch (e2) {}
        ta.remove();
        return ok;
    }
}

// === 알림 (화면 아래에 잠깐) ===
const toastBox = byId("toasts");
let lastToast = {text: "", at: 0};

function toast(text, kind = "info", ms) {
    if (!toastBox || !text) return () => {};
    const now = performance.now();
    if (lastToast.text === text && now - lastToast.at < 1500) return () => {};
    lastToast = {text, at: now};
    const el = document.createElement("div");
    el.className = `toast toast-${kind}`;
    el.setAttribute("role", kind === "error" ? "alert" : "status");
    el.innerHTML = `${icon(kind === "error" ? "warn" : kind === "success" ? "check" : "info")}
        <span class="toast-text"></span>
        <button type="button" class="icon-btn toast-x" aria-label="알림 닫기">${icon("close")}</button>`;
    el.querySelector(".toast-text").textContent = text;
    let closed = false;
    const close = () => {
        if (closed) return;
        closed = true;
        el.classList.add("is-leaving");
        setTimeout(() => el.remove(), 260);
    };
    el.querySelector(".toast-x").onclick = close;
    toastBox.append(el);
    while (toastBox.children.length > 3) toastBox.firstElementChild.remove();
    setTimeout(close, ms ?? (kind === "error" ? 6500 : 3200));
    return close;
}

function showError(error) {
    toast(error?.message || "요청을 완료하지 못했어요.", "error");
}

// === 서버 요청 ===
async function postRoom(action, data = {}) {
    const response = await fetch("/api/" + action + "/" + ROOM_CODE, {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        body: JSON.stringify(data),
    });
    const result = await response.json().catch(() => ({}));
    if (!response.ok || result.error) throw new Error(result.error || "요청에 실패했어요. 잠시 후 다시 해 주세요.");
    return result;
}

// 모든 소리가 지나는 마지막 단계에서 왼쪽·오른쪽 귀를 따로 줄인다 (둘 다 1이면 원래 소리 그대로)
function connectEars(ctx, input, output, levels) {
    // 모노 곡도 양쪽 귀에 나오게 먼저 스테레오로 펼친다
    input.channelCount = 2;
    input.channelCountMode = "explicit";
    input.channelInterpretation = "speakers";
    const split = ctx.createChannelSplitter(2), merge = ctx.createChannelMerger(2);
    const gains = {left: ctx.createGain(), right: ctx.createGain()};
    input.connect(split);
    ["left", "right"].forEach((ear, i) => {
        gains[ear].gain.value = levels[ear];
        split.connect(gains[ear], i);
        gains[ear].connect(merge, 0, i);
    });
    merge.connect(output);
    return gains;
}

// === 오디오 켜기 (브라우저 정책상 한 번 눌러야 소리가 난다) ===
async function enableAudio() {
    if (!audioCtx) {
        const AC = window.AudioContext || window.webkitAudioContext;
        audioCtx = new AC();
        masterGain = audioCtx.createGain();
        masterGain.gain.value = muted ? 0 : volumeValue;
        earGains = connectEars(audioCtx, masterGain, audioCtx.destination, earLevels);
        audioCtx.onstatechange = onAudioState;
    }
    if (audioCtx.state !== "running") await audioCtx.resume();
    audioEnabled = true;
    hideWelcome();
    await refreshState();
}

function onAudioState() {
    if (!audioCtx) return;
    if (audioCtx.state === "running") {
        hideWelcome();
        return;
    }
    // 휴대폰: 전화·다른 앱 소리 때문에 멈춤 → 다시 누르면 같은 위치로 이어서
    if (audioEnabled && !sessionClosed && !document.hidden) showWelcome(true);
}

document.addEventListener("visibilitychange", () => {
    if (document.hidden || !audioCtx || audioCtx.state === "running") return;
    audioCtx.resume().catch(() => {}).finally(() => {
        if (audioCtx.state !== "running") onAudioState();
    });
});

let welcomeResume = false;
function showWelcome(resume) {
    if (!welcome) return;
    welcomeResume = resume;
    if (resume) {
        byId("welcomeTitle").textContent = "소리가 잠시 멈췄어요";
        byId("welcomeText").textContent = "다른 앱이 소리를 쓰는 동안 멈췄어요. 누르면 지금 위치로 다시 맞춰 들어요.";
        byId("welcomeBtnText").textContent = "다시 듣기";
    }
    welcome.hidden = false;
    document.body.classList.add("modal-open");
    byId("welcomeBtn").focus({preventScroll: true});
}

function hideWelcome() {
    if (!welcome || welcome.hidden) return;
    welcome.hidden = true;
    document.body.classList.remove("modal-open");
}

if (welcome) {
    welcome.addEventListener("click", () => enableAudio().catch(showError));
    document.body.classList.add("modal-open");
    requestAnimationFrame(() => byId("welcomeBtn").focus({preventScroll: true}));
}

// 처음 화면: 지금 재생 중인 곡을 미리 보여 준다
let welcomeArtKey = null;
function updateWelcome(state) {
    if (!welcome || welcome.hidden || welcomeResume) return;
    const meta = state.track_meta?.[state.current_file];
    if (!meta) return;
    if (meta.thumbnail && welcomeArtKey !== meta.thumbnail) {
        welcomeArtKey = meta.thumbnail;
        const img = new Image();
        img.alt = "";
        img.src = meta.thumbnail;
        byId("welcomeArt").replaceChildren(img);
    }
    byId("welcomeTitle").textContent = trackName(state.current_file, meta);
    if (IS_HOST) {
        byId("welcomeText").textContent = state.is_playing
            ? "방에서 이 곡이 재생 중이에요. 누르면 지금 위치부터 이어서 들려요."
            : "이 곡에서 멈춰 있어요. 소리를 켠 뒤 재생 버튼으로 이어서 틀어요.";
        byId("welcomeBtnText").textContent = "이어서 듣기";
    } else {
        byId("welcomeText").textContent = state.is_playing
            ? "지금 이 곡이 재생 중이에요. 누르면 같은 순간부터 함께 들어요."
            : "호스트가 이 곡을 골라 두었어요. 재생하면 바로 함께 들려요.";
    }
}

// === 앨범 아트 색 (배경 그라데이션 + 강조색) ===
let currentArtwork = null;

function readArtColors(src) {
    return new Promise(resolve => {
        const img = new Image();
        img.crossOrigin = "anonymous";
        img.onload = () => {
            const size = 48;
            const canvas = document.createElement("canvas");
            canvas.width = canvas.height = size;
            const ctx = canvas.getContext("2d", {willReadFrequently: true});
            ctx.drawImage(img, 0, 0, size, size);
            let data;
            try { data = ctx.getImageData(0, 0, size, size).data; } catch (e) { resolve(null); return; }

            // 네 구역 평균 (배경용)
            const half = size / 2;
            const regions = [[0, 0], [half, 0], [0, half], [half, half]].map(([x0, y0]) => {
                let r = 0, g = 0, b = 0, n = 0;
                for (let y = y0; y < y0 + half; y++) for (let x = x0; x < x0 + half; x++) {
                    const i = (y * size + x) * 4;
                    r += data[i]; g += data[i + 1]; b += data[i + 2]; n++;
                }
                return {r: r / n, g: g / n, b: b / n};
            });

            // 가장 많이 보이는 선명한 색 (강조색용): 색상을 24칸으로 나눠 채도만큼 무게를 준다
            const bins = Array.from({length: 24}, () => ({w: 0, r: 0, g: 0, b: 0}));
            for (let i = 0; i < data.length; i += 4) {
                const [h, s, l] = rgbToHsl(data[i], data[i + 1], data[i + 2]);
                if (s < 0.25 || l < 0.12 || l > 0.9) continue;
                const bin = bins[Math.floor(h / 15) % 24];
                const w = s * (1 - Math.abs(l - 0.5));
                bin.w += w; bin.r += data[i] * w; bin.g += data[i + 1] * w; bin.b += data[i + 2] * w;
            }
            const best = bins.reduce((a, b) => (b.w > a.w ? b : a));
            const vivid = best.w > 6 ? {r: best.r / best.w, g: best.g / best.w, b: best.b / best.w} : null;
            resolve({regions, vivid});
        };
        img.onerror = () => resolve(null);
        img.src = src;
    });
}

function rgbToHsl(r, g, b) {
    r /= 255; g /= 255; b /= 255;
    const max = Math.max(r, g, b), min = Math.min(r, g, b), l = (max + min) / 2, d = max - min;
    if (!d) return [0, 0, l];
    const s = d / (1 - Math.abs(2 * l - 1));
    let h = max === r ? ((g - b) / d) % 6 : max === g ? (b - r) / d + 2 : (r - g) / d + 4;
    h *= 60;
    return [h < 0 ? h + 360 : h, s, l];
}

function setTint(color) {
    if (!color) {
        document.documentElement.style.removeProperty("--tint");
        return;
    }
    // 어두운 배경 위에서 잘 보이도록 밝기·채도를 맞춘다
    const [h, s] = rgbToHsl(color.r, color.g, color.b);
    const sat = Math.round(Math.min(0.85, Math.max(0.55, s)) * 100);
    document.documentElement.style.setProperty("--tint", `hsl(${Math.round(h)} ${sat}% 66%)`);
}

async function updateArtColors(thumbnailUrl) {
    if (currentArtwork === thumbnailUrl) return;
    currentArtwork = thumbnailUrl;
    if (!thumbnailUrl) {
        bgGradient.classList.remove("active");
        bgGradientNext.classList.remove("active");
        setTint(null);
        return;
    }
    const result = await readArtColors(thumbnailUrl);
    if (!result || currentArtwork !== thumbnailUrl) return;
    const {regions, vivid} = result;
    const dark = (c, f) => `${Math.round(c.r * f)},${Math.round(c.g * f)},${Math.round(c.b * f)}`;
    const accent = vivid || regions[1];
    const gradient = `
        radial-gradient(90% 70% at 15% 0%, rgba(${dark(regions[0], 0.7)},0.85) 0%, transparent 68%),
        radial-gradient(70% 60% at 90% 15%, rgba(${dark(accent, 0.6)},0.6) 0%, transparent 62%),
        radial-gradient(80% 60% at 40% 100%, rgba(${dark(regions[3], 0.4)},0.5) 0%, transparent 65%),
        #121212`;
    // 두 장을 겹쳐 천천히 바꾼다
    bgGradientNext.style.background = gradient;
    bgGradientNext.classList.add("active");
    setTint(vivid);
    setTimeout(() => {
        if (currentArtwork !== thumbnailUrl) return;
        bgGradient.style.background = gradient;
        bgGradient.classList.add("active");
        bgGradientNext.classList.remove("active");
    }, 1600);
}

// === 지금 재생 중 ===
const placeholder = albumArtEl.querySelector(".art-placeholder").cloneNode(true);
let shownArt = null;

function currentMeta(state = lastState) {
    return state?.current_file ? (state.track_meta?.[state.current_file] || {}) : null;
}

function trackName(path, meta) {
    return meta?.title || String(path || "").split(/[\\/]/).pop().replace(/\.(mp3|duet)$/i, "");
}

function setArt(el, thumb, alt) {
    if (thumb) {
        const img = new Image();
        img.alt = alt || "";
        img.decoding = "async";
        img.src = thumb;
        img.onerror = () => el.replaceChildren(placeholder.cloneNode(true));
        el.replaceChildren(img);
    } else {
        el.replaceChildren(placeholder.cloneNode(true));
    }
}

function renderNow(state) {
    const path = state.current_file;
    const meta = currentMeta(state);
    document.body.classList.toggle("has-track", !!path);

    trackTitleEl.textContent = path ? trackName(path, meta) : EMPTY_TITLE;
    trackTitleEl.title = path ? trackName(path, meta) : "";
    trackArtistEl.textContent = path ? (meta.artist || "") : EMPTY_ARTIST;

    nowMethodEl.innerHTML = miniMethodEl.innerHTML = methodBadge(meta);

    const thumb = meta?.thumbnail || "";
    if (thumb !== shownArt) {
        shownArt = thumb;
        albumArtEl.classList.toggle("is-empty", !thumb);
        setArt(albumArtEl, thumb, meta?.title);
        miniArt.replaceChildren();
        if (thumb) {
            const img = new Image();
            img.alt = "";
            img.src = thumb;
            miniArt.append(img);
        } else {
            miniArt.innerHTML = icon("note");
        }
        updateArtColors(thumb);
        // 플레이어 뒤에 앨범 아트를 흐리게 깐다
        playerBg.style.setProperty("--cover-bg",
            thumb ? `url(${JSON.stringify(new URL(thumb, location.href).href)})` : "none");
    }
    miniTitle.textContent = path ? trackName(path, meta) : "대기 중";
    miniArtist.textContent = path ? (meta.artist || "") : "";

    // 다음 곡
    const idx = state.playlist.indexOf(path);
    const nextPath = idx >= 0 ? state.playlist[idx + 1] : null;
    const nextPending = !nextPath && state.pending?.[0];
    if (nextPath || nextPending) {
        const name = nextPath ? trackName(nextPath, state.track_meta[nextPath]) : nextPending.title;
        upNextEl.innerHTML = `<b>다음 곡</b><span></span>`;
        upNextEl.querySelector("span").textContent = name + (nextPending ? " (받는 중)" : "");
        upNextEl.hidden = !path;
    } else {
        upNextEl.hidden = true;
    }
    automixChip.hidden = !state.automix_enabled || !path;

    updateMediaSession(state);
}

// 재생 상태 글자: 매 프레임 계산하지만 바뀔 때만 화면에 쓴다
let shownStatus = "";
function updateStatusText() {
    const state = lastState;
    const serverPlaying = !!(state?.is_playing && state.current_file);
    const audioOn = audioCtx?.state === "running";
    let eyebrow, sync;
    if (!state?.current_file) {
        eyebrow = "대기 중"; sync = ["idle", "대기 중"];
    } else if (!audioOn) {
        eyebrow = serverPlaying ? "재생 중" : "일시정지"; sync = ["off", "소리 꺼짐"];
    } else if (!serverPlaying) {
        eyebrow = "일시정지"; sync = ["paused", "일시정지됨"];
    } else if (!isPlaying) {
        eyebrow = "불러오는 중"; sync = ["loading", "맞추는 중"];
    } else {
        eyebrow = "지금 재생 중"; sync = ["playing", "함께 듣는 중"];
    }
    const key = `${eyebrow}|${sync[0]}|${serverPlaying}`;
    if (key === shownStatus) return;
    shownStatus = key;

    nowEyebrowText.textContent = eyebrow;
    document.body.classList.toggle("is-playing", serverPlaying);
    if (syncStateEl) {
        syncStateEl.dataset.state = sync[0];
        syncStateEl.querySelector(".sync-text").textContent = sync[1];
    }
    const label = serverPlaying ? "일시정지" : "재생";
    if (playPauseBtn) playPauseBtn.setAttribute("aria-label", label);
    if (miniPlay) miniPlay.setAttribute("aria-label", label);

    const meta = currentMeta();
    document.title = state?.current_file
        ? `${serverPlaying ? "▶ " : ""}${trackName(state.current_file, meta)} · 방 ${ROOM_CODE}`
        : DEFAULT_TITLE;
    if ("mediaSession" in navigator) {
        try { navigator.mediaSession.playbackState = serverPlaying ? "playing" : "paused"; } catch (e) {}
    }
}

// 잠금 화면·이어폰 버튼 (지원하는 브라우저만)
let mediaKey = null;
function updateMediaSession(state) {
    if (!("mediaSession" in navigator) || typeof MediaMetadata === "undefined") return;
    const meta = currentMeta(state);
    const key = state.current_file ? JSON.stringify([state.current_file, meta]) : "";
    if (key === mediaKey) return;
    mediaKey = key;
    try {
        navigator.mediaSession.metadata = state.current_file ? new MediaMetadata({
            title: trackName(state.current_file, meta),
            artist: meta.artist || "",
            album: `hajiMusicShare · 방 ${ROOM_CODE}`,
            artwork: meta.thumbnail ? [{src: new URL(meta.thumbnail, location.href).href}] : [],
        }) : null;
    } catch (e) {}
}

if (IS_HOST && "mediaSession" in navigator) {
    const handlers = {
        play: () => togglePlay(true),
        pause: () => togglePlay(false),
        nexttrack: () => skip(1),
        previoustrack: () => skip(-1),
    };
    for (const [action, fn] of Object.entries(handlers)) {
        try { navigator.mediaSession.setActionHandler(action, fn); } catch (e) {}
    }
}

// === 재생목록 ===
let lastQueueKey = null;
let automixBusy = false;
let playlistDrag = null;        // 끄는 동안에는 폴링으로 목록을 다시 그리지 않는다
let knownTracks = null;

function duetRunning(state) {
    const s = state?.duet_status;
    return !!s && !/^((VOCAL SWAP|ONE BACKING) )?(완료|실패|취소)/.test(s);
}

// 곡을 받는 작업 수 (오토믹스·듀엣 작업도 서버의 loading_count 에 들어 있어서 뺀다)
function downloadCount(state) {
    if (typeof state.loading_count !== "number") return state.is_loading ? 1 : 0;
    return Math.max(0, state.loading_count - (state.mixing ? 1 : 0) - (duetRunning(state) ? 1 : 0));
}

// 듀엣 곡을 만든 방식 스티커 (이름은 '만드는 방식' 화면과 같게). 일반 곡은 빈 문자열
const METHOD_NAMES = {mix: "DUET MIX", one_backing: "반주 하나로", swap: "VOCAL SWAP"};
function methodBadge(meta) {
    const name = METHOD_NAMES[meta?.method];
    return name ? `<span class="track-badge method-${meta.method}" title="만든 방식: ${name}">${name}</span>` : "";
}

function trackRowHtml(path, idx, state, mixed) {
    const meta = state.track_meta[path] || {};
    const title = trackName(path, meta);
    const current = path === state.current_file;
    const badge = methodBadge(meta) || (mixed.has(path) ? `<span class="track-badge mix" title="앞 곡과 자연스럽게 이어지는 오토믹스 버전">MIX</span>` : "");
    const thumb = meta.thumbnail ? `<img src="${escHtml(meta.thumbnail)}" alt="" loading="lazy" decoding="async">` : icon("note");
    return `<li class="track${current ? " is-current" : ""}" data-key="${escHtml(path)}" data-path="${escHtml(path)}"
            ${IS_HOST ? `tabindex="0" aria-label="${escHtml(title)}${current ? ", 지금 곡" : ""}"` : ""} ${current ? `aria-current="true"` : ""}>
        <div class="track-lead">
            <span class="track-index">${idx + 1}</span>
            ${IS_HOST ? `<button type="button" class="track-handle" tabindex="-1" aria-hidden="true" title="끌어서 순서 바꾸기">${icon("drag")}</button>` : ""}
        </div>
        <div class="track-thumb">${thumb}<span class="eq-overlay"><span class="eq"><i></i><i></i><i></i></span></span></div>
        <div class="track-info">
            <span class="track-title" title="${escHtml(title)}">${escHtml(title)}</span>
            <span class="track-sub">${badge}<span>${escHtml(meta.artist || "")}</span></span>
        </div>
        <span class="track-time">${meta.duration ? formatTime(meta.duration) : ""}</span>
        ${IS_HOST ? `<button type="button" class="icon-btn icon-btn-sm track-more" aria-haspopup="menu" aria-expanded="false"
                aria-label="${escHtml(title)} 메뉴" title="더 보기">${icon("more")}</button>` : ""}
    </li>`;
}

// 곡 받기 진행: 원형 링 + 퍼센트. 퍼센트를 모르는 단계(준비·MP3 변환)는 도는 링과 문구로
function progressText(p) {
    if (p.phase === "convert") return "MP3 로 바꾸는 중…";
    return typeof p.percent === "number" ? `받는 중 ${p.percent}%` : "받을 준비 중…";
}

function progressRingHtml(p) {
    const known = p.phase !== "convert" && typeof p.percent === "number";
    return `<span class="dl-ring${known ? "" : " is-indeterminate"}" style="--p:${known ? p.percent : 25}"
            role="progressbar" aria-label="곡 받기 진행" aria-valuemin="0" aria-valuemax="100"
            ${known ? `aria-valuenow="${p.percent}"` : ""} aria-valuetext="${progressText(p)}">
        <svg viewBox="0 0 36 36" aria-hidden="true"><circle class="dl-ring-track" cx="18" cy="18" r="15"/>
            <circle class="dl-ring-bar" cx="18" cy="18" r="15" pathLength="100"/></svg>
        <span class="dl-ring-text">${known ? p.percent : ""}</span>
    </span>`;
}

// 다시 그리지 않고 링과 문구만 바꾼다 (500ms 마다 목록 전체를 다시 그리면 메뉴·초점이 흔들림)
function patchProgress(row, p) {
    const ring = row?.querySelector(".dl-ring");
    if (!ring) return;
    const known = p.phase !== "convert" && typeof p.percent === "number";
    ring.classList.toggle("is-indeterminate", !known);
    ring.style.setProperty("--p", known ? p.percent : 25);
    ring.querySelector(".dl-ring-text").textContent = known ? p.percent : "";
    if (known) ring.setAttribute("aria-valuenow", p.percent); else ring.removeAttribute("aria-valuenow");
    ring.setAttribute("aria-valuetext", progressText(p));
    const sub = row.querySelector(".dl-sub");
    if (sub) sub.textContent = progressText(p);
}

function pendingRowHtml(t, idx) {
    return `<li class="track is-pending${t.downloading ? " is-downloading" : ""}" data-key="p:${escHtml(t.id)}" data-pending="${escHtml(t.id)}"
            ${IS_HOST ? `tabindex="0"` : ""}>
        <div class="track-lead"><span class="track-index">${idx + 1}</span></div>
        <div class="track-thumb">${t.downloading ? progressRingHtml(t) : icon("clock")}</div>
        <div class="track-info">
            <span class="track-title" title="${escHtml(t.title)}">${escHtml(t.title)}</span>
            <span class="track-sub"><span${t.downloading ? ` class="dl-sub"` : ""}>${t.downloading ? progressText(t) : "차례를 기다리는 중"}</span></span>
        </div>
        <span class="track-time">${t.duration ? formatTime(t.duration) : ""}</span>
        ${IS_HOST ? `<button type="button" class="icon-btn icon-btn-sm track-more" aria-haspopup="menu" aria-expanded="false"
                aria-label="${escHtml(t.title)} 메뉴" title="더 보기">${icon("more")}</button>` : ""}
    </li>`;
}

function renderQueue(state) {
    if (playlistStatusEl) playlistStatusEl.textContent = state.playlist_status || "";
    if (playlistDrag) return;
    const pending = state.pending || [];
    const duet = duetRunning(state);
    const downloads = state.downloads || [];
    // 목록 받기(제목·ID 가져오는 중)처럼 진행값이 없는 받기 작업은 예전처럼 도는 줄 하나로
    const others = Math.max(0, downloadCount(state) - downloads.length);
    const shape = pending.map(({phase, percent, ...rest}) => rest);
    const key = JSON.stringify([state.playlist, state.current_file, state.track_meta, shape,
                                downloads.map(d => d.id), others > 0, duet && state.duet_status,
                                Object.keys(state.mix_map || {})]);
    if (key === lastQueueKey) {
        for (const t of pending) if (t.downloading) patchProgress(playlistEl.querySelector(`[data-pending="${CSS.escape(t.id)}"]`), t);
        for (const d of downloads) patchProgress(playlistEl.querySelector(`[data-download="${CSS.escape(d.id)}"]`), d);
        return;
    }
    lastQueueKey = key;

    const list = state.playlist;
    const meta = state.track_meta || {};
    const mixed = new Set(Object.values(state.mix_map || {}).map(v => v.next));

    // 다시 그린 뒤에도 같은 곡에 초점을 둔다 (키보드 사용자)
    const focused = document.activeElement?.closest?.("#playlist .track");
    const focusKey = focused?.dataset.key;
    const focusMore = document.activeElement?.classList.contains("track-more");

    let html = list.map((path, i) => trackRowHtml(path, i, state, mixed)).join("");
    html += pending.map((t, i) => pendingRowHtml(t, list.length + i)).join("");
    const loadingRow = (title, sub) => `<li class="track is-loading">
            <div class="track-lead"></div>
            <div class="track-thumb"><span class="spinner" aria-hidden="true"></span></div>
            <div class="track-info">
                <span class="track-title">${title}</span>
                <span class="track-sub"><span>${sub}</span></span>
            </div>
        </li>`;
    const downloadTitle = IS_HOST ? "곡 가져오는 중…" : "호스트가 곡을 추가하는 중…";
    html += downloads.map(d => `<li class="track is-loading" data-download="${escHtml(d.id)}">
            <div class="track-lead"></div>
            <div class="track-thumb">${progressRingHtml(d)}</div>
            <div class="track-info">
                <span class="track-title">${downloadTitle}</span>
                <span class="track-sub"><span class="dl-sub">${progressText(d)}</span></span>
            </div>
        </li>`).join("");
    if (others) html += loadingRow(downloadTitle, "YouTube 에서 받고 있어요");
    if (duet) html += loadingRow("듀엣 곡 만드는 중", escHtml(state.duet_status));
    if (!list.length && !pending.length && !downloads.length && !others && !duet) {
        html = `<li class="queue-empty">
            <span class="empty-icon">${icon(IS_HOST ? "link" : "headphones")}</span>
            <strong>${IS_HOST ? "첫 곡을 추가해 보세요" : "아직 곡이 없어요"}</strong>
            <p>${IS_HOST ? "YouTube 곡·플레이리스트 링크를 위 칸에 붙여 넣으면 여기에 쌓여요."
                         : "호스트가 곡을 추가하면 여기에 나타나고, 같은 순간에 함께 들려요."}</p>
        </li>`;
    }
    playlistEl.innerHTML = html;

    const total = list.reduce((sum, p) => sum + (meta[p]?.duration || 0), 0);
    trackCountEl.textContent = `${list.length}곡` + (total >= 60 ? ` · ${formatTotal(total)}` : "")
        + (pending.length ? ` · 대기 ${pending.length}곡` : "");
    tabCount.textContent = list.length + pending.length ? String(list.length + pending.length) : "";

    if (focusKey) {
        const row = [...playlistEl.querySelectorAll(".track")].find(r => r.dataset.key === focusKey);
        const target = focusMore ? row?.querySelector(".track-more") : row;
        target?.focus({preventScroll: true});
    }
    if (menuState) {
        const row = rowByKey(menuState.key);
        if (!row) closeMenu(false);
        else row.querySelector(".track-more")?.setAttribute("aria-expanded", "true");
    }
}

function rowByKey(key) {
    return [...playlistEl.querySelectorAll(".track")].find(r => r.dataset.key === key) || null;
}

// 넓은 화면에서 곡이 바뀌면 재생목록 안에서 지금 곡이 보이도록
let scrolledTo = null;
function revealCurrent(state) {
    if (!state.current_file || state.current_file === scrolledTo || playlistDrag) return;
    scrolledTo = state.current_file;
    if (!isPanelScroll()) return;
    const row = playlistEl.querySelector(".track.is-current");
    if (!row) return;
    const box = queueScroll.getBoundingClientRect(), r = row.getBoundingClientRect();
    if (r.top < box.top + 8 || r.bottom > box.bottom - 8) {
        // 컴퓨터 화면은 통째로 배율(--fit)이 걸려 있어 화면 px 를 CSS px 로 바꿔서 스크롤
        queueScroll.scrollBy({top: (r.top - box.top) / fitScale() - 80, behavior: "smooth"});
    }
}

// 컴퓨터 배치(1152×720 화면을 통째로 맞춤)인지, 그 배율은 얼마인지 (room.html 맨 앞 스크립트가 정함)
const isCanvas = () => document.body.classList.contains("is-canvas");
const fitScale = () => parseFloat(getComputedStyle(document.documentElement).getPropertyValue("--fit")) || 1;

function isPanelScroll() {
    const o = getComputedStyle(queueScroll).overflowY;
    return o === "auto" || o === "scroll";
}

// === 곡 고르기·옮기기 (호스트) ===
function selectTrack(path) {
    if (!lastState) return;
    if (path === lastState.current_file) {
        if (!lastState.is_playing) togglePlay(true);
        return;
    }
    playbackCommand("set_state", {current_file: path, position: 0, is_playing: true});
}

function moveTrack(path, index) {
    lastQueueKey = null;          // 서버 결과로 다시 그리기
    return playbackCommand("move", {path, index});
}

function removeTrack(path) {
    const title = trackName(path, lastState?.track_meta?.[path]);
    return playbackCommand("remove_from_playlist", {path, delete_file: true})
        .then(ok => { if (ok) toast(`'${title}'을(를) 목록에서 뺐어요`); });
}

function removePending(id) {
    return postRoom("remove_pending", {id}).then(refreshState).catch(showError);
}

if (IS_HOST) {
    playlistEl.addEventListener("click", e => {
        const row = e.target.closest(".track");
        if (!row) return;
        const more = e.target.closest(".track-more");
        if (more) {
            e.stopPropagation();
            if (menuState?.key === row.dataset.key) closeMenu(true);
            else openMenu(row, more);
            return;
        }
        if (e.target.closest(".track-handle")) return;
        if (row.dataset.path) selectTrack(row.dataset.path);
    });

    playlistEl.addEventListener("keydown", e => {
        const row = e.target.closest(".track");
        if (!row || e.target !== row) return;
        const path = row.dataset.path;
        const rows = [...playlistEl.querySelectorAll(".track[data-key]")];
        const i = rows.indexOf(row);
        if ((e.key === "Enter" || e.key === " ") && path) {
            e.preventDefault();
            selectTrack(path);
        } else if (e.altKey && (e.key === "ArrowUp" || e.key === "ArrowDown") && path) {
            e.preventDefault();
            const idx = lastState.playlist.indexOf(path);
            const to = idx + (e.key === "ArrowUp" ? -1 : 1);
            if (to >= 0 && to < lastState.playlist.length) moveTrack(path, to);
        } else if (e.key === "ArrowUp" || e.key === "ArrowDown") {
            e.preventDefault();
            rows[i + (e.key === "ArrowUp" ? -1 : 1)]?.focus();
        } else if (e.key === "ContextMenu" || e.key === "Delete" || (e.shiftKey && e.key === "F10")) {
            e.preventDefault();
            openMenu(row, row.querySelector(".track-more"));
        }
    });

    playlistEl.addEventListener("pointerdown", e => {
        const handle = e.target.closest(".track-handle");
        const row = handle?.closest(".track[data-path]");
        if (row) startPlaylistDrag(e, row, row.dataset.path);
    });
}

// 손잡이를 끌어 순서 변경. 포인터 이벤트라 마우스·터치·펜 모두 같은 코드로 동작한다.
// 끄는 동안 줄(li)을 실제로 옮기므로 포인터 캡처 대신 document 에서 이동·놓기를 받는다.
function startPlaylistDrag(e, li, path) {
    if (e.button > 0 || playlistDrag || changingPlayback) return;
    e.preventDefault();
    closeMenu(false);
    const rows = () => [...playlistEl.querySelectorAll(".track[data-path]")];
    const panel = isPanelScroll();
    const scroller = panel ? queueScroll : document.scrollingElement;
    const from = rows().indexOf(li);
    const pointerId = e.pointerId;
    let lastY = e.clientY;
    playlistDrag = {path};
    li.classList.add("is-dragging");
    document.body.classList.add("is-dragging");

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
    // 스크롤 영역 위·아래 끝 근처로 끌면 스크롤 (위쪽 막대·미니 플레이어에 가린 부분은 빼고)
    const autoScroll = () => {
        let top = 0, bottom = window.innerHeight;
        if (panel) {
            const box = queueScroll.getBoundingClientRect();
            top = box.top; bottom = box.bottom;
        } else {
            top = topbar.getBoundingClientRect().bottom;
            if (miniPlayer.classList.contains("is-visible")) bottom = miniPlayer.getBoundingClientRect().top;
        }
        const edge = 56;
        const dy = lastY < top + edge ? -Math.ceil((top + edge - lastY) / 4)
                 : lastY > bottom - edge ? Math.ceil((lastY - bottom + edge) / 4) : 0;
        if (dy) { scroller.scrollBy(0, Math.max(-18, Math.min(18, dy))); place(); }
    };
    const scrollTimer = setInterval(autoScroll, 30);
    const onMove = ev => {
        if (ev.pointerId !== pointerId) return;
        ev.preventDefault();
        lastY = ev.clientY;
        place();
    };
    const onKey = ev => { if (ev.key === "Escape") finish({pointerId, type: "cancel"}); };
    const finish = ev => {
        if (ev.pointerId !== pointerId) return;
        document.removeEventListener("pointermove", onMove);
        document.removeEventListener("pointerup", finish);
        document.removeEventListener("pointercancel", finish);
        document.removeEventListener("keydown", onKey, true);
        clearInterval(scrollTimer);
        li.classList.remove("is-dragging");
        document.body.classList.remove("is-dragging");
        playlistDrag = null;
        const to = rows().indexOf(li);
        if (ev.type === "pointerup" && to !== from) moveTrack(path, to);
        else { lastQueueKey = null; if (lastState) renderQueue(lastState); }   // 취소면 원래대로
    };
    document.addEventListener("pointermove", onMove, {passive: false});
    document.addEventListener("pointerup", finish);
    document.addEventListener("pointercancel", finish);
    document.addEventListener("keydown", onKey, true);
}

// === 곡 메뉴 ===
let menuState = null;     // {key, path?, pendingId?}

function menuItem(action, iconName, label, danger) {
    return `<button type="button" class="menu-item${danger ? " danger" : ""}" role="menuitem" data-action="${action}">
        ${icon(iconName)}<span>${label}</span></button>`;
}

function openMenu(row, button) {
    if (!row || !button || !lastState) return;
    closeMenu(false);
    const path = row.dataset.path;
    const pendingId = row.dataset.pending;
    const state = lastState;
    let head, items = "";

    if (path) {
        const meta = state.track_meta[path] || {};
        const list = state.playlist;
        const idx = list.indexOf(path);
        const cur = list.indexOf(state.current_file);
        const isCurrent = path === state.current_file;
        const nextIdx = idx < cur ? cur : cur + 1;
        head = {title: trackName(path, meta), sub: meta.artist || "", thumb: meta.thumbnail};
        if (!isCurrent) items += menuItem("play", "play", "지금 재생");
        else if (!state.is_playing) items += menuItem("resume", "play", "이어서 재생");
        if (!isCurrent && cur >= 0 && idx !== cur + 1) items += menuItem("next", "queue-next", "다음 곡으로");
        if (idx > 0) items += menuItem("up", "up", "위로 한 칸");
        if (idx < list.length - 1) items += menuItem("down", "down", "아래로 한 칸");
        items += `<div class="menu-sep" role="separator"></div>`;
        items += menuItem("remove", "trash", "목록에서 삭제", true);
        menuState = {key: row.dataset.key, path, nextIdx, idx};
    } else if (pendingId) {
        const t = (state.pending || []).find(p => p.id === pendingId);
        head = {title: t?.title || "", sub: t?.downloading ? "받는 중…" : "차례를 기다리는 중"};
        items = menuItem("remove-pending", "close", t?.downloading ? "받기 취소" : "목록에서 빼기", true);
        menuState = {key: row.dataset.key, pendingId};
    } else {
        return;
    }

    trackMenu.innerHTML = `<div class="menu-head">
            <span class="track-thumb">${head.thumb ? `<img src="${escHtml(head.thumb)}" alt="">` : icon("note")}</span>
            <span class="menu-head-text"><span class="menu-head-title"></span><span class="menu-head-sub"></span></span>
        </div>${items}`;
    trackMenu.querySelector(".menu-head-title").textContent = head.title;
    trackMenu.querySelector(".menu-head-sub").textContent = head.sub;

    menuBackdrop.hidden = false;
    trackMenu.hidden = false;
    button.setAttribute("aria-expanded", "true");

    // 넓은 화면: 버튼 옆 (휴대폰은 CSS 가 아래쪽 시트로 바꾼다)
    const r = button.getBoundingClientRect();
    const mw = trackMenu.offsetWidth, mh = trackMenu.offsetHeight;
    const left = Math.max(8, Math.min(r.right - mw, window.innerWidth - mw - 8));
    let top = r.bottom + 6;
    if (top + mh > window.innerHeight - 8) top = Math.max(8, r.top - mh - 6);
    trackMenu.style.left = left + "px";
    trackMenu.style.top = top + "px";
    trackMenu.querySelector(".menu-item")?.focus({preventScroll: true});
}

function closeMenu(returnFocus) {
    if (!menuState) return;
    const key = menuState.key;
    menuState = null;
    trackMenu.hidden = true;
    menuBackdrop.hidden = true;
    const button = rowByKey(key)?.querySelector(".track-more");
    button?.setAttribute("aria-expanded", "false");
    if (returnFocus) button?.focus({preventScroll: true});
}

trackMenu.addEventListener("click", e => {
    const item = e.target.closest(".menu-item");
    if (!item || !menuState) return;
    const m = menuState;
    closeMenu(true);
    switch (item.dataset.action) {
        case "play": selectTrack(m.path); break;
        case "resume": togglePlay(true); break;
        case "next": moveTrack(m.path, m.nextIdx).then(ok => ok && toast("다음 곡으로 옮겼어요")); break;
        case "up": moveTrack(m.path, m.idx - 1); break;
        case "down": moveTrack(m.path, m.idx + 1); break;
        case "remove": removeTrack(m.path); break;
        case "remove-pending": removePending(m.pendingId); break;
    }
});

trackMenu.addEventListener("keydown", e => {
    const items = [...trackMenu.querySelectorAll(".menu-item")];
    const i = items.indexOf(document.activeElement);
    if (e.key === "ArrowDown" || e.key === "ArrowUp") {
        e.preventDefault();
        const d = e.key === "ArrowDown" ? 1 : -1;
        items[(i + d + items.length) % items.length]?.focus();
    } else if (e.key === "Home" || e.key === "End") {
        e.preventDefault();
        items[e.key === "Home" ? 0 : items.length - 1]?.focus();
    } else if (e.key === "Tab") {
        e.preventDefault();
        closeMenu(true);
    }
});

menuBackdrop.addEventListener("click", () => closeMenu(false));
menuBackdrop.addEventListener("contextmenu", e => { e.preventDefault(); closeMenu(false); });
window.addEventListener("resize", () => closeMenu(false));
queueScroll.addEventListener("scroll", () => { if (isPanelScroll()) closeMenu(false); }, {passive: true});

// === 재생 (Web Audio) ===
function getLocalCurrentTime() {
    if (!currentBuffer) return 0;
    const elapsed = isPlaying ? audioCtx.currentTime - startTime : 0;
    return Math.min(currentBuffer.duration, Math.max(0, startOffset + elapsed));
}

// 아직 소리를 켜지 않았거나 불러오는 중일 때: 서버 기준 위치
function serverPosition() {
    const s = lastState;
    if (!s?.current_file) return 0;
    const elapsed = s.is_playing ? Math.max(0, s.server_time - s.position_time) + (performance.now() - lastReceivedAt) / 1000 : 0;
    const duration = currentMeta(s)?.duration || Infinity;
    return Math.min(duration, s.position + elapsed);
}

function currentPosition() {
    return currentBuffer && currentPath === lastState?.current_file ? getLocalCurrentTime() : serverPosition();
}

async function decodeTrack(path) {
    if (Studio.isStudioPath(path)) return Studio.load(path);
    const response = await fetch("/stream/" + ROOM_CODE + "?file=" + encodeURIComponent(path));
    if (!response.ok) throw new Error("오디오 파일을 가져올 수 없어요.");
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
        if (IS_HOST) finishCurrentTrack();
    };
    isPlaying = true;
}

function finishCurrentTrack() {
    if (currentPath && currentPath === lastState?.current_file) {
        return playbackCommand("remove_from_playlist", {path: currentPath, finished: true});
    }
}

let decodeFailed = null;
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
    let buffer;
    try {
        buffer = await loadBuffer(path);
    } catch (error) {
        if (decodeFailed !== path) {
            decodeFailed = path;
            toast(`이 곡을 재생하지 못했어요: ${error.message}`, "error");
        }
        return;
    }
    if (version !== readVersion || changingPlayback) return;

    // 서버 시각 차이로 경과 시간을 구하고, 여기서 디코딩하느라 걸린 시간도 더한다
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
        if (IS_HOST) await finishCurrentTrack();
    } else if (!isPlaying || Math.abs(getLocalCurrentTime() - position) > (anchorChanged ? 0.05 : DRIFT_TOLERANCE)) {
        startSource(position);
    }

    if (next && !bufferCache.has(next)) loadBuffer(next).catch(() => {});
}

// === 상태 그리기 ===
function renderState(state, previous) {
    renderNow(state);
    renderQueue(state);
    revealCurrent(state);
    renderHostTools(state, previous);
    updateWelcome(state);
    Studio.onState(state);
    Studio.setBusy(duetRunning(state));
    syncDuetConfirm(state);
    renderPeople(state, previous);
    updateMini();
    if (previous) announce(state, previous);
}

// === 참가자 목록 · 닉네임 ===
const NICK_KEY = "hajiNickname";
const peopleList = byId("peopleList");
const nameModal = byId("nameModal");
const nameInput = byId("nameInput");
const nameError = byId("nameError");
let peopleKey = "";
let nameAsked = false;
let nameRequired = false;

function savedNick() {
    try { return (localStorage.getItem(NICK_KEY) || "").replace(/\s+/g, " ").trim(); } catch (e) { return ""; }
}

function personRow(p) {
    const initial = escHtml([...p.name][0] || "?");
    const badges = (p.host ? `<span class="chip chip-accent">호스트</span>` : "")
                 + (p.me ? `<span class="chip">나</span>` : "");
    return `<li class="person${p.me ? " is-me" : ""}${p.away ? " is-away" : ""}" data-id="${escHtml(p.id)}">
        <span class="person-avatar" aria-hidden="true">${initial}</span>
        <span class="person-main">
            <span class="person-name" title="${escHtml(p.name)}">${escHtml(p.name)}</span>
            <span class="person-status">${p.away ? "자리 비움" : "접속 중"}</span>
        </span>
        <span class="person-badges">${badges}</span>
    </li>`;
}

function renderPeople(state, previous) {
    const people = state.members || [];
    const key = JSON.stringify(people);
    if (key !== peopleKey) {
        peopleKey = key;
        peopleList.innerHTML = people.map(personRow).join("");
        const here = people.filter(p => !p.away).length;
        byId("peopleCount").textContent = here === people.length ? `${people.length}명` : `${people.length}명 · 접속 ${here}`;
        byId("peopleTabCount").textContent = people.length || "";
    }
    // 들어옴 / 나감 알림 (나 자신과 첫 화면은 빼고). 초대 링크로 온 사람은 닉네임을 정한 뒤에 알린다
    if (previous?.members) {
        const before = new Map(previous.members.map(p => [p.id, p]));
        const now = new Set(people.map(p => p.id));
        for (const p of people) {
            if (!p.me && p.named && !before.get(p.id)?.named) toast(`${p.name}님이 들어왔어요`);
        }
        for (const p of previous.members) if (!now.has(p.id) && !p.me && p.named) toast(`${p.name}님이 나갔어요`);
    }
    maybeAskName(state);
}

// 초대 링크로 바로 들어와 닉네임이 없으면: 기억해 둔 이름을 쓰거나 한 번 묻는다
function maybeAskName(state) {
    if (nameAsked || !state.me || state.me.named) return;
    if (welcome && !welcome.hidden) return;          // 소리 켜기 카드를 먼저 닫은 뒤
    nameAsked = true;
    const saved = savedNick();
    if (saved && [...saved].length <= 16) {
        submitName(saved).catch(() => openNameModal(true));
        return;
    }
    openNameModal(true);
}

function openNameModal(required) {
    nameRequired = required;
    byId("nameTitle").textContent = required ? "닉네임 정하기" : "이름 바꾸기";
    byId("nameCancel").hidden = required;
    nameInput.value = lastState?.me?.named ? lastState.me.name.replace(/ \(\d+\)$/, "") : savedNick();
    nameError.textContent = "";
    nameInput.removeAttribute("aria-invalid");
    openModal(nameModal);
    nameInput.focus();
    nameInput.select();
}

async function submitName(raw) {
    const name = raw.replace(/\s+/g, " ").trim();
    if (!name) throw new Error("닉네임을 입력해 주세요 (공백만은 안 돼요)");
    if ([...name].length > 16) throw new Error("닉네임은 16자까지 쓸 수 있어요");
    const result = await postRoom("name", {name});
    try { localStorage.setItem(NICK_KEY, name); } catch (e) {}
    await refreshState();
    return result.name;
}

byId("nameForm").addEventListener("submit", async e => {
    e.preventDefault();
    const save = byId("nameSave");
    save.disabled = true;
    try {
        const name = await submitName(nameInput.value);
        closeModal(nameModal);
        toast(name === nameInput.value.replace(/\s+/g, " ").trim() ? `'${name}'(으)로 정했어요`
              : `같은 이름이 있어서 '${name}'(으)로 정했어요`, "success");
    } catch (error) {
        nameError.textContent = error.message;
        nameInput.setAttribute("aria-invalid", "true");
        nameInput.focus();
    } finally {
        save.disabled = false;
    }
});
nameInput.addEventListener("input", () => { nameError.textContent = ""; nameInput.removeAttribute("aria-invalid"); });
byId("nameCancel").onclick = () => closeModal(nameModal);
nameModal.addEventListener("click", e => { if (e.target === nameModal && !nameRequired) closeModal(nameModal); });
byId("renameBtn").onclick = () => openNameModal(false);

function renderHostTools(state, previous) {
    if (!IS_HOST) return;
    const idx = state.playlist.indexOf(state.current_file);
    playPauseBtn.disabled = idx < 0;
    seekBar.disabled = idx < 0;
    prevBtn.disabled = idx < 0;
    nextBtn.disabled = idx < 0 || idx === state.playlist.length - 1;
    if (miniPlay) miniPlay.disabled = idx < 0;
    const miniNext = byId("miniNext");
    if (miniNext) miniNext.disabled = nextBtn.disabled;
    if (!automixBusy) automixBtn.setAttribute("aria-checked", String(!!state.automix_enabled));

    const task = duetRunning(state) ? "듀엣: " + state.duet_status
        : state.mixing ? "오토믹스: 곡 사이 이음새 만드는 중" : "";
    taskChip.hidden = !task;
    if (task) taskChip.querySelector(".task-text").textContent = task;
    if (duetStatus && state.duet_status && state.duet_status !== previous?.duet_status) {
        duetStatus.textContent = state.duet_status;
    }
    if (state.load_error !== previous?.load_error) setLoadError(state.load_error || "");
}

// 상태가 바뀐 순간 알려 줄 것들 (처음 그릴 때는 알리지 않음)
let expectSingles = 0;
function announce(state, previous) {
    if (!IS_HOST) return;
    if (state.load_error && state.load_error !== previous.load_error) {
        toast(state.load_error, "error");
        expectSingles = Math.max(0, expectSingles - 1);
    }
    // 직접 넣은 곡이 도착하면 알림 (플레이리스트에서 받은 곡은 목록에서 바로 보이므로 생략)
    const before = new Set(previous.playlist);
    const added = state.playlist.filter(p => !before.has(p) && !Studio.isStudioPath(p)
        && !Object.values(state.mix_map || {}).some(v => v.next === p));
    const nowPending = new Set((state.pending || []).map(t => t.id));
    const fromPending = (previous.pending || []).filter(t => t.downloading && !nowPending.has(t.id)).length;
    let singles = Math.min(expectSingles, Math.max(0, added.length - fromPending));
    for (const p of added.slice(added.length - singles)) {
        toast(`추가했어요 · ${trackName(p, state.track_meta[p])}`, "success");
    }
    expectSingles -= singles;

    if (state.playlist_status && state.playlist_status !== previous.playlist_status
        && /목록에 넣었어요/.test(state.playlist_status)) {
        toast(state.playlist_status, "success", 4500);
    }
    const wasRunning = duetRunning(previous);
    if (wasRunning && !duetRunning(state) && state.duet_status) {
        const failed = /실패/.test(state.duet_status);
        if (/취소/.test(state.duet_status)) toast(state.duet_status);
        else toast(failed ? state.duet_status : "듀엣 곡이 준비됐어요. 재생목록에서 확인해 보세요", failed ? "error" : "success", 5000);
    }
}

// === 세션 (탭 ID, 방 종료, IP 당 페이지 1개) ===
// 탭마다 다른 ID. 새로고침해도 같은 탭이면 유지된다 (sessionStorage).
const CLIENT_ID = (() => {
    const key = "msv3_client_id";
    let id = null;
    try { id = sessionStorage.getItem(key); } catch (e) {}
    if (!id) {
        id = (crypto.randomUUID ? crypto.randomUUID() : String(Math.random()).slice(2) + Date.now());
        try { sessionStorage.setItem(key, id); } catch (e) {}
    }
    return id;
})();
let sessionClosed = false;

function closeSession(title, message) {
    if (sessionClosed) return;
    sessionClosed = true;
    try { stopCurrentSource(); } catch (e) {}
    closeMenu(false);
    hideWelcome();
    byId("sessionNoticeTitle").textContent = title;
    byId("sessionNoticeText").textContent = message;
    openModal(byId("sessionNotice"));
    document.title = title;
}

// 탭을 닫거나 다른 곳으로 이동하면 페이지 자리를 바로 반납 (같은 IP 로 곧바로 다시 들어올 수 있게)
window.addEventListener("pagehide", () => {
    if (!sessionClosed) {
        navigator.sendBeacon("/api/leave/" + ROOM_CODE + "?client=" + encodeURIComponent(CLIENT_ID));
    }
});

// 페이지 안 확인 상자 (브라우저 confirm 은 재생·동기화까지 멈춰서 쓰지 않음)
let modalReturn = null;
function openModal(modal) {
    modalReturn = document.activeElement;
    modal.hidden = false;
    document.body.classList.add("modal-open");
    modal.querySelector(".btn")?.focus({preventScroll: true});
}

function closeModal(modal) {
    modal.hidden = true;
    if (!document.querySelector(".modal:not([hidden]), .welcome:not([hidden])")) {
        document.body.classList.remove("modal-open");
    }
    modalReturn?.focus?.({preventScroll: true});
    modalReturn = null;
}

// Tab 이 확인 상자 밖으로 나가지 않게
document.addEventListener("keydown", e => {
    if (e.key !== "Tab") return;
    const modal = document.querySelector(".modal:not([hidden]) .modal-card, .welcome:not([hidden]) .welcome-card");
    if (!modal) return;
    const items = [...modal.querySelectorAll("button, a[href], input, textarea, select")].filter(el => !el.disabled);
    if (!items.length) return;
    const first = items[0], last = items[items.length - 1];
    if (!modal.contains(document.activeElement)) { e.preventDefault(); first.focus(); }
    else if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
    else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
});

const endSessionBtn = byId("endSessionBtn");
const endConfirm = byId("endConfirm");
endSessionBtn.onclick = () => {
    if (IS_HOST) openModal(endConfirm);
    else endSession();
};
byId("endConfirmNo").onclick = () => closeModal(endConfirm);

// 듀엣 만들기 전 주의: 서버 작업이 받은 곡을 들고 답을 기다린다 (답이 없으면 서버가 시간이 지나 취소)
const duetConfirm = byId("duetConfirm");
let shownConfirm = null;
function syncDuetConfirm(state) {
    if (!IS_HOST) return;
    const c = state.duet_confirm;
    if (c && c.id !== shownConfirm) {
        shownConfirm = c.id;
        byId("duetConfirmKind").textContent = c.label;
        byId("duetConfirmReasons").innerHTML = c.reasons.map(r => `<li>${escHtml(r)}</li>`).join("");
        toastBox?.replaceChildren();       // 좁은 화면에서 알림이 답 버튼을 가리지 않게
        if (duetConfirm.hidden) openModal(duetConfirm);
    } else if (!c && shownConfirm) {
        shownConfirm = null;
        if (!duetConfirm.hidden) closeModal(duetConfirm);
    }
}
function answerDuetConfirm(proceed) {
    const id = shownConfirm;
    closeModal(duetConfirm);
    if (!id) return;
    postRoom("duet_confirm", {id, proceed}).then(refreshState).catch(error => {
        shownConfirm = null;               // 답이 전달되지 않았으면 다음 상태에서 다시 묻는다
        toast(error.message, "error");
    });
}
byId("duetConfirmNo").onclick = () => answerDuetConfirm(false);
byId("duetConfirmYes").onclick = () => answerDuetConfirm(true);
byId("endConfirmYes").onclick = () => endSession();
endConfirm.addEventListener("click", e => { if (e.target === endConfirm) closeModal(endConfirm); });

async function endSession() {
    endSessionBtn.disabled = true;
    byId("endConfirmYes").disabled = true;
    sessionClosed = true;
    try { stopCurrentSource(); } catch (e) {}
    const url = IS_HOST
        ? "/api/end/" + ROOM_CODE
        : "/api/leave/" + ROOM_CODE + "?exit=1&client=" + encodeURIComponent(CLIENT_ID);
    try {
        await fetch(url, {method: "POST"});
    } finally {
        location.href = IS_HOST ? "/?notice=ended" : "/?notice=left";
    }
}

// === 폴링 ===
let failures = 0;

async function refreshState() {
    if (changingPlayback || sessionClosed) return;
    const version = ++readVersion;
    try {
        const response = await fetch("/api/state/" + ROOM_CODE,
                                     {cache: "no-store", headers: {"X-Client-Id": CLIENT_ID}});
        if (response.status === 404) {
            const info = await response.json().catch(() => ({}));
            closeSession("방이 닫혔어요", info.message || "호스트가 세션을 종료해서 방이 사라졌어요.");
            return;
        }
        if (response.status === 409) {
            const info = await response.json().catch(() => ({}));
            closeSession("다른 페이지에서 열려 있어요", info.message || "이 IP에서 이미 다른 방 페이지가 열려 있어요.");
            return;
        }
        if (!response.ok) throw new Error("방 상태를 가져올 수 없어요.");
        const state = await response.json();
        if (version !== readVersion) return;
        connectionOk();
        const previous = lastState;
        lastState = state;
        lastReceivedAt = performance.now();
        renderState(state, previous);
        await syncPlayer(state, lastReceivedAt, version);
    } catch (error) {
        if (version === readVersion) connectionLost();
    }
}

function connectionLost() {
    failures++;
    if (failures >= 3 && netBanner.hidden) netBanner.hidden = false;
}

function connectionOk() {
    if (!netBanner.hidden) {
        netBanner.hidden = true;
        toast("다시 연결됐어요", "success");
    }
    failures = 0;
}

async function poll() {
    await refreshState();
    if (!sessionClosed) setTimeout(poll, failures ? Math.min(4000, 500 * failures) : 500);
}

// 결과: 성공하면 true
async function playbackCommand(action, data) {
    if (!IS_HOST || changingPlayback) return false;
    // 이 명령 전에 시작한 읽기·디코딩은 무시
    changingPlayback = true;
    readVersion++;
    let ok = true;
    try {
        await postRoom(action, data);
    } catch (error) {
        ok = false;
        showError(error);
    } finally {
        changingPlayback = false;
    }
    await refreshState();
    return ok;
}

// === 화면 갱신 (매 프레임) ===
let shownSecond = -1, shownDuration = -1;

function uiLoop() {
    const hasLocal = currentBuffer && currentPath === lastState?.current_file;
    const time = hasLocal ? getLocalCurrentTime() : serverPosition();
    const duration = hasLocal ? currentBuffer.duration : (currentMeta()?.duration || 0);
    if (!seeking) {
        seekBar.max = duration;
        seekBar.value = time;
    }
    const shown = seeking ? Number(seekBar.value) : time;
    const pct = duration ? Math.min(100, shown / duration * 100) : 0;
    progressEl.style.setProperty("--p", pct + "%");
    miniFill.style.width = pct + "%";
    const sec = Math.floor(shown);
    if (sec !== shownSecond || duration !== shownDuration) {
        shownSecond = sec;
        shownDuration = duration;
        currentTimeLabel.textContent = formatTime(shown);
        durationLabel.textContent = formatTime(duration);
        seekBar.setAttribute("aria-valuetext", `${formatTime(shown)} / ${formatTime(duration)}`);
    }
    updateStatusText();
    if (currentBuffer?.isDuet && hasLocal) Studio.tick(currentBuffer, getLocalCurrentTime(), isPlaying);
    else Studio.hideMeter();

    const transition = lastState?.mix_map?.[currentPath];
    if (IS_HOST && isPlaying && !changingPlayback && lastState.automix_enabled
        && transition && getLocalCurrentTime() >= transition.t1) finishCurrentTrack();
    requestAnimationFrame(uiLoop);
}

// === 호스트 조작 ===
function togglePlay(play) {
    if (!IS_HOST || !lastState?.current_file) return;
    const want = play ?? !lastState.is_playing;
    if (want === lastState.is_playing) return;
    playbackCommand("set_state", {position: currentPosition(), is_playing: want});
}

function skip(delta) {
    if (!IS_HOST || !lastState?.current_file) return;
    // 이전: 3초 넘게 들었으면 처음부터, 아니면 앞 곡
    if (delta < 0 && currentPosition() > 3) {
        seekTo(0);
        return;
    }
    const index = lastState.playlist.indexOf(lastState.current_file);
    const path = lastState.playlist[index + delta];
    if (path) playbackCommand("set_state", {current_file: path, position: 0, is_playing: true});
    else if (delta < 0) seekTo(0);
}

function seekTo(position) {
    if (!IS_HOST || !lastState?.current_file) return;
    const duration = currentBuffer?.duration || currentMeta()?.duration || 0;
    position = Math.max(0, Math.min(duration ? duration - 0.25 : position, position));
    if (!Number.isFinite(position)) return;
    seeking = false;
    progressEl.classList.remove("is-seeking");
    // 호스트는 바로 반영하고, 게스트는 같은 서버 기준점으로 맞춘다
    if (currentBuffer && currentPath === lastState.current_file) {
        if (isPlaying) startSource(position);
        else startOffset = position;
    }
    playbackCommand("set_state", {position, is_playing: lastState.is_playing});
}

if (IS_HOST) {
    playPauseBtn.onclick = () => togglePlay();
    prevBtn.onclick = () => skip(-1);
    nextBtn.onclick = () => skip(1);
    miniPlay.onclick = () => togglePlay();
    byId("miniNext").onclick = () => skip(1);

    seekBar.addEventListener("input", () => {
        seeking = true;
        progressEl.classList.add("is-seeking");
    });
    seekBar.addEventListener("change", () => seekTo(Number(seekBar.value)));
    seekBar.addEventListener("blur", () => {
        seeking = false;
        progressEl.classList.remove("is-seeking");
    });
    // 화살표는 5초, PageUp/Down 은 30초씩
    seekBar.addEventListener("keydown", e => {
        const steps = {ArrowLeft: -5, ArrowDown: -5, ArrowRight: 5, ArrowUp: 5, PageDown: -30, PageUp: 30};
        if (e.key in steps) {
            e.preventDefault();
            seekTo(currentPosition() + steps[e.key]);
        } else if (e.key === "Home" || e.key === "End") {
            e.preventDefault();
            seekTo(e.key === "Home" ? 0 : Infinity);
        }
    });
}

// === 음량 ===
function updateVolume() {
    const level = muted ? 0 : volumeValue;
    if (masterGain) masterGain.gain.setTargetAtTime(level, masterGain.context.currentTime, 0.015);
    volumeBar.value = level;
    volumeBar.style.setProperty("--v", level * 100 + "%");
    iconVol.style.display = level ? "" : "none";
    iconMute.style.display = level ? "none" : "";
    muteBtn.setAttribute("aria-pressed", String(!level));
    muteBtn.setAttribute("aria-label", level ? "음소거" : "음소거 해제");
    if (miniMute) {
        miniMute.setAttribute("aria-pressed", String(!level));
        miniMute.setAttribute("aria-label", level ? "음소거" : "음소거 해제");
    }
    try { localStorage.setItem("msv3_audio", JSON.stringify({volume: volumeValue, muted, ...earLevels})); } catch (e) {}
}

function toggleMute() {
    muted = !muted;
    if (!muted && volumeValue === 0) volumeValue = 0.5;
    updateVolume();
}

volumeBar.oninput = () => {
    volumeValue = Number(volumeBar.value);
    muted = volumeValue === 0;
    updateVolume();
};
muteBtn.onclick = toggleMute;
if (miniMute) miniMute.onclick = toggleMute;
updateVolume();

// 왼쪽·오른쪽 귀 음량: 음량 테두리(또는 L R 버튼)를 누르면 열리고, 다시 누르거나 바깥을 누르면 닫힌다
const volBox = byId("volBox"), earBtn = byId("earBtn"), earPanel = byId("earPanel");
// 닫힌(닫히는 중인) 동안은 inert 라서 막대를 누르거나 초점을 둘 수 없다. 움직임은 room.css
const earOpen = () => !earPanel.inert;
function setEarPanel(open) {
    earPanel.inert = !open;
    earPanel.classList.toggle("is-open", open);
    earBtn.setAttribute("aria-expanded", String(open));
    if (open && !isCanvas()) earPanel.scrollIntoView({block: "nearest", behavior: smooth()});
}
setEarPanel(false);
earPanel.hidden = false;
for (const [ear, id] of [["left", "earLeft"], ["right", "earRight"]]) {
    const bar = byId(id);
    const show = () => {
        const percent = Math.round(earLevels[ear] * 100) + "%";
        byId(id + "Val").textContent = percent;
        bar.style.setProperty("--v", percent);
    };
    bar.value = earLevels[ear];
    show();
    bar.oninput = () => {
        earLevels[ear] = Number(bar.value);
        if (earGains) earGains[ear].gain.setTargetAtTime(earLevels[ear], audioCtx.currentTime, 0.015);
        show();
        updateVolume();
    };
}
const volControl = el => el?.closest?.("#muteBtn, #volumeBar, #earPanel");
let volPressed = null;
document.addEventListener("pointerdown", e => {
    volPressed = e.target;
    if (earOpen() && !volBox.contains(e.target)) setEarPanel(false);
});
volBox.addEventListener("click", e => {
    // 막대를 끌다가 테두리 위에서 놓아도 click 이 오므로, 누르기 시작한 곳도 본다 (detail 0 은 키보드)
    if (volControl(e.target) || (e.detail && volControl(volPressed))) return;
    setEarPanel(!earOpen());
});

// === 곡 추가 (호스트) ===
const YT_HOSTS = new Set(["youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be"]);
const VIDEO_ID = /^[A-Za-z0-9_-]{11}$/;

// 붙여 넣은 링크가 무엇인지 미리 알려 준다 (최종 판단은 서버)
function linkKind(raw) {
    const text = raw.trim();
    if (!text) return {kind: "", text: DEFAULT_HINT};
    let u;
    try { u = new URL(/^[a-z][a-z0-9+.-]*:\/\//i.test(text) ? text : "https://" + text); }
    catch (e) { return {kind: "warn", text: "YouTube 링크를 붙여 넣어 주세요", block: true}; }
    const host = u.hostname.toLowerCase();
    if (!YT_HOSTS.has(host)) {
        return host.includes(".") ? {kind: "warn", text: "YouTube 링크만 넣을 수 있어요", block: true}
                                  : {kind: "warn", text: "YouTube 링크를 붙여 넣어 주세요", block: true};
    }
    const list = u.searchParams.get("list");
    const segs = u.pathname.split("/").filter(Boolean);
    const video = host === "youtu.be" ? segs[0]
        : u.searchParams.get("v") || (["shorts", "live", "embed", "v", "e"].includes(segs[0]) ? segs[1] : null);
    if (list && /^[A-Za-z0-9_-]{2,64}$/.test(list)) {
        if (["WL", "LL", "LM"].includes(list) || list.startsWith("RDMM")) {
            return VIDEO_ID.test(video || "")
                ? {kind: "warn", text: "본인 목록은 가져올 수 없어서 이 곡 하나만 넣어요"}
                : {kind: "warn", text: "'좋아요'·'나중에 볼 동영상' 같은 본인 목록은 가져올 수 없어요"};
        }
        return list.startsWith("RD")
            ? {kind: "ok", text: "추천 믹스 · 앞에서부터 차례로 받아요"}
            : {kind: "ok", text: "플레이리스트 · 곡을 앞에서부터 차례로 받아요"};
    }
    if (VIDEO_ID.test(video || "")) return {kind: "ok", text: "곡 1개를 추가해요 (20분 이하)"};
    return {kind: "warn", text: "곡이나 플레이리스트 링크가 아닌 것 같아요"};
}

function updateHint() {
    if (!urlHint) return;
    const k = linkKind(urlInput.value);
    urlHint.dataset.kind = k.kind;
    urlHint.textContent = k.text;
    return k;
}

function setLoadError(text) {
    if (!loadError) return;
    loadError.textContent = text;
    urlInput?.setAttribute("aria-invalid", String(!!text));
}

if (IS_HOST) {
    urlInput.addEventListener("input", () => {
        updateHint();
        if (loadError.textContent) setLoadError("");
    });

    addForm.addEventListener("submit", async e => {
        e.preventDefault();
        const url = urlInput.value.trim();
        if (!url) {
            urlInput.focus();
            urlHint.dataset.kind = "warn";
            urlHint.textContent = "YouTube 링크를 먼저 붙여 넣어 주세요";
            return;
        }
        const kind = updateHint();
        if (kind?.block) {
            setLoadError(kind.text);
            urlInput.focus();
            return;
        }
        loadBtn.disabled = true;
        loadBtn.classList.add("is-busy");
        setLoadError("");
        try {
            const result = await postRoom("load", {url});
            urlInput.value = "";
            updateHint();
            if (result.playlist) toast("플레이리스트를 읽는 중이에요");
            else { expectSingles++; toast("곡을 가져오는 중이에요"); }
            if (matchMedia("(pointer: coarse)").matches) urlInput.blur();
            await refreshState();
        } catch (error) {
            setLoadError(error.message);
            urlInput.focus();
        } finally {
            loadBtn.disabled = false;
            loadBtn.classList.remove("is-busy");
        }
    });

    // 클립보드에서 바로 붙여넣기 (https·localhost 에서만 가능)
    if (navigator.clipboard?.readText && window.isSecureContext) {
        pasteBtn.hidden = false;
        pasteBtn.onclick = async () => {
            try {
                const text = (await navigator.clipboard.readText()).trim();
                if (!text) { toast("클립보드가 비어 있어요"); return; }
                urlInput.value = text;
                updateHint();
                urlInput.focus();
            } catch (e) {
                toast("클립보드를 읽지 못했어요. 칸에 직접 붙여 넣어 주세요", "error");
            }
        };
    }

    // 입력 칸 밖에서 붙여 넣어도 YouTube 링크면 칸에 넣어 준다
    document.addEventListener("paste", e => {
        if (isTyping(e.target) || document.body.classList.contains("modal-open")) return;
        const text = (e.clipboardData?.getData("text") || "").trim();
        if (!text || linkKind(text).block) return;
        e.preventDefault();
        urlInput.value = text;
        updateHint();
        urlInput.focus();
        urlInput.scrollIntoView({block: "nearest", behavior: "smooth"});
    });

    // 오토믹스: 누르자마자 바뀐 것처럼 보이고, 서버 결과로 확정
    automixBtn.onclick = async () => {
        if (automixBusy) return;
        automixBusy = true;
        const want = automixBtn.getAttribute("aria-checked") !== "true";
        automixBtn.setAttribute("aria-checked", String(want));
        try {
            const result = await postRoom("automix");
            toast(result.automix_enabled ? "오토믹스를 켰어요 · 곡과 곡 사이를 자연스럽게 이어요" : "오토믹스를 껐어요");
        } catch (error) {
            automixBtn.setAttribute("aria-checked", String(!want));
            showError(error);
        } finally {
            automixBusy = false;
        }
        await refreshState();
    };
}

// === 방 코드 복사 · 초대 ===
(() => {
    const btn = byId("roomCodeBtn");
    let timer = null;
    btn.addEventListener("click", async () => {
        const ok = await copyText(ROOM_CODE);
        btn.classList.toggle("copied", ok);
        clearTimeout(timer);
        timer = setTimeout(() => btn.classList.remove("copied"), 1600);
        toast(ok ? `방 코드 ${ROOM_CODE}를 복사했어요` : "복사하지 못했어요. 코드를 직접 알려 주세요", ok ? "success" : "error");
    });

    byId("inviteBtn").addEventListener("click", async () => {
        const url = `${location.origin}/room/${ROOM_CODE}`;
        // 휴대폰: 공유 시트 / 컴퓨터: 링크 복사
        if (navigator.share && matchMedia("(pointer: coarse)").matches) {
            try {
                await navigator.share({title: "hajiMusicShare", text: `방 ${ROOM_CODE}에서 같이 음악 들어요`, url});
                return;
            } catch (e) {
                if (e.name === "AbortError") return;
            }
        }
        const ok = await copyText(url);
        toast(ok ? "초대 링크를 복사했어요. 친구에게 보내 주세요" : `복사하지 못했어요: ${url}`, ok ? "success" : "error", 4500);
    });
})();

// === 미니 플레이어 (휴대폰·세로 화면에서 재생 화면이 위로 지나가면) ===
let transportVisible = true;

function updateMini() {
    const show = !isCanvas() && !transportVisible && !!lastState?.current_file && !sessionClosed;
    if (miniPlayer.classList.contains("is-visible") === show) return;
    miniPlayer.classList.toggle("is-visible", show);
    document.body.classList.toggle("has-mini", show);
}

if ("IntersectionObserver" in window) {
    new IntersectionObserver(([entry]) => {
        transportVisible = entry.isIntersecting && entry.intersectionRatio > 0.5;
        updateMini();
    }, {rootMargin: "-64px 0px 0px 0px", threshold: [0, 0.5, 1]}).observe(document.querySelector(".transport"));
}
window.addEventListener("resize", updateMini);

byId("miniOpen").addEventListener("click", () => {
    window.scrollTo({top: 0, behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth"});
});

// === 오른쪽 탭: 재생목록 | 듀엣 (어느 화면이든 하나만 보인다) ===
const sideTabs = [...document.querySelectorAll(".side-tab")];
const smooth = () => matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth";

function setSide(side, focusTab) {
    document.body.dataset.side = side;
    for (const tab of sideTabs) {
        const on = tab.dataset.side === side;
        tab.setAttribute("aria-selected", String(on));
        tab.tabIndex = on ? 0 : -1;
        if (on && focusTab) tab.focus();
    }
}

for (const tab of sideTabs) {
    tab.addEventListener("click", () => setSide(tab.dataset.side));
    tab.addEventListener("keydown", e => {
        if (e.key !== "ArrowLeft" && e.key !== "ArrowRight") return;
        e.preventDefault();
        const i = sideTabs.indexOf(tab) + (e.key === "ArrowRight" ? 1 : -1);
        setSide(sideTabs[(i + sideTabs.length) % sideTabs.length].dataset.side, true);
    });
}
setSide("queue");

// 플레이어의 듀엣 버튼(헤드폰) → 듀엣 탭의 '듣는 방식'으로
byId("duetJump").addEventListener("click", () => {
    setSide("duet");
    const card = byId("duetCard");
    if (isCanvas()) card.scrollIntoView({block: "nearest", behavior: smooth()});
    else byId("tabDuet").scrollIntoView({block: "start", behavior: smooth()});
    card.focus({preventScroll: true});
});

// 위쪽 막대: 내려가면 배경을 깐다
const onScroll = () => topbar.classList.toggle("is-scrolled", window.scrollY > 4);
window.addEventListener("scroll", onScroll, {passive: true});
onScroll();

// === 단축키 ===
// Space/K 재생·정지 · N 다음 · P 이전 · ←/→ 5초 · M 음소거 · / 곡 추가 칸 · Esc 닫기
document.addEventListener("keydown", e => {
    if (e.key === "Escape") {
        if (menuState) closeMenu(true);
        else if (!endConfirm.hidden) closeModal(endConfirm);
        else if (!duetConfirm.hidden) answerDuetConfirm(false);
        else if (!nameModal.hidden && !nameRequired) closeModal(nameModal);
        else if (earOpen()) { setEarPanel(false); earBtn.focus(); }
        return;
    }
    if (e.defaultPrevented || e.ctrlKey || e.metaKey || e.altKey) return;
    if (isTyping(e.target) || document.body.classList.contains("modal-open") || menuState) return;
    const onControl = e.target.closest?.("button, a, [role=switch], .track, input");
    const key = e.key.length === 1 ? e.key.toLowerCase() : e.key;

    if (key === "m") { e.preventDefault(); toggleMute(); return; }
    if (!IS_HOST) return;
    if ((key === " " && !onControl) || key === "k") { e.preventDefault(); togglePlay(); }
    else if (key === "n") { e.preventDefault(); skip(1); }
    else if (key === "p") { e.preventDefault(); skip(-1); }
    else if ((key === "ArrowLeft" || key === "ArrowRight") && !(e.target.type === "range")) {
        e.preventDefault();
        seekTo(currentPosition() + (key === "ArrowLeft" ? -5 : 5));
    } else if (key === "/") {
        e.preventDefault();
        setSide("queue");
        urlInput.focus();
        urlInput.scrollIntoView({block: "nearest"});
    }
});

poll();
requestAnimationFrame(uiLoop);
