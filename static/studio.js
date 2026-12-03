// === 듀엣 스튜디오 (추가 기능) ===
// 서버가 만든 메인/서브(/화음) 트랙을 동시에 재생하면서, 분석 데이터(.duet)와 방 설정에 따라
// 좌우 위치·볼륨을 실시간으로 바꾼다. 호스트와 게스트가 같은 위치·같은 설정으로 계산하므로
// 호스트가 설정을 바꾸면 게스트도 똑같이 들린다.
//
// room.js 가 쓰는 함수: Studio.isStudioPath, load, start, stop, tick, onState
// (audioCtx, masterGain, ROOM_CODE, ROLE 은 room.js / 템플릿의 전역)

const Studio = (() => {
    const DEFAULT = {
        mode: "stereo", pan: 1.0, swap: false, sweep: 16,
        other_gain: 0.15, loud: false, chorus: false, harmony_gain: 0.35,
    };
    const MODE_LABEL = {
        stereo: "좌우 고정", sweep: "좌우 넘기기",
        alternate: "소절마다 번갈아", follow: "높은 목소리 메인",
    };
    const STEMS = ["main", "sub", "harmony"];

    let settings = { ...DEFAULT };
    let nodes = null;          // { bus, main:{src,gain,pan}, sub:{...}, harmony:{...} }
    let lastApply = 0;
    let lastMeter = 0;
    let pendingSend = null;
    let sending = false;
    let settingsVersion = 0;

    const meterEl = document.getElementById("studioMeter");

    function isStudioPath(p) {
        return !!p && String(p).endsWith(".duet");
    }

    // ---------- 불러오기 ----------
    async function fetchBuffer(name) {
        const r = await fetch(`/stream/${ROOM_CODE}?file=${encodeURIComponent(name)}`,
                              { credentials: "include" });
        if (!r.ok) throw new Error(`stem ${name}: ${r.status}`);
        return await audioCtx.decodeAudioData(await r.arrayBuffer());
    }

    async function load(path) {
        const r = await fetch(`/api/duet_manifest/${ROOM_CODE}?file=${encodeURIComponent(path)}`,
                              { credentials: "include" });
        if (!r.ok) throw new Error(`manifest ${r.status}`);
        const manifest = await r.json();
        const buffers = {};
        await Promise.all(Object.entries(manifest.stems).map(async ([k, name]) => {
            buffers[k] = await fetchBuffer(name);
        }));
        const duration = Math.min(...Object.values(buffers).map(b => b.duration));
        return { isDuet: true, duration, buffers, manifest };
    }

    // ---------- 재생 ----------
    function stop() {
        if (!nodes) return;
        const n = nodes;
        nodes = null;
        for (const k of STEMS) {
            if (n[k]) {
                n[k].src.onended = null;
                try { n[k].src.stop(); } catch (e) {}
            }
        }
        setTimeout(() => { try { n.bus.disconnect(); } catch (e) {} }, 200);
    }

    // 모든 스템을 같은 시각(when)·같은 위치(offset)에서 시작. onended 는 메인 소스에 room.js 가 붙인다.
    function start(track, when, offset) {
        stop();
        // 두 곡이 겹치는 모드에서 소리가 깨지지 않게 가벼운 리미터
        const bus = audioCtx.createDynamicsCompressor();
        bus.threshold.value = -4;
        bus.knee.value = 4;
        bus.ratio.value = 10;
        bus.attack.value = 0.003;
        bus.release.value = 0.25;
        bus.connect(masterGain);

        const n = { bus };
        for (const k of STEMS) {
            const buf = track.buffers[k];
            if (!buf) continue;
            const src = audioCtx.createBufferSource();
            src.buffer = buf;
            const gain = audioCtx.createGain();
            const pan = audioCtx.createStereoPanner();
            src.connect(gain);
            gain.connect(pan);
            pan.connect(bus);
            n[k] = { src, gain, pan };
        }
        nodes = n;
        applyMix(computeMix(track, offset), true);
        for (const k of STEMS) {
            if (n[k]) n[k].src.start(when, Math.min(offset, n[k].src.buffer.duration));
        }
        return n.main.src;
    }

    // ---------- 믹스 계산 (호스트/게스트 동일) ----------
    function frameIndex(man, t) {
        const len = man.frames.am.length;
        return Math.max(0, Math.min(len - 1, Math.floor(t * man.fps)));
    }

    function phraseIndex(man, t) {
        // t 이전에 지나간 소절 경계 개수 (이진 탐색)
        const b = man.phrases;
        let lo = 0, hi = b.length;
        while (lo < hi) {
            const mid = (lo + hi) >> 1;
            if (b[mid] <= t) lo = mid + 1; else hi = mid;
        }
        return lo;
    }

    function computeMix(track, t) {
        const s = settings;
        const man = track.manifest;
        const f = man.frames;
        const i = frameIndex(man, t);
        const P = s.pan;
        const sideMain = s.swap ? 1 : -1;      // 기본: 메인 왼쪽(-1), 서브 오른쪽(+1)

        let gM = 1, gS = 1;
        let pM = sideMain * P, pS = -sideMain * P;
        let active = null;
        let note = "";

        if (s.mode === "sweep") {
            // 1-1 좌우 자연스럽게 넘기기: 두 곡이 가운데를 지나 서로 자리를 바꿨다 돌아옴
            const c = Math.cos(2 * Math.PI * t / s.sweep);
            pM = sideMain * P * c;
            pS = -pM;
        } else if (s.mode === "alternate") {
            // 1-2 소절마다 번갈아
            active = phraseIndex(man, t) % 2 === 0 ? "main" : "sub";
        } else if (s.mode === "follow") {
            // 1-3 높게 부르는 쪽을 자동으로 메인
            active = f.high[i] ? "sub" : "main";
        }

        if (active) {
            const actVocal = active === "main" ? f.am[i] : f.as[i];
            const othVocal = active === "main" ? f.as[i] : f.am[i];
            let gOther = s.other_gain;
            // 2-2 코러스 메꾸기: 메인 쪽이 쉬는데 다른 쪽이 노래하면 다른 쪽을 올림
            if (s.chorus && !actVocal && othVocal) {
                gOther = Math.max(gOther, 0.85);
                note = "코러스 메꾸는 중";
            }
            if (active === "main") {
                gM = 1; gS = gOther;
                pM = sideMain * P * 0.35; pS = -sideMain * P;
            } else {
                gS = 1; gM = gOther;
                pS = -sideMain * P * 0.35; pM = sideMain * P;
            }
        }

        // 2-1 성량 맞춤: 둘 다 노래할 때 작은 쪽을 큰 쪽 크기로 (최대 +6dB)
        if (s.loud && f.am[i] && f.as[i] && f.vm[i] != null && f.vs[i] != null) {
            const d = f.vm[i] - f.vs[i];
            const boost = Math.min(Math.pow(10, Math.abs(d) / 20), 2.0);
            if (d > 0) gS *= boost; else gM *= boost;
            const mx = Math.max(gM, gS);
            if (mx > 1) { gM /= mx; gS /= mx; }
            if (boost > 1.12) note = note || `성량 맞춤 +${(20 * Math.log10(boost)).toFixed(0)}dB`;
        }

        const gH = track.buffers.harmony ? s.harmony_gain : 0;
        return { gM, gS, gH, pM, pS, active, note };
    }

    function setParam(param, v, tc, immediate) {
        const now = audioCtx.currentTime;
        if (immediate) {
            param.cancelScheduledValues(now);
            param.setValueAtTime(v, now);
        } else {
            param.setTargetAtTime(v, now, tc);
        }
    }

    function applyMix(m, immediate = false) {
        if (!nodes) return;
        // 소절 전환은 빠르게(0.12s), 좌우 이동은 부드럽게(0.35s) 따라감 → 자연스러운 이동
        const panTc = settings.mode === "sweep" ? 0.05 : 0.35;
        setParam(nodes.main.gain.gain, m.gM, 0.12, immediate);
        setParam(nodes.main.pan.pan, m.pM, panTc, immediate);
        setParam(nodes.sub.gain.gain, m.gS, 0.12, immediate);
        setParam(nodes.sub.pan.pan, m.pS, panTc, immediate);
        if (nodes.harmony) {
            setParam(nodes.harmony.gain.gain, m.gH, 0.2, immediate);
            setParam(nodes.harmony.pan.pan, 0, 0.2, immediate);
        }
    }

    // room.js 의 화면 갱신 루프에서 매 프레임 호출
    function tick(track, t, playing) {
        const now = performance.now();
        if (playing && nodes && now - lastApply > 40) {
            lastApply = now;
            applyMix(computeMix(track, t));
        }
        if (now - lastMeter > 250) {
            lastMeter = now;
            updateMeter(track, t);
        }
    }

    // ---------- 표시 ----------
    function sideName(p) {
        return p < -0.33 ? "왼쪽" : p > 0.33 ? "오른쪽" : "가운데";
    }

    function updateMeter(track, t) {
        if (!meterEl) return;
        if (!track || !track.isDuet) {
            meterEl.style.display = "none";
            return;
        }
        const m = computeMix(track, t);
        const pct = v => `${Math.round(v * 100)}%`;
        let txt = `🎧 ${MODE_LABEL[settings.mode] || settings.mode} · 메인 ${sideName(m.pM)} ${pct(m.gM)} · 서브 ${sideName(m.pS)} ${pct(m.gS)}`;
        if (track.buffers.harmony) txt += ` · 화음 ${pct(m.gH)}`;
        if (m.note) txt += ` · ${m.note}`;
        meterEl.textContent = txt;
        meterEl.style.display = "block";
    }

    function hideMeter() {
        if (meterEl) meterEl.style.display = "none";
    }

    // ---------- 설정 (서버 상태) ----------
    function onState(s) {
        if (s.studio) {
            // 호스트가 방금 바꾼 값은 서버 반영 전까지 로컬 값을 유지
            if (!pendingSend && !sending) settings = { ...DEFAULT, ...s.studio };
            syncControls();
        }
    }

    // ---------- 호스트 UI ----------
    const $ = id => document.getElementById(id);
    const ui = {
        panel: $("extraPanel"), btn: $("extraBtn"),
        mode: $("studioMode"), swap: $("studioSwap"), pan: $("studioPan"),
        sweep: $("studioSweep"), sweepVal: $("studioSweepVal"),
        other: $("studioOther"), harm: $("studioHarm"),
        loud: $("studioLoud"), chorus: $("studioChorus"),
        create: $("studioBtn"), same: $("studioSame"), key: $("studioKey"),
        harmony: $("studioHarmony"), status: $("duetStatus"),
    };

    function syncControls() {
        if (ROLE !== "host" || !ui.mode) return;
        const set = (el, v) => { if (el && document.activeElement !== el) el.value = v; };
        set(ui.mode, settings.mode);
        set(ui.pan, settings.pan);
        set(ui.sweep, settings.sweep);
        set(ui.other, settings.other_gain);
        set(ui.harm, settings.harmony_gain);
        if (ui.loud) ui.loud.checked = !!settings.loud;
        if (ui.chorus) ui.chorus.checked = !!settings.chorus;
        if (ui.sweepVal) ui.sweepVal.textContent = `${Math.round(settings.sweep)}초`;
        if (ui.swap) ui.swap.setAttribute("aria-pressed", String(settings.swap));
    }

    async function flushSettings() {
        pendingSend = null;
        if (sending) return;
        sending = true;
        const version = settingsVersion;
        try {
            await postRoom("studio_settings", settings);
        } catch (error) {
            ui.status.textContent = error.message;
        } finally {
            sending = false;
            if (version !== settingsVersion && !pendingSend) flushSettings();
        }
    }

    function sendSettings(partial) {
        settings = { ...settings, ...partial };      // 호스트는 바로 반영
        syncControls();
        if (pendingSend) clearTimeout(pendingSend);
        settingsVersion++;
        pendingSend = setTimeout(flushSettings, 120);
    }

    if (ROLE === "host" && ui.panel) {
        ui.btn.onclick = () => {
            ui.panel.hidden = !ui.panel.hidden;
            ui.btn.setAttribute("aria-expanded", String(!ui.panel.hidden));
            ui.btn.querySelector("span").textContent = ui.panel.hidden ? "▾" : "▴";
        };
        ui.mode.onchange = () => sendSettings({ mode: ui.mode.value });
        ui.swap.onclick = () => sendSettings({ swap: !settings.swap });
        ui.pan.oninput = () => sendSettings({ pan: Number(ui.pan.value) });
        ui.sweep.oninput = () => sendSettings({ sweep: Number(ui.sweep.value) });
        ui.other.oninput = () => sendSettings({ other_gain: Number(ui.other.value) });
        ui.harm.oninput = () => sendSettings({ harmony_gain: Number(ui.harm.value) });
        ui.loud.onchange = () => sendSettings({ loud: ui.loud.checked });
        ui.chorus.onchange = () => sendSettings({ chorus: ui.chorus.checked });

        async function createDuet(endpoint, options) {
            const mainUrl = $("duetMainUrl").value.trim();
            const subUrl = $("duetSubUrl").value.trim();
            if (!mainUrl || !subUrl) {
                ui.status.textContent = "메인/서브 URL을 모두 입력하세요";
                return;
            }
            setBusy(true);
            ui.status.textContent = "요청 중...";
            try {
                await postRoom(endpoint, {main_url: mainUrl, sub_url: subUrl, ...options});
                await refreshState();
            } catch (error) {
                ui.status.textContent = error.message;
                setBusy(false);
            }
        }
        ui.create.onclick = () => createDuet("studio", {
            same_song: ui.same.value === "1", key_match: ui.key.value, harmony: ui.harmony.checked,
        });
        $("duetBtn").onclick = () => createDuet("duet", { match_key: true });
        $("duetRawBtn").onclick = () => createDuet("duet", { match_key: false });
        syncControls();
    }

    function setBusy(busy) {
        if (ui.create) ui.create.disabled = busy;
        if ($("duetBtn")) $("duetBtn").disabled = busy;
        if ($("duetRawBtn")) $("duetRawBtn").disabled = busy;
    }

    return { isStudioPath, load, start, stop, tick, onState, hideMeter, setBusy, computeMix };
})();
