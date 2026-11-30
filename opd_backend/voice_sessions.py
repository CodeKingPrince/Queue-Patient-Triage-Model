"""Short-lived voice room grants. Patient credentials stay on the application server."""
from collections import deque
from dataclasses import dataclass, field
from datetime import timedelta
import hmac
import json
import os
import secrets
from threading import Lock
from time import monotonic
from typing import Annotated, Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, Header, Request
from pydantic import BaseModel, ConfigDict, StringConstraints

from .models import TicketIdentifier
from .service import ServiceError

VoiceLanguage = Literal["auto", "hi", "en", "hinglish"]
SecretString = Annotated[str, StringConstraints(min_length=16, max_length=128)]


@dataclass(frozen=True, repr=False)
class VoiceSettings:
    status: str
    url: str = ""
    api_key: str = ""
    api_secret: str = ""
    agent_name: str = "kgmu-opd"

    @classmethod
    def from_env(cls, settings):
        if not settings.livekit_enabled:
            return cls("disabled")
        if settings.mode != "demo":
            return cls("synthetic_demo_only")
        url = os.getenv("LIVEKIT_URL", "")
        key = os.getenv("LIVEKIT_API_KEY", "")
        secret = os.getenv("LIVEKIT_API_SECRET", "")
        if not (key and len(secret) >= 32 and os.getenv("OPD_INTEGRATION_KEY")):
            return cls("configuration_required")
        try:
            target = urlsplit(url)
        except ValueError:
            return cls("configuration_required")
        if (target.scheme != "wss" or not target.hostname or target.username or
                target.query or target.fragment or target.path not in ("", "/")):
            return cls("configuration_required")
        stt = os.getenv("OPD_VOICE_STT_PROVIDER", "sarvam")
        llm = os.getenv("OPD_VOICE_LLM_PROVIDER", "inference")
        tts = os.getenv("OPD_VOICE_TTS_PROVIDER", "sarvam")
        if stt not in ("sarvam", "inference") or llm not in ("inference", "openai", "sarvam") or tts not in ("sarvam", "inference"):
            return cls("configuration_required")
        if ("sarvam" in (stt, llm, tts) and not os.getenv("SARVAM_API_KEY")) or (
            llm == "openai" and not os.getenv("OPENAI_API_KEY")
        ) or (tts == "inference" and not os.getenv("OPD_VOICE_TTS_VOICE")):
            return cls("configuration_required")
        return cls("configured", url, key, secret, os.getenv("LIVEKIT_AGENT_NAME") or "kgmu-opd")


class StartVoice(BaseModel):
    model_config = ConfigDict(extra="forbid")
    language: VoiceLanguage = "auto"
    identifier: TicketIdentifier | None = None
    patient_token: SecretString | None = None


class WorkerGrant(BaseModel):
    grant: SecretString
    room: Annotated[str, StringConstraints(max_length=100)]


class WorkerTicket(WorkerGrant):
    identifier: TicketIdentifier
    patient_token: SecretString


@dataclass(repr=False)
class VoiceGrant:
    room: str
    identity: str
    browser_secret: str
    language: VoiceLanguage
    expires: float
    access: dict | None
    result: dict | None = field(default=None)


class GrantStore:
    def __init__(self):
        self.lock = Lock()
        self.grants = {}
        self.issued = deque()

    def create(self, source, language, access):
        now = monotonic()
        with self.lock:
            self.grants = {key: value for key, value in self.grants.items() if value.expires > now}
            while self.issued and self.issued[0][0] <= now - 60:
                self.issued.popleft()
            if len(self.grants) >= 64 or sum(peer == source for _, peer in self.issued) >= 6:
                raise ServiceError(429, "voice_session_limit")
            grant_id = secrets.token_urlsafe(32)
            grant = VoiceGrant("opd-" + secrets.token_hex(16), "patient-" + secrets.token_hex(12),
                               secrets.token_urlsafe(32), language, now + 20 * 60, access)
            self.grants[grant_id] = grant
            self.issued.append((now, source))
            return grant_id, grant

    def find(self, key):
        grant = self.grants.get(key)
        if grant is None or grant.expires <= monotonic():
            raise ServiceError(404, "voice_session_unavailable")
        return grant


def mint_token(config, grant_id, grant):
    from livekit import api

    return (
        api.AccessToken(config.api_key, config.api_secret)
        .with_identity(grant.identity)
        .with_ttl(timedelta(minutes=5))
        .with_grants(api.VideoGrants(
            room_join=True, room=grant.room, can_publish=True,
            can_publish_sources=["microphone"], can_subscribe=True, can_publish_data=True,
            can_update_own_metadata=False,
        ))
        .with_room_config(api.RoomConfiguration(
            max_participants=2,
            agents=[api.RoomAgentDispatch(agent_name=config.agent_name, metadata=json.dumps({"grant": grant_id}))],
        ))
        .to_jwt()
    )


def voice_routes(config, service, integration_access):
    router = APIRouter(prefix="/voice")
    store = GrantStore()

    @router.post("/session")
    def start(body: StartVoice, request: Request):
        if config.status != "configured":
            raise ServiceError(503, "live_voice_unavailable")
        origin = request.headers.get("origin")
        if origin and origin != f"{request.url.scheme}://{request.url.netloc}":
            raise ServiceError(403, "voice_origin_not_allowed")
        access = None
        if body.identifier or body.patient_token:
            if not body.identifier or not body.patient_token:
                raise ServiceError(404, "ticket_or_receipt_unavailable")
            service.ticket(body.identifier, body.patient_token)
            access = {"identifier": body.identifier, "token": body.patient_token}
        grant_id, grant = store.create(request.client.host if request.client else "", body.language, access)
        return {"server_url": config.url, "participant_token": mint_token(config, grant_id, grant),
                "session_id": grant_id, "session_token": grant.browser_secret}

    @router.post("/worker/context", dependencies=[Depends(integration_access)])
    def worker_context(body: WorkerGrant):
        with store.lock:
            grant = store.find(body.grant)
            if grant.room != body.room:
                raise ServiceError(404, "voice_session_unavailable")
            return {"identity": grant.identity, "language": grant.language, "access": grant.result or grant.access}

    @router.post("/worker/ticket", dependencies=[Depends(integration_access)])
    def worker_ticket(body: WorkerTicket):
        service.ticket(body.identifier, body.patient_token)
        with store.lock:
            grant = store.find(body.grant)
            if grant.room != body.room:
                raise ServiceError(404, "voice_session_unavailable")
            grant.result = {"identifier": body.identifier, "token": body.patient_token}
        return {"status": "ok"}

    @router.get("/session/{session_id}/ticket")
    def browser_ticket(session_id: SecretString, session_token: Annotated[str, Header(alias="X-Voice-Session", max_length=128)]):
        with store.lock:
            grant = store.find(session_id)
            if not hmac.compare_digest(grant.browser_secret.encode(), session_token.encode()):
                raise ServiceError(404, "voice_session_unavailable")
            return {"access": grant.result}

    return router
