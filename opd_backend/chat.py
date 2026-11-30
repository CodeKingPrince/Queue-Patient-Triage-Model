"""Session-based semantic chat shared by the web and WhatsApp adapters."""
import asyncio
from collections import OrderedDict
import secrets
from time import monotonic
from typing import Annotated, Literal

from fastapi import APIRouter, Header
from pydantic import BaseModel, ConfigDict, StringConstraints
import httpx

from . import spoken
from .agent_tools import OPDAgentTools, PatientAccess
from .models import TicketIdentifier
from .semantics import REJECTION, IntakeMemory, normalized
from .service import ServiceError
from .voice_workflow import VoiceWorkflow

TEXT = {
    "symptoms": ("What symptoms are present now?", "अभी क्या तकलीफ़ है?"),
    "age": ("How old is the patient?", "मरीज़ की उम्र कितनी है?"),
    "severity": ("Is the discomfort mild, moderate, or severe?", "तकलीफ़ हल्की है, मध्यम है, या बहुत तेज़ है?"),
    "duration": ("How long has this been happening?", "यह तकलीफ़ कब से हो रही है?"),
    "location": ("Where is the pain?", "दर्द कहाँ है?"),
    "correction": ("Which detail should I correct?", "कौन-सी जानकारी सुधारनी है?"),
    "review": ("An unclear or unsupported symptom needs hospital triage staff review. I have not issued a ticket.",
               "तकलीफ़ स्पष्ट नहीं है। अस्पताल के ट्रायेज़ स्टाफ से मदद लें। टिकट जारी नहीं हुआ है।"),
    "access": ("Verify your receipt or ticket in the secure form before asking for patient-specific information.",
               "अपनी जानकारी देखने से पहले सुरक्षित फ़ॉर्म में रसीद या टिकट की पुष्टि करें।"),
    "retry": ("Service unavailable. Ask hospital staff for help. For an emergency, seek immediate help.",
              "अभी सेवा उपलब्ध नहीं है। अस्पताल के स्टाफ से मदद लें। आपात स्थिति में तुरंत मदद लें।"),
    "emergency": ("Seek emergency medical help now. Do not wait for an outpatient ticket.",
                  "अभी इमरजेंसी में मदद लें। ओ पी डी टिकट का इंतज़ार न करें।"),
    "receipt_unlinked": ("This receipt is verified. What symptoms are present now?",
                         "रसीद की पुष्टि हो गई है। अभी क्या तकलीफ़ है?"),
    "help": ("Describe your symptoms or ask about a verified ticket, queue position, or wait.",
             "अपनी तकलीफ़ बताइए, या अपने सत्यापित टिकट की कतार और इंतज़ार के बारे में पूछिए।"),
}
READS = {
    "lookup": "lookup_ticket", "wait": "estimated_waiting_time", "position": "current_queue_position",
    "ahead": "patients_ahead", "consultation": "current_consultation_status",
}


class Conversation:
    def __init__(self, workflow):
        self.flow = workflow
        self.lock = asyncio.Lock()
        self.turns = 0

    def text(self, key):
        return TEXT[key][self.flow.language != "en"]

    def answer(self, text, status="ok", **extra):
        return {"text": text, "status": status, "mode": self.flow.semantic_status, **extra}

    async def turn(self, text):
        flow = self.flow
        result = await flow.observe(text)
        if result.get("status") == "emergency_handoff":
            return self.answer(self.text("emergency"), "emergency_handoff")
        if "error" in result:
            return self.answer(self.text("retry"), "unavailable")
        if flow.confirmed and flow.pending[0] == "intake":
            return await self.register()
        if REJECTION.fullmatch(normalized(text)):
            return self.answer(self.text("correction"), "needs_more_information")
        if spoken.affirmative(text) and not flow.pending:
            if flow.assessment and flow.assessment.get("status") == "no_emergency_rule_triggered":
                return self.answer(self.text("correction"), "needs_more_information")
            return self.format_result(flow.assessment or {"status": "needs_more_information", "field": "symptoms"})
        intent = flow.latest_extraction.intent if flow.latest_extraction else "intake"
        if intent == "reset":
            flow.memory = IntakeMemory()
            flow.assessment = flow.latest_extraction = None
            flow.expected = "symptoms"
            return self.answer(self.text("symptoms"))
        if intent in READS:
            return await self.lookup(intent)
        if intent == "help":
            return self.answer(self.text("help"))
        result = flow.stage_intake()
        if result.get("status") == "needs_confirmation":
            readback = result["read_back"]
            shown, age, severity, duration = (readback[field] for field in ("symptoms", "age", "severity", "duration"))
            response = (f"Symptoms: {shown}. Age {age}; severity {severity}; duration {duration}. Is this correct?"
                        if flow.language == "en" else
                        f"मैंने सुना: {shown}। उम्र {age}, तकलीफ़ {severity}, समय {duration}। क्या यह सही है? हाँ कहें या सुधार बताइए।")
            return self.answer(response, "needs_confirmation")
        return self.format_result(result)

    async def register(self):
        result = await self.flow.register_patient()
        response = self.format_result(result)
        access = self.flow.tools.patient_access
        if result.get("status") in ("registered", "existing_ticket") and access:
            response["access"] = {"identifier": access.identifier, "token": access.token}
            estimate = await self.flow.tools.estimated_waiting_time()
            response["text"] += " " + self.format_result(estimate, "wait")["text"]
        return response

    async def lookup(self, intent):
        result = await getattr(self.flow.tools, READS[intent])()
        return self.format_result(result, intent)

    def format_result(self, result, view=None):
        code = result.get("status")
        english = self.flow.language == "en"
        if code == "emergency_handoff":
            return self.answer(self.text("emergency"), code)
        if code == "receipt_unlinked":
            return self.answer(self.text("receipt_unlinked"), code)
        if code == "needs_more_information":
            field = result.get("field")
            if field in ("symptoms", "location", "age", "severity", "duration"):
                return self.answer(self.text(field), code)
            return self.answer(self.text("review"), "human_review")
        if code == "human_review":
            return self.answer(self.text("review"), code)
        if "error" in result:
            unavailable = result["error"] in ("backend_unavailable", "database_unavailable", "queue_requires_staff_review")
            return self.answer(self.text("retry" if unavailable else "access"), "unavailable" if unavailable else "access_required")
        labels = {
            "wait": ("estimated_wait_minutes", "Estimated demo wait (minutes)", "डेमो में अनुमानित इंतज़ार (मिनट)"),
            "position": ("position", "Queue position", "कतार में स्थान"),
            "ahead": ("patients_ahead", "Patients waiting ahead", "आपसे पहले मरीज़"),
            "consultation": ("status", "Consultation status", "मुलाक़ात की स्थिति"),
        }
        if view in labels:
            field, en, hi = labels[view]
            value = result.get(field)
            if value is None:
                return self.answer("This information is unavailable." if english else "यह जानकारी उपलब्ध नहीं है।")
            prefix = en if english else hi
            if view == "wait":
                position = result.get("queue_position")
                ahead = result.get("patients_ahead")
                suffix = (f" Queue position: {position}. Patients ahead: {ahead}." if english else
                          f" कतार में स्थान {position}। आपसे पहले मरीज़ {ahead}।") if position is not None and ahead is not None else ""
                return self.answer(f"{prefix}: {value}." + suffix)
            return self.answer(f"{prefix}: {value}.")
        if result.get("ticket_id") and result.get("department"):
            label = "Demo ticket" if english else "डेमो टिकट"
            department = "Department" if english else "विभाग"
            return self.answer(f"{label}: {result['ticket_id']}. {department}: {result['department']}.", code or "ok")
        return self.answer(self.text("retry"), "unavailable")


class ChatStart(BaseModel):
    model_config = ConfigDict(extra="forbid")
    language: Literal["auto", "en", "hi", "hinglish"] = "auto"
    identifier: TicketIdentifier | None = None
    patient_token: Annotated[str, StringConstraints(min_length=16, max_length=128)] | None = None


class ChatTurn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]


class Conversations:
    def __init__(self, app, service, integration_key, extractor):
        self.app, self.service = app, service
        self.integration_key, self.extractor = integration_key, extractor
        self.active = OrderedDict()

    def create(self, language="auto", identifier=None, token=None):
        access = None
        if identifier or token:
            if not identifier or not token:
                raise ServiceError(404, "ticket_or_receipt_unavailable")
            self.service.ticket(identifier, token)
            access = PatientAccess(identifier, token)
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url="http://opd-api")
        tools = OPDAgentTools(client, self.integration_key, access)
        return Conversation(VoiceWorkflow(tools, language=language, extractor=self.extractor))

    async def sweep(self):
        now = monotonic()
        while self.active:
            keep, (seen, conversation) = next(iter(self.active.items()))
            if now - seen <= 1800 and len(self.active) < 128:
                break
            if conversation.lock.locked():
                break
            self.active.pop(keep)
            await conversation.flow.tools._client.aclose()

    def router(self):
        router = APIRouter(prefix="/chat")

        @router.post("/sessions")
        async def start(body: ChatStart):
            await self.sweep()
            if len(self.active) >= 128:
                raise ServiceError(429, "chat_capacity")
            key = secrets.token_urlsafe(32)
            self.active[key] = (monotonic(), self.create(body.language, body.identifier, body.patient_token))
            return {"session": key, "mode": "ready" if self.extractor else "demo"}

        @router.post("/turn")
        async def turn(body: ChatTurn, session: Annotated[str, Header(alias="X-Chat-Session", max_length=64)]):
            match = self.active.get(session)
            if match is None or monotonic() - match[0] > 1800:
                raise ServiceError(404, "chat_session_unavailable")
            conversation = match[1]
            async with conversation.lock:
                if conversation.turns >= 80:
                    raise ServiceError(429, "chat_turn_limit")
                conversation.turns += 1
                if len(body.text.split()) > 130:
                    raise ServiceError(422, "chat_turn_too_long")
                self.active.move_to_end(session)
                self.active[session] = (monotonic(), conversation)
                return await conversation.turn(body.text)
        return router
