# Frontline Voice Recap (working name)

An open-source service that turns short phone calls from frontline staff into
records a small business can use. Retell AI handles the phone call. This repo is
everything after the call, plus the two webhooks Retell talks to: ingestion,
extraction, the guardrails, the immediate alert, and `recap export`. The morning
digest, weekly patterns and owner questions are example agent skills in `skills/`
that read the export (`docs/DECISIONS.md`, 2026-12-18).

## Start here

1. Read `docs/BUILD_SPEC.md` end to end before writing code. Where
   `docs/ARCHITECTURE.md` or `docs/DECISIONS.md` disagree with it, they win.
2. Work through `docs/TASKS.md` in order. One milestone per session.
3. At the end of each milestone, run its acceptance checks, show the results,
   and stop. Do not start the next milestone unasked.

## Stack

- Python 3.12, FastAPI, Uvicorn, Pydantic v2
- PostgreSQL 16, SQLAlchemy 2, Alembic
- `uv` for dependencies, `ruff` for lint and format, `pytest` for tests
- Docker Compose: `api`, `worker`, `db`. No Redis, no Celery, no n8n.
- Retell AI Python SDK (`retell-sdk`), Anthropic Python SDK, MCP Python SDK

## Commands (create these in M0 and keep them working)

```
make up          # docker compose up --build
make test        # pytest inside the api image
make lint        # ruff check and ruff format --check
make migrate     # alembic upgrade head
make seed        # load the fictional demo tenant
make simulate    # post fixture webhooks end to end against the local stack
```

## Hard rules

- **Check current docs before coding against any external API.** Use Context7
  (`/websites/retellai`, `/retellai/retell-python-sdk`, the MCP Python SDK, the
  Anthropic SDK). The spec marks which Retell facts were verified on
  2026-12-17 and which were not. Never invent an API field. If the docs
  disagree with the spec, follow the docs and note the difference in
  `docs/DECISIONS.md`.
- **Webhook handlers verify, store, enqueue and return.** They never call an
  LLM or any slow service inline. Target under 500 ms.
- **Signature verification uses the raw request body.** Never re-serialize
  parsed JSON. An unsigned or badly signed request gets 401 in every
  environment except an explicit local dev bypass that refuses to start when
  `APP_ENV=prod`.
- **Every webhook is idempotent** on `(event, call_id)`.
- **Every table has `tenant_id` and every query is tenant-scoped.** Go through
  the tenant-scoped repository layer. No raw cross-tenant queries outside the
  scheduler.
- **Raw records are immutable.** Extraction is re-runnable and versioned.
  Corrections supersede, they never overwrite.
- **Timestamps come from code, never from the model.** The model points at
  utterances; code computes seconds from Retell's word timings.
- **Never guess a name.** An entity either resolves to a roster ID or is stored
  as unresolved with what was heard.
- **No speech, telephony or audio processing in this repo.** Retell does that.
- **No secrets in the repo.** `.env` is git-ignored; keep `.env.example` current.
- **No transcript text, phone numbers or names in logs.** Log IDs only.
- **Fixtures use fictional people, businesses and places only.**

## Product guardrails (these are requirements, not suggestions)

- This is the employee's voice to the business. Do not build anything that
  scores, ranks or profiles an individual caller, and do not add patterns about
  a person's behavior. If a task seems to need that, stop and ask.
- Every extracted item keeps who said it and when.
- A reported injury raises an immediate alert. It never waits for the digest.
- If a caller says something is off the record, that span is excluded from the
  recap and from events. The raw transcript is still stored unchanged.

## Out of scope for v1

A web UI, booking-system integrations, SMS nudges, outbound calls, a graph
database, other voice providers, an MCP server, and digest or pattern logic in
code (those are agent skills over `recap export`). Keep one thin `voice` adapter boundary so a
second provider can be added later, and build nothing more than Retell behind it.

## Conventions

- Type hints everywhere. Pydantic models at every boundary.
- One Alembic migration per schema change. Never edit an applied migration.
- Structured JSON logs with `tenant_id`, `call_id`, `job_id` where known.
- New dependency? Add a line to `docs/DECISIONS.md` saying why.
- Tests ship with the code they cover, in the same milestone.
