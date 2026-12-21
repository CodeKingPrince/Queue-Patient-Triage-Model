# Queue-Patient-Triage-Model
push 
"# Queue-Patient-Triage-Model" 
Triage new update done.
Phase 2 is now ready to code -10/7/26
Ticketing Start
Wating time listing start as well

## Local startup

Run from the repository root with Docker Engine and Compose installed.

```powershell
docker compose up --build
```

Open [the demo](http://localhost:3000). No API keys or `.env` are required. The container uses a named volume for its synthetic SQLite database and retains verified tickets across restarts. Use **Run sample case** for a synthetic OPD visit, **Create demo receipt** to try receipt-based registration, or **WhatsApp simulator** for the text chat. The simulator sends no messages to WhatsApp. Browser speech is optional and may use the browser's speech provider. Typing works without a speech provider or cloud API. The initial Docker build may need internet access to download the base image and Python dependencies.

To start directly with Python 3.12, run:

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m uvicorn opd_backend.api:create_app --factory --host 127.0.0.1 --port 3000 --no-access-log
```

## Protected API and agent tools

Set `OPD_MODE=protected` and provide three distinct random values for `OPD_INTEGRATION_KEY`, `OPD_STAFF_KEY`, and `OPD_TOKEN_SECRET`. See `.env.example`. The protected mode on the native host uses `Phase1/kgmu_queue.db` by default. Set `OPD_DB_PATH` to an explicit database path for a separate test database or a mounted SQLite file. Compose uses `/data/queue.sqlite3` by default in protected mode. Use a copy of any existing database when first testing the API. The demo mode always uses its own synthetic queue file and disables the public demo routes when switched to protected mode.

Python startup creates any missing tables and reconstructs each department's waiting and active consultation queue from SQLite as needed. The backend writes queue, consultation, idempotency, and access records transactionally. The legacy CLI still works independently in memory.

| Method and route | Access and behavior |
| --- | --- |
| `GET /health` | Public check of SQLite and demo/integration status |
| `POST /v1/registrations` | Integration key and high-entropy `Idempotency-Key`. Receipt registration also requires its patient token |
| `GET /v1/tickets/{identifier}` | Integration key and patient token. Accepts internal `OPD-…` and synthetic `DEMO-KGMU-…` IDs |
| `GET /v1/tickets/{identifier}/position` | Verified ticket's current position among waiting patients |
| `GET /v1/tickets/{identifier}/patients-ahead` | Verified ticket's number of patients still waiting ahead |
| `GET /v1/tickets/{identifier}/wait-time` | Existing estimator response labeled `DEMO_SIMULATION` |
| `GET /v1/tickets/{identifier}/consultation` | Verified ticket's status and current station when available |
| `GET /v1/departments?name=Medicine` | Integration key. Omit `name` for the directory |
| `POST /v1/emergency-handoff` | Integration key. Screens reported symptoms immediately using the existing safety gate |
| `POST /v1/staff/demo-receipts` | Staff key. Returns a synthetic receipt and patient token. Optionally link an existing internal ticket using `ticket_id` |
| `POST /v1/staff/tickets/{ticket_id}/access` | Staff key. Issues the access token for an existing ticket after staff verify the patient's entitlement |
| `POST /v1/staff/tickets/{ticket_id}/consultation/{start\|complete}` | Staff key. Calls the existing consultation transitions and persists them |

Integration requests use `X-Integration-Key`, staff requests use `X-Staff-Key`, and patient tokens go in `X-Patient-Token`. Retain the signing secret across restarts and keep all keys and tokens out of logs, URLs, chat transcripts, and prompts. Generate a fresh unpredictable idempotency key for each logical new registration. Reuse it and the same payload when retrying a request whose result is unknown. Normal registration returns a token for delivery through the verified client session. An existing legacy ticket requires staff pairing, and synthetic receipt access requires the matching receipt token. Neither flow queries KGMU registration systems.

`OPDAgentTools` provides nine async callables over HTTP. The LiveKit adapter creates one instance per patient session and binds any verified `PatientAccess(identifier, token)` outside the model-visible arguments and results. It reads confirmed ticket and queue facts directly from backend tool results. The engine supplies follow-up questions and emergency decisions. Wait estimates always come from the existing wait-time tool.

`LIVEKIT_ENABLED=true` enables real-time voice with configured credentials. **Chat with AI** uses the hosted structured extractor when `OPENAI_API_KEY` is configured and reports Demo Mode when extraction is unavailable. The extractor preserves reported observations and unknowns; existing rules determine emergency and routing outcomes. Use synthetic cases only. Clinical coverage is limited and unvalidated.

For WhatsApp Cloud API testing, set `WHATSAPP_ENABLED=true`, the Meta app secret, verify token, sender phone-number ID, access token, Graph version and comma-separated test sender numbers in `.env`. Set the Meta test app callback to the public HTTPS origin plus `/whatsapp/webhook` and subscribe to messages. Voice notes require `OPENAI_API_KEY`. Set `WHATSAPP_TTS_MODEL` only if the account supports that speech model. Use `VERIFY <synthetic-ID> <access-token>` to bind a synthetic record over the approved test channel. The in-app WhatsApp simulator is available independently.

For mobile testing, tunnel the synthetic loopback gateway (`python -m opd_backend.mobile_proxy --password-file <ignored-password-file>`) at port 8316, pointing to a synthetic backend on 8315. Keep the protected gateway and tunnel running. Set `OPD_PUBLIC_TEST_URL` and `OPD_PUBLIC_TEST_QR` to display the current verified tester link and QR. Compatible browsers can read a synthetic receipt ID from a QR image locally. The secure lookup form still requires its access token.

## Hindi-first live voice

Copy `.env.example` to `.env` if you have no local file. Set these values through the local environment or the ignored `.env` file.

| Setting | Value |
| --- | --- |
| `OPD_MODE` and `LIVEKIT_ENABLED` | `demo` and `true`. This live voice feature is scoped to synthetic records. |
| `LIVEKIT_URL`, `LIVEKIT_API_KEY`, `LIVEKIT_API_SECRET` | The WebSocket URL, key, and secret from a LiveKit project. Use a `wss://` URL. |
| `OPD_INTEGRATION_KEY` | The same locally generated random secret of at least 32 characters for the backend and worker. |
| `SARVAM_API_KEY` | Required for the default Sarvam STT and TTS. The account needs access to Sarvam's real-time STT. |
| `OPENAI_API_KEY` | Required only when `OPD_VOICE_LLM_PROVIDER=openai`. The default LLM uses LiveKit Inference. |

The default pipeline uses Sarvam real-time code-mixed transcription, LiveKit Inference for the LLM, and Sarvam Bulbul v3 for speech. The language selector can fix Hindi, English, or Hinglish during a call. Auto mode starts in Hindi and picks the response language from transcribed turns. To change providers, set `OPD_VOICE_STT_PROVIDER` to `sarvam` or `inference`, `OPD_VOICE_LLM_PROVIDER` to `inference`, `openai`, or `sarvam`, and `OPD_VOICE_TTS_PROVIDER` to `sarvam` or `inference`. Provider-specific model overrides use the corresponding `OPD_VOICE_*_MODEL` variables when supported. Sarvam real-time STT defaults to `saaras:v3-realtime`. Inference TTS requires a multilingual voice ID in `OPD_VOICE_TTS_VOICE`. Pick models that support Hindi and English if you override the defaults.

### Start with Docker

```powershell
docker compose --profile voice up --build
```

Use `docker compose up --build` without the profile for the credential-free browser demo.

### Start directly on Windows

```powershell
if (!(Test-Path .env)) { Copy-Item .env.example .env }
npm ci
.\.venv\Scripts\python.exe -m pip install -r requirements-voice.txt
.\.venv\Scripts\python.exe -m uvicorn opd_backend.api:create_app --factory --host 127.0.0.1 --port 3000 --no-access-log
```

After filling the settings, run the worker from the same repository in a second terminal.

```powershell
.\.venv\Scripts\python.exe -m opd_backend.voice_agent start
```

Open [localhost:3000](http://localhost:3000), choose **Start live voice**, and allow microphone access. A returning patient enters their ID and token in the secure form. For a new visit, the agent reads back the symptom, age, severity and duration and waits for confirmation before registering. If an ID is spoken, the agent reads it back before querying the already-authorized visit. The queue panel receives new ticket access directly from the backend over an authenticated session endpoint. Access tokens never go into the agent prompt or transcript.

Use synthetic input only. The app does not persist live transcripts, and the worker starts each LiveKit session with recording disabled. Configured speech and model providers still process the synthetic content. Browser fallback uses `hi-IN` or `en-IN` where supported and leaves the recognized text editable before sending. Live voice requires HTTPS or localhost for microphone access.

### Live microphone check

Use a quiet room and headphones. Start a fresh conversation for each case.

1. In Hindi, say “मुझे दो दिन से हल्का बुखार है। मेरी उम्र पैंतीस साल है।” Check that the agent reads back the intake, speaks Hindi, waits for “हाँ”, then returns a demo ticket.
2. In Hinglish, say “Mujhe do din se mild fever hai aur meri age thirty-five hai.” Interrupt a reply, ask for queue status, and confirm the agent uses the actual backend result. Try **English** in the language selector and ask again.
3. For a synthetic receipt, enter the ID and token in the secure form. Speak the ID one symbol at a time. Verify the readback and check the real backend queue status after confirming.
4. In a fresh call, say “मुझे सीने में दर्द है।” Check for an immediate emergency handoff and no new queue ticket. Also exercise mute, disconnect, and text fallback.

The automated voice tests use synthetic transcripts, local backend calls, and mocked audio/provider events. A passing suite does not verify microphone audio or pronunciation.

- [LiveKit Agents quickstart](https://docs.livekit.io/agents/start/voice-ai/)
- [Sarvam real-time speech recognition](https://docs.livekit.io/agents/models/stt/sarvam/)
- [Sarvam speech synthesis](https://docs.livekit.io/agents/models/tts/sarvam/)

### Example requests

For a credential-free local demo, send an invented registration and use its returned token.

```powershell
$key = py -3.12 -c "import secrets; print(secrets.token_urlsafe(32))"
$body = @{ symptoms = 'fever'; age = 35; severity = 'MILD'; duration = '1_TO_3_DAYS' } | ConvertTo-Json
$visit = Invoke-RestMethod http://localhost:3000/demo/registrations -Method Post -ContentType 'application/json' -Headers @{ 'Idempotency-Key' = $key } -Body $body
Invoke-RestMethod "http://localhost:3000/demo/tickets/$($visit.ticket_id)/wait-time" -Headers @{ 'X-Patient-Token' = $visit.patient_access_token }
```

Example response with an illustrative ticket ID.

```json
{
  "ticket_id": "OPD-12AB34CD",
  "department": "Medicine",
  "status": "WAITING",
  "available": true,
  "queue_position": 1,
  "patients_ahead": 0,
  "estimated_wait_minutes": 10.0,
  "estimate_type": "DEMO_SIMULATION"
}
```

```powershell
Invoke-RestMethod http://localhost:3000/demo/emergency-handoff -Method Post -ContentType 'application/json' -Body '{"symptoms":"chest pain"}'
```

The response has `status: emergency_handoff`, the configured destination, and `queue_required: false`. No OPD ticket is created.

### Tests and container smoke check

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
Get-ChildItem Phase1/test_*.py | ForEach-Object { .\.venv\Scripts\python.exe $_.FullName; if ($LASTEXITCODE) { throw $_.Name } }
docker compose config --quiet
docker compose up --build -d --wait
Invoke-RestMethod http://localhost:3000/health
docker compose down
```

Run the Compose smoke check with all OPD and provider variables unset and no `.env` file to verify credential-free startup. `docker compose down` retains the synthetic named volume.
Daily working on this.
Start to implement my the Livekit voice agent
