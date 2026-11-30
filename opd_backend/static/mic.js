"use strict";

(() => {
  const el = (id) => document.getElementById(id);
  const button = el("mic-test");
  const meter = el("mic-level");
  const status = el("mic-connection");
  const permissions = el("mic-permission");
  const supported = window.isSecureContext && Boolean(navigator.mediaDevices?.getUserMedia);
  const Audio = window.AudioContext || window.webkitAudioContext;
  let context, source, frame, testStream, timer;
  let live = false;
  let pending = false;
  let testActive = false;

  function prepare() {
    if (!Audio) return;
    try {
      if (!context || context.state === "closed") context = new Audio();
      if (context.state === "suspended") context.resume().catch(() => {});
    } catch {}
  }

  function stopMeter() {
    cancelAnimationFrame(frame);
    if (source) source.disconnect();
    source = null;
    if (context && context.state !== "closed") context.close().catch(() => {});
    context = null;
    meter.value = 0;
  }

  function stopTest() {
    clearTimeout(timer);
    if (testStream) {
      testStream.getTracks().forEach((track) => track.stop());
      testStream = null;
    }
    if (testActive && !live) stopMeter();
    testActive = false;
    button.textContent = "Test microphone";
    button.disabled = live || !supported || pending;
  }

  function readLevel(track, mode) {
    if (!Audio) {
      status.textContent = mode + " connected · audio meter unsupported";
      return;
    }
    prepare();
    if (!context) {
      status.textContent = mode + " connected · audio meter unavailable";
      return;
    }
    try {
      if (source) source.disconnect();
      cancelAnimationFrame(frame);
      const analyser = context.createAnalyser();
      source = context.createMediaStreamSource(new MediaStream([track]));
      source.connect(analyser);
      const samples = new Float32Array(analyser.fftSize);
      let heard = false;
      function tick() {
        analyser.getFloatTimeDomainData(samples);
        const rms = Math.sqrt(samples.reduce((sum, sample) => sum + sample * sample, 0) / samples.length);
        meter.value = Math.min(rms * 7, 1);
        if (rms > 0.012) heard = true;
        const report = heard ? mode + " connected · sound detected" : mode + " connected · speak now";
        if (status.textContent !== report) status.textContent = report;
        frame = requestAnimationFrame(tick);
      }
      tick();
    } catch {
      status.textContent = mode + " connected · audio meter unavailable";
    }
  }

  function explain(error) {
    if (error?.name === "NotAllowedError" || error?.name === "SecurityError") return "Microphone denied. Allow it in site settings.";
    if (error?.name === "NotFoundError" || error?.name === "DevicesNotFoundError") return "No microphone was found.";
    if (error?.name === "NotReadableError" || error?.name === "TrackStartError") return "Microphone unavailable. Close other apps using it.";
    return "The microphone could not start. Use text or try another browser.";
  }

  button.addEventListener("click", async () => {
    if (testStream) { stopTest(); status.textContent = "Microphone test ended"; return; }
    if (!supported || pending || live) return;
    pending = true;
    button.disabled = true;
    status.textContent = "Requesting microphone access…";
    prepare();
    try {
      testStream = await navigator.mediaDevices.getUserMedia({ audio: true, video: false });
      if (live || document.hidden) {
        stopTest();
        return;
      }
      testActive = true;
      permissions.textContent = "Permission granted";
      const track = testStream.getAudioTracks()[0];
      if (!track) throw new DOMException("No microphone", "NotFoundError");
      track.addEventListener("ended", () => {
        stopTest();
        status.textContent = "The microphone disconnected.";
      }, { once: true });
      readLevel(track, "Microphone");
      button.textContent = "Stop microphone test";
      timer = setTimeout(() => {
        const heard = status.textContent.includes("sound detected");
        stopTest();
        status.textContent = heard ? "Test passed · browser detected sound" : "No sound detected · check your mic and try again";
      }, 12000);
    } catch (error) {
      stopTest();
      if (error?.name === "NotAllowedError") permissions.textContent = "Permission denied";
      status.textContent = explain(error);
    } finally {
      pending = false;
      button.disabled = live || !supported;
    }
  });

  if (!supported) {
    button.disabled = true;
    permissions.textContent = window.isSecureContext ? "Microphone unsupported" : "Microphone requires HTTPS";
  } else if (navigator.permissions?.query) {
    navigator.permissions.query({ name: "microphone" }).then((permission) => {
      const update = () => {
        permissions.textContent = {
          granted: "Permission granted", denied: "Permission denied", prompt: "Permission not yet requested",
        }[permission.state] || "Permission check unavailable";
      };
      update();
      permission.addEventListener("change", update);
    }).catch(() => {});
  }

  window.opdMicrophone = {
    beginLive() {
      stopTest();
      live = true;
      button.disabled = true;
      prepare();
      status.textContent = "Waiting for the live microphone…";
    },
    liveTrack(track) {
      if (track) {
        permissions.textContent = "Permission granted";
        readLevel(track, "Live microphone");
      } else status.textContent = "Waiting for the live microphone…";
    },
    mute() {
      stopMeter();
      status.textContent = "Microphone muted";
    },
    prepare,
    endLive(message = "Microphone disconnected") {
      live = false;
      stopMeter();
      button.disabled = !supported || pending;
      status.textContent = message;
    },
    explain,
    transcript(text) {
      el("mic-transcript").textContent = text;
    },
  };

  window.addEventListener("pagehide", () => { stopTest(); stopMeter(); });
})();
