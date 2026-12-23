// === 듀엣 스튜디오 (추가 기능) ===
// 서버가 만든 메인/서브(/화음) 트랙을 동시에 재생하면서, 분석 데이터(.duet)와 방 설정에 따라
// 좌우 위치·볼륨을 실시간으로 바꾼다. 호스트와 게스트가 같은 위치·같은 설정으로 계산하므로
// 호스트가 설정을 바꾸면 게스트도 똑같이 들린다.
//
// DUET MIX(.duet 의 kind == "lr")는 서버가 섞은 파일 없이 원곡 두 개 + 설정값(키 차이, 시간 대응표,
// 음량 배율)만 받는다. 키 맞춤·시간 정렬은 Signalsmith Stretch(WASM, MIT) 노드가 브라우저에서 실시간으로 한다.
//
// room.js 가 쓰는 함수: Studio.isStudioPath, load, start, stop, tick, onState, hideMeter, setBusy
// (audioCtx, masterGain, currentBuffer, postRoom, refreshState, toast, ROOM_CODE, ROLE 은 room.js / 템플릿의 전역)

const Studio = (() => {
    const DEFAULT = {
        mode: "stereo", pan: 1.0, swap: false, both: false, sweep: 16,
        other_gain: 0.15, loud: false, chorus: false, harmony_gain: 0.35,
        key: "normal", place: "lr", vshift: 0,
    };
    // Stretch 노드는 자기 지연을 보정하려면 조금 앞서 예약해야 한다 → DUET MIX 는 이만큼 늦게 시작
    const LR_LEAD = 0.15;
    const MODE_LABEL = {
        stereo: "좌우 고정", sweep: "좌우 넘기기",
        alternate: "소절마다 번갈아", follow: "높은 목소리 메인",
    };
    const STEMS = ["main", "sub", "harmony"];
    // 보컬 분리 듀엣 (VOCAL SWAP / 반주 하나로): 스템 이름, 길이 기준 스템, 시간 대응표·키를 따르는 보컬.
    // DUET MIX 와 같은 엔진(원본 스템 + 설정값을 브라우저에서 실시간으로)으로 재생한다
    const LAYER_KINDS = {
        swap: { base: "backing", stems: ["backing", "vocal"], warped: "vocal", body: "swap" },
        one_backing: { base: "main_acc", stems: ["main_acc", "main_voc", "sub_voc"], warped: "sub_voc",
                       body: "onebacking" },
    };
    const VOCAL_FADE = 2.5;    // 반주가 먼저 끝나 보컬이 잘릴 때 페이드아웃 (초)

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
        const layered = LAYER_KINDS[manifest.kind];
        if (manifest.kind === "lr" || layered) {
            // 메인(보컬 듀엣은 반주) 타임라인 기준 길이. 서브는 시간 대응표로 메인에 맞춰 재생한다
            const base = buffers[layered ? layered.base : "main"];
            const track = { isDuet: true, duration: base.duration, buffers, manifest,
                            startLead: LR_LEAD };
            track.stretch = await prepareStretch(audioCtx, track);
            track.dispose = () => Object.values(track.stretch).forEach(disposeStretch);
            return track;
        }
        const duration = Math.min(...Object.values(buffers).map(b => b.duration));
        return { isDuet: true, duration, buffers, manifest };
    }

    // ---------- DUET MIX (브라우저 믹스) ----------
    // 시간 대응표: [[메인 시각, 서브 시각], ...] 꺾은선. 마지막 구간은 그대로 연장한다
    function mapTime(knots, t) {
        let j = 0;
        while (j < knots.length - 2 && knots[j + 1][0] <= t) j++;
        const [t0, s0] = knots[j], [t1, s1] = knots[j + 1];
        return s0 + (t - t0) * (s1 - s0) / (t1 - t0);
    }

    function isPlainShift(knots) {   // 서브 = 메인 + 일정한 시간 (속도 그대로)
        if (knots.length !== 2) return false;
        const [[t0, s0], [t1, s1]] = knots;
        return Math.abs((s1 - s0) / (t1 - t0) - 1) < 1e-4;
    }

    function lrSemitones(man, k, s = settings) {
        return s.key !== "off" && man.lower === k ? man.pitch_shift : 0;
    }

    // Stretch 노드가 필요한 쪽: 키를 올릴 수 있는 쪽, 속도가 바뀌거나 구간이 건너뛰는 서브
    function needsStretch(man, k) {
        const L = LAYER_KINDS[man.kind];
        if (L) return k === L.warped && (!!man.vocal_shift || !isPlainShift(man.time_map));
        return (man.lower === k && man.pitch_shift > 0) || (k === "sub" && !isPlainShift(man.time_map));
    }

    // 이 듀엣의 스템(소리 줄) 이름들
    function sideKeys(man) {
        return LAYER_KINDS[man.kind]?.stems || ["main", "sub"];
    }

    // VOCAL SWAP 보컬 위치: 자동 제안 + 호스트 슬라이더(박 단위, + 면 보컬이 늦게 나옴)
    function layerShift(man, s = settings) {
        return man.kind === "swap" ? (man.suggested_shift || 0) - (s.vshift || 0) * (man.beat || 0.5) : 0;
    }

    // 스템 하나를 어떻게 재생할지: 시간 대응표(없으면 메인 시각 그대로)와 반음
    function sidePlan(man, k, s = settings) {
        const L = LAYER_KINDS[man.kind];
        if (!L) return { knots: k === "sub" ? man.time_map : null, semis: lrSemitones(man, k, s) };
        if (k !== L.warped) return { knots: null, semis: 0 };       // 반주·메인 곡은 손대지 않는다
        const sh = layerShift(man, s);
        return { knots: sh ? man.time_map.map(([t, v]) => [t, v + sh]) : man.time_map,
                 semis: s.key !== "off" ? (man.vocal_shift || 0) : 0 };
    }

    // 이 값이 바뀌면 재생 중인 소리를 다시 예약해야 한다
    function launchSig(man, s = settings) {
        return man.kind === "swap" ? `${s.key}|${s.vshift || 0}` : s.key;
    }

    async function prepareStretch(ctx, track) {
        const out = {};
        for (const k of sideKeys(track.manifest)) {
            if (!needsStretch(track.manifest, k)) continue;
            const buf = track.buffers[k];
            const st = await SignalsmithStretch(ctx);
            await st.addBuffers([buf.getChannelData(0), buf.getChannelData(buf.numberOfChannels > 1 ? 1 : 0)]);
            out[k] = st;
        }
        return out;
    }

    // Stretch 노드 예약: 이 시각(output) 뒤의 기존 예약은 지워진다.
    // 여러 구간을 미리 예약할 수 있도록 static/vendor/SignalsmithStretch.js 에 패치가 들어가 있다.
    // 워크렛이 처리하면 끝나는 Promise 를 돌려준다 (오프라인 렌더는 처리 확인 뒤 시작해야 함)
    function sched(st, change) {
        return st.schedule(change);
    }

    function disposeStretch(st) {
        try { st.stop(); st.dropBuffers(); st.disconnect(); } catch (e) {}
    }

    // ctx 시각 when 에 메인 위치 offset 부터 재생하도록 Stretch 노드 예약 (이후 예약은 지워짐)
    function scheduleStretch(st, knots, when, offset, semis, formant) {
        const base = { semitones: semis, formantCompensation: !!(formant && semis), formantBaseHz: 0 };
        if (!knots) {
            return [sched(st, { ...base, output: when, active: true, input: offset, rate: 1 })];
        }
        const done = [];
        const slope = j => (knots[j + 1][1] - knots[j][1]) / (knots[j + 1][0] - knots[j][0]);
        let j = 0;
        while (j < knots.length - 2 && knots[j + 1][0] <= offset) j++;
        const events = [{ t: offset, input: mapTime(knots, offset), rate: slope(j) }];
        for (let q = j + 1; q < knots.length - 1; q++) events.push({ t: knots[q][0], input: knots[q][1], rate: slope(q) });
        let last = -Infinity;
        for (const e of events) {
            // 거의 수직(구간을 건너뜀)인 구간은 정상 속도로 두고 다음 점에서 위치를 바로 옮긴다
            const rate = e.rate > 0.25 && e.rate < 4 ? e.rate : 1;
            let out = when + (e.t - offset), input = e.input;
            if (input < 0) { out += -input / rate; input = 0; }   // 서브가 아직 시작 전
            if (out <= last) continue;
            if (last === -Infinity && out > when) done.push(sched(st, { output: when, active: false }));
            done.push(sched(st, { ...base, output: out, active: true, input, rate }));
            last = out;
        }
        return done;
    }

    // 메인/서브 소리를 when 부터 offset 위치로 (다시) 예약. 이미 재생 중이면 when 에 이어서 바뀐다.
    // 반환: Stretch 노드 예약이 모두 처리되면 끝나는 Promise
    function launchLr(ctx, n, when, offset) {
        const done = [];
        const track = n.track, man = track.manifest;
        n.when = when;
        n.offset = offset;
        n.key = launchSig(man);
        for (const k of sideKeys(man)) {
            const side = n[k];
            const { knots, semis } = sidePlan(man, k);
            const st = n.stretch[k];
            const useSt = st && (semis || (knots && !isPlainShift(knots)));
            if (side.src) {
                side.src.onended = null;
                try { side.src.stop(when); } catch (e) {}
                side.src = null;
            }
            if (side.st && !useSt) {
                sched(side.st, { output: when, active: false });
                side.st = null;
            }
            if (useSt) {
                st.connect(side.gain);
                side.st = st;
                done.push(...scheduleStretch(st, knots, when, offset, semis, settings.key === "formant"));
                continue;
            }
            const buf = track.buffers[k];
            const src = ctx.createBufferSource();
            src.buffer = buf;
            src.connect(side.gain);
            let input = knots ? mapTime(knots, offset) : offset, w = when;
            if (input < 0) { w = when - input; input = 0; }
            if (input < buf.duration) src.start(w, input);
            side.src = src;
        }
        return Promise.all(done);
    }

    function makeBus(ctx, dest) {
        // 두 곡이 겹치는 모드에서 소리가 깨지지 않게 가벼운 리미터
        const bus = ctx.createDynamicsCompressor();
        bus.threshold.value = -4;
        bus.knee.value = 4;
        bus.ratio.value = 10;
        bus.attack.value = 0.003;
        bus.release.value = 0.25;
        bus.connect(dest);
        return bus;
    }

    function lrNodes(ctx, bus, track, stretch) {
        const n = { bus, track, stretch, lr: true, layers: sideKeys(track.manifest) };
        for (const k of n.layers) {
            const gain = ctx.createGain();
            const pan = ctx.createStereoPanner();
            gain.connect(pan);
            pan.connect(bus);
            n[k] = { gain, pan, base: track.manifest.gain?.[k] ?? 1 };
        }
        return n;
    }

    function startLr(track, when, offset) {
        const bus = makeBus(audioCtx, masterGain);
        const n = lrNodes(audioCtx, bus, track, track.stretch);
        // 곡 끝을 알리는 소리 없는 시계 (room.js 가 onended 를 붙인다)
        const clockGain = audioCtx.createGain();
        clockGain.gain.value = 0;
        clockGain.connect(bus);
        n.clock = audioCtx.createConstantSource();
        n.clock.connect(clockGain);
        n.clock.start(when);
        n.clock.stop(when + Math.max(0.01, track.duration - offset));
        nodes = n;
        launchLr(audioCtx, n, when, offset);
        applyMix(computeMix(track, offset), true);
        return n.clock;
    }

    // 키 맞춤 설정이 바뀌면 지금 위치에서 끊김 없이 다시 예약
    function relaunchLr() {
        const n = nodes;
        if (!n || !n.lr || n.key === launchSig(n.track.manifest)) return;
        const when = audioCtx.currentTime + LR_LEAD;
        launchLr(audioCtx, n, when, n.offset + (when - n.when));
    }

    // 지금 설정 그대로 곡 전체를 WAV 로 (오프라인 렌더, 4분 곡 몇 초)
    async function exportLr(track) {
        const sr = track.buffers[sideKeys(track.manifest)[0]].sampleRate;
        const lead = 0.5;
        const ctx = new OfflineAudioContext({ numberOfChannels: 2, sampleRate: sr,
                                              length: Math.ceil((track.duration + lead) * sr) });
        const stretch = await prepareStretch(ctx, track);
        const n = lrNodes(ctx, makeBus(ctx, ctx.destination), track, stretch);
        const scheduled = launchLr(ctx, n, lead, 0);
        // 좌우 넘기기 등 시간에 따라 바뀌는 믹스는 0.05초 간격으로 그대로 옮긴다
        for (let t = 0; t < track.duration; t += 0.05) {
            for (const [k, g, p] of mixSides(computeMix(track, t))) {
                n[k].gain.gain.setValueAtTime(g * n[k].base, lead + t);
                n[k].pan.pan.setValueAtTime(p, lead + t);
            }
        }
        // 오프라인 렌더는 아주 빨라서, 예약 메시지가 워크렛에 닿기 전에 지나가 버릴 수 있다
        await scheduled;
        const out = await ctx.startRendering();
        Object.values(stretch).forEach(disposeStretch);
        return wavBlob(out, Math.round(lead * sr));
    }

    function wavBlob(ab, skip) {
        const n = ab.length - skip, ch = ab.numberOfChannels;
        const dv = new DataView(new ArrayBuffer(44 + n * ch * 2));
        const w = (o, s) => { for (let i = 0; i < s.length; i++) dv.setUint8(o + i, s.charCodeAt(i)); };
        w(0, "RIFF"); dv.setUint32(4, 36 + n * ch * 2, true); w(8, "WAVE"); w(12, "fmt ");
        dv.setUint32(16, 16, true); dv.setUint16(20, 1, true); dv.setUint16(22, ch, true);
        dv.setUint32(24, ab.sampleRate, true); dv.setUint32(28, ab.sampleRate * ch * 2, true);
        dv.setUint16(32, ch * 2, true); dv.setUint16(34, 16, true); w(36, "data"); dv.setUint32(40, n * ch * 2, true);
        const data = [...Array(ch)].map((_, c) => ab.getChannelData(c));
        let o = 44;
        for (let i = skip; i < ab.length; i++) {
            for (let c = 0; c < ch; c++) {
                const v = Math.max(-1, Math.min(1, data[c][i]));
                dv.setInt16(o, v < 0 ? v * 0x8000 : v * 0x7fff, true);
                o += 2;
            }
        }
        return new Blob([dv.buffer], { type: "audio/wav" });
    }

    // ---------- 재생 ----------
    function stop() {
        if (!nodes) return;
        const n = nodes;
        nodes = null;
        const now = audioCtx.currentTime;
        for (const k of n.layers || STEMS) {
            const side = n[k];
            if (!side) continue;
            if (side.src) {
                side.src.onended = null;
                try { side.src.stop(); } catch (e) {}
            }
            if (side.st) {
                sched(side.st, { output: now, active: false });
                try { side.st.disconnect(); } catch (e) {}
            }
        }
        if (n.clock) {
            n.clock.onended = null;
            try { n.clock.stop(); } catch (e) {}
        }
        setTimeout(() => { try { n.bus.disconnect(); } catch (e) {} }, 200);
    }

    // 모든 스템을 같은 시각(when)·같은 위치(offset)에서 시작. onended 는 메인 소스에 room.js 가 붙인다.
    function start(track, when, offset) {
        stop();
        if (track.manifest.kind === "lr" || LAYER_KINDS[track.manifest.kind]) return startLr(track, when, offset);
        const bus = makeBus(audioCtx, masterGain);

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
        const f = man.frames;            // DUET MIX 에는 보컬 분석 데이터가 없다
        const i = f ? frameIndex(man, t) : 0;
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
        } else if (s.mode === "alternate" && f) {
            // 1-2 소절마다 번갈아
            active = phraseIndex(man, t) % 2 === 0 ? "main" : "sub";
        } else if (s.mode === "follow" && f) {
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
        if (s.loud && f && f.am[i] && f.as[i] && f.vm[i] != null && f.vs[i] != null) {
            const d = f.vm[i] - f.vs[i];
            const boost = Math.min(Math.pow(10, Math.abs(d) / 20), 2.0);
            if (d > 0) gS *= boost; else gM *= boost;
            const mx = Math.max(gM, gS);
            if (mx > 1) { gM /= mx; gS /= mx; }
            if (boost > 1.12) note = note || `성량 맞춤 +${(20 * Math.log10(boost)).toFixed(0)}dB`;
        }

        if (LAYER_KINDS[man.kind]) return layerMix(track, t, { gM, gS, pM, pS, active, note });

        // 동시 음향: 두 곡을 양쪽 귀에 똑같이. 겹쳐서 커지는 만큼 각각 -3dB (전체 크기는 비슷하게)
        if (s.both) {
            pM = pS = 0;
            gM *= Math.SQRT1_2;
            gS *= Math.SQRT1_2;
        }

        const gH = track.buffers.harmony ? s.harmony_gain : 0;
        return { gM, gS, gH, pM, pS, active, note };
    }

    // 반주가 먼저 끝나 보컬이 중간에 잘리면 마지막 몇 초를 줄여서 끝낸다
    function vocalFade(track, t) {
        const L = LAYER_KINDS[track.manifest.kind];
        const { knots } = sidePlan(track.manifest, L.warped);
        const vocalLeft = track.buffers[L.warped].duration - mapTime(knots, track.duration);
        if (vocalLeft < 1) return 1;                 // 보컬이 먼저(또는 같이) 끝남 → 그대로
        return Math.max(0, Math.min(1, (track.duration - t) / VOCAL_FADE));
    }

    // 보컬 분리 듀엣의 스템별 음량·위치. M = 메인 보컬, S = 서브 쪽(반주 또는 서브 보컬)
    function layerMix(track, t, m) {
        const man = track.manifest, s = settings;
        const fade = vocalFade(track, t);
        if (man.kind === "swap") {
            // 메인 곡 보컬 + 서브 곡 반주, 둘 다 가운데 (효과 없음)
            return { gM: fade, gS: 1, pM: 0, pS: 0, active: null, note: "",
                     layers: { backing: { g: 1, p: 0 }, vocal: { g: fade, p: 0 } } };
        }
        // 반주 하나로: 메인 반주는 늘 가운데 그대로. 두 보컬만 좌우(메인 L·서브 R, 좌우 바꾸기·넘기기 가능) 또는 가운데
        const center = s.place === "center" || s.both;
        const pM = center ? 0 : m.pM, pS = center ? 0 : m.pS;
        const gS = m.gS * fade;
        return { ...m, pM, pS, gS,
                 layers: { main_acc: { g: 1, p: 0 }, main_voc: { g: m.gM, p: pM }, sub_voc: { g: gS, p: pS } } };
    }

    // 스템별 [이름, 음량, 위치]
    function mixSides(m) {
        if (m.layers) return Object.entries(m.layers).map(([k, v]) => [k, v.g, v.p]);
        return [["main", m.gM, m.pM], ["sub", m.gS, m.pS]];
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
        for (const [k, g, p] of mixSides(m)) {
            const side = nodes[k];
            if (!side) continue;
            setParam(side.gain.gain, g * (side.base ?? 1), 0.12, immediate);
            setParam(side.pan.pan, p, panTc, immediate);
        }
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

    // ---------- 표시 (재생 화면의 듀엣 미터) ----------
    function sideName(p) {
        return p < -0.33 ? "왼쪽" : p > 0.33 ? "오른쪽" : "가운데";
    }

    let meterParts = null;
    function meterSkeleton() {
        meterEl.innerHTML = `
            <div class="meter-head">
                <span class="meter-title"><svg class="icon" aria-hidden="true"><use href="#i-headphones"/></svg><span class="meter-mode"></span></span>
                <span class="chip meter-key"></span>
            </div>
            <div class="meter-stage" aria-hidden="true">
                <span class="meter-side l">L</span>
                <span class="meter-dot m" title="메인">M</span>
                <span class="meter-dot s" title="서브">S</span>
                <span class="meter-side r">R</span>
            </div>
            <p class="meter-text"></p>`;
        meterParts = {
            mode: meterEl.querySelector(".meter-mode"), key: meterEl.querySelector(".meter-key"),
            m: meterEl.querySelector(".meter-dot.m"), s: meterEl.querySelector(".meter-dot.s"),
            text: meterEl.querySelector(".meter-text"),
        };
    }

    function placeDot(dot, pan, gain) {
        dot.style.left = `${((pan + 1) / 2) * 100}%`;
        dot.style.opacity = String(0.3 + 0.7 * Math.min(1, gain));
        dot.style.transform = `scale(${0.75 + 0.3 * Math.min(1, gain)})`;
    }

    function updateMeter(track, t) {
        if (!meterEl) return;
        if (!track || !track.isDuet) {
            hideMeter();
            return;
        }
        if (!meterParts) meterSkeleton();
        const m = computeMix(track, t);
        const pct = v => `${Math.round(v * 100)}%`;
        const man = track.manifest;

        const L = LAYER_KINDS[man.kind];
        const overlap = settings.both || (L && m.pM === 0 && m.pS === 0);
        let modeText = settings.both ? "동시 음향" : (MODE_LABEL[settings.mode] || settings.mode);
        if (man.kind === "swap") modeText = "VOCAL SWAP";
        else if (L) modeText = `반주 하나로 · ${overlap ? "가운데" : modeText}`;
        meterParts.mode.textContent = modeText;
        // 동시 음향·가운데: 둘 다 가운데에서 살짝 비켜 겹쳐 보이게
        placeDot(meterParts.m, overlap ? -0.08 : m.pM, m.gM);
        placeDot(meterParts.s, overlap ? 0.08 : m.pS, m.gS);

        let key = "";
        if (man.kind === "lr") {
            const semis = lrSemitones(man, man.lower);
            key = semis ? `${man.lower === "main" ? "메인" : "서브"} +${semis}반음${settings.key === "formant" ? " · 톤 유지" : ""}`
                        : man.pitch_shift ? "원키" : "키 같음";
        } else if (L) {
            const semis = sidePlan(man, L.warped).semis;
            const who = man.kind === "swap" ? "보컬" : "서브 보컬";
            key = semis ? `${who} ${semis > 0 ? "+" : ""}${semis}반음${settings.key === "formant" ? " · 톤 유지" : ""}`
                        : man.vocal_shift ? "원키" : "키 같음";
        }
        meterParts.key.textContent = key;
        meterParts.key.hidden = !key;

        let parts;
        if (man.kind === "swap") {
            parts = [`메인 보컬 ${pct(m.gM)} + 서브 반주`,
                     man.same_song ? `같은 노래 · 보컬로 싱크${settings.vshift ? " · " + shiftText(settings.vshift) : ""}`
                                   : `박자 맞춤 · 보컬 위치 ${shiftText(settings.vshift)}`];
        } else if (L) {
            parts = ["반주 가운데", overlap ? `두 보컬 가운데` : `메인 보컬 ${sideName(m.pM)}`,
                     overlap ? `서브 보컬 ${pct(m.gS)}` : `서브 보컬 ${sideName(m.pS)} ${pct(m.gS)}`];
        } else {
            parts = settings.both
                ? [`양쪽 귀에 메인 ${pct(m.gM)} + 서브 ${pct(m.gS)}`]
                : [`메인 ${sideName(m.pM)} ${pct(m.gM)}`, `서브 ${sideName(m.pS)} ${pct(m.gS)}`];
        }
        if (track.buffers.harmony) parts.push(`화음 ${pct(m.gH)}`);
        if (man.kind !== "swap" && !man.frames && (settings.mode === "alternate" || settings.mode === "follow")) {
            parts.push("이 모드는 스튜디오 듀엣 전용이라 좌우 고정으로 재생해요");
        }
        if (m.note) parts.push(m.note);
        meterParts.text.textContent = parts.join(" · ");
        meterEl.hidden = false;
        // 플레이어 듀엣 버튼·탭에 불을 켜고, 이 듀엣 종류에 맞는 조작만 남긴다 (room.css)
        const kind = man.kind === "lr" ? "mix" : L ? L.body : "studio";
        if (document.body.dataset.duet !== kind) {
            document.body.dataset.duet = kind;
        }
    }

    // 듀엣이 아닐 때 매 프레임 불린다: 바뀔 것이 있을 때만 손댄다
    // 보컬 위치 슬라이더 값(박) → "자동", "+1마디 2박 늦게" …
    function shiftText(v) {
        v = Math.round(v || 0);
        if (!v) return "자동";
        const a = Math.abs(v), bars = Math.floor(a / 4), beats = a % 4;
        const amount = [bars ? `${bars}마디` : "", beats ? `${beats}박` : ""].filter(Boolean).join(" ");
        return `${amount} ${v > 0 ? "늦게" : "빠르게"}`;
    }

    function hideMeter() {
        if (meterEl && !meterEl.hidden) meterEl.hidden = true;
        if ("duet" in document.body.dataset) {
            delete document.body.dataset.duet;
        }
    }

    // ---------- 설정 (서버 상태) ----------
    function onState(s) {
        if (s.studio) {
            // 호스트가 방금 바꾼 값은 서버 반영 전까지 로컬 값을 유지
            if (!pendingSend && !sending) settings = { ...DEFAULT, ...s.studio };
            syncControls();
            relaunchLr();
        }
    }

    // ---------- 호스트 UI (듀엣 스튜디오 서랍) ----------
    const $ = id => document.getElementById(id);

    // 라디오 버튼 묶음(.seg)을 값 하나처럼 다룬다
    function radios(id) {
        const el = $(id);
        if (!el) return null;
        return {
            el,
            get value() { return el.querySelector("input:checked")?.value; },
            set(v) {
                const input = [...el.querySelectorAll("input")].find(r => r.value === String(v));
                if (input && !input.checked) input.checked = true;
            },
            onChange(fn) { el.addEventListener("change", fn); },
        };
    }

    const ui = {
        panel: $("extraPanel"),
        mode: radios("studioMode"), duetKey: radios("duetKey"),
        same: radios("studioSame"), key: radios("studioKey"),
        swap: $("studioSwap"), both: $("studioBoth"),
        pan: $("studioPan"), panVal: $("studioPanVal"),
        sweep: $("studioSweep"), sweepVal: $("studioSweepVal"),
        other: $("studioOther"), otherVal: $("studioOtherVal"),
        harm: $("studioHarm"), harmVal: $("studioHarmVal"),
        loud: $("studioLoud"), chorus: $("studioChorus"),
        create: $("studioBtn"), duetBtn: $("duetBtn"), harmony: $("studioHarmony"),
        vswapBtn: $("vswapBtn"), obBtn: $("obBtn"),
        place: radios("studioPlace"), vshift: $("studioVshift"), vshiftVal: $("studioVshiftVal"),
        status: $("duetStatus"), exportBtn: $("duetExportBtn"),
        mainUrl: $("duetMainUrl"), subUrl: $("duetSubUrl"),
    };

    function syncControls() {
        if (ROLE !== "host" || !ui.panel) return;
        const set = (el, v) => { if (el && document.activeElement !== el) el.value = v; };
        const pct = v => `${Math.round(v * 100)}%`;
        ui.mode.set(settings.mode);
        ui.duetKey.set(settings.key);
        set(ui.pan, settings.pan);
        set(ui.sweep, settings.sweep);
        set(ui.other, settings.other_gain);
        set(ui.harm, settings.harmony_gain);
        ui.panVal.textContent = pct(settings.pan);
        ui.sweepVal.textContent = `${Math.round(settings.sweep)}초`;
        ui.otherVal.textContent = pct(settings.other_gain);
        ui.harmVal.textContent = pct(settings.harmony_gain);
        ui.loud.checked = !!settings.loud;
        ui.chorus.checked = !!settings.chorus;
        ui.swap.setAttribute("aria-pressed", String(!!settings.swap));
        ui.both.setAttribute("aria-pressed", String(!!settings.both));
        ui.place?.set(settings.place);
        set(ui.vshift, settings.vshift);
        if (ui.vshiftVal) ui.vshiftVal.textContent = shiftText(settings.vshift);
    }

    async function flushSettings() {
        pendingSend = null;
        if (sending) return;
        sending = true;
        const version = settingsVersion;
        try {
            await postRoom("studio_settings", settings);
        } catch (error) {
            toast(`믹스 설정을 보내지 못했어요: ${error.message}`, "error");
        } finally {
            sending = false;
            if (version !== settingsVersion && !pendingSend) flushSettings();
        }
    }

    function sendSettings(partial) {
        settings = { ...settings, ...partial };      // 호스트는 바로 반영
        syncControls();
        relaunchLr();
        if (pendingSend) clearTimeout(pendingSend);
        settingsVersion++;
        pendingSend = setTimeout(flushSettings, 120);
    }

    function setStatus(text) {
        if (ui.status) ui.status.textContent = text;
    }

    if (ROLE === "host" && ui.panel) {
        ui.mode.onChange(() => sendSettings({ mode: ui.mode.value }));
        ui.duetKey.onChange(() => sendSettings({ key: ui.duetKey.value }));
        ui.swap.onclick = () => sendSettings({ swap: !settings.swap });
        ui.both.onclick = () => sendSettings({ both: !settings.both });
        ui.pan.oninput = () => sendSettings({ pan: Number(ui.pan.value) });
        ui.sweep.oninput = () => sendSettings({ sweep: Number(ui.sweep.value) });
        ui.other.oninput = () => sendSettings({ other_gain: Number(ui.other.value) });
        ui.harm.oninput = () => sendSettings({ harmony_gain: Number(ui.harm.value) });
        ui.loud.onchange = () => sendSettings({ loud: ui.loud.checked });
        ui.chorus.onchange = () => sendSettings({ chorus: ui.chorus.checked });
        ui.place?.onChange(() => sendSettings({ place: ui.place.value }));
        if (ui.vshift) ui.vshift.oninput = () => sendSettings({ vshift: Number(ui.vshift.value) });

        for (const input of [ui.mainUrl, ui.subUrl]) {
            input.addEventListener("input", () => input.removeAttribute("aria-invalid"));
        }
        // Enter: 왼쪽 칸 → 오른쪽 칸 → 만들기
        ui.mainUrl.addEventListener("keydown", e => {
            if (e.key !== "Enter" || e.isComposing) return;
            e.preventDefault();
            if (!ui.subUrl.value.trim()) ui.subUrl.focus();
            else ui.duetBtn.click();
        });
        ui.subUrl.addEventListener("keydown", e => {
            if (e.key !== "Enter" || e.isComposing) return;
            e.preventDefault();
            ui.duetBtn.click();
        });

        async function createDuet(endpoint, options) {
            const mainUrl = ui.mainUrl.value.trim();
            const subUrl = ui.subUrl.value.trim();
            const missing = !mainUrl ? ui.mainUrl : !subUrl ? ui.subUrl : null;
            if (missing) {
                missing.setAttribute("aria-invalid", "true");
                missing.focus();
                setStatus("왼쪽·오른쪽 칸에 YouTube 곡 링크를 모두 넣어 주세요");
                return;
            }
            setBusy(true);
            setStatus("요청하는 중…");
            try {
                await postRoom(endpoint, {main_url: mainUrl, sub_url: subUrl, ...options});
                // 진행 상황은 아래 상태 줄과 재생목록(만드는 중 줄)에 나온다
                ui.mainUrl.value = ui.subUrl.value = "";
                toast("듀엣 곡을 만들기 시작했어요. 다 되면 재생목록에 들어가요");
                await refreshState();
            } catch (error) {
                setStatus(error.message);
                setBusy(false);
            }
        }
        ui.create.onclick = () => createDuet("studio", {
            same_song: ui.same.value === "1", key_match: ui.key.value, harmony: ui.harmony.checked,
        });
        ui.duetBtn.onclick = () => createDuet("duet", {});
        if (ui.vswapBtn) ui.vswapBtn.onclick = () => createDuet("vocalswap", {});
        if (ui.obBtn) ui.obBtn.onclick = () => createDuet("onebacking", {});

        // 만드는 방식 묶음: 누르면 펼치고, 마우스가 벗어나면(잠깐 머뭇거려도 되게 조금 기다렸다가)·
        // 바깥을 누르면·다시 누르면·Esc·Tab 으로 벗어나면 접는다
        const group = $("makeGroup"), toggle = $("makeToggle"), options = $("makeOptions");
        if (group && toggle && options) {
            let leaveTimer = null;
            const setOpen = open => {
                clearTimeout(leaveTimer);
                options.hidden = !open;
                toggle.setAttribute("aria-expanded", String(open));
            };
            toggle.addEventListener("click", () => setOpen(options.hidden));
            group.addEventListener("pointerleave", e => {
                if (e.pointerType !== "mouse" || options.hidden) return;
                clearTimeout(leaveTimer);
                leaveTimer = setTimeout(() => setOpen(false), 600);
            });
            group.addEventListener("pointerenter", () => clearTimeout(leaveTimer));
            document.addEventListener("pointerdown", e => {
                if (!options.hidden && !group.contains(e.target)) setOpen(false);
            });
            group.addEventListener("keydown", e => {
                if (e.key === "Escape" && !options.hidden) {
                    setOpen(false);
                    toggle.focus();
                }
            });
            group.addEventListener("focusout", e => {
                if (e.relatedTarget && !group.contains(e.relatedTarget)) setOpen(false);
            });
        }

        ui.exportBtn.onclick = async () => {
            const track = currentBuffer;
            const kind = track?.manifest?.kind;
            if (kind !== "lr" && !LAYER_KINDS[kind]) {
                toast("지금 재생 중인 곡이 DUET MIX · VOCAL SWAP · 반주 하나로 일 때 저장할 수 있어요");
                return;
            }
            ui.exportBtn.disabled = true;
            ui.exportBtn.classList.add("is-busy");
            setStatus("브라우저에서 파일을 만드는 중…");
            try {
                const t0 = performance.now();
                const blob = await exportLr(track);
                const a = document.createElement("a");
                a.href = URL.createObjectURL(blob);
                a.download = `${(track.manifest.title || "duet").replace(/[\/:*?"<>|]/g, "_")}.wav`;
                a.click();
                setTimeout(() => URL.revokeObjectURL(a.href), 60000);
                const msg = `파일을 저장했어요 (${((performance.now() - t0) / 1000).toFixed(1)}초)`;
                setStatus(msg);
                toast(msg, "success");
            } catch (error) {
                setStatus(`파일 저장 실패: ${error.message}`);
                toast(`파일을 저장하지 못했어요: ${error.message}`, "error");
            } finally {
                ui.exportBtn.disabled = false;
                ui.exportBtn.classList.remove("is-busy");
            }
        };
        syncControls();
    }

    function setBusy(busy) {
        if (ui.create) ui.create.disabled = busy;
        if (ui.duetBtn) ui.duetBtn.disabled = busy;
        if (ui.vswapBtn) ui.vswapBtn.disabled = busy;
        if (ui.obBtn) ui.obBtn.disabled = busy;
    }

    return { isStudioPath, load, start, stop, tick, onState, hideMeter, setBusy, computeMix,
             exportLr, mapTime, sidePlan, shiftText };
})();
