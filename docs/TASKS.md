# Tasks

Work in order. One milestone per session. Each ends with acceptance checks:
run them, show the output, then stop.

Direction since 2026-12-18 (`docs/DECISIONS.md`, "open-source direction"): `recap`
is an open-source project. Code owns the path from phone call to record, plus the
guardrails. Digest, patterns and owner questions are example agent skills over an
export of the record. Client setup is a runbook, not code.

## M0. Scaffold

- [x] `pyproject.toml` with `uv`, `ruff`, `pytest`. Package name `recap`.
- [x] FastAPI app with `/healthz` that checks the database.
- [x] `Dockerfile` (python:3.12-slim) and `docker-compose.yml` with `api`,
      `worker`, `db`, a named volume for Postgres and one for audio,
      health checks on all three.
- [x] `Makefile` with `up`, `test`, `lint`, `migrate`, `seed`, `simulate`.
- [x] `.env.example`, `.gitignore`, `docs/DECISIONS.md` (empty log with a header).
- [x] Settings via `pydantic-settings`. Startup fails if `APP_ENV=prod` and
      `DEV_SKIP_SIGNATURE=1`.
- [x] Structured JSON logging.

**Accept:** `make up` brings up three healthy containers. `curl /healthz`
returns 200. `make lint` and `make test` pass. A test proves the prod and
bypass combination refuses to start.

## M1. Schema, tenants, profiles, roster

- [x] Alembic migration for every table in spec section 4.
- [x] Tenant-scoped repository layer. No model is queried without a tenant.
- [x] Profile loader with a strict Pydantic model. Load `profiles/limo_tours.yaml`.
- [x] CLI: `recap tenant create`, `recap roster import`, `recap jobs import`.
- [x] `make seed` creates the fictional demo tenant from the profile's
      `demo_seed` block, plus a second fictional tenant for isolation tests.

**Accept:** `make migrate && make seed` works on an empty database and is safe
to run twice. Tests: profile validation rejects an unknown key; roster import
handles duplicate phones; isolation test shows tenant A's repository returns
none of tenant B's rows.

## M2. Retell webhooks

Confirm every **[check]** item in spec section 5.1 to 5.3 against current docs
first, and record what you found in `docs/DECISIONS.md`.

- [x] Signature dependency using `retell.verify` on the raw body.
- [x] `POST /retell/inbound` per spec 5.1, including safe defaults on any error.
- [x] `POST /retell/events` per spec 5.2: dedupe, raw storage, `calls` upsert,
      enqueue `extract` and `alert`.
- [x] Postgres-backed queue (`queue_jobs`) with `SELECT ... FOR UPDATE SKIP
      LOCKED`, retries with backoff, dedupe keys. Worker loop with a stub
      handler for `extract`.
- [x] Fixtures: `fixtures/call_inbound.json`, `fixtures/call_ended.json`,
      `fixtures/call_analyzed.json`, built from the verified payload shapes
      and the fictional sample transcript.
- [x] `recap simulate inbound` and `recap simulate call`.

**Accept:** Tests for: missing signature 401, bad signature 401, repeated event
handled once, unknown `to_number` returns 200 with empty `call_inbound`,
unknown caller returns `UNKNOWN_CALLER`, database error still returns 200 with
defaults, inbound handler median under 300 ms locally. `make simulate` leaves
one `calls` row and one queued `extract` job.

## M3. Extraction

- [x] `recap/prompts/extract.md` and the output schema (spec 8.1 to 8.3).
- [x] Anthropic call with schema-constrained output. Look up current model IDs
      and the current structured-output pattern before coding.
- [x] Post-processing in code: evidence times, entity validation, candidates,
      off-the-record removal, report date.
- [x] Transactional write of capture, events, entity links, open items.
- [x] `alert` job and delivery (`log` mode first, then SMTP).
- [x] `recap extract rerun`.

**Accept:** Unit tests with saved model outputs cover: evidence mapped from
word timings, a nonexistent utterance number dropped, a made-up `entity_id`
rejected and turned into a candidate, an off-the-record span removed, report
date correct for a call at 11:50 pm local, injury event raises exactly one
alert even when the Retell flag is also set. `make simulate` now ends with a
capture and events. The opt-in live test passes with `RUN_LIVE=1`.

**Status (2026-12-18):** done. On an empty database, `make simulate` ended with
`capture v1: 10 events, 2 new entity candidates`; the live test passed; `make test` 74
passed, 1 skipped; `make lint` clean. The model may add a `safety/observation` for the sticking
Sprinter door; accepted (DECISIONS "M3 close"), and the live test asserts only that nothing
alerts.

## M4. Retell provisioning and first live call

Confirm the **[check]** items in spec 5.4 first.

- [x] Prompt rendering from `retell/agent_prompt.md` and the profile.
- [x] `recap retell sync` (idempotent create or update of LLM, agent, post-call
      fields, webhook URL, number binding), `publish`, `promote`.
- [x] `docs/RUNBOOK.md`: the manual steps the operator does in Retell (create the
      API key and flag it as the webhook key, buy a test number, create `staging`
      and `prod` tags), and how to run a tunnel for local testing.

**Accept:** Against a real Retell workspace: `sync` twice makes no duplicate
objects. A phone call to the test number reaches the agent, the agent greets
the caller by name, and within two minutes of hanging up there is a capture.
The operator makes this call. Stop here for feedback on how the agent listens
before tuning anything. Save the transcript and record of a fictional test call
as the demo pair for the README (M8).

**Status (2026-12-18):** done. Live call to the test number (198 s): the agent greeted
the caller by name, the capture was written 10 s after hang-up, an unknown stop became an
entity candidate, and the off-the-record remark is absent from the record. A second
`sync` printed the same IDs and Retell holds one agent. Operator feedback: quick
responses, no dead air or misunderstandings; the agent repeats a lot back, which some
clients may not want, left as is for now. The demo pair is saved outside the repo
(`~/recap-test/demo_pair_2026-12-18.json`) because it names the operator; M8 decides
whether to use it or record a fully fictional call. Offline: `make test` 85 passed, 1 skipped; `make lint` clean. The real
SDK, run through a mock HTTP transport, sends the expected request for create, re-sync,
publish, re-sync after publish, and promote. Second sync creates nothing.

## M5. Nightly reconcile

- [x] Nightly reconcile per spec 5.5, through `calls.record_event`.
- [x] The scheduler: a pure `due(now_utc, tenant)` that offers `Reconcile` once
      per tenant-local date. It is the only scheduled task in the worker.

**Accept:** Test with a mocked Retell client: a call missing from `calls` is
backfilled and extracted once. A second reconcile run for the same date is a
no-op. A DST change does not run it twice.

**Status (2026-12-18): done.** `tests/test_reconcile.py` (6 tests) passes from an empty
database, with `make simulate`, `make lint` and `make test` (91 passed, 1 skipped: the live extraction test). Live:
on `test-tours` the worker's own tick queued `reconcile:2026-12-18`. The reset had wiped
the tenant's data, so it backfilled the 2026-12-18 call (`listed 1, stored 1`) and the
extraction ran. A manual `recap reconcile --tenant test-tours` then stored 0, and the
queue gained no new extract job.

## M6. Record export and example agent skills

The public read surface is an export of current records, not views or an MCP
server. Agents read the export; they never get database credentials.

- [x] `recap export --tenant <key> --since <date> [--until <date>]` writes JSON
      Lines to stdout: one current `record.Record` (v1.0) per call, with call ID,
      report date and caller first name and role. Tenant-scoped, current
      captures only, so superseded and off-the-record content never leaves.
- [x] `--no-caller`: drops caller identity from every line. The patterns skill
      must use it, so "no patterns about a person" is enforced by code.
- [x] `--open-items` and `--candidates`: the `v_open_items` and
      `v_entity_candidates` views as JSON Lines.
- [x] `skills/morning-digest/SKILL.md`: reads yesterday's export and open items,
      writes the digest in the profile's section order (spec 10). Rules in the
      skill: cite the call for each line, no transcripts, a short version on an
      empty day.
- [x] `skills/weekly-patterns/SKILL.md`: reads 28 days with `--no-caller`. Rules:
      repeats about the same entity, aging open items, first mentions, rising
      subtypes (spec 11), each finding cites events; nothing about any person.
- [x] `skills/ask-the-records/SKILL.md`: answers an owner's question from the
      export. Items are staff reports with a source and date, not verified facts.
- [x] `docs/SCHEDULING.md`: run the skills from cron with `claude -p`, and send
      the result by email with `recap notify send` (a thin CLI over `notify.deliver`).
- [x] Remove dead code for the old plan in one migration and one change:
      `SendDigest` and `FindPatterns` tasks, their handlers, `DIGEST_MODEL`, and the
      `digests`, `pattern_findings` and `mcp_tokens` tables. Keep `pattern_facts`
      only if the patterns skill reads it; otherwise drop it too.

**Accept:** Tests: export returns only the current capture after a rerun; an
off-the-record span never appears; tenant A's export never contains tenant B's
calls; `--no-caller` output has no caller name, role or person ID anywhere. After
`make simulate`, running the digest skill on the export produces a digest that
cites the simulated call. The M4 call shows up in a real digest run.

**Status (2026-12-18): done.** From an empty database (`docker compose down -v`, `make up`,
`make migrate`, `make seed`): `tests/test_export.py` (5 tests) passes, and `make test` gives
96 passed, 1 skipped (the live extraction test). `make simulate` wrote capture v1 with 8
events, and `make lint` is clean. Migration 0002 round-trips (downgrade to 0001, then
upgrade to head). The morning-digest skill, run with `claude -p` on the
`example-bourbon-tours` export, cites the simulated call. After `test-tours` was restored,
reconcile backfilled the 2026-12-18 live call, and the skill run on its export cites it
(`[call_09ecdd]`).

## M7. Hardening and client setup

- [x] Second profile (a construction end-of-day profile) to prove the profile
      boundary. No code changes allowed outside `profiles/` and seed data. If
      code has to change, write down why in `docs/DECISIONS.md`.
- [x] `recap queue failed` and a daily summary log line per tenant.
- [x] `docs/RUNBOOK.md`, client setup end to end: Retell number and agent, roster
      and job import, email delivery, deploy on Coolify (including the
      non-superuser role check), backups, rotating the Retell key, adding a
      tenant, re-running extraction, offboarding a tenant.

**Accept:** A second tenant on the construction profile runs in the same stack
and neither tenant's export contains the other's data. A failed job shows in
`recap queue failed`.

**Status (2026-12-18): done.** The checks ran from an empty database
(`docker compose down -v`, `make up`, `make migrate`, `make seed`):
- `make seed` creates Example Ridgeline Builders on `construction_eod`.
- The real worker extracted the construction fixture call with the live model: 6
  events and an injury alert.
- Neither tenant's export contains the other's call IDs or names.
- A job forced to its last attempt failed in the worker and shows in
  `recap queue failed`.
- `make simulate`, `make lint` and `make test` pass (108 passed, 1 skipped). New tests:
  `tests/test_construction.py` (2) and `tests/test_ops.py` (4).
- The second profile needed one code change, in `tenancy.seed`, which is seed code
  (DECISIONS, M7). The other code changes are this milestone's other tasks.
- The Coolify steps in the RUNBOOK come from the docs. Nothing was deployed.

## M8. Open-source launch

- [x] Scrub before the first commit (list in `docs/HANDOFF.md`): personal names,
      business notes and pricing move to a private file outside the repo.
      `BUILD_SPEC.md` section 18 goes with them.
- [x] `git init`, check `.gitignore` covers `.env`, `.claude/settings.local.json`,
      `out/` and caches.
- [x] `LICENSE`: AGPL-3.0 (DECISIONS 2026-12-18).
- [x] `README.md` that leads with the story: the employee's voice to the business,
      with off-the-record, no guessed names, immediate injury alerts and no
      profiling of individuals enforced by code and tests. Then the demo pair from
      M4, the quick start, and "what you need to run it for a real business".
- [x] `CONTRIBUTING.md`: the hard rules and guardrails from `CLAUDE.md`, how to run
      checks, how to add a profile.
- [x] CI: one GitHub Actions workflow running `make lint` and `make test`.

**Accept:** On a clean clone with only `ANTHROPIC_API_KEY` set:
`make up && make migrate && make seed && make simulate` ends with a capture, and
the digest skill produces a digest. `grep -ri` for the maintainer's name, email
and pricing finds nothing. CI is green.

**Status (2026-12-18):** done locally, not yet committed or pushed. On a copy of exactly
the files git would track, with only `ANTHROPIC_API_KEY` set: `make up`, `make migrate`,
`make seed` and `make simulate` ended with `capture v1: 9 events, 2 new entity
candidates`, and the morning-digest skill produced a digest citing the call. In the
same copy, `make lint` was clean and `make test` gave 108 passed, 1 skipped. A
case-insensitive grep for the maintainer's name and email finds nothing. "pric" matches
only the license text, fictional dialogue and the `pricing` subtype. CI green is
unverified until the first push.
