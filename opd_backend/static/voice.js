"use strict";

(() => {
  const el = (id) => document.getElementById(id);
  const status = el("voice-status");
  const transcript = el("voice-transcript");
  const segments = new Map();
  let connection = null;
  let sdk;
  let joining = false;

  async function json(path, options) {
    const response = await fetch(path, { signal: AbortSignal.timeout(8000), ...options });
    if (!response.ok) {
      if (response.status === 404) throw Error("Verify the ticket or receipt and its access token.");
      if (response.status === 429) throw Error("Live voice is busy. Try again or use the browser demo.");
      throw Error("Live voice unavailable. You can continue with browser speech or text below.");
    }
    return response.json();
  }

  function loadSdk() {
    if (window.LivekitClient) return Promise.resolve(window.LivekitClient);
    return new Promise((resolve, reject) => {
      const script = document.createElement("script");
      script.src = "/voice/sdk.js";
      script.onload = () => window.LivekitClient ? resolve(window.LivekitClient) : reject(Error("Voice SDK unavailable."));
      script.onerror = () => { script.remove(); reject(Error("Voice SDK unavailable.")); };
      document.head.append(script);
    });
  }

  function line(text, role, id, final = true) {
    const known = segments.get(id);
    if (known?.final) return;
    const node = known?.node || document.createElement("p");
    node.className = "bubble " + (role === "patient" ? "user" : role === "emergency" ? "emergency" : "assistant");
    if (!known) transcript.append(node);
    const label = document.createElement("strong");
    label.className = "transcript-name";
    label.textContent = role === "patient" ? "You" : role === "emergency" ? "Emergency handoff" : "Assistant";
    node.replaceChildren(label, document.createTextNode(text));
    segments.set(id, { node, final });
    while (segments.size > 70) {
      const oldest = segments.keys().next().value;
      segments.get(oldest).node.remove();
      segments.delete(oldest);
    }
    transcript.scrollTop = transcript.scrollHeight;
  }

  function buttons() {
    const active = Boolean(connection);
    el("voice-start").disabled = joining || active;
    el("voice-kind").disabled = joining || active;
    el("voice-mute").hidden = !active;
    el("voice-mute").disabled = !connection?.ready;
    el("voice-mute").textContent = connection?.muted ? "Unmute microphone" : "Mute microphone";
    el("voice-mute").setAttribute("aria-pressed", String(Boolean(connection?.muted)));
    el("voice-end").hidden = !active;
    if (!active) el("voice-play").hidden = true;
  }

  async function getTicket(current) {
    if (!current.access || current.ticketReceived) return;
    const result = await json("/voice/session/" + encodeURIComponent(current.access.session_id) + "/ticket", {
      headers: { "X-Voice-Session": current.access.session_token }
    });
    if (result.access) {
      current.ticketReceived = true;
      await window.opdBindVoiceTicket?.(result.access);
    }
  }

  async function end(message = "Live voice ended. Browser speech and text are available below.") {
    const current = connection;
    connection = null;
    joining = false;
    window.opdMicrophone?.endLive();
    if (current) {
      clearTimeout(current.readyTimer);
      try { await current.room.disconnect(); } catch {}
      el("voice-audio").replaceChildren();
      getTicket(current).catch(() => {});
    }
    status.textContent = message;
    buttons();
  }

  async function connect() {
    if (connection || joining) return;
    if (!window.isSecureContext || !navigator.mediaDevices) {
      status.textContent = "Live microphone access needs HTTPS or localhost. Text is available below.";
      return;
    }
    const body = { language: el("voice-language").value };
    if (el("voice-kind").value === "existing") {
      body.identifier = el("voice-identifier").value.trim().toUpperCase();
      body.patient_token = el("voice-token").value.trim();
      if (!body.identifier || !body.patient_token) {
        status.textContent = "Enter the receipt or ticket ID and its access token.";
        return;
      }
    }
    joining = true;
    window.opdMicrophone?.beginLive();
    buttons();
    status.textContent = "Connecting live voice…";
    transcript.hidden = false;
    transcript.replaceChildren();
    segments.clear();
    try {
      const access = await json("/voice/session", {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body)
      });
      sdk = await loadSdk();
      const room = new sdk.Room({ adaptiveStream: true });
      const current = { room, access, ready: false, muted: false, ticketReceived: false };
      connection = current;
      buttons();

      room.registerTextStreamHandler("lk.transcription", async (reader, participant) => {
        const attributes = reader.info.attributes || {};
        const sender = attributes["lk.transcribed_participant_identity"] || participant.identity;
        const role = sender === room.localParticipant.identity ? "patient" : "assistant";
        const key = sender + ":" + (attributes["lk.segment_id"] || reader.info.id);
        const final = attributes["lk.transcription_final"] !== "false";
        try {
          let text = "";
          for await (const chunk of reader) {
            if (connection !== current) return;
            text += chunk;
            line(text, role, key, false);
          }
          if ((final || reader.info.attributes?.["lk.transcription_final"] === "true") && text) {
            line(text, role, key);
            if (role === "patient") window.opdMicrophone?.transcript(text);
          }
        } catch {
          if (connection === current) status.textContent = "Part of the transcript was unavailable. Please repeat if needed.";
        }
      });
      room.registerTextStreamHandler("opd.voice.status", async (reader, participant) => {
        if (participant.identity === room.localParticipant.identity) return;
        try {
          const result = JSON.parse(await reader.readAll());
          if (connection !== current) return;
          if (result.status === "ready") {
            current.ready = true;
            current.agentIdentity = participant.identity;
            clearTimeout(current.readyTimer);
            if (current.micReady) status.textContent = "Live voice connected · synthetic cases only";
            buttons();
          } else if (result.status === "emergency") {
            line(result.message, "emergency", "emergency");
          } else if (result.status === "ticket_ready") {
            await getTicket(current);
          } else if (result.status === "semantic_unavailable" || result.status === "semantic_restored") {
            status.textContent = result.message;
          } else {
            status.textContent = result.status === "ticket_transfer_unavailable"
              ? "The queue panel could not receive the ticket. Ask the voice assistant for its status."
              : "Voice service interrupted. End the call and continue with browser speech or text.";
          }
        } catch {}
      });
      room.on(sdk.RoomEvent.TrackSubscribed, (track) => {
        if (connection === current && track.kind === sdk.Track.Kind.Audio) el("voice-audio").append(track.attach());
      });
      room.on(sdk.RoomEvent.TrackUnsubscribed, (track) => track.detach().forEach((element) => element.remove()));
      room.on(sdk.RoomEvent.AudioPlaybackStatusChanged, () => {
        if (connection === current) el("voice-play").hidden = room.canPlaybackAudio;
      });
      room.on(sdk.RoomEvent.Reconnecting, () => {
        if (connection === current) status.textContent = "Reconnecting voice…";
      });
      room.on(sdk.RoomEvent.Reconnected, () => {
        if (connection === current) status.textContent = "Live voice reconnected";
      });
      room.on(sdk.RoomEvent.ParticipantDisconnected, (participant) => {
        if (connection === current && participant.identity === current.agentIdentity) {
          end("The voice worker disconnected. Continue with browser speech or text below.");
        }
      });
      room.on(sdk.RoomEvent.Disconnected, () => {
        if (connection === current) end("Voice disconnected. Browser speech and text are available below.");
      });
      current.readyTimer = setTimeout(() => {
        if (connection === current && !current.ready) end("Voice worker did not answer. Check the worker or use the text demo.");
      }, 25000);
      await room.connect(access.server_url, access.participant_token);
      if (connection !== current) { await room.disconnect(); return; }
      const publication = await room.localParticipant.setMicrophoneEnabled(true, {
        echoCancellation: true, noiseSuppression: true, autoGainControl: true
      });
      if (connection !== current) { await room.disconnect(); return; }
      current.micReady = true;
      window.opdMicrophone?.liveTrack(publication?.track?.mediaStreamTrack);
      joining = false;
      buttons();
      status.textContent = current.ready ? "Live voice connected · synthetic cases only" : "Microphone connected · waiting for voice worker";
      room.startAudio().catch(() => { if (connection === current) el("voice-play").hidden = false; });
    } catch (error) {
      const micError = ["NotAllowedError", "NotFoundError", "NotReadableError"].includes(error.name);
      await end(micError ? window.opdMicrophone?.explain(error) || "Microphone unavailable. Continue with text."
        : "Live voice unavailable. You can continue with browser speech or text below.");
      if (micError) window.opdMicrophone?.endLive(window.opdMicrophone.explain(error));
    }
  }

  el("voice-kind").addEventListener("change", () => {
    const existing = el("voice-kind").value === "existing";
    el("voice-credentials").hidden = !existing;
    if (existing) {
      el("voice-identifier").value ||= el("identifier").value;
      el("voice-token").value ||= el("token").value;
    }
  });
  el("voice-start").addEventListener("click", connect);
  el("voice-end").addEventListener("click", () => end());
  el("voice-mute").addEventListener("click", async () => {
    const current = connection;
    if (!current) return;
    try {
      if (current.muted) window.opdMicrophone?.prepare();
      const publication = await current.room.localParticipant.setMicrophoneEnabled(current.muted);
      current.muted = !current.muted;
      if (current.muted) window.opdMicrophone?.mute();
      else window.opdMicrophone?.liveTrack(publication?.track?.mediaStreamTrack);
      buttons();
    } catch { status.textContent = "Could not change microphone state."; }
  });
  el("voice-play").addEventListener("click", () => connection?.room.startAudio().catch(() => {}));
  el("voice-language").addEventListener("change", () => {
    if (connection?.ready) connection.room.localParticipant.sendText(el("voice-language").value, {
      topic: "opd.voice.language"
    }).catch(() => { status.textContent = "Could not switch live language. Try again."; });
  });
  window.addEventListener("pagehide", () => { if (connection) connection.room.disconnect().catch(() => {}); });

  json("/health").then((info) => {
    const configured = info.integrations.livekit === "configured";
    el("voice-live").hidden = !configured;
    status.textContent = configured ? "Live voice configured · synthetic cases only"
      : "Live service unavailable · use Demo Mode below";
  }).catch(() => { status.textContent = "Backend connection unavailable"; });
})();
