"""The api container: FastAPI app factory, /healthz and the two Retell webhooks.

Webhooks verify, store, enqueue and return (docs/ARCHITECTURE.md section 2). They never
call a model or the network. M8 mounts /mcp.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import Depends, FastAPI, HTTPException, Request, Response

from recap import calls, db, log, retell, tenancy, voice
from recap.settings import get_settings

SIGNATURE_HEADER = "X-Retell-Signature"


async def verified_body(request: Request) -> voice.VerifiedBody:
    """The single signature check. The only place a VerifiedBody is built.

    The raw bytes are checked as received, never re-serialized. The dev bypass needs both
    APP_ENV=dev and DEV_SKIP_SIGNATURE=1; Settings refuses the bypass in prod.
    """
    raw = await request.body()
    s = get_settings()
    bypass = s.app_env == "dev" and s.dev_skip_signature
    signature = request.headers.get(SIGNATURE_HEADER, "")
    if not bypass and not retell.verify(raw, s.retell_api_key.get_secret_value(), signature):
        log.warning("webhook.bad_signature", path=request.url.path)
        raise HTTPException(status_code=401)
    return voice.VerifiedBody(raw)


Body = Annotated[voice.VerifiedBody, Depends(verified_body)]


@asynccontextmanager
async def _lifespan(app: FastAPI) -> AsyncIterator[None]:
    db.assert_rls_effective()
    log.info("api.started")
    yield


def create_app() -> FastAPI:
    settings = get_settings()  # raises on prod + signature bypass, before anything listens
    log.configure_logging()
    log.info("api.configured", app_env=settings.app_env)
    app = FastAPI(title="recap", lifespan=_lifespan)

    @app.get("/healthz")
    def healthz(response: Response) -> dict[str, str]:
        if db.ping():
            return {"status": "ok"}
        response.status_code = 503
        return {"status": "db_unavailable"}

    @app.post("/retell/events", status_code=204)
    def retell_events(body: Body) -> None:
        event = retell.parse_event(body)
        if event is None:  # ignored event kinds, or no call object
            return
        with log.bound(call_id=event.call.call_id):
            tid = tenancy.by_agent(event.call.agent_id)  # system lookup, no cache
            if tid is None:  # decision 10: store nothing; nightly reconcile recovers it
                log.warning("webhook.unknown_agent", agent_id=event.call.agent_id)
                return
            with db.tenant_scope(tid) as tdb:  # one transaction: dedupe, upsert, enqueue
                calls.record_event(tdb, event)

    @app.post("/retell/inbound")
    def retell_inbound(body: Body) -> dict[str, Any]:
        """Never fails the call: any error after verification answers with safe defaults."""
        try:
            inbound = retell.parse_inbound(body)
            if inbound is None:
                return retell.inbound_response(voice.EMPTY_REPLY)
            with log.bound(call_id=inbound.call_id):
                tid = tenancy.by_number(inbound.to_number)
                if tid is None:
                    log.warning("inbound.unknown_number", agent_id=inbound.agent_id)
                    return retell.inbound_response(voice.EMPTY_REPLY)
                with db.tenant_scope(tid, read_only=True) as tdb:
                    context = calls.precall(tdb, inbound, datetime.now(UTC))
                reply = calls.build_reply(context)
                log.info("inbound.answered", call_status=reply.dynamic_variables["call_status"])
                return retell.inbound_response(reply)
        except Exception as exc:
            log.error("inbound.failed", exc)
            return retell.inbound_response(voice.DEFAULT_REPLY)

    return app
