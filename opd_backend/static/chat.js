"use strict";

(() => {
  const el = (id) => document.getElementById(id);
  const panel = el("ai-chat"), button = el("ai-chat-open"), input = el("ai-chat-input");
  const label = el("ai-chat-mode"), messages = el("ai-chat-messages"), send = el("ai-chat-send");
  let session, busy = false;

  function line(text, role) {
    const message = document.createElement("p");
    message.className = "bubble " + role;
    message.textContent = text;
    messages.append(message);
    messages.scrollTop = messages.scrollHeight;
  }

  async function post(path, body, secret) {
    const response = await fetch(path, {
      method: "POST",
      headers: { "Content-Type": "application/json", ...(secret ? { "X-Chat-Session": secret } : {}) },
      body: JSON.stringify(body), signal: AbortSignal.timeout(16000)
    });
    if (!response.ok) throw Error(response.status === 404 ? "Verify your receipt or reopen chat." : "Chat unavailable.");
    return response.json();
  }

  button.addEventListener("click", async () => {
    if (busy) return;
    panel.hidden = !panel.hidden;
    button.setAttribute("aria-expanded", String(!panel.hidden));
    if (panel.hidden) return;
    busy = true;
    send.disabled = true;
    session = null;
    messages.replaceChildren();
    const body = { language: el("voice-language").value };
    const id = el("identifier").value.trim().toUpperCase();
    const token = el("token").value.trim();
    if (id || token) { body.identifier = id; body.patient_token = token; }
    try {
      const opened = await post("/chat/sessions", body);
      session = opened.session;
      label.textContent = opened.mode === "ready" ? "AI provider configured · awaiting first response" : "Demo Mode · rule-based chat";
      line(body.language === "en" ? "Tell me what you need help with." : "बताइए, आपको किस बारे में मदद चाहिए?", "assistant");
      input.focus();
    } catch (error) { label.textContent = error.message; }
    finally { busy = false; send.disabled = !session; }
  });

  el("ai-chat-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const text = input.value.trim();
    if (!session || busy || !text) return;
    busy = true;
    send.disabled = true;
    line(text, "user");
    input.value = "";
    try {
      const message = await post("/chat/turn", { text }, session);
      label.textContent = message.mode === "live" ? "Live AI Mode · semantic chat" : "Demo Mode · rule-based chat";
      line(message.text, message.status === "emergency_handoff" ? "emergency" : "assistant");
      if (message.access) await window.opdBindVoiceTicket?.(message.access);
    } catch (error) { label.textContent = error.message; }
    finally { busy = false; send.disabled = false; input.focus(); }
  });
})();

(() => {
  const el = (id) => document.getElementById(id);
  fetch("/demo/mobile").then(response => response.ok ? response.json() : null).then(info => {
    if (!info?.url) return;
    el("mobile-link").href = info.url;
    el("mobile-share").hidden = false;
    if (info.qr) {
      el("mobile-qr").src = "/demo/mobile-qr";
      el("mobile-qr").hidden = false;
    }
  }).catch(() => {});
  if (!window.BarcodeDetector?.getSupportedFormats || !window.createImageBitmap) return;
  BarcodeDetector.getSupportedFormats().then(formats => {
    if (!formats.includes("qr_code")) return;
    el("receipt-image-field").hidden = false;
    el("receipt-image").addEventListener("change", async () => {
      const file = el("receipt-image").files[0];
      const status = el("receipt-image-status");
      if (!file || file.size > 5 * 1024 * 1024) { status.textContent = "Choose an image up to 5 MB."; return; }
      let bitmap;
      try {
        bitmap = await createImageBitmap(file);
        const candidates = await new BarcodeDetector({ formats: ["qr_code"] }).detect(bitmap);
        const ids = candidates.map(x => x.rawValue.trim().toUpperCase())
          .filter(x => /^(OPD-[A-F0-9]{8}|DEMO-KGMU-[A-F0-9]{16})$/.test(x));
        if (ids.length !== 1) throw Error();
        el("identifier").value = ids[0];
        status.textContent = "Check this ID, enter its access token, and select Verify to confirm.";
      } catch { status.textContent = "Could not read a synthetic receipt QR. Enter its ID manually."; }
      finally { bitmap?.close(); }
    });
  }).catch(() => {});
})();
