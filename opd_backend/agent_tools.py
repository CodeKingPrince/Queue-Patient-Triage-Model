"""Async callable tools backed by the shared HTTP API. No channel SDK is required."""
import asyncio
from dataclasses import dataclass
import secrets
from typing import Literal
from urllib.parse import quote

import httpx


@dataclass(frozen=True, repr=False)
class PatientAccess:
    identifier: str
    token: str


class OPDAgentTools:
    def __init__(self, client: httpx.AsyncClient, integration_key: str, patient_access: PatientAccess | None = None):
        self._client = client
        self._integration_key = integration_key
        self._access = patient_access
        self._registration_key = secrets.token_urlsafe(32)
        self._registration_lock = asyncio.Lock()

    @property
    def patient_access(self):
        """Trusted session state for the caller, never a model-facing return value."""
        return self._access

    def callables(self):
        return [
            self.register_patient, self.lookup_ticket, self.department_information,
            self.current_queue_position, self.patients_ahead, self.estimated_waiting_time,
            self.current_consultation_status, self.emergency_handoff, self.health_check,
        ]

    async def register_patient(
        self, symptoms: str | None = None, age: int | None = None,
        severity: Literal["MILD", "MODERATE", "SEVERE"] | None = None,
        duration: Literal["LESS_THAN_24_HOURS", "1_TO_3_DAYS", "4_TO_7_DAYS", "MORE_THAN_1_WEEK"] | None = None,
        follow_up: str | None = None, *, findings: list[dict] | None = None,
    ) -> dict:
        """Submit the patient's own answers. Use the returned follow-up or handoff as written."""
        intake = self._intake(symptoms, age, severity, duration, follow_up, findings)
        async with self._registration_lock:
            if self._access and self._access.identifier.startswith("OPD-"):
                decision = await self._request("POST", "/v1/emergency-handoff", json=intake)
                if decision.get("status") == "emergency_handoff" or "error" in decision:
                    return decision
                return await self.lookup_ticket()

            if self._access:
                intake["hospital_registration_id"] = self._access.identifier
            result = await self._request("POST", "/v1/registrations", json=intake,
                                         patient=True, idempotency_key=self._registration_key)
            token = result.pop("patient_access_token", None)
            if token is not None:
                self._access = PatientAccess(result["ticket_id"], token)
            return result

    async def lookup_ticket(self) -> dict:
        """Look up the ticket already verified by the patient's session."""
        return await self._ticket()

    async def department_information(self, name: str | None = None) -> dict:
        """Get the department list or information for one exact department name."""
        return await self._request("GET", "/v1/departments", params={"name": name} if name else None)

    async def current_queue_position(self) -> dict:
        """Get the verified ticket's current position among waiting patients."""
        return await self._ticket("/position")

    async def patients_ahead(self) -> dict:
        """Get the number of still-waiting patients ahead of the verified ticket."""
        return await self._ticket("/patients-ahead")

    async def estimated_waiting_time(self) -> dict:
        """Get the existing engine's explicitly labeled demo estimate. Never invent a number."""
        return await self._ticket("/wait-time")

    async def current_consultation_status(self) -> dict:
        """Get the verified ticket's consultation status."""
        return await self._ticket("/consultation")

    async def emergency_handoff(self, symptoms: str | None = None, follow_up: str | None = None, *,
                                findings: list[dict] | None = None, age=None, severity=None, duration=None) -> dict:
        """Run the existing emergency rules immediately using the patient's reported symptoms."""
        intake = self._intake(symptoms, age, severity, duration, follow_up, findings)
        return await self._request("POST", "/v1/emergency-handoff", json=intake)

    async def health_check(self) -> dict:
        """Check whether the backend and SQLite are available."""
        return await self._request("GET", "/health")

    async def _ticket(self, suffix=""):
        if self._access is None:
            return {"error": "verified_patient_access_required"}
        path = "/v1/tickets/" + quote(self._access.identifier, safe="") + suffix
        return await self._request("GET", path, patient=True)

    async def _request(self, method, path, *, patient=False, idempotency_key=None, **kwargs):
        headers = {"X-Integration-Key": self._integration_key}
        if patient and self._access is not None:
            headers["X-Patient-Token"] = self._access.token
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        try:
            response = await self._client.request(method, path, headers=headers, **kwargs)
            payload = response.json()
            if isinstance(payload, dict):
                return payload
        except (httpx.RequestError, ValueError):
            pass
        return {"error": "backend_unavailable"}

    @staticmethod
    def _intake(symptoms, age, severity, duration, follow_up, findings=None):
        return {
            key: value for key, value in
            {"symptoms": symptoms, "age": age, "severity": severity, "duration": duration,
             "follow_up": follow_up, "findings": findings}.items()
            if value is not None
        }
