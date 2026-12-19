"""Retell AI: the only module that knows Retell's wire format or imports its SDK.

M2: signature checks and webhook parsing. M4: agent sync, publish and promote. M5: list and get
calls for nightly reconcile.
Wire shapes were checked against docs.retellai.com on 2026-12-17 (docs/DECISIONS.md, M2).
"""

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict
from retell.lib.webhook_auth import symmetric
from retell.lib.webhook_auth import verify as _sdk_verify
from retell.types.phone_number_update_params import InboundAgent

from recap import voice
from recap.profile import Profile
from recap.settings import get_settings
from retell import Retell, omit

PARSED_EVENTS = ("call_ended", "call_analyzed")
INCIDENT_FIELD = "incident_reported"  # a Post Call Extraction field in the profile
MAX_BOOSTED_KEYWORDS = 100  # Retell's per-list limit as of October 2026


def verify(raw: bytes, api_key: str, signature: str) -> bool:
    """The SDK check (HMAC-SHA256 over the raw body plus a timestamp, 5-minute window).

    An empty key never verifies: HMAC with an empty secret is something anyone can sign.
    """
    if not api_key or not signature:
        return False
    try:
        body = raw.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return bool(_sdk_verify(body, api_key, signature))


def sign(raw: bytes, api_key: str) -> str:
    """An X-Retell-Signature value for `raw`. Used by `recap simulate` and tests."""
    return str(symmetric["sign"](raw.decode("utf-8"), api_key))


class _Wire(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True)


class _Word(_Wire):
    word: str
    start: float
    end: float


class _Utterance(_Wire):
    role: str
    content: str
    words: tuple[_Word, ...] = ()


class _Call(_Wire):
    call_id: str
    agent_id: str
    from_number: str | None = None
    to_number: str | None = None
    start_timestamp: int | None = None  # epoch milliseconds
    end_timestamp: int | None = None
    duration_ms: int | None = None
    disconnection_reason: str | None = None
    transcript: str | None = None
    transcript_object: tuple[_Utterance, ...] | None = None
    call_analysis: dict[str, Any] | None = None  # call_analyzed only
    call_cost: dict[str, Any] | None = None
    metadata: dict[str, Any] | None = None


class _Inbound(_Wire):
    call_id: str
    agent_id: str | None = None
    from_number: str
    to_number: str


def _when(ms: int | None) -> datetime | None:
    return datetime.fromtimestamp(ms / 1000, UTC) if ms is not None else None


def _incident(analysis: dict[str, Any] | None) -> bool:
    custom = (analysis or {}).get("custom_analysis_data") or {}
    return custom.get(INCIDENT_FIELD) is True


def parse_event(body: voice.VerifiedBody) -> voice.CallEvent | None:
    """`call_ended` and `call_analyzed` become a CallEvent. Every other kind is None."""
    return _event(json.loads(body))


def _event(payload: Any) -> voice.CallEvent | None:
    if not isinstance(payload, dict) or payload.get("event") not in PARSED_EVENTS:
        return None
    if not isinstance(payload.get("call"), dict):
        return None
    c = _Call.model_validate(payload["call"])
    call = voice.Call(
        call_id=c.call_id,
        agent_id=c.agent_id,
        from_number=c.from_number,
        to_number=c.to_number,
        started_at=_when(c.start_timestamp),
        ended_at=_when(c.end_timestamp),
        duration_ms=c.duration_ms,
        disconnection_reason=c.disconnection_reason,
        transcript=c.transcript,
        utterances=None
        if c.transcript_object is None
        else tuple(
            voice.Utterance(
                role=u.role,
                content=u.content,
                words=tuple(voice.Word(word=w.word, start=w.start, end=w.end) for w in u.words),
            )
            for u in c.transcript_object
        ),
        analysis=c.call_analysis,
        cost=c.call_cost,
        metadata=c.metadata or {},
        incident_reported=_incident(c.call_analysis),
    )
    return voice.CallEvent(kind=payload["event"], call=call, payload=payload)


def parse_inbound(body: voice.VerifiedBody) -> voice.InboundCall | None:
    payload = json.loads(body)
    if not isinstance(payload, dict) or payload.get("event") != "call_inbound":
        return None
    i = _Inbound.model_validate(payload.get("call_inbound"))
    return voice.InboundCall(**i.model_dump())


def inbound_response(reply: voice.InboundReply) -> dict[str, Any]:
    """The inbound webhook's JSON. Every field under `call_inbound` is optional."""
    body: dict[str, Any] = {}
    if reply.dynamic_variables:
        body["dynamic_variables"] = reply.dynamic_variables
    if reply.metadata:
        body["metadata"] = reply.metadata
    if reply.boosted_keywords:
        keywords = list(reply.boosted_keywords[:MAX_BOOSTED_KEYWORDS])
        body["agent_override"] = {"agent": {"boosted_keywords": keywords}}
    return {"call_inbound": body}


PROMPT_TEMPLATE = Path(__file__).resolve().parent.parent / "retell" / "agent_prompt.md"
BEGIN_MESSAGE = (
    "Hey {{caller_name}}, it's {{agent_name}} on the {{business_name}} recap line. "
    "Quick heads up, this call's recorded so I can write it up for the office."
)
LIVE_TAG = "prod"
STAGING_TAG = "staging"


def render_prompt(profile: Profile, business_name: str) -> str:
    """The agent prompt with every `[[name]]` filled. `{{name}}` stays for Retell to fill."""
    text = re.sub(r"\A<!--.*?-->\s*", "", PROMPT_TEMPLATE.read_text(), flags=re.DOTALL)
    values = {
        "agent_name": profile.agent.name,
        "business_name": business_name,
        "caller_role": profile.caller.role,
        "job_noun": profile.caller.job_noun,
        "target_minutes": str(profile.caller.target_minutes),
        "opener_with_job": profile.opener.with_job.format(job_noun=profile.caller.job_noun),
        "opener_without_job": profile.opener.without_job.format(job_noun=profile.caller.job_noun),
        "coverage_questions": "\n".join(f'- "{c.ask}"' for c in profile.coverage),
    }
    text = re.sub(r"\[\[(\w+)\]\]", lambda m: values.get(m[1], m[0]), text)
    if "[[" in text:
        raise ValueError(f"unfilled placeholder in {PROMPT_TEMPLATE.name}")
    return text


@dataclass(frozen=True)
class Desired:
    """SDK keyword arguments for what Retell should hold. Built by `desired`, applied by `sync`."""

    llm: dict[str, Any]
    agent: dict[str, Any]  # no response_engine; no voice_id until one is known
    phone: dict[str, Any]  # for every number


def desired(
    profile: Profile, business_name: str, public_base_url: str, voice_id: str | None
) -> Desired:
    if not profile.agent.model:
        raise ValueError(f"set agent.model in profiles/{profile.key}.yaml")
    url = urlparse(public_base_url)
    if url.scheme != "https" or url.hostname in (None, "localhost", "127.0.0.1"):
        raise ValueError(
            f"{public_base_url!r}: Retell cannot reach it; set PUBLIC_BASE_URL to your tunnel"
        )
    base = public_base_url.rstrip("/")
    a = profile.agent
    llm: dict[str, Any] = {
        "general_prompt": render_prompt(profile, business_name),
        "begin_message": BEGIN_MESSAGE,
        "start_speaker": "agent",
        "general_tools": [
            {
                "type": "end_call",
                "name": "end_call",
                "description": "End the call once the caller has nothing more to add.",
            }
        ],
        "default_dynamic_variables": {
            "caller_name": "there",
            "business_name": business_name,
            "agent_name": a.name,
            "call_status": "UNKNOWN_CALLER",
            "job_context": "none",
            "open_items": "none",
            "last_recap": "none",
            "today_local": "today",
        },
        "model_config": {"type": "cascading", "primary": {"model": a.model}},
    }
    agent: dict[str, Any] = {
        "agent_name": f"{business_name} recap",
        "language": a.language,
        "max_call_duration_ms": a.max_call_minutes * 60_000,
        "end_call_after_silence_ms": a.end_after_silence_seconds * 1000,
        "responsiveness": a.responsiveness,
        "interruption_sensitivity": a.interruption_sensitivity,
        "enable_backchannel": a.enable_backchannel,
        "post_call_analysis_data": [f.model_dump() for f in profile.retell_post_call_fields],
        "webhook_url": f"{base}/retell/events",
        "webhook_events": list(PARSED_EVENTS),
        "data_storage_setting": "everything",
        "opt_in_signed_url": True,
    }
    if voice_id:
        agent["voice_id"] = voice_id
    phone: dict[str, Any] = {"inbound_webhook_url": f"{base}/retell/inbound"}
    return Desired(llm=llm, agent=agent, phone=phone)


def client() -> Retell:
    key = get_settings().retell_api_key.get_secret_value()
    if not key:
        raise RuntimeError("set RETELL_API_KEY")
    return Retell(api_key=key)


def sync(
    client: Retell,
    d: Desired,
    llm_id: str | None,
    agent_id: str | None,
    numbers: Sequence[str],
) -> tuple[str, str]:
    """Create what is missing, else edit the latest draft in place. Safe to run any number of times.

    A published version cannot be edited, so the first sync after a publish makes one new draft.
    """
    if agent_id is None:
        if "voice_id" not in d.agent:
            raise ValueError("first sync needs --voice")
        # ponytail: an LLM created before a failed agent create is orphaned; the next sync
        # makes a new one. Delete strays in the Retell dashboard.
        llm_id = llm_id or client.llm.create(**d.llm).llm_id
        agent_id = client.agent.create(
            response_engine={"type": "retell-llm", "llm_id": llm_id}, **d.agent
        ).agent_id
    else:
        latest = client.agent.retrieve(agent_id)
        if latest.is_published:
            client.agent.create_version(agent_id, base_version=latest.version)
            latest = client.agent.retrieve(agent_id)
        engine = latest.response_engine
        llm_id = getattr(engine, "llm_id", llm_id)
        if llm_id is None:
            raise ValueError("the agent has no Retell LLM")
        version = getattr(engine, "version", None)
        llm_version = {} if version is None else {"version": int(version)}
        client.llm.update(llm_id, **llm_version, **d.llm)
        client.agent.update(agent_id, **d.agent)
    bound: list[InboundAgent] = [{"agent_id": agent_id, "weight": 1, "agent_version": LIVE_TAG}]
    for number in numbers:
        client.phone_number.update(number, inbound_agents=bound, **d.phone)
    return llm_id, agent_id


def publish(client: Retell, agent_id: str) -> int:
    """Freeze the latest draft and point `staging` at it. Returns the version."""
    latest = client.agent.retrieve(agent_id)
    if not latest.is_published:
        client.agent.publish(agent_id, version=latest.version)
    client.agent.update_root(agent_id, tags={STAGING_TAG: {"version": latest.version}})
    return latest.version


def promote(client: Retell, agent_id: str) -> int:
    """Point `prod`, which inbound calls use, at the version `staging` holds."""
    staged = client.agent.get_root(agent_id).tags.get(STAGING_TAG)
    if staged is None or staged.version is None:
        raise ValueError("publish first")
    client.agent.update_root(agent_id, tags={LIVE_TAG: {"version": staged.version}})
    return staged.version


LIST_PAGE = 1000  # the most /v3/list-calls returns per page


def ended_call_ids(client: Retell, agent_id: str, since: datetime, until: datetime) -> list[str]:
    """IDs of the agent's ended calls that started in [since, until]. Follows every page.

    List calls carry no transcript, so `fetch_analyzed` gets each one that is needed.
    """
    criteria: Any = {
        "agent": [{"agent_id": agent_id}],
        "call_status": {"op": "in", "type": "enum", "value": ["ended"]},
        "start_timestamp": {
            "op": "bt",
            "type": "range",
            "value": [since.timestamp() * 1000, until.timestamp() * 1000],
        },
    }
    ids: list[str] = []
    key: str | None = None
    while True:
        # ponytail: sequential pages, and the SDK retries a 429. Fine at a few tenants; the
        # list budget is 30 requests per 10 s per organization.
        page = client.call.list(
            filter_criteria=criteria,
            limit=LIST_PAGE,
            sort_order="ascending",
            pagination_key=key or omit,
        )
        ids += [item.call_id for item in page.items]
        if not page.has_more or not page.pagination_key:
            return ids
        key = page.pagination_key


def fetch_analyzed(client: Retell, call_id: str) -> voice.CallEvent | None:
    """The call as a `call_analyzed` event, or None while Retell's analysis is not ready.

    The stored payload is the Get Call object, marked `"source": "reconcile"`.
    """
    call = client.call.retrieve(call_id).to_dict()
    if call.get("call_status") != "ended" or not call.get("call_analysis"):
        return None
    return _event({"event": "call_analyzed", "call": call, "source": "reconcile"})
