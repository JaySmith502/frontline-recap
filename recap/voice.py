"""Provider-neutral call types: the voice adapter boundary (docs/ARCHITECTURE.md section 6).

retell.py turns Retell's wire JSON into these, and everything else reads only these. A
second provider would add its own parser module that returns the same types. There is no
Protocol: one implementation does not need one.
"""

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict


class VerifiedBody(bytes):
    """A raw webhook body whose signature has been checked.

    Only `api.verified_body` constructs one (tests/test_architecture.py), so a parser that
    takes a VerifiedBody cannot be handed an unverified request.
    """


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True)


class Word(_Frozen):
    word: str
    start: float  # seconds from the start of the call
    end: float


class Utterance(_Frozen):
    role: str  # "agent" or "user"
    content: str
    words: tuple[Word, ...] = ()


class Call(_Frozen):
    call_id: str
    agent_id: str
    from_number: str | None = None
    to_number: str | None = None
    started_at: datetime | None = None
    ended_at: datetime | None = None
    duration_ms: int | None = None
    disconnection_reason: str | None = None
    transcript: str | None = None
    utterances: tuple[Utterance, ...] | None = None
    analysis: dict[str, Any] | None = None  # provider's post-call analysis, stored as-is
    cost: dict[str, Any] | None = None
    metadata: dict[str, Any] = {}  # what the inbound reply set, echoed back by the provider
    incident_reported: bool = False


class CallEvent(_Frozen):
    kind: Literal["call_ended", "call_analyzed"]
    call: Call
    payload: dict[str, Any]  # the raw event, for webhook_events


class InboundCall(_Frozen):
    call_id: str
    agent_id: str | None = None
    from_number: str
    to_number: str


class InboundReply(_Frozen):
    """What the voice agent gets before it speaks. Every dynamic variable is a short string."""

    dynamic_variables: dict[str, str] = {}
    metadata: dict[str, str] = {}
    boosted_keywords: tuple[str, ...] = ()


CallerStatus = Literal["FIRST_CALL", "RETURNING", "UNKNOWN_CALLER"]

# Safe defaults when anything goes wrong after the signature check (spec 5.1).
DEFAULT_REPLY = InboundReply(dynamic_variables={"call_status": "UNKNOWN_CALLER"})
EMPTY_REPLY = InboundReply()
