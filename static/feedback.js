// 피드백 버튼 → 작은 입력 창 → /api/feedback
// 방 화면이면 방 코드(ROOM_CODE)를 같이 보낸다. 버튼은 data-feedback 속성이 붙은 요소.
(() => {
    const TYPES = [["bug", "버그"], ["sound", "음질·싱크"], ["idea", "기능 제안"], ["other", "기타"]];

    const box = document.createElement("div");
    box.className = "fb-overlay";
    box.hidden = true;
    box.innerHTML = `
        <form class="fb-box" novalidate>
            <div class="fb-title">피드백 보내기</div>
            <div class="fb-types">${TYPES.map(([v, t], i) =>
                `<label><input type="radio" name="type" value="${v}" ${i === 0 ? "checked" : ""}> ${t}</label>`).join("")}</div>
            <textarea name="message" maxlength="2000" rows="6"
                placeholder="불편했던 점, 버그가 난 상황, 바라는 기능을 적어 주세요."></textarea>
            <div class="fb-count"><span>0</span>/2000</div>
            <input name="contact" maxlength="100" placeholder="답장 받을 연락처 (선택)">
            <p class="fb-msg" role="status"></p>
            <div class="fb-actions">
                <button type="button" class="fb-cancel">닫기</button>
                <button type="submit" class="fb-send">보내기</button>
            </div>
        </form>`;
    document.body.appendChild(box);

    const form = box.querySelector("form");
    const msg = box.querySelector(".fb-msg");
    const text = form.elements.message;
    const count = box.querySelector(".fb-count span");
    const send = box.querySelector(".fb-send");

    const open = () => { box.hidden = false; msg.textContent = ""; text.focus(); };
    const close = () => { box.hidden = true; };
    document.querySelectorAll("[data-feedback]").forEach(b => b.addEventListener("click", open));
    box.querySelector(".fb-cancel").onclick = close;
    box.addEventListener("click", e => { if (e.target === box) close(); });
    text.addEventListener("input", () => { count.textContent = text.value.length; });

    form.onsubmit = async (e) => {
        e.preventDefault();
        if (!text.value.trim()) { msg.textContent = "내용을 적어 주세요."; return; }
        send.disabled = true;
        msg.textContent = "보내는 중...";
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
            if (!res.ok) throw new Error(data.error || "보내지 못했어요.");
            msg.textContent = "고마워요! 피드백이 전달됐어요.";
            text.value = ""; form.elements.contact.value = ""; count.textContent = "0";
            setTimeout(close, 1200);
        } catch (err) {
            msg.textContent = err.message;
        } finally {
            send.disabled = false;
        }
    };
})();
