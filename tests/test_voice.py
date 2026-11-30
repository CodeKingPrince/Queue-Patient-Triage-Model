import asyncio
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

from fastapi.testclient import TestClient
import httpx

from opd_backend import spoken
from opd_backend.agent_tools import OPDAgentTools, PatientAccess
from opd_backend.api import create_app
from opd_backend.settings import Settings
from opd_backend.voice_workflow import VoiceWorkflow


class VoiceTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.settings = Settings(Path(directory) / "voice.sqlite3", "i" * 40, "s" * 40, "t" * 40, mode="demo")
        self.app = create_app(self.settings)
        self.api = self.enterContext(TestClient(self.app))

    def tools(self, client, access=None):
        return OPDAgentTools(client, self.settings.integration_key, access)

    def run_async(self, exercise):
        async def run():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url="http://test") as client:
                return await exercise(client)
        return asyncio.run(run())

    def test_hindi_hinglish_and_english_spoken_values(self):
        self.assertEqual(spoken.detect_language("मुझे बुखार है"), "hi")
        self.assertEqual(spoken.detect_language("मुझे fever है"), "hinglish")
        self.assertEqual(spoken.detect_language("mujhe pet me dard hai"), "hinglish")
        self.assertEqual(spoken.detect_language("I have a headache"), "en")
        self.assertEqual(spoken.age("मैं पैंतीस साल का हूँ"), 35)
        self.assertEqual(spoken.age("thirty five years old"), 35)
        self.assertEqual(spoken.age("पच्चीस"), 25)
        self.assertEqual(spoken.duration("दो दिनों से"), "1_TO_3_DAYS")
        self.assertEqual(spoken.duration("for six days"), "4_TO_7_DAYS")
        self.assertEqual(spoken.duration("do din se"), "1_TO_3_DAYS")
        self.assertEqual(spoken.severity("हल्की"), "MILD")
        self.assertEqual(spoken.identifier("ओ पी डी एक दो ए बी तीन चार सी डी"), "OPD-12AB34CD")
        self.assertEqual(spoken.identifier("डेमो के जी एम यू १२३४ ए बी सी डी 5678 ef90"), "DEMO-KGMU-1234ABCD5678EF90")
        self.assertIsNone(spoken.identifier("OPD A B C"))
        self.assertEqual(self.api.post("/demo/interpret", json={"field": "severity", "value": "सांस नहीं आ रही"}).json()["value"], None)
        self.assertIn("emergency", self.api.post("/demo/interpret", json={"field": "severity", "value": "सांस नहीं आ रही"}).json())
        self.assertEqual(self.api.post("/voice/session", json={}).status_code, 503)

    def test_hindi_registration_requires_confirmation_and_preserves_queue_tools(self):
        async def exercise(client):
            tools = self.tools(client)
            on_access = AsyncMock()
            workflow = VoiceWorkflow(tools, on_access=on_access)
            intake = ("मुझे बुखार है", "पैंतीस", "हल्की", "दो दिन")
            self.assertEqual((await workflow.register_patient(*intake))["status"], "needs_confirmation")
            self.assertEqual((await workflow.register_patient())["status"], "confirmation_required")
            self.assertIsNone(tools.patient_access)
            await workflow.observe("नहीं")
            self.assertEqual((await workflow.register_patient(*intake))["status"], "needs_confirmation")
            await workflow.observe("हाँ, सही है")
            result = await workflow.register_patient()
            self.assertEqual((result["status"], result["department"]), ("registered", "Medicine"))
            self.assertNotIn("patient_access_token", result)
            on_access.assert_awaited_once()
            self.assertEqual((await tools.current_queue_position())["position"], 1)
            self.assertEqual((await tools.patients_ahead())["patients_ahead"], 0)
            self.assertEqual((await tools.estimated_waiting_time())["estimate_type"], "DEMO_SIMULATION")
            self.assertEqual((await tools.current_consultation_status())["status"], "WAITING")
        self.run_async(exercise)

    def test_hinglish_emergency_and_hindi_follow_up_bypass_registration(self):
        async def exercise(client):
            tools = self.tools(client)
            workflow = VoiceWorkflow(tools)
            self.assertEqual((await workflow.observe("mujhe seene mein dard hai"))["status"], "emergency_handoff")
            self.assertEqual(workflow.language, "hinglish")
            self.assertEqual((await workflow.register_patient("fever", "35", "mild", "two days"))["status"],
                             "emergency_handoff")
            self.assertIsNone(tools.patient_access)
            workflow = VoiceWorkflow(tools)
            intake = ("दर्द", "३५", "हल्की", "दो दिन")
            await workflow.register_patient(*intake)
            await workflow.observe("हाँ")
            self.assertEqual((await workflow.register_patient(*intake))["status"], "needs_more_information")
            self.assertEqual((await workflow.observe("सीने में"))["status"], "emergency_handoff")
            self.assertIsNone(tools.patient_access)
        self.run_async(exercise)

    def test_transcript_correction_uses_shared_structured_intake(self):
        async def exercise(client):
            workflow = VoiceWorkflow(self.tools(client))
            first = await workflow.observe("I am 41 years old and had mild pain for two days")
            self.assertEqual(first["field"], "location")
            await workflow.observe("in my knee")
            readback = await workflow.register_patient()
            self.assertEqual(readback["status"], "needs_confirmation")
            self.assertIn("knee", readback["read_back"]["symptoms"])
            await workflow.observe("actually, moderate")
            corrected = await workflow.register_patient()
            self.assertEqual(corrected["read_back"]["severity"], "moderate")
            await workflow.observe("yes")
            result = await workflow.register_patient()
            self.assertEqual((result["status"], result["department"]), ("registered", "Orthopedic Surgery"))
            self.assertEqual(workflow.semantic_status, "demo")
        self.run_async(exercise)

    def test_hinglish_receipt_confirmation_does_not_accept_another_identifier(self):
        receipt = self.api.post("/demo/sample-receipt").json()
        access = PatientAccess(receipt["hospital_registration_id"], receipt["patient_access_token"])

        async def exercise(client):
            workflow = VoiceWorkflow(self.tools(client, access))
            self.assertEqual((await workflow.lookup_ticket(access.identifier))["status"], "needs_confirmation")
            self.assertEqual((await workflow.lookup_ticket())["status"], "confirmation_required")
            await workflow.observe("haan correct")
            self.assertEqual((await workflow.lookup_ticket())["status"], "receipt_unlinked")
            other = "OPD-1234ABCD"
            self.assertEqual((await workflow.lookup_ticket(other))["status"], "needs_confirmation")
            await workflow.observe("yes")
            self.assertEqual((await workflow.lookup_ticket(other))["error"], "verified_patient_access_required")
            workflow.set_language("en")
            await workflow.observe("मुझे पेट में दर्द है")
            self.assertEqual(workflow.language, "en")
            workflow.set_language("auto")
            await workflow.observe("mujhe fever hai")
            self.assertEqual(workflow.language, "hinglish")
        self.run_async(exercise)

    def test_server_token_is_room_scoped_and_patient_access_stays_server_side(self):
        import jwt

        env = {"LIVEKIT_URL": "wss://test.livekit.cloud", "LIVEKIT_API_KEY": "test-key",
               "LIVEKIT_API_SECRET": "l" * 40, "OPD_INTEGRATION_KEY": self.settings.integration_key,
               "SARVAM_API_KEY": "synthetic-test-only"}
        settings = Settings(self.settings.db_path, self.settings.integration_key, self.settings.staff_key,
                            self.settings.token_secret, mode="demo", livekit_enabled=True)
        with patch.dict("os.environ", env, clear=True):
            app = create_app(settings)
        with TestClient(app) as api:
            receipt = api.post("/demo/sample-receipt").json()
            body = {"identifier": receipt["hospital_registration_id"], "patient_token": receipt["patient_access_token"]}
            self.assertEqual(api.post("/voice/session", json={**body, "patient_token": "incorrect" * 4}).status_code, 404)
            self.assertEqual(api.post("/voice/session", json=body, headers={"Origin": "https://other.test"}).status_code, 403)
            session = api.post("/voice/session", json=body).json()
            claims = jwt.decode(session["participant_token"], env["LIVEKIT_API_SECRET"], algorithms=["HS256"])
            self.assertEqual(claims["video"]["canPublishSources"], ["microphone"])
            self.assertNotIn(body["patient_token"], json.dumps(claims))
            self.assertNotIn(body["identifier"], json.dumps(claims))
            scope = {"grant": session["session_id"], "room": claims["video"]["room"]}
            context = api.post("/voice/worker/context", json=scope)
            self.assertEqual(context.status_code, 401)
            headers = {"X-Integration-Key": settings.integration_key}
            self.assertEqual(api.post("/voice/worker/context", headers=headers, json=scope).json()["access"]["identifier"],
                             body["identifier"])
            self.assertEqual(api.post("/voice/worker/context", headers=headers, json={**scope, "room": "other"}).status_code, 404)
            self.assertEqual(api.post("/voice/worker/ticket", headers=headers, json={**scope, **body}).status_code, 200)
            path = "/voice/session/" + session["session_id"] + "/ticket"
            self.assertEqual(api.get(path, headers={"X-Voice-Session": "wrong"}).status_code, 404)
            verified = api.get(path, headers={"X-Voice-Session": session["session_token"]}).json()
            self.assertEqual(verified["access"]["token"], body["patient_token"])

    def test_livekit_hook_and_function_tools_with_mocked_speech(self):
        try:
            from livekit.agents import ChatMessage, StopResponse
            from opd_backend.voice_agent import OPDVoiceAgent, patient_statement
        except ModuleNotFoundError as error:
            self.skipTest(f"Optional LiveKit worker dependencies missing: {error.name}")

        async def exercise(client):
            workflow = VoiceWorkflow(self.tools(client))
            send = AsyncMock()
            select = Mock()
            fake_session = Mock()

            class TestAgent(OPDVoiceAgent):
                @property
                def session(self):
                    return fake_session

            agent = TestAgent(workflow, select, send)
            self.assertEqual(len(agent.tools), 9)
            with self.assertRaises(StopResponse):
                await agent.on_user_turn_completed(Mock(), ChatMessage(role="user", content=["मुझे सीने में दर्द है"]))
            fake_session.say.assert_called_once()
            self.assertIn("इमरजेंसी", fake_session.say.call_args.args[0])
            send.assert_awaited_once()
            wait = {"ticket_id": "OPD-1234ABCD", "estimated_wait_minutes": 17.5}
            self.assertEqual(patient_statement("wait", wait, "hinglish"), "Demo wait करीब 17.5 मिनट है।")
            self.assertIsNone(patient_statement("ticket", {"status": "needs_confirmation"}, "hi"))
        self.run_async(exercise)
