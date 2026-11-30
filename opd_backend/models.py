from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

TicketId = Annotated[str, StringConstraints(strip_whitespace=True, pattern=r"^OPD-[A-F0-9]{8}$")]
ReceiptId = Annotated[str, StringConstraints(strip_whitespace=True, pattern=r"^DEMO-KGMU-[A-F0-9]{16}$")]
TicketIdentifier = Annotated[str, StringConstraints(pattern=r"^(OPD-[A-F0-9]{8}|DEMO-KGMU-[A-F0-9]{16})$")]
Severity = Literal["MILD", "MODERATE", "SEVERE"]
Duration = Literal["LESS_THAN_24_HOURS", "1_TO_3_DAYS", "4_TO_7_DAYS", "MORE_THAN_1_WEEK"]


class Finding(BaseModel):
    model_config = ConfigDict(extra="forbid")

    category: str = Field(min_length=1, max_length=40)
    evidence: str = Field(min_length=1, max_length=160)
    state: Literal["current", "negated", "uncertain", "historical", "other"]
    location: str | None = Field(default=None, max_length=60)
    onset: str | None = Field(default=None, max_length=60)


class Intake(BaseModel):
    model_config = ConfigDict(extra="forbid")

    symptoms: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)] | None = None
    follow_up: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)] | None = None
    age: Annotated[int, Field(strict=True, ge=0, le=120)] | None = None
    severity: Severity | None = None
    duration: Duration | None = None
    findings: list[Finding] | None = Field(default=None, max_length=80)


class Registration(Intake):
    hospital_registration_id: ReceiptId | None = None


class DemoReceiptRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ticket_id: TicketId | None = None
