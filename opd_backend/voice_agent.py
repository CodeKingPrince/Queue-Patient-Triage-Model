"""Named LiveKit Agents worker for the synthetic KGMU OPD voice demo."""
import asyncio
import json
import logging
import os
from inspect import signature

import httpx
from dotenv import load_dotenv
from livekit.agents import Agent, AgentServer, AgentSession, ChatContext, ChatMessage, JobContext
from livekit.agents import APIError, StopResponse, cli, function_tool, inference, room_io
from livekit.plugins import openai, sarvam, silero

from .agent_tools import OPDAgentTools, PatientAccess
from .settings import ROOT
from .semantics import Extraction, REJECTION, extract_result, normalized, prompt_messages
from .voice_workflow import VoiceWorkflow

load_dotenv(ROOT / ".env")
server = AgentServer()
logger = logging.getLogger(__name__)
AGENT_NAME = os.getenv("LIVEKIT_AGENT_NAME") or "kgmu-opd"

INSTRUCTIONS = """
You are the KGMU OPD synthetic demo assistant. Use a friendly, short, conversational tone.
Default to simple Hindi. Match the patient's Hindi, English, or mixed Hindi/English as instructed
for each turn. For Hindi, use Devanagari. For Hinglish, use Devanagari for Hindi words and English
script for natural borrowed terms. Say numbers clearly. Start with the patient's intent, not a fixed
interview. Use details volunteered anywhere earlier in this conversation, even several in one
sentence. Ask only about the next missing or genuinely unclear fact. For example, if a patient
already said "हल्का बुखार दो दिन से है", keep the symptom, severity and duration, and ask only for age.
Use only invented demo cases. If someone is seeking real care, direct them to hospital staff.
Never diagnose, give a treatment plan, invent an ID, imply a real registration, or reassure
someone that they are safe. Use the safety tool on any reported symptom, including new symptoms
during a queue inquiry. Relay a handoff immediately, before seeking confirmation.
New patient: the backend parses patient turns and gives you the next required detail. Ask only
about that detail in your own words. When the intake is complete, call register_patient to stage
the backend's readback. Read the returned fields in one brief confirmation and ask for an explicit
yes. Call register_patient after yes to commit. If the patient corrects the readback, use the updated
backend action. Never supply your own findings, priority, department or intake values.
Use only returned routing and queue data.
Returning patient: the secure web form binds their ticket or receipt. If they say an ID, call
lookup_ticket with it, read back the proposed ID one symbol at a time and wait for explicit yes,
then call lookup_ticket with no arguments to use the confirmed ID. Never ask for access tokens, names, phone numbers
or credentials aloud. For an unlinked receipt, offer a new demo registration with that receipt.
Use queue position, ahead count, wait, and consultation tools to answer status requests.
Call one patient result tool at a time. The agent speaks verified ticket and queue results directly.
For any estimate say it is a demo estimate. If a result is missing, say it is unavailable.
If the tool reports an error or needs staff, direct the patient to staff. Do not speculate.
"""

LANGUAGE_INSTRUCTIONS = {
    "hi": "Speak simple Hindi in Devanagari for this turn.",
    "hinglish": "Speak natural Hinglish. Use Devanagari for Hindi words and English script for English words.",
    "en": "Speak simple Indian English for this turn.",
}

SAY = {
    "greet": ("नमस्ते। यह के जी एम यू का डेमो है। कृपया केवल काल्पनिक जानकारी दें। मैं आपकी क्या मदद करूँ?",
              "Hello. This is the KGMU demo. Use invented information only. How can I help?"),
    "emergency": ("अभी इमरजेंसी में मदद लें। ओ पी डी टिकट या कतार का इंतज़ार न करें।",
                  "Seek emergency medical help now. Do not wait for an outpatient ticket."),
    "unavailable": ("अभी सेवा उपलब्ध नहीं है। अस्पताल के स्टाफ से मदद लें। हालत गंभीर हो तो इमरजेंसी में जाएँ।",
                    "The service is unavailable. Ask hospital staff for help. Seek emergency help if the situation is urgent."),
    "repeat": ("मुझे साफ़ सुनाई नहीं दिया। कृपया फिर से बोलें। आप लिखकर भी जवाब दे सकते हैं।",
               "I did not hear that clearly. Please repeat, or switch to text."),
    "away": ("क्या आप अभी भी सुन रहे हैं? आप बोल सकते हैं या लिखकर डेमो जारी रख सकते हैं।",
             "Are you still there? You can speak or continue with the text demo."),
    "review": ("अपनी तकलीफ़ अस्पताल के ट्रायेज़ स्टाफ को बताइए। टिकट जारी नहीं हुआ है।",
               "Please tell hospital triage staff about these symptoms. A ticket has not been issued."),
}


class OPDVoiceAgent(Agent):
    def __init__(self, workflow, select_voice, send_status):
        super().__init__(instructions=INSTRUCTIONS)
        self.workflow = workflow
        self.select_voice = select_voice
        self.send_status = send_status
        self.semantic_notice = False

    def phrase(self, key):
        return SAY[key][self.workflow.language == "en"]

    def use_language(self):
        self.select_voice(self.workflow.language)

    def speak_result(self, view, result):
        statement = patient_statement(view, result, self.workflow.language)
        if statement is not None:
            self.session.say(statement)
            raise StopResponse()
        return result

    async def on_user_turn_completed(self, turn_ctx: ChatContext, new_message: ChatMessage) -> None:
        transcript = new_message.text_content
        if not transcript or not transcript.strip():
            self.session.say(self.phrase("repeat"))
            raise StopResponse()
        checked = await self.workflow.observe(transcript)
        self.use_language()
        if checked.get("status") == "emergency_handoff":
            message = self.phrase("emergency")
            await self.send_status("emergency", message)
            self.session.say(message, allow_interruptions=False)
            raise StopResponse()
        if "error" in checked:
            self.session.say(self.phrase("unavailable"))
            raise StopResponse()
        turn_ctx.add_message(role="system", content=LANGUAGE_INSTRUCTIONS[self.workflow.language])
        if self.workflow.latest_extraction:
            if self.workflow.semantic_status == "demo":
                if not self.semantic_notice:
                    self.semantic_notice = True
                    await self.send_status("semantic_unavailable", "Symptom extraction unavailable · using limited safety rules")
                turn_ctx.add_message(role="system", content="Structured extraction is temporarily unavailable. Tell the patient and clarify uncertain symptoms.")
            elif self.semantic_notice:
                self.semantic_notice = False
                await self.send_status("semantic_restored", "Live semantic extraction restored")
        if self.workflow.confirmed and self.workflow.pending:
            action = "register_patient" if self.workflow.pending[0] == "intake" else "lookup_ticket"
            instruction = f"The patient confirmed the staged details. Call {action} now."
        elif REJECTION.fullmatch(normalized(transcript)):
            instruction = "Ask which detail the patient wants to correct."
        elif self.workflow.latest_extraction and self.workflow.latest_extraction.intent == "intake":
            if checked.get("status") == "human_review":
                self.session.say(self.phrase("review"))
                raise StopResponse()
            if self.workflow.expected:
                instruction = f"Ask only for the following missing patient detail: {self.workflow.expected}."
            elif checked.get("status") == "no_emergency_rule_triggered":
                instruction = "Call register_patient now to stage the patient's own details for confirmation."
            else:
                return
        else:
            return
        turn_ctx.add_message(role="system", content=instruction)

    @function_tool()
    async def register_patient(self) -> dict:
        """Stage structured answers already collected from the patient. Call again after an explicit yes to register."""
        result = await self.workflow.register_patient()
        return self.speak_result("ticket", result)

    @function_tool()
    async def lookup_ticket(self, spoken_identifier: str | None = None) -> dict:
        """Look up the verified patient. If an ID was spoken, supply it for readback confirmation."""
        return self.speak_result("ticket", await self.workflow.lookup_ticket(spoken_identifier))

    @function_tool()
    async def department_information(self, name: str | None = None) -> dict:
        """Get only configured department information from the backend."""
        return await self.workflow.tools.department_information(name)

    @function_tool()
    async def current_queue_position(self) -> dict:
        """Get the verified patient's current position."""
        return self.speak_result("position", await self.workflow.tools.current_queue_position())

    @function_tool()
    async def patients_ahead(self) -> dict:
        """Get the count of patients still waiting ahead."""
        return self.speak_result("ahead", await self.workflow.tools.patients_ahead())

    @function_tool()
    async def estimated_waiting_time(self) -> dict:
        """Get the existing wait estimator's explicitly simulated result."""
        return self.speak_result("wait", await self.workflow.tools.estimated_waiting_time())

    @function_tool()
    async def current_consultation_status(self) -> dict:
        """Get the verified patient's current consultation status."""
        return self.speak_result("consultation", await self.workflow.tools.current_consultation_status())

    @function_tool()
    async def emergency_handoff(self, symptoms: str) -> dict:
        """Screen the patient's own words through the existing emergency rules."""
        return await self.workflow.emergency_handoff(symptoms)

    @function_tool()
    async def health_check(self) -> dict:
        """Check if the backend and SQLite are available."""
        return await self.workflow.tools.health_check()


def patient_statement(view, result, language):
    if "ticket_id" not in result:
        return None
    english = language == "en"
    mixed = language == "hinglish"
    if view == "ticket":
        code = " ".join(result["ticket_id"].replace("-", ""))
        department = result["department"]
        if english:
            return f"Your demo ticket is {code}. Department: {department}."
        if mixed:
            return f"आपका demo ticket {code} है। Department {department} है।"
        return f"आपका डेमो टिकट {code} है। विभाग {department} है।"
    if view == "consultation":
        status = result["status"]
        labels = {
            "WAITING": ("You are waiting.", "आप अभी इंतज़ार कर रहे हैं।", "आप अभी queue में हैं।"),
            "IN_CONSULTATION": ("Your consultation is in progress.", "डॉक्टर से आपकी मुलाक़ात चल रही है।", "आपकी consultation चल रही है।"),
            "COMPLETED": ("Your consultation is complete.", "डॉक्टर से आपकी मुलाक़ात पूरी हो गई है।", "आपकी consultation पूरी हो गई है।"),
        }
        return labels.get(status, ("Consultation status unavailable.", "मुलाक़ात की जानकारी उपलब्ध नहीं है।", "Consultation status उपलब्ध नहीं है।"))[
            0 if english else 2 if mixed else 1
        ]
    field = {"position": "position", "ahead": "patients_ahead", "wait": "estimated_wait_minutes"}[view]
    value = result.get(field)
    if value is None:
        return "That information is unavailable." if english else "यह जानकारी अभी उपलब्ध नहीं है।"
    if view == "position":
        return f"Your queue position is {value}." if english else f"कतार में आपका नंबर {value} है।"
    if view == "ahead":
        return f"{value} patients are waiting ahead of you." if english else f"आपसे पहले {value} मरीज़ इंतज़ार कर रहे हैं।"
    minutes = f"{value:g}"
    if english:
        return f"The estimated demo wait is {minutes} minutes."
    return f"Demo wait करीब {minutes} मिनट है।" if mixed else f"डेमो में अनुमानित इंतज़ार {minutes} मिनट है।"


def build_pipeline(language, mode="auto"):
    use_sarvam_stt = os.getenv("OPD_VOICE_STT_PROVIDER", "sarvam") == "sarvam"
    input_modes = {"en": "en-IN", "hi": "hi-IN", "auto": "auto", "hinglish": "auto"} if use_sarvam_stt else {
        "en": "en", "hi": "hi", "auto": "multi", "hinglish": "multi",
    }
    if use_sarvam_stt:
        stt = sarvam.STTRealtime(language=input_modes[mode], mode="codemix", endpointing="manual",
                                 model=os.getenv("OPD_VOICE_STT_MODEL") or "saaras:v3-realtime")
    else:
        stt = inference.STT(os.getenv("OPD_VOICE_STT_MODEL") or "deepgram/flux-general-multi",
                            language=input_modes[mode])

    llm_provider = os.getenv("OPD_VOICE_LLM_PROVIDER", "inference")
    if llm_provider == "sarvam":
        llm = sarvam.LLM(model=os.getenv("OPD_VOICE_LLM_MODEL") or "sarvam-105b")
    elif llm_provider == "openai":
        llm = openai.responses.LLM(model=os.getenv("OPD_VOICE_LLM_MODEL") or "gpt-5.4-mini", store=False)
    else:
        llm = inference.LLM(model=os.getenv("OPD_VOICE_LLM_MODEL") or "openai/gpt-5.4-mini")

    use_sarvam_tts = os.getenv("OPD_VOICE_TTS_PROVIDER", "sarvam") == "sarvam"
    if use_sarvam_tts:
        tts = sarvam.TTS(model=os.getenv("OPD_VOICE_TTS_MODEL") or "bulbul:v3",
                         speaker=os.getenv("OPD_VOICE_TTS_VOICE") or "shubh",
                         target_language_code="en-IN" if language == "en" else "hi-IN")
    else:
        tts = inference.TTS(model=os.getenv("OPD_VOICE_TTS_MODEL") or "cartesia/sonic-3.6",
                            voice=os.environ["OPD_VOICE_TTS_VOICE"], language="en" if language == "en" else "hi")

    selected = "en" if language == "en" else "hi"

    def select_voice(language):
        nonlocal selected
        next_language = "en" if language == "en" else "hi"
        if next_language == selected:
            return
        if use_sarvam_tts:
            tts.update_options(target_language_code=next_language + "-IN")
        else:
            tts.update_options(language=next_language)
        selected = next_language

    def select_input(mode):
        stt.update_options(language=input_modes[mode])

    return stt, llm, tts, select_voice, select_input


class VoiceExtractor:
    def __init__(self, llm):
        self.llm = llm
        self.options = {"response_format": Extraction} if "response_format" in signature(llm.chat).parameters else {}

    async def extract(self, text, history):
        context = ChatContext()
        for message in prompt_messages(text, history):
            context.add_message(role=message["role"], content=message["content"])
        try:
            async with asyncio.timeout(6):
                async with self.llm.chat(chat_ctx=context, **self.options) as stream:
                    parts = []
                    size = 0
                    async for chunk in stream:
                        content = chunk.delta.content if chunk.delta else None
                        if content:
                            size += len(content)
                            if size > 12000:
                                raise ValueError("Semantic response exceeds limit")
                            parts.append(content)
        except APIError:
            raise ValueError("Semantic provider unavailable") from None
        return extract_result("".join(parts), text)


@server.rtc_session(agent_name=AGENT_NAME)
async def run_voice(ctx: JobContext):
    client = httpx.AsyncClient(base_url=os.getenv("OPD_BACKEND_URL", "http://127.0.0.1:3000"),
                               timeout=4.0, trust_env=False)
    ctx.add_shutdown_callback(client.aclose)
    try:
        grant = json.loads(ctx.job.metadata)["grant"]
        scope = {"grant": grant, "room": ctx.job.room.name}
        integration_key = os.environ["OPD_INTEGRATION_KEY"]
        headers = {"X-Integration-Key": integration_key}
        response = await client.post("/voice/worker/context", json=scope, headers=headers)
        response.raise_for_status()
        info = response.json()
    except (httpx.HTTPError, KeyError, ValueError, TypeError):
        ctx.shutdown(reason="voice context unavailable")
        return

    async def send_status(status, message=""):
        try:
            await ctx.room.local_participant.send_text(
                json.dumps({"status": status, "message": message}, ensure_ascii=False),
                topic="opd.voice.status", destination_identities=[info["identity"]],
            )
        except Exception:
            logger.warning("Voice status delivery unavailable")

    async def bind_access(access):
        try:
            response = await client.post("/voice/worker/ticket", headers=headers, json={
                **scope, "identifier": access.identifier, "patient_token": access.token,
            })
            response.raise_for_status()
            await send_status("ticket_ready")
        except httpx.HTTPError:
            await send_status("ticket_transfer_unavailable")

    access = PatientAccess(**info["access"]) if info.get("access") else None
    workflow = VoiceWorkflow(OPDAgentTools(client, integration_key, access), info["language"], bind_access)
    stt, llm, tts, select_voice, select_input = build_pipeline(workflow.language, workflow.mode)
    workflow.extractor = VoiceExtractor(llm)
    agent = OPDVoiceAgent(workflow, select_voice, send_status)
    session = AgentSession(
        stt=stt, llm=llm, tts=tts,
        vad=silero.VAD.load(min_speech_duration=0.12, min_silence_duration=0.45),
        turn_handling={
            "turn_detection": "vad",
            "interruption": {"enabled": True, "mode": "vad", "min_duration": 0.45,
                             "false_interruption_timeout": 1.5, "resume_false_interruption": True},
            "preemptive_generation": {"enabled": False},
        },
        user_away_timeout=25,
        transcription_timeout=4,
        max_tool_steps=5,
    )

    async def language_control(reader, participant_identity):
        if participant_identity != info["identity"]:
            return
        try:
            language = (await reader.read_all()).strip()
            if language in ("auto", "hi", "en", "hinglish"):
                select_input(language)
                workflow.set_language(language)
                agent.use_language()
        except Exception:
            logger.warning("Voice language selection unavailable")

    ctx.room.register_text_stream_handler("opd.voice.language", language_control)

    @session.on("user_transcription_timeout")
    def transcription_timeout(_event):
        if workflow.handoff is None:
            session.say(agent.phrase("repeat"))

    @session.on("user_state_changed")
    def user_state(event):
        if event.new_state == "away" and workflow.handoff is None:
            session.say(agent.phrase("away"))

    @session.on("error")
    def provider_error(event):
        if not event.error.recoverable:
            asyncio.create_task(send_status("unavailable", agent.phrase("unavailable")))

    try:
        await session.start(
            room=ctx.room, agent=agent, record=False,
            room_options=room_io.RoomOptions(participant_identity=info["identity"], text_input=False),
        )
        await ctx.connect()
    except Exception:
        await send_status("unavailable", agent.phrase("unavailable"))
        ctx.shutdown(reason="voice providers unavailable")
        return
    await send_status("ready")
    session.say(agent.phrase("greet"))

    async def limit_session():
        await asyncio.sleep(15 * 60)
        await send_status("unavailable", agent.phrase("unavailable"))
        ctx.shutdown(reason="voice demo time limit")

    timer = asyncio.create_task(limit_session())

    async def cancel_timer():
        timer.cancel()

    ctx.add_shutdown_callback(cancel_timer)


if __name__ == "__main__":
    cli.run_app(server)
