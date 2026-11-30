import hmac
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from opd_backend.api import create_app
from opd_backend.models import Intake
from opd_backend.semantics import Extraction, extract_result
from opd_backend.service import OPDService
from opd_backend.settings import Settings


def extraction(intent="intake", language="en", findings=(), **fields):
    return {"intent": intent, "language": language, "findings": [
        {"category": category, "evidence": evidence, "state": state, "location": None, "onset": None}
        for category, evidence, state in findings
    ], "age": None, "severity": None, "duration": None} | fields


class HybridTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.settings = Settings(Path(directory) / "demo.sqlite3", "i" * 40, "s" * 40, "t" * 40, mode="demo")

    def client(self, extractor=None):
        with patch("opd_backend.api.OpenAIExtractor.from_env", return_value=extractor):
            return self.enterContext(TestClient(create_app(self.settings)))

    @staticmethod
    def turn(client, session, text):
        response = client.post("/chat/turn", json={"text": text}, headers={"X-Chat-Session": session})
        assert response.status_code == 200, response.text
        return response.json()

    def test_semantic_non_keyword_multi_turn_registration_and_verified_reads(self):
        first = "Meri umar 35 saal hai aur mujhe do din se body feels hot and everything aches"
        replies = {
            first: extraction(language="hinglish", age="35 saal", duration="do din se", findings=[
                ("fever", "body feels hot", "current"), ("body pain", "everything aches", "current")]),
            "हल्की": extraction(language="hi", severity="हल्की"),
            "actually, moderate": extraction(severity="moderate"),
            "wait time": extraction(intent="wait"),
            "queue position": extraction(intent="position"),
        }

        class Model:
            async def extract(self, text, history):
                if text in ("हल्की", "actually, moderate"):
                    assert first in history
                return extract_result(json.dumps(replies[text]), text)

        client = self.client(Model())
        session = client.post("/chat/sessions", json={"language": "en"}).json()["session"]
        reply = self.turn(client, session, first)
        self.assertEqual(reply["mode"], "live")
        self.assertIn("mild, moderate", reply["text"])
        draft = self.turn(client, session, "हल्की")
        self.assertEqual(draft["status"], "needs_confirmation")
        corrected = self.turn(client, session, "actually, moderate")
        self.assertIn("moderate", corrected["text"])
        registered = self.turn(client, session, "yes")
        self.assertEqual(registered["status"], "registered")
        self.assertIn("Medicine", registered["text"])
        self.assertIn("Estimated demo wait", self.turn(client, session, "wait time")["text"])
        self.assertIn("Queue position: 1", self.turn(client, session, "queue position")["text"])
        pair = registered["access"]
        self.assertEqual(client.post("/chat/sessions", json={"identifier": pair["identifier"]}).status_code, 404)
        authorized = client.post("/chat/sessions", json={"language": "en", "identifier": pair["identifier"],
                                                       "patient_token": pair["token"]}).json()["session"]
        self.assertIn("Estimated demo wait", self.turn(client, authorized, "wait time")["text"])

    def test_historical_negation_mixed_emergency_and_unknown(self):
        def assess(text):
            return OPDService.assess(Intake(symptoms=text))["status"]
        self.assertNotEqual(assess("No chest pain, just fever"), "emergency_handoff")
        self.assertNotEqual(assess("chest pain last year, resolved"), "emergency_handoff")
        self.assertEqual(assess("no fever and chest pain"), "emergency_handoff")
        self.assertEqual(assess("I can't breathe"), "emergency_handoff")
        self.assertEqual(assess("my father has severe bleeding"), "emergency_handoff")
        self.assertEqual(assess("my mother has fever"), "human_review")
        self.assertEqual(OPDService.assess(Intake(symptoms="thyroid lump", age=40, severity="MILD",
                                              duration="1_TO_3_DAYS"))["department"], "Endocrine Surgery")

        class Model:
            async def extract(self, text, _history):
                return extract_result(json.dumps(extraction(findings=[("unknown", text, "current")])), text)

        client = self.client(Model())
        session = client.post("/chat/sessions", json={"language": "en"}).json()["session"]
        self.assertEqual(self.turn(client, session, "strange vibrating sensations")["status"], "human_review")
        self.assertEqual(self.turn(client, session, "chest pain")["status"], "emergency_handoff")
        self.assertEqual(self.turn(client, session, "yes")["status"], "emergency_handoff")

    def test_fallback_starts_without_keys_and_grounding_rejects_hallucination(self):
        with self.assertRaises(ValueError):
            extract_result(json.dumps(extraction(findings=[("fever", "made up", "current")])), "hello")
        failed = AsyncMock()
        failed.extract.side_effect = TimeoutError()
        client = self.client(failed)
        session = client.post("/chat/sessions", json={"language": "en"}).json()["session"]
        status = self.turn(client, session, "fever")
        self.assertEqual(status["mode"], "demo")
        self.assertIn("old", status["text"])
        status = self.turn(client, session, "पैंतीस")
        self.assertIn("mild", status["text"])
        self.assertEqual(client.get("/").status_code, 200)

    def test_demo_asks_location_and_rechecks_safety_before_enrollment(self):
        client = self.client()
        session = client.post("/chat/sessions", json={"language": "en"}).json()["session"]
        self.assertEqual(self.turn(client, session, "pain")["text"], "Where is the pain?")
        self.assertEqual(self.turn(client, session, "chest")["status"], "emergency_handoff")

    def test_real_fallback_conversations_use_structured_routing(self):
        with patch.dict("os.environ", {"OPENAI_API_KEY": ""}):
            client = self.enterContext(TestClient(create_app(self.settings)))

        def start(language):
            opened = client.post("/chat/sessions", json={"language": language}).json()
            self.assertEqual(opened["mode"], "demo")
            return opened["session"]

        en = start("en")
        self.assertEqual(self.turn(client, en, "I am 41 years old and had mild pain for two days")["text"],
                         "Where is the pain?")
        self.assertEqual(self.turn(client, en, "in my knee")["status"], "needs_confirmation")
        self.assertIn("Orthopedic Surgery", self.turn(client, en, "yes")["text"])

        hi = start("hi")
        self.assertEqual(self.turn(client, hi, "मेरी उम्र पैंतीस साल है, दो दिन से हल्की खांसी है")["status"],
                         "needs_confirmation")

        mixed = start("hinglish")
        first = "meri umar 35 saal hai aur do din se halka bukhar aur badan mein dard hai"
        self.assertEqual(self.turn(client, mixed, first)["status"], "needs_confirmation")
        corrected = self.turn(client, mixed, "bukhar nahi hai sirf badan mein dard hai")
        self.assertEqual(corrected["status"], "needs_confirmation")
        self.assertNotIn("bukhar", corrected["text"])
        self.assertEqual(self.turn(client, mixed, "Bukhar nahi hai, lekin saans nahi aa rahi")["status"],
                         "emergency_handoff")
        self.assertEqual(self.turn(client, start("en"), "My belly feels wrung out and meals keep coming back up, "
                                                       "but no chest pain.")["status"], "human_review")

    def test_engine_accepts_structured_findings_without_keyword_evidence(self):
        client = self.client()
        headers = {"X-Integration-Key": self.settings.integration_key, "Idempotency-Key": "k" * 32}
        body = {
            "age": 41, "severity": "MILD", "duration": "1_TO_3_DAYS",
            "findings": [
                {"category": "persistent vomiting", "state": "current", "evidence": "Everything I eat comes back up",
                 "onset": "yesterday"},
                {"category": "chest pain", "state": "negated", "evidence": "no squeezing behind my breastbone"},
            ],
        }
        result = client.post("/v1/registrations", json=body, headers=headers).json()
        self.assertEqual((result["status"], result["department"], result["priority"]),
                         ("registered", "Medical Gastroenterology", "URGENT"))
        body["findings"].append({"category": "pain", "state": "uncertain",
                                "location": "chest", "evidence": "maybe a tight feeling here"})
        safety = client.post("/v1/emergency-handoff", json=body, headers=headers).json()
        self.assertEqual(safety["status"], "emergency_handoff")

    def test_signed_whatsapp_webhook_and_persistent_dedup(self):
        from opd_backend.whatsapp import WhatsApp

        env = {"WHATSAPP_APP_SECRET": "test-secret", "WHATSAPP_VERIFY_TOKEN": "verify",
               "WHATSAPP_ACCESS_TOKEN": "synthetic-token", "WHATSAPP_PHONE_NUMBER_ID": "123",
               "WHATSAPP_GRAPH_VERSION": "v24.0", "WHATSAPP_DEMO_SENDERS": "919000000001"}
        settings = Settings(self.settings.db_path, self.settings.integration_key, self.settings.staff_key,
                            self.settings.token_secret, mode="demo", whatsapp_enabled=True)
        event = {"entry": [{"changes": [{"field": "messages", "value": {"metadata": {"phone_number_id": "123"},
                 "messages": [{"id": "wamid.fake", "from": "919000000001", "type": "text",
                               "text": {"body": "chest pain"}}]}}]}]}
        body = json.dumps(event).encode()
        sig = "sha256=" + hmac.digest(b"test-secret", body, "sha256").hex()
        with patch.dict("os.environ", env, clear=True), patch.object(WhatsApp, "send", new_callable=AsyncMock) as send:
            for i in range(2):
                with TestClient(create_app(settings)) as app:
                    if i == 0:
                        q = {"hub.mode": "subscribe", "hub.verify_token": "verify", "hub.challenge": "42"}
                        self.assertEqual(app.get("/whatsapp/webhook", params=q).text, "42")
                        self.assertEqual(app.post("/whatsapp/webhook", content=body).status_code, 403)
                    self.assertEqual(app.post("/whatsapp/webhook", content=body, headers={"X-Hub-Signature-256": sig}).status_code, 200)
            send.assert_awaited_once()
            self.assertIn("emergency medical help", send.await_args.args[-1]["body"])
