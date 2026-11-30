"""Conversation guardrails around the existing async backend tools."""
import logging

from Phase1.main1 import PAIN_AT_LOCATION

from . import spoken
from .agent_tools import OPDAgentTools
from .semantics import EXTRACTION_ERRORS, REJECTION, IntakeMemory, current_text, fallback_extract, normalized

logger = logging.getLogger(__name__)


class VoiceWorkflow:
    def __init__(self, tools: OPDAgentTools, language="auto", on_access=None, extractor=None):
        self.tools = tools
        self.mode = language
        self.language = "hi" if language == "auto" else language
        self.on_access = on_access
        self.pending = None
        self.confirmed = False
        self.handoff = None
        self.followups = 0
        self.follow_up_symptoms = None
        self.extractor = extractor
        self.memory = IntakeMemory()
        self.semantic_status = "demo"
        self.latest_extraction = None
        self.expected = None
        self.assessment = None

    def set_language(self, mode):
        if mode in spoken.LANGUAGES:
            self.mode = mode
            if mode != "auto":
                self.language = mode

    async def observe(self, transcript):
        if self.mode == "auto":
            self.language = spoken.detect_language(transcript, self.language)
        result = await self.emergency_handoff(transcript)
        if result.get("status") == "emergency_handoff" or "error" in result:
            return result
        if self.follow_up_symptoms:
            result = await self.emergency_handoff(self.follow_up_symptoms, transcript)
            if result.get("status") == "emergency_handoff" or "error" in result:
                return result
        self.confirmed = self.pending is not None and spoken.affirmative(transcript)
        if self.confirmed:
            return {}
        if (self.pending and self.pending[0] == "intake" and ("pain", "") in self.memory.findings
                and spoken.location(transcript) in PAIN_AT_LOCATION):
            self.expected = "location"
        self.pending = None
        if spoken.affirmative(transcript) or REJECTION.fullmatch(normalized(transcript)):
            return {}
        return await self.observe_meaning(transcript)

    async def observe_meaning(self, text):
        extraction = None
        if self.extractor is not None:
            try:
                context = self.memory.history
                if self.expected:
                    context = [*context, {"awaiting": self.expected}]
                extraction = await self.extractor.extract(text, context)
            except EXTRACTION_ERRORS as error:
                logger.warning("Semantic provider failed (%s); using deterministic fallback", type(error).__name__)
        self.semantic_status = "live" if extraction is not None else "demo"
        fallback = fallback_extract(text, self.expected, self.language)
        if extraction is not None and extraction.intent == "intake":
            updates = {field: getattr(fallback, field) for field in ("age", "severity", "duration")
                       if getattr(extraction, field) is None}
            if not extraction.findings and (self.expected == "location" or
                    not any(getattr(extraction, field) or updates.get(field) for field in ("age", "severity", "duration"))):
                updates["findings"] = fallback.findings
            extraction = extraction.model_copy(update=updates)
        self.latest_extraction = extraction or fallback
        self.memory.apply(self.latest_extraction, text)
        if self.mode == "auto":
            self.language = self.latest_extraction.language
        previous_question = self.expected
        self.assessment = await self.tools.emergency_handoff(**self.memory.intake())
        if self.assessment.get("status") == "emergency_handoff":
            self.handoff = self.assessment
        if self.latest_extraction.intent == "intake":
            self.expected = self.assessment.get("field")
            if self.expected == previous_question == "location":
                self.assessment = {"status": "human_review"}
        return self.assessment

    async def emergency_handoff(self, symptoms, follow_up=None):
        if self.handoff is not None:
            return self.handoff
        text = spoken.symptoms_for_rules(current_text(symptoms))
        if not text:
            return {"status": "no_transcript"}
        detail = spoken.follow_up_for_rules(follow_up)[:500] if follow_up else None
        result = await self.tools.emergency_handoff(text[:500], detail or None)
        if result.get("status") == "emergency_handoff":
            self.handoff = result
        return result

    def confirm(self, kind, normalized, readback):
        proposed = (kind, normalized)
        if self.pending == proposed and self.confirmed:
            return None
        self.pending = proposed
        self.confirmed = False
        return {"status": "needs_confirmation", "read_back": readback,
                "instruction": "Read back the confirmed fields clearly and wait for an explicit yes."}

    def stage_intake(self):
        if self.handoff:
            return self.handoff
        if not self.assessment or not self.latest_extraction or self.latest_extraction.intent != "intake":
            return {"status": "needs_more_information", "field": "symptoms"}
        if self.assessment.get("status") != "no_emergency_rule_triggered":
            return self.assessment

        evidence = dict.fromkeys(
            item.evidence + (f" ({item.location})" if item.location and
                             normalized(item.location) not in normalized(item.evidence) else "")
            for item in self.memory.active()
        )
        readback = {"symptoms": ", ".join(evidence)[:300], **self.memory.fields,
                    "age": self.memory.values["age"]}
        return self.confirm("intake", self.memory.intake(), readback)

    async def register_patient(self, symptoms=None, age=None, severity=None, duration=None, follow_up=None):
        prior_access = self.tools.patient_access
        if self.handoff is not None:
            return self.handoff
        if self.latest_extraction is not None:
            if not self.confirmed or self.pending is None or self.pending[0] != "intake":
                return self.stage_intake()
            symptoms = age = severity = duration = follow_up = None
        if all(value is None for value in (symptoms, age, severity, duration, follow_up)):
            if not self.confirmed or self.pending is None or self.pending[0] != "intake":
                return {"status": "confirmation_required", "instruction": "Stage the intake and obtain a clear yes first."}
            canonical = self.pending[1]
        else:
            if symptoms:
                safety = await self.emergency_handoff(symptoms, follow_up)
                if safety.get("status") == "emergency_handoff" or "error" in safety:
                    return safety
            canonical = {
                "symptoms": spoken.symptoms_for_rules(symptoms) if symptoms else None,
                "age": spoken.age(age) if age else None,
                "severity": spoken.severity(severity) if severity else None,
                "duration": spoken.duration(duration) if duration else None,
                "follow_up": spoken.follow_up_for_rules(follow_up) if follow_up else None,
            }
            missing = [key for key in ("symptoms", "age", "severity", "duration") if not canonical[key] and canonical[key] != 0]
            if missing:
                return {"status": "needs_more_information", "fields": missing}
            if len(canonical["symptoms"]) > 500 or len(canonical["follow_up"] or "") > 500:
                return {"status": "needs_more_information", "fields": ["symptoms"]}
            readback = {"symptoms": symptoms, "age": age, "severity": severity, "duration": duration}
            if follow_up:
                readback["follow_up"] = follow_up
            confirmation = self.confirm("intake", canonical, readback)
            if confirmation:
                return confirmation
        result = await self.tools.register_patient(**canonical)
        if result.get("status") == "needs_more_information":
            self.follow_up_symptoms = canonical.get("symptoms")
            self.pending = None
            self.confirmed = False
            self.followups += 1
            if self.followups >= 2:
                return {"status": "human_review", "message": "Ask hospital triage staff for help."}
        else:
            self.follow_up_symptoms = None
            if "error" not in result:
                self.pending = None
                self.confirmed = False
        if self.on_access and self.tools.patient_access and self.tools.patient_access != prior_access:
            await self.on_access(self.tools.patient_access)
        return result

    async def lookup_ticket(self, spoken_identifier=None):
        if spoken_identifier is None and self.pending is not None and self.pending[0] == "identifier":
            if not self.confirmed:
                return {"status": "confirmation_required", "instruction": "Wait for explicit confirmation of the spoken ID."}
            spoken_identifier = self.pending[1]
        if spoken_identifier is not None:
            identifier = spoken.identifier(spoken_identifier)
            if identifier is None:
                return {"error": "unclear_identifier", "instruction": "Ask for the ID one letter or digit at a time."}
            confirmation = self.confirm("identifier", identifier, {"identifier": identifier})
            if confirmation:
                return confirmation
            access = self.tools.patient_access
            if access is None or identifier != access.identifier:
                return {"error": "verified_patient_access_required",
                        "instruction": "Use the secure form in the app. Never ask for the access token aloud."}
            self.pending = None
            self.confirmed = False
        return await self.tools.lookup_ticket()
