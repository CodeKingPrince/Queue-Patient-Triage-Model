import hashlib
import hmac
import json
import secrets
from typing import Literal

from Phase1 import main1

from .models import Intake, Registration
from .semantics import OTHER, current_text
from . import spoken
from .settings import Settings
from .storage import QueueStorage

DEMO_ESTIMATE = "DEMO_SIMULATION"
TicketView = Literal["position", "patients-ahead", "wait-time", "consultation"]


class ServiceError(Exception):
    def __init__(self, status, code):
        self.status = status
        self.code = code


class OPDService:
    def __init__(self, settings: Settings):
        self.storage = QueueStorage(settings.db_path)
        self.secret = settings.token_secret.encode()

    def health(self):
        with self.storage.transaction() as connection:
            connection.execute("SELECT 1 FROM patient_visits LIMIT 1").fetchone()
        return {"status": "ok", "database": "ok"}

    def departments(self, name=None):
        if name is None:
            return {"departments": sorted(main1.OPD_CONFIG), "mode": "demo"}
        department = next((key for key in main1.OPD_CONFIG if key.casefold() == name.strip().casefold()), None)
        if department is None:
            raise ServiceError(404, "department_not_found")
        config = main1.OPD_CONFIG[department]
        return {
            "department": department,
            "demo_consultation_stations": config["active_doctors"],
            "wait_estimate_type": DEMO_ESTIMATE,
        }

    @staticmethod
    def assess(intake: Intake):
        if intake.findings is not None:
            return OPDService.assess_findings(intake)
        if intake.symptoms is None:
            return {"status": "needs_more_information", "field": "symptoms", "question": "What is the main symptom?"}

        patient = intake.model_dump(include=set(Intake.model_fields), exclude_none=True)
        follow_up = patient.pop("follow_up", None)
        if follow_up:
            original = patient["symptoms"]
            # Keep safety-relevant text from both turns when the legacy helper rewrites pain location.
            updated = main1.update_patient_from_follow_up(dict(patient), follow_up)
            patient["symptoms"] = original + " " + follow_up if updated["symptoms"] == original else (
                original + " " + updated["symptoms"]
            )
        source = patient["symptoms"]
        patient["symptoms"] = spoken.symptoms_for_rules(current_text(source))
        result = main1.triage_patient(patient)
        handoff = main1.safety_gate(result)
        if handoff["pathway"] == "EMERGENCY":
            return {
                "status": "emergency_handoff",
                "destination": handoff["destination"],
                "queue_required": handoff["queue_required"],
                "message": "Seek emergency medical help now. Do not wait for an OPD ticket.",
            }
        if OTHER.search(source.casefold()):
            return {"status": "human_review", "message": "Ask hospital triage staff for help for the person experiencing symptoms."}
        if not patient["symptoms"]:
            return {"status": "needs_more_information", "field": "symptoms", "question": "What symptoms are present now?"}

        questions = {
            "age": "How old is the patient in years?",
            "severity": "Is the symptom mild, moderate, or severe?",
            "duration": "How long has the patient had the symptom?",
        }
        for field, question in questions.items():
            if field not in patient:
                return {"status": "needs_more_information", "field": field, "question": question}

        department = main1.route_department(patient, result["priority"])
        if result["priority"] == "NEEDS_MORE_INFORMATION" or department == "NEEDS_MORE_INFORMATION":
            question = main1.generate_follow_up_question(
                patient, result["context"], result["symptoms"], result["red_flags"]
            )
            return {
                "status": "needs_more_information",
                "field": "follow_up",
                "question": question or "Can you describe the main symptom and where it occurs?",
                "fallback": "Ask a hospital triage clinician if the information remains unclear.",
            }
        if department not in main1.OPD_CONFIG or department.casefold() == "emergency medicine":
            return {
                "status": "human_review",
                "message": "Ask hospital triage staff for help. An OPD ticket was not issued.",
            }
        return {"status": "opd_eligible", "department": department, "priority": result["priority"]}

    @staticmethod
    def assess_findings(intake: Intake):
        if intake.symptoms:
            raw = OPDService.assess(intake.model_copy(update={"findings": None}))
            if raw["status"] == "emergency_handoff":
                return raw

        patient = intake.model_dump(include={"age", "severity", "duration", "findings"}, exclude_none=True)
        for finding in patient["findings"]:
            if finding.get("location"):
                finding["location"] = spoken.location(finding["location"])
        result = main1.triage_patient(patient)
        handoff = main1.safety_gate(result)
        if handoff["pathway"] == "EMERGENCY":
            return {"status": "emergency_handoff", "destination": handoff["destination"],
                    "queue_required": handoff["queue_required"],
                    "message": "Seek emergency medical help now. Do not wait for an OPD ticket."}

        review = {"status": "human_review", "message": "Ask hospital triage staff for help. No OPD ticket was issued."}
        findings = patient["findings"]
        if any(item["state"] in ("uncertain", "other") or
               (item["state"] == "current" and item["category"] not in main1.SYMPTOM_CODES) for item in findings):
            return review
        codes = result["symptom_codes"]
        if not codes:
            return {"status": "needs_more_information", "field": "symptoms"}
        if "pain" in codes:
            return {"status": "needs_more_information", "field": "location"}
        department = main1.route_department(result, result["priority"])
        if department not in main1.OPD_CONFIG or department == "Emergency Medicine":
            return review
        for field in ("age", "severity", "duration"):
            if field not in patient:
                return {"status": "needs_more_information", "field": field}
        return {"status": "opd_eligible", "department": department, "priority": result["priority"]}

    def emergency_handoff(self, intake: Intake):
        decision = self.assess(intake)
        if decision["status"] != "opd_eligible":
            return decision
        return {
            "status": "no_emergency_rule_triggered",
            "message": "The demo rules did not trigger an emergency handoff. Seek staff help if you are concerned or symptoms worsen.",
        }

    def register(self, registration: Registration, idem_key: str, patient_token: str | None):
        decision = self.assess(registration)
        if decision["status"] == "emergency_handoff":
            return decision

        receipt_id = registration.hospital_registration_id
        key_digest = self.digest("idempotency-key", idem_key)
        request_digest = self.digest(
            "registration-request", registration.model_dump_json(exclude_none=True)
        )
        with self.storage.transaction(write=True) as connection:
            receipt = self.verify_receipt(connection, receipt_id, patient_token) if receipt_id else None
            replay = connection.execute(
                "SELECT request_digest, ticket_id, result FROM opd_backend_registrations WHERE key_digest = ?",
                (key_digest,),
            ).fetchone()
            if replay is not None:
                if not hmac.compare_digest(replay["request_digest"], request_digest):
                    raise ServiceError(409, "idempotency_key_reused")
                return self.registration_response(connection, replay["ticket_id"], json.loads(replay["result"]))

            if receipt is not None and receipt["ticket_id"]:
                existing = self.storage.visit(connection, receipt["ticket_id"])
                ticket_id = existing["ticket_id"]
                result = {
                    "status": "existing_ticket", "department": existing["department"],
                    "priority": existing["priority"], "source": "demo_receipt",
                }
            else:
                if decision["status"] != "opd_eligible":
                    return decision
                department = decision["department"]
                priority = decision["priority"]
                queues = self.storage.active_queue(connection, department)
                for _ in range(3):
                    enrolled = main1.add_to_opd_queue(department, priority, queues=queues)
                    if not enrolled["queued"]:
                        return {"status": "human_review", "message": "Ask hospital triage staff for help."}
                    ticket = enrolled["ticket"]
                    ticket_id = ticket["ticket_id"]
                    if self.storage.visit(connection, ticket_id) is None:
                        break
                    queues[department].remove(ticket)
                else:
                    raise ServiceError(503, "ticket_generation_unavailable")
                self.storage.save_visit(connection, ticket)
                if receipt is not None:
                    connection.execute(
                        "UPDATE opd_backend_receipts SET ticket_id = ? WHERE receipt_id = ?",
                        (ticket_id, receipt_id),
                    )
                result = {
                    "status": "registered", "department": department, "priority": priority,
                    "source": "demo_receipt" if receipt is not None else "new_patient",
                }

            connection.execute(
                """
                INSERT INTO opd_backend_registrations(key_digest, request_digest, ticket_id, result)
                VALUES (?, ?, ?, ?)
                """,
                (key_digest, request_digest, ticket_id, json.dumps(result)),
            )
            return self.registration_response(connection, ticket_id, result)

    def registration_response(self, connection, ticket_id, result):
        return {**result, "ticket_id": ticket_id, "patient_access_token": self.issue_ticket_access(connection, ticket_id)}

    def ticket(self, identifier, patient_token, view: TicketView | None = None):
        with self.storage.transaction() as connection:
            if identifier.startswith("DEMO-KGMU-"):
                receipt = self.verify_receipt(connection, identifier, patient_token)
                if not receipt["ticket_id"]:
                    return {"status": "receipt_unlinked", "source": "demo_receipt"}
                ticket_id = receipt["ticket_id"]
            else:
                ticket_id = identifier
                expected = self.ticket_token(connection, ticket_id)
                if expected is None or not self.same_secret(expected, patient_token):
                    raise ServiceError(404, "ticket_or_receipt_unavailable")

            visit = self.storage.visit(connection, ticket_id)
            if visit is None:
                raise ServiceError(404, "ticket_or_receipt_unavailable")
            result = {
                "ticket_id": ticket_id,
                "department": visit["department"],
                "status": visit["status"],
            }
            if view is None:
                return {**result, "priority": visit["priority"]}
            if view == "consultation":
                return {
                    **result,
                    "station": visit["consultation_station"] if visit["status"] == "IN_CONSULTATION" else None,
                    "started_at": visit["consultation_started_at"],
                    "completed_at": visit["consultation_completed_at"],
                }
            if visit["status"] != "WAITING":
                if view == "wait-time":
                    return {**result, "available": False, "reason": "PATIENT_NOT_WAITING", "estimate_type": DEMO_ESTIMATE}
                return {**result, "position" if view == "position" else "patients_ahead": None}

            department = visit["department"]
            queues = self.storage.active_queue(connection, department)
            if view == "wait-time":
                estimate = main1.estimate_wait_time(department, ticket_id, queues=queues)
                return {**result, **estimate, "estimate_type": DEMO_ESTIMATE}
            position = main1.get_queue_position(department, ticket_id, queues=queues)
            if view == "position":
                return {**result, "position": position}
            return {**result, "patients_ahead": position - 1 if position is not None else None}

    def provision_receipt(self, ticket_id):
        receipt_id = f"DEMO-KGMU-{secrets.token_hex(8).upper()}"
        token = secrets.token_urlsafe(32)
        with self.storage.transaction(write=True) as connection:
            if ticket_id is not None:
                self.staff_visit(connection, ticket_id)
                if connection.execute(
                    "SELECT 1 FROM opd_backend_receipts WHERE ticket_id = ?", (ticket_id,)
                ).fetchone():
                    raise ServiceError(409, "ticket_already_linked_to_demo_receipt")
            connection.execute(
                "INSERT INTO opd_backend_receipts(receipt_id, token_digest, ticket_id) VALUES (?, ?, ?)",
                (receipt_id, self.digest("receipt-token", token), ticket_id),
            )
        return {"hospital_registration_id": receipt_id, "patient_access_token": token, "source": "synthetic_demo_receipt"}

    def pair_ticket(self, ticket_id):
        with self.storage.transaction(write=True) as connection:
            self.staff_visit(connection, ticket_id)
            return {"ticket_id": ticket_id, "patient_access_token": self.issue_ticket_access(connection, ticket_id)}

    def change_consultation(self, ticket_id, action):
        engine = main1.start_consultation if action == "start" else main1.complete_consultation
        success_key = "started" if action == "start" else "completed"
        with self.storage.transaction(write=True) as connection:
            visit = self.staff_visit(connection, ticket_id)
            department = visit["department"]
            queues = self.storage.active_queue(connection, department)
            outcome = engine(department, ticket_id, queues=queues)
            if not outcome[success_key]:
                raise ServiceError(409, outcome["reason"])
            patient = next(item for item in queues[department] if item["ticket_id"] == ticket_id)
            self.storage.save_consultation(connection, patient)
            return {**outcome, "status": patient["status"]}

    def staff_visit(self, connection, ticket_id):
        visit = self.storage.visit(connection, ticket_id)
        if visit is None:
            raise ServiceError(404, "ticket_not_found")
        return visit

    def issue_ticket_access(self, connection, ticket_id):
        connection.execute(
            "INSERT OR IGNORE INTO opd_backend_ticket_access(ticket_id, nonce) VALUES (?, ?)",
            (ticket_id, secrets.token_urlsafe(24)),
        )
        return self.ticket_token(connection, ticket_id)

    def ticket_token(self, connection, ticket_id):
        row = connection.execute(
            "SELECT nonce FROM opd_backend_ticket_access WHERE ticket_id = ?", (ticket_id,)
        ).fetchone()
        return self.digest("ticket-token", ticket_id + ":" + row["nonce"]) if row is not None else None

    def verify_receipt(self, connection, receipt_id, token):
        receipt = connection.execute(
            "SELECT ticket_id, token_digest FROM opd_backend_receipts WHERE receipt_id = ?", (receipt_id,)
        ).fetchone()
        if receipt is None or not token or not hmac.compare_digest(receipt["token_digest"], self.digest("receipt-token", token)):
            raise ServiceError(404, "ticket_or_receipt_unavailable")
        return receipt

    def digest(self, purpose, value):
        return hmac.new(self.secret, (purpose + "\0" + value).encode(), hashlib.sha256).hexdigest()

    @staticmethod
    def same_secret(expected, supplied):
        return bool(supplied) and hmac.compare_digest(expected.encode(), supplied.encode())
