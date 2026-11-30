"use strict";
const el = (id) => document.getElementById(id);
const recognitionClass = window.SpeechRecognition || window.webkitSpeechRecognition;
const speech = window.speechSynthesis;
const options = {
  severity: " Choose 1 mild, 2 moderate, or 3 severe.",
  duration: " Choose 1 under 24 hours, 2 one to three days, 3 four to seven days, or 4 over a week."
};
const hindi = {
  start: "नमस्ते। अपने काल्पनिक मामले की मुख्य तकलीफ़ बताइए।",
  symptoms: "मुख्य तकलीफ़ क्या है?",
  age: "मरीज़ की उम्र कितने साल है? जैसे, पैंतीस।",
  severity: "तकलीफ़ कितनी है? १ हल्की, २ मध्यम, या ३ बहुत तेज़।",
  duration: "कब से है? जैसे, आज से, दो दिन से, या एक हफ़्ते से।",
  follow_up: "तकलीफ़ कहाँ है? थोड़ा और बताइए।",
  fallback: "अस्पताल के स्टाफ से मदद लें। डेमो टिकट जारी नहीं हुआ।",
  emergency: "अभी इमरजेंसी में मदद लें। ओ पी डी टिकट या कतार का इंतज़ार न करें।",
  readback: "आपकी आवाज़ से ये शब्द आए हैं। जाँचकर भेजें।",
};
let spokenLanguage = "hi";
let intake = {}, access = null, requestKey = "", field = "symptoms";
let busy = false, finished = false, simulator = false, recognition = null, followUps = 0;

function language() {
  const mode = el("voice-language").value;
  return mode === "auto" ? spokenLanguage : mode;
}

function controls() {
  for (const id of ["restart", "sample", "receipt", "refresh"]) el(id).disabled = busy;
  for (const id of ["answer", "send"]) el(id).disabled = busy || finished;
  el("mic").disabled = busy || finished || simulator || !recognitionClass || Boolean(recognition);
  el("speak").disabled = simulator || !speech;
}

function message(text, type = "assistant") {
  const node = document.createElement("p");
  node.className = "bubble " + type;
  node.textContent = text;
  el("messages").append(node);
  el("messages").scrollTop = el("messages").scrollHeight;
  if (type !== "user" && !simulator && speech && el("speak").checked) {
    speech.cancel();
    const utterance = new SpeechSynthesisUtterance(text);
    utterance.lang = language() === "en" ? "en-IN" : "hi-IN";
    speech.speak(utterance);
  }
}

function start() {
  if (recognition) recognition.abort();
  if (speech) speech.cancel();
  intake = {};
  access = null;
  requestKey = "";
  field = "symptoms";
  followUps = 0;
  finished = false;
  el("messages").replaceChildren();
  el("status").textContent = "";
  el("answer").value = "";
  el("receipt-info").hidden = true;
  el("identifier").value = "";
  el("token").value = "";
  el("ticket-empty").hidden = false;
  el("ticket-details").hidden = true;
  el("refresh").hidden = true;
  message(language() === "en" ? "What is the main symptom in your invented case?" : hindi.start);
  controls();
}

async function api(path, method = "GET", body, headers = {}) {
  const response = await fetch(path, {
    method,
    headers: body ? { ...headers, "Content-Type": "application/json" } : headers,
    body: body ? JSON.stringify(body) : undefined
  });
  if (!response.ok) {
    if (response.status === 404) throw Error("That ticket or receipt could not be verified.");
    if (response.status === 409) throw Error("This registration request already has a different result.");
    throw Error("The request could not be completed. Please try again.");
  }
  return response.json();
}

async function action(fn) {
  if (busy) return;
  busy = true;
  el("status").textContent = "";
  controls();
  try { await fn(); }
  catch (error) { el("status").textContent = error.message; }
  finally { busy = false; controls(); }
}

function key() {
  return Array.from(crypto.getRandomValues(new Uint8Array(24)), n => n.toString(16).padStart(2, "0")).join("");
}

async function register() {
  requestKey ||= key();
  const headers = { "Idempotency-Key": requestKey };
  if (access) headers["X-Patient-Token"] = access.token;
  const result = await api("/demo/registrations", "POST", intake, headers);
  if (result.status === "needs_more_information") {
    if (result.field === "follow_up" && followUps >= 2) {
      message(language() === "en" ? "Ask hospital triage staff for help. No demo ticket was issued." : hindi.fallback);
      finished = true;
      return;
    }
    field = result.field;
    message(language() === "en" ? result.question + (options[field] || "") : (hindi[field] || hindi.follow_up));
    return;
  }
  finished = true;
  if (result.status === "registered" || result.status === "existing_ticket") {
    access = { id: result.ticket_id, token: result.patient_access_token };
    el("identifier").value = access.id;
    el("token").value = access.token;
    message(language() === "en" ? "Verified demo ticket " + result.ticket_id + " for " + result.department + "."
      : "आपका डेमो टिकट " + result.ticket_id + " है। विभाग " + result.department + "।");
    await refresh();
  } else {
    const emergency = result.status === "emergency_handoff";
    message(language() === "en" ? result.message : (emergency ? hindi.emergency : hindi.fallback),
      emergency ? "emergency" : "assistant");
  }
}

async function lookup(suffix = "") {
  return api("/demo/tickets/" + encodeURIComponent(access.id) + suffix, "GET", null,
    { "X-Patient-Token": access.token });
}

async function refresh() {
  const result = await lookup("/wait-time");
  el("ticket-empty").hidden = true;
  el("ticket-details").hidden = false;
  el("refresh").hidden = false;
  el("ticket-id").textContent = result.ticket_id;
  el("dept").textContent = result.department;
  el("ticket-status").textContent = result.status.replaceAll("_", " ");
  el("position").textContent = result.queue_position ?? "—";
  el("ahead").textContent = result.patients_ahead ?? "—";
  el("wait").textContent = result.available ? result.estimated_wait_minutes + " min" : "Unavailable";
}

el("chat-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const input = el("answer").value.trim();
  if (!input || finished) return;
  action(async () => {
    const parsed = await api("/demo/interpret", "POST", { field, value: input, language: language() });
    if (el("voice-language").value === "auto") spokenLanguage = parsed.language;
    if (parsed.emergency) {
      message(language() === "en" ? parsed.emergency : hindi.emergency, "emergency");
      finished = true;
      return;
    }
    const value = parsed.value;
    if (value === null || value === "") {
      message(language() === "en" ? (options[field] || "Please repeat that answer.") : hindi[field]);
      return;
    }
    if (field === "follow_up" && intake[field] !== value) followUps += 1;
    intake[field] = value;
    message(input, "user");
    await register();
    el("answer").value = "";
  });
});

el("lookup-form").addEventListener("submit", (event) => {
  event.preventDefault();
  action(async () => {
    const candidate = { id: el("identifier").value.trim().toUpperCase(), token: el("token").value.trim() };
    const result = await api("/demo/tickets/" + encodeURIComponent(candidate.id), "GET", null,
      { "X-Patient-Token": candidate.token });
    access = candidate;
    intake = {};
    requestKey = "";
    followUps = 0;
    if (result.status === "receipt_unlinked") {
      finished = false;
      field = "symptoms";
      intake.hospital_registration_id = access.id;
      el("ticket-empty").hidden = false;
      el("ticket-details").hidden = true;
      el("refresh").hidden = true;
      message("Demo receipt verified. What is the main symptom?");
    } else {
      finished = true;
      message("Demo ticket verified. Queue details are in the ticket panel.");
      await refresh();
    }
  });
});

el("receipt").addEventListener("click", () => action(async () => {
  const result = await api("/demo/sample-receipt", "POST", {});
  el("lookup-form").parentElement.open = true;
  el("identifier").value = result.hospital_registration_id;
  el("token").value = result.patient_access_token;
  el("receipt-info").textContent = "Synthetic receipt " + result.hospital_registration_id + ". Choose Verify and look up to attach it.";
  el("receipt-info").hidden = false;
}));
el("sample").addEventListener("click", () => action(async () => {
  if (finished) start();
  const receiptId = intake.hospital_registration_id;
  const sample = { symptoms: "fever", age: 35, severity: "MILD", duration: "1_TO_3_DAYS" };
  if (receiptId) sample.hospital_registration_id = receiptId;
  intake = sample;
  message("Invented case: fever for two days, mild, age 35.", "user");
  await register();
}));
el("refresh").addEventListener("click", () => action(refresh));
el("restart").addEventListener("click", start);

function channel(isSimulator) {
  simulator = isSimulator;
  if (recognition) recognition.abort();
  if (speech) speech.cancel();
  el("sim").setAttribute("aria-pressed", String(simulator));
  el("web").setAttribute("aria-pressed", String(!simulator));
  el("chat-title").textContent = simulator ? "WhatsApp text simulator" : "Rule-based intake · Demo Mode";
  el("channel-note").textContent = simulator
    ? "Local simulation. No WhatsApp messages or voice notes are sent."
    : (recognitionClass ? "Review the transcript before sending." : "Microphone unavailable. Use text input.");
  el("demo").querySelector(".conversation").classList.toggle("sim", simulator);
  controls();
}
el("web").addEventListener("click", () => channel(false));
el("sim").addEventListener("click", () => channel(true));

el("mic").addEventListener("click", () => {
  if (!recognitionClass || busy || simulator || finished) return;
  if (speech) speech.cancel();
  const listener = new recognitionClass();
  recognition = listener;
  listener.lang = language() === "en" ? "en-IN" : "hi-IN";
  listener.onstart = () => { el("status").textContent = "Listening…"; };
  listener.onresult = (event) => {
    if (busy || finished || simulator || recognition !== listener) return;
    el("answer").value = event.results[0][0].transcript.slice(0, 500);
    window.opdMicrophone?.transcript(el("answer").value);
    el("status").textContent = language() === "en" ? "Review what you said, then send." : hindi.readback;
    el("answer").focus();
  };
  listener.onerror = () => { el("status").textContent = "Speech recognition unavailable. Type your answer."; };
  listener.onend = () => {
    recognition = null;
    if (el("status").textContent === "Listening…") el("status").textContent = "";
    controls();
  };
  try { listener.start(); } catch {
    recognition = null;
    el("status").textContent = "Speech recognition unavailable. Type your answer.";
  }
  controls();
});
el("speak").addEventListener("change", () => { if (!el("speak").checked && speech) speech.cancel(); });

el("voice-language").addEventListener("change", () => {
  if (recognition) recognition.abort();
  if (speech) speech.cancel();
});

window.opdBindVoiceTicket = async (verified) => {
  access = { id: verified.identifier, token: verified.token };
  el("identifier").value = access.id;
  el("token").value = access.token;
  finished = true;
  controls();
  await refresh();
};

api("/health").then((info) => {
  el("health").textContent = "Backend online · " + (info.mode === "demo" ? "Offline demo" : "Protected mode");
  el(info.mode === "demo" ? "demo" : "locked").hidden = false;
  if (info.mode === "demo") { start(); channel(false); }
}).catch(() => { el("health").textContent = "Backend unavailable"; });
