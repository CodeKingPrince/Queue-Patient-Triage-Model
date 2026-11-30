import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
import secrets
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
import httpx

from opd_backend.agent_tools import OPDAgentTools, PatientAccess
from opd_backend.api import create_app
from opd_backend.settings import Settings

INTAKE = {"symptoms": "fever", "age": 35, "severity": "MILD", "duration": "1_TO_3_DAYS"}


class BackendTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.settings = Settings(self.directory / "queue.sqlite3", "i" * 40, "s" * 40, "t" * 40)
        self.app = create_app(self.settings)
        self.client = self.enterContext(TestClient(self.app))
        self.integration = {"X-Integration-Key": self.settings.integration_key}
        self.staff = {"X-Staff-Key": self.settings.staff_key}

    def register(self, body=None, *, key=None, token=None, client=None, path="/v1/registrations"):
        headers = {**self.integration, "Idempotency-Key": key or secrets.token_urlsafe(32)}
        if token:
            headers["X-Patient-Token"] = token
        return (client or self.client).post(path, headers=headers, json=INTAKE if body is None else body)

    def lookup(self, ticket, suffix="", *, client=None, token=None):
        headers = {**self.integration, "X-Patient-Token": token or ticket["patient_access_token"]}
        return (client or self.client).get("/v1/tickets/" + ticket["ticket_id"] + suffix, headers=headers)

    def count(self):
        with closing(sqlite3.connect(self.settings.db_path)) as connection:
            return connection.execute("SELECT COUNT(*) FROM patient_visits").fetchone()[0]

    def test_registration_ticket_access_and_all_wait_views(self):
        self.assertEqual(self.client.get("/v1/departments").status_code, 401)
        ticket = self.register().json()
        self.assertEqual(ticket["status"], "registered")
        path = "/v1/tickets/" + ticket["ticket_id"]
        no_token = self.client.get(path, headers=self.integration)
        unknown = self.client.get("/v1/tickets/OPD-00000000", headers=self.integration)
        self.assertEqual(no_token.status_code, 404)
        self.assertEqual(no_token.json(), unknown.json())
        self.assertEqual(self.lookup(ticket, token="wrong").status_code, 404)
        self.assertEqual(self.lookup(ticket).json()["department"], "Medicine")
        self.assertEqual(self.lookup(ticket, "/position").json()["position"], 1)
        self.assertEqual(self.lookup(ticket, "/patients-ahead").json()["patients_ahead"], 0)
        estimate = self.lookup(ticket, "/wait-time").json()
        self.assertEqual(estimate["estimated_wait_minutes"], 10.0)
        self.assertEqual(estimate["estimate_type"], "DEMO_SIMULATION")
        self.assertEqual(self.lookup(ticket, "/consultation").json()["status"], "WAITING")
        self.assertEqual(self.client.get("/v1/departments?name=Medicine", headers=self.integration).json()["department"], "Medicine")
        self.assertEqual(self.client.get("/health").json()["database"], "ok")

    def test_idempotency_survives_concurrent_calls_and_restart(self):
        key = secrets.token_urlsafe(32)
        with ThreadPoolExecutor(max_workers=4) as pool:
            responses = list(pool.map(lambda _: self.register(key=key), range(8)))
        self.assertTrue(all(response.status_code == 200 for response in responses))
        self.assertTrue(all(response.json() == responses[0].json() for response in responses))
        self.assertEqual(self.count(), 1)
        with TestClient(create_app(self.settings)) as restarted:
            self.assertEqual(self.register(key=key, client=restarted).json(), responses[0].json())
        conflict = self.register({**INTAKE, "age": 36}, key=key)
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(self.count(), 1)

    def test_emergency_and_unresolved_do_not_create_visits(self):
        for path in ("/v1/emergency-handoff", "/v1/registrations"):
            response = self.register({"symptoms": "chest pain"}, path=path)
            self.assertEqual(response.json()["status"], "emergency_handoff")
            self.assertFalse(response.json()["queue_required"])
            self.assertNotIn("ticket_id", response.json())
        unspecified = self.register({**INTAKE, "symptoms": "pain"}).json()
        self.assertEqual(unspecified["status"], "needs_more_information")
        self.assertEqual(unspecified["field"], "follow_up")
        self.assertEqual(self.register({**INTAKE, "symptoms": "pain", "follow_up": "chest"}).json()["status"],
                         "emergency_handoff")
        self.assertEqual(self.count(), 0)
        clarified = self.register({**INTAKE, "symptoms": "pain", "follow_up": "stomach"}).json()
        self.assertEqual(clarified["department"], "Medical Gastroenterology")
        invalid = self.register({**INTAKE, "priority": "EMERGENCY", "age": "private-text"})
        self.assertEqual(invalid.status_code, 422)
        self.assertNotIn("private-text", invalid.text)

    def test_synthetic_receipt_has_own_access_and_one_ticket(self):
        issued = self.client.post("/v1/staff/demo-receipts", headers=self.staff, json={}).json()
        identifier = issued["hospital_registration_id"]
        token = issued["patient_access_token"]
        self.assertRegex(identifier, r"^DEMO-KGMU-[A-F0-9]{16}$")
        self.assertEqual(self.client.get("/v1/tickets/" + identifier, headers=self.integration).status_code, 404)
        self.assertEqual(self.lookup({"ticket_id": identifier, "patient_access_token": token}).json()["status"],
                         "receipt_unlinked")
        body = {**INTAKE, "hospital_registration_id": identifier}
        self.assertEqual(self.register(body, token="wrong").status_code, 404)
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: self.register(body, token=token).json(), range(2)))
        self.assertEqual({result["status"] for result in results}, {"registered", "existing_ticket"})
        ticket = results[0]
        self.assertEqual(self.register({"hospital_registration_id": identifier}, token=token).json()["ticket_id"],
                         ticket["ticket_id"])
        self.assertEqual(self.lookup({"ticket_id": identifier, "patient_access_token": token}).json()["ticket_id"],
                         ticket["ticket_id"])
        self.assertEqual(self.count(), 1)

    def test_legacy_ticket_requires_pairing_and_can_link_to_receipt(self):
        ticket_id = "OPD-1234ABCD"
        with closing(sqlite3.connect(self.settings.db_path)) as connection, connection:
            connection.execute("INSERT INTO patient_visits VALUES (?, 'Medicine', 'ROUTINE', ?, 'WAITING')",
                               (ticket_id, "2026-05-12 10:00:00"))
        auth_path = "/v1/staff/tickets/" + ticket_id + "/access"
        self.assertEqual(self.client.post(auth_path, headers=self.integration).status_code, 401)
        self.assertEqual(self.client.get("/v1/tickets/" + ticket_id, headers=self.integration).status_code, 404)
        paired = self.client.post(auth_path, headers=self.staff).json()
        self.assertEqual(self.lookup(paired).json()["ticket_id"], ticket_id)
        receipt = self.client.post("/v1/staff/demo-receipts", headers=self.staff, json={"ticket_id": ticket_id}).json()
        self.assertEqual(self.lookup({"ticket_id": receipt["hospital_registration_id"],
                                      "patient_access_token": receipt["patient_access_token"]}).json()["ticket_id"],
                         ticket_id)

    def test_consultation_queue_count_and_station_survive_restart(self):
        first, second, third = [self.register().json() for _ in range(3)]
        prefix = "/v1/staff/tickets/"
        start = lambda client, ticket: client.post(prefix + ticket["ticket_id"] + "/consultation/start", headers=self.staff)
        self.assertEqual(start(self.client, second).status_code, 409)
        self.assertEqual(start(self.client, first).json()["consultation_station"], 1)
        self.assertEqual(self.lookup(second, "/position").json()["position"], 1)
        self.assertEqual(self.lookup(second, "/wait-time").json()["patients_ahead"], 0)
        with TestClient(create_app(self.settings)) as restarted:
            self.assertEqual(self.lookup(first, "/consultation", client=restarted).json()["station"], 1)
            self.assertEqual(start(restarted, second).json()["consultation_station"], 2)
            self.assertEqual(start(restarted, third).status_code, 409)
            completed = restarted.post(prefix + first["ticket_id"] + "/consultation/complete", headers=self.staff)
            self.assertEqual(completed.json()["status"], "COMPLETED")
            self.assertEqual(start(restarted, third).json()["consultation_station"], 1)
            self.assertEqual(self.lookup(first, "/wait-time", client=restarted).json()["available"], False)
        self.assertEqual(self.lookup(first, "/consultation").json()["status"], "COMPLETED")

    def test_agent_tools_use_only_trusted_session_credentials(self):
        async def scenario():
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url="http://test") as client:
                tools = OPDAgentTools(client, self.settings.integration_key)
                self.assertEqual(len(tools.callables()), 9)
                self.assertEqual((await tools.lookup_ticket())["error"], "verified_patient_access_required")
                registered = await tools.register_patient(**INTAKE)
                self.assertNotIn("patient_access_token", registered)
                self.assertIsInstance(tools.patient_access, PatientAccess)
                for call in (tools.lookup_ticket, tools.current_queue_position, tools.patients_ahead,
                             tools.estimated_waiting_time, tools.current_consultation_status):
                    self.assertEqual((await call())["ticket_id"], registered["ticket_id"])
                self.assertEqual((await tools.department_information("Medicine"))["department"], "Medicine")
                self.assertEqual((await tools.emergency_handoff("chest pain"))["status"], "emergency_handoff")
                self.assertEqual((await tools.health_check())["status"], "ok")
                self.assertEqual((await tools.register_patient(**INTAKE))["ticket_id"], registered["ticket_id"])
        asyncio.run(scenario())
        self.assertEqual(self.count(), 1)

    def test_zero_credentials_demo_and_synthetic_storage_restart(self):
        with patch.dict("os.environ", {"OPD_DEMO_DATA_DIR": str(self.directory / "demo")}, clear=True), \
                patch("opd_backend.settings.load_dotenv"):
            with TestClient(create_app()) as demo:
                self.assertIn("WhatsApp simulator", demo.get("/").text)
                self.assertEqual(demo.get("/health").json()["integrations"]["whatsapp"], "simulator")
                receipt = demo.post("/demo/sample-receipt").json()
                ticket = self.register({**INTAKE, "hospital_registration_id": receipt["hospital_registration_id"]},
                                       token=receipt["patient_access_token"], client=demo, path="/demo/registrations").json()
                self.assertEqual(demo.get("/demo/tickets/" + ticket["ticket_id"]).status_code, 404)
            with TestClient(create_app()) as demo_restarted:
                verified = demo_restarted.get(
                    "/demo/tickets/" + ticket["ticket_id"],
                    headers={"X-Patient-Token": ticket["patient_access_token"]},
                )
                self.assertEqual(verified.json()["status"], "WAITING")
        self.assertEqual(self.client.post("/demo/sample-receipt").status_code, 404)
        self.assertEqual(self.count(), 0)


if __name__ == "__main__":
    unittest.main()
