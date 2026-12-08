// 피드백 버튼 → 입력 창 → /api/feedback
// 방 화면이면 방 코드(ROOM_CODE)를 같이 보낸다. 버튼은 data-feedback 속성이 붙은 요소.
(() => {
    const TYPES = [["bug", "버그"], ["sound", "음질·싱크"], ["idea", "기능 제안"], ["other", "기타"]];
    const MAX = 2000;

    const box = document.createElement("div");
    box.className = "modal fb-modal";
    box.hidden = true;
    box.innerHTML = `
        <form class="modal-card fb-card" role="dialog" aria-modal="true" aria-labelledby="fbTitle" novalidate>
            <div class="fb-head">
                <h2 id="fbTitle" class="modal-title">피드백 보내기</h2>
                <button type="button" class="icon-btn icon-btn-sm fb-x" aria-label="닫기">
                    <svg class="icon" aria-hidden="true"><use href="#i-close"/></svg>
                </button>
            </div>
            <p class="modal-text fb-intro">불편했던 점, 버그가 난 상황, 바라는 기능을 알려 주세요.</p>
            <fieldset class="fb-types">
                <legend class="sr-only">종류</legend>
                ${TYPES.map(([v, t], i) =>
                    `<label><input type="radio" name="type" value="${v}" ${i === 0 ? "checked" : ""}><span>${t}</span></label>`).join("")}
            </fieldset>
            <label class="field-label fb-field"><span class="sr-only">내용</span>
                <textarea class="field" name="message" maxlength="${MAX}" rows="5"
                    placeholder="예) 게스트 쪽 소리가 반 박자 늦게 나와요"></textarea>
            </label>
            <div class="fb-count" aria-hidden="true"><span>0</span>/${MAX}</div>
            <label class="field-label fb-field"><span>답장 받을 연락처 <small>(선택)</small></span>
                <input class="field" name="contact" maxlength="100" autocomplete="off" placeholder="이메일이나 메신저 아이디">
            </label>
            <p class="fb-msg" role="status"></p>
            <div class="modal-actions">
                <button type="button" class="btn btn-ghost btn-lg fb-cancel">닫기</button>
                <button type="submit" class="btn btn-primary btn-lg fb-send">보내기</button>
            </div>
        </form>`;
    document.body.appendChild(box);

    const form = box.querySelector("form");
    const msg = box.querySelector(".fb-msg");
    const text = form.elements.message;
    const count = box.querySelector(".fb-count span");
    const send = box.querySelector(".fb-send");
    let opener = null;

    const setMsg = (t, kind = "") => { msg.textContent = t; msg.dataset.kind = kind; };

    const open = e => {
        opener = e?.currentTarget || document.activeElement;
        box.hidden = false;
        document.body.classList.add("modal-open");
        setMsg("");
        text.focus();
    };
    const close = () => {
        if (box.hidden) return;
        box.hidden = true;
        if (!document.querySelector(".modal:not([hidden]), .welcome:not([hidden])")) {
            document.body.classList.remove("modal-open");
        }
        opener?.focus?.({preventScroll: true});
        opener = null;
    };

    document.querySelectorAll("[data-feedback]").forEach(b => b.addEventListener("click", open));
    box.querySelector(".fb-cancel").onclick = close;
    box.querySelector(".fb-x").onclick = close;
    box.addEventListener("click", e => { if (e.target === box) close(); });
    text.addEventListener("input", () => {
        count.textContent = text.value.length;
        if (msg.dataset.kind === "error") setMsg("");
    });

    box.addEventListener("keydown", e => {
        if (e.key === "Escape") {
            e.stopPropagation();
            close();
        } else if (e.key === "Tab" && !e.defaultPrevented) {
            // 창 밖으로 초점이 나가지 않게 (방 화면은 room.js 가 먼저 처리)
            const items = [...form.querySelectorAll("button, input, textarea")].filter(el => !el.disabled
                && !(el.type === "radio" && !el.checked));
            const first = items[0], last = items[items.length - 1];
            if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
            else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
        }
    });

    form.onsubmit = async (e) => {
        e.preventDefault();
        if (!text.value.trim()) {
            setMsg("내용을 적어 주세요.", "error");
            text.focus();
            return;
        }
        send.disabled = true;
        setMsg("보내는 중…");
        try {
            const res = await fetch("/api/feedback", {
                method: "POST",
                headers: {"Content-Type": "application/json"},
                body: JSON.stringify({
                    type: form.elements.type.value,
                    message: text.value,
                    contact: form.elements.contact.value,
                    room: typeof ROOM_CODE !== "undefined" ? ROOM_CODE : "",
                    page: location.pathname,
                }),
            });
            const data = await res.json().catch(() => ({}));
            if (!res.ok) throw new Error(data.error || "보내지 못했어요. 잠시 후 다시 해 주세요.");
            text.value = "";
            form.elements.contact.value = "";
            count.textContent = "0";
            if (typeof toast === "function") {
                close();
                toast("고마워요! 피드백이 전달됐어요", "success");
            } else {
                setMsg("고마워요! 피드백이 전달됐어요.", "success");
                setTimeout(close, 1400);
            }
        } catch (err) {
            setMsg(err.message, "error");
        } finally {
            send.disabled = false;
        }
    };
})();
