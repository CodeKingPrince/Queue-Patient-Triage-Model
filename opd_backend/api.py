from contextlib import asynccontextmanager
import os
from pathlib import Path
import re
import sqlite3
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, FastAPI, Header, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.security import APIKeyHeader
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, StringConstraints

from . import spoken
from .chat import Conversations
from .models import DemoReceiptRequest, Intake, Registration, TicketId, TicketIdentifier
from .service import OPDService, ServiceError, TicketView
from .settings import Settings
from .storage import QueueDataError
from .semantics import OpenAIExtractor
from .voice_sessions import VoiceSettings, voice_routes
from .whatsapp import WhatsApp

STATIC = Path(__file__).parent / "static"
LIVEKIT_BROWSER = STATIC.parent.parent / "node_modules" / "livekit-client" / "dist" / "livekit-client.umd.js"
IntegrationHeader = APIKeyHeader(name="X-Integration-Key", auto_error=False)
StaffHeader = APIKeyHeader(name="X-Staff-Key", auto_error=False)
PatientToken = Annotated[str | None, Header(alias="X-Patient-Token", max_length=128)]
IdempotencyKey = Annotated[str, Header(alias="Idempotency-Key", pattern=r"^[A-Za-z0-9_-]{22,128}$")]


class BrowserAnswer(BaseModel):
    model_config = ConfigDict(extra="forbid")
    field: Literal["symptoms", "follow_up", "age", "severity", "duration"]
    value: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
    language: Literal["hi", "en", "hinglish"] = "hi"


def create_app(settings: Settings | None = None):
    settings = settings or Settings.from_env()
    settings.validate()
    service = OPDService(settings)
    voice = VoiceSettings.from_env(settings)

    @asynccontextmanager
    async def lifespan(_app):
        service.storage.initialize()
        yield

    app = FastAPI(title="KGMU OPD Prototype", version="1.0.0", lifespan=lifespan)
    conversations = Conversations(app, service, settings.integration_key,
                                  OpenAIExtractor.from_env() if settings.mode == "demo" else None)
    whatsapp = WhatsApp(service, conversations) if settings.mode == "demo" and settings.whatsapp_enabled else None
    if whatsapp and whatsapp.configured:
        app.include_router(whatsapp.router())
    app.mount("/assets", StaticFiles(directory=STATIC), name="assets")

    @app.middleware("http")
    async def response_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    @app.exception_handler(ServiceError)
    async def service_error(_request, error):
        return JSONResponse({"error": error.code}, status_code=error.status)

    @app.exception_handler(RequestValidationError)
    async def bad_request(_request, error):
        details = [{"field": list(item["loc"]), "issue": item["type"]} for item in error.errors()]
        return JSONResponse({"error": "invalid_request", "fields": details}, status_code=422)

    @app.exception_handler(sqlite3.Error)
    async def database_error(_request, _error):
        return JSONResponse({"error": "database_unavailable"}, status_code=503)

    @app.exception_handler(QueueDataError)
    async def queue_data_error(_request, _error):
        return JSONResponse({"error": "queue_requires_staff_review"}, status_code=503)

    def integration_access(key: Annotated[str | None, Depends(IntegrationHeader)]):
        if not service.same_secret(settings.integration_key, key):
            raise ServiceError(401, "integration_access_required")

    def staff_access(key: Annotated[str | None, Depends(StaffHeader)]):
        if not service.same_secret(settings.staff_key, key):
            raise ServiceError(401, "staff_access_required")

    @app.get("/", include_in_schema=False)
    def home():
        return FileResponse(STATIC / "index.html")

    @app.get("/health", tags=["Health"])
    def health():
        return {**service.health(), "mode": settings.mode,
                "integrations": {**settings.integration_status(), "livekit": voice.status,
                                 "chat": "configured" if conversations.extractor else "demo",
                                 "whatsapp": "configured" if whatsapp and whatsapp.configured else
                                 ("simulator" if settings.mode == "demo" else "disabled")}}

    def register(body: Registration, idempotency_key: IdempotencyKey, patient_token: PatientToken = None):
        return service.register(body, idempotency_key, patient_token)

    def ticket(identifier: TicketIdentifier, patient_token: PatientToken = None):
        return service.ticket(identifier, patient_token)

    def ticket_view(identifier: TicketIdentifier, view: TicketView, patient_token: PatientToken = None):
        return service.ticket(identifier, patient_token, view)

    def departments(name: Annotated[str | None, Query(max_length=100)] = None):
        return service.departments(name)

    def emergency(body: Intake):
        return service.emergency_handoff(body)

    def patient_routes(router):
        router.add_api_route("/registrations", register, methods=["POST"])
        router.add_api_route("/tickets/{identifier}", ticket, methods=["GET"])
        router.add_api_route("/tickets/{identifier}/{view}", ticket_view, methods=["GET"])
        router.add_api_route("/departments", departments, methods=["GET"])
        router.add_api_route("/emergency-handoff", emergency, methods=["POST"])

    api = APIRouter(prefix="/v1", dependencies=[Depends(integration_access)], tags=["Agent API"])
    patient_routes(api)
    app.include_router(api)

    staff = APIRouter(prefix="/v1/staff", dependencies=[Depends(staff_access)], tags=["Staff API"])

    @staff.post("/demo-receipts")
    def provision_receipt(body: DemoReceiptRequest):
        return service.provision_receipt(body.ticket_id)

    @staff.post("/tickets/{ticket_id}/access")
    def pair_ticket(ticket_id: TicketId):
        return service.pair_ticket(ticket_id)

    @staff.post("/tickets/{ticket_id}/consultation/{action}")
    def consultation(ticket_id: TicketId, action: Literal["start", "complete"]):
        return service.change_consultation(ticket_id, action)

    app.include_router(staff)
    app.include_router(voice_routes(voice, service, integration_access))

    @app.get("/voice/sdk.js", include_in_schema=False)
    def browser_sdk():
        if voice.status != "configured" or not LIVEKIT_BROWSER.is_file():
            raise ServiceError(503, "live_voice_unavailable")
        return FileResponse(LIVEKIT_BROWSER, media_type="text/javascript; charset=utf-8")

    if settings.mode == "demo":
        app.include_router(conversations.router())
        demo = APIRouter(prefix="/demo", include_in_schema=False)
        patient_routes(demo)

        @demo.post("/sample-receipt")
        def sample_receipt():
            return service.provision_receipt(None)

        @demo.get("/mobile")
        def mobile():
            url = os.getenv("OPD_PUBLIC_TEST_URL", "")
            if not re.fullmatch(r"https://[a-z0-9-]+\.trycloudflare\.com/try/[a-f0-9]{32}", url):
                return {"url": None, "qr": False}
            qr = Path(os.getenv("OPD_PUBLIC_TEST_QR") or ".")
            return {"url": url, "qr": qr.is_file() and qr.suffix.lower() == ".png"}

        @demo.get("/mobile-qr")
        def mobile_qr():
            if not mobile()["qr"]:
                raise ServiceError(404, "mobile_qr_unavailable")
            return FileResponse(os.environ["OPD_PUBLIC_TEST_QR"], media_type="image/png")

        @demo.post("/interpret")
        def interpret(body: BrowserAnswer):
            parsers = {
                "symptoms": spoken.symptoms_for_rules, "follow_up": spoken.follow_up_for_rules,
                "age": spoken.age, "severity": spoken.severity, "duration": spoken.duration,
            }
            response = {"value": parsers[body.field](body.value),
                        "language": spoken.detect_language(body.value, body.language)}
            if body.field == "duration" and response["value"] is None:
                response["value"] = spoken.DURATION_OPTIONS.get(str(spoken.number(body.value)))
            if body.field not in ("symptoms", "follow_up"):
                text = spoken.symptoms_for_rules(body.value)
                if text:
                    decision = service.emergency_handoff(Intake(symptoms=text[:500]))
                    if decision["status"] == "emergency_handoff":
                        response["emergency"] = decision["message"]
            return response

        app.include_router(demo)

    return app
