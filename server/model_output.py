"""Wire schemas for the existing tool-free roles. Input-dependent gates remain with the caller."""
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from server import agent_model_client as base
from server.json_utils import loads_object

Probability = Annotated[float, Field(ge=0, le=1)]
Text = Annotated[str, Field(min_length=1)]
Evidence = Annotated[list[Text], Field(min_length=1)]


class Closed(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Envelope(Closed):
    schema_version: Literal[1]


class NoAction(Envelope):
    decision: Literal["no_action"]
    reason: Text


class Proposal(Envelope):
    decision: Literal["proposal"]
    side: Literal["buy", "sell"]
    max_notional: Annotated[float, Field(gt=0)]
    stop: Annotated[float, Field(gt=0)] | None
    confidence: Probability
    thesis: Text
    invalidation: Text
    evidence_ids: Evidence


class Veto(Envelope):
    decision: Literal["allow", "veto"]
    candidate_sha256: Text
    reason: Text
    evidence_ids: Evidence


class Assessment(Closed):
    ticker: Text
    thesis: Text
    invalidation: Text
    evidence_ids: Evidence


class Score(Assessment):
    p_outperform_5: Probability
    expected_excess_bp_5: float
    expected_excess_bp_10: float
    action: Literal["ignore", "watch", "buy_candidate", "exit"]


class Event(Score):
    trigger_id: int
    event_type: Text


class Alert(Closed):
    direction: Literal["above", "below"]
    price: Annotated[float, Field(gt=0)]
    expires_sessions: Annotated[int, Field(ge=1, le=10)]


class Opportunity(Assessment):
    decision: Literal["ignore", "watch", "hold", "swing"]
    action: Literal["none", "buy", "sell"]
    horizon_sessions: Annotated[int, Field(ge=1, le=20)]
    confidence: Probability
    alert: Alert | None


class Batch[T](Envelope):
    assessments: list[T]


class Decision(Closed):
    intent_id: int
    decision: Literal["keep", "cancel"]
    reason: Text
    evidence_ids: list[Text]


class Preopen(Envelope):
    decisions: list[Decision]


class Historical(Envelope):
    asset: Text
    direction: Literal["up", "down", "flat"]
    expected_return_pct: Annotated[float, Field(ge=-30, le=30)]
    confidence: Probability
    thesis: Text
    invalidation: Text


SCHEMAS = {role: TypeAdapter(model) for role, model in {
    "proposal": NoAction | Proposal, "veto": Veto, "historical_replay": Historical,
    "opportunity": Batch[Opportunity], "intraday_opportunity": Batch[Opportunity],
    "p15_scoring": Batch[Score], "p15_event": Batch[Event], "p15_preopen": Preopen,
}.items()}


def validate(text: str, role: str) -> dict:
    try:
        output = loads_object(text)
        if type(output.get("schema_version")) is not int:
            raise ValueError
        SCHEMAS[role].validate_python(output, strict=True)
        return output
    except (TypeError, ValueError, ValidationError) as exc:
        raise base.ModelOutputError("model output does not match the role's JSON schema") from exc
