# Architecture: `recap` v1

Synthesized on 2026-12-17 from four parallel design candidates (opus, fable, sonnet,
haiku), a cross-judge, and twelve decisions the maintainer made. This is the contract each
milestone builds against. If you deviate, update this file and add a line to
`docs/DECISIONS.md`. Do not leave the two disagreeing.

> **Direction change, 2026-12-18** (`DECISIONS.md`, "open-source direction"). The
> project is open source. Code owns call to record, the guardrails and the immediate
> alert. The digest, weekly patterns and owner questions are agent skills in `skills/`
> that read `recap export` (JSON Lines of current v1.0 records). There is no
> `digest.py`, `patterns.py` or `mcp_server.py`. M6 removed `SendDigest`, `FindPatterns`,
> `DIGEST_MODEL`, the `digests`, `pattern_findings` and `mcp_tokens` tables and the
> `pattern_facts` view (migration 0002). Where an older passage below (Synthesis decision, Tradeoffs)
> still mentions the template digest, SQL pattern rules or MCP, this note wins.

## Problem

Turn a Retell phone call into an immutable call row and a versioned capture, then
derive three products from captures: an alert, a morning digest, a weekly pattern
report, plus a read-only MCP surface. Several businesses share one Postgres. Most
rules in `CLAUDE.md` hold on day one and then erode by the tenth contributor. Examples:
every query is tenant-scoped, no names in logs, timestamps come from code, no patterns
by person, webhooks never do slow work.

Assume the next contributor is an agent that opens two files and copies the nearest
example. So the design question is where each rule lives, so that code that looks
right from one file is right. The answer: push each rule down to the lowest layer
that can enforce it. That layer is Postgres, a type, a missing column, or an import
test. Keep what is left small and flat.

## Usage (caller's view)

Operator:

```
make up && make migrate && make seed && make simulate
recap tenant create --profile limo_tours --name "Example Bourbon Tours" --timezone America/Kentucky/Louisville
recap roster import --tenant example-bourbon-tours --file roster.csv
recap retell sync --tenant example-bourbon-tours        # also re-pins the profile snapshot
recap export --tenant example-bourbon-tours --since 2026-12-17   # JSON Lines records
claude -p /morning-digest        # a skill in skills/ that reads the export; docs/SCHEDULING.md
```

To add a business on a new profile, add `profiles/construction_eod.yaml` and run
`recap tenant create --profile construction_eod ...`. No other file changes. M7 did
exactly this. The one code change was to `tenancy.seed`, which now seeds every
profile's `demo_seed` (DECISIONS, M7).

The event webhook, complete (`api.py`):

```python
@app.post("/retell/events", status_code=204)
def retell_events(body: VerifiedBody) -> None:  # only the signature dependency builds one
    event = retell.parse_event(body)  # wire JSON -> voice.CallEvent
    if event is None:  # ignored event kinds, or no call object
        return
    tenant = tenancy.by_agent(event.call.agent_id)  # SystemDb lookup, no cache
    if tenant is None:
        log.warning("webhook.unknown_agent", call_id=event.call.call_id)
        return
    with tenant_scope(tenant.id) as db:  # one transaction
        calls.record_event(db, event)  # dedupe + fill-once upsert + enqueue
```

A domain query has no tenant filter, because it cannot need one:

```python
def open_items(db: TenantDb, older_than_days: int | None = None) -> list[OpenItemRow]:
    return db.execute(select(v_open_items) ...).all()   # RLS scopes it
```

Extraction, the whole pipeline (`extract.run`):

```python
with tenant_scope(tid) as db:
    ctx = load_context(db, task.call_id)  # values only: utterances, E/O refs, profile
out = llm.structured(
    model=s.extraction_model, schema=ModelOutput, **build_prompt(ctx)
)  # no tx held
final = finalize(out, ctx)  # pure: all of spec 8.2 step 4
if final.recap_lines_empty_after_redaction:
    final = finalize(regenerate_masked(ctx, final), ctx)  # rare fallback, see 4
with tenant_scope(tid) as db:
    write_capture(db, ctx.call_id, to_record(final, ctx, provenance))
```

A test of the tricky logic needs no database, HTTP or model:

```python
final = finalize(ModelOutput.model_validate_json(saved), ctx_from_fixture())
assert final.dropped.off_record_events == 1
assert "Hollow Creek" in {c.heard_as for c in final.candidates}
```

## Shape

### Module map

The package is flat, with no `services/`, `repositories/` or `schemas/` layers. Each
table has one writer module. Any flow traces through at most three files:
`api -> calls -> queue`, `worker -> extract -> llm`, `cli -> export -> record`.

```
recap/
  settings.py    env -> frozen Settings; refuses prod + bypass                         M0
  log.py         JSON logs; API takes static event names + ID-shaped fields only         M0
  db.py          engine, ping, assert_rls_effective (M0); tenant_scope, system_scope,
                 TenantDb/SystemDb, tenant_rls_ddl (M1)                                  M0/M1
  api.py         create_app, /healthz (M0); signature dependency + webhooks (M2)
  worker.py      loop + heartbeat (M0); HANDLERS, run_one (M2); due(), tick (M5);
                 summarize (M7)                                                          M0+
  cli.py         Typer `recap`; one line per command into the owning module             M0+
  models.py      all tables (RLS, views and triggers are SQL in migration 0001)        M1
  profile.py     strict Profile, closed enums (EventType, SectionKey, Trigger), loader   M1
  tenancy.py     tenants, profile snapshot, cross-tenant lookups; offboard (M7)          M1
  roster.py      people, entities, jobs; Roster snapshot with E-refs; CSV import          M1
  voice.py       provider-neutral types: the adapter boundary                            M2
  retell.py      the only importer of the Retell SDK: verify, parse, sync, list/get      M2/M4/M5
  queue.py       Task union, enqueue / claim / complete / fail; failed (M7)              M2
  calls.py       precall(), record_event(); owns webhook_events + calls                  M2
  record.py      record contract v1.0 (Pydantic)                                         M3
  llm.py         the only importer of anthropic: structured(), text()                    M3
  extract.py     Model* types, finalize() and its pure parts, write_capture, run, rerun  M3
  notify.py      deliver() log|smtp; run_alert                                           M3
  export.py      current records, open items, candidates as JSON Lines; --no-caller;
                 --profile prints the pinned snapshot (M7)                               M6
  prompts/       extract.md
skills/          morning-digest, weekly-patterns, ask-the-records (agent skills)         M6
migrations/      Alembic; every create_table calls db.tenant_rls_ddl()
docker/initdb.sh creates the non-superuser `recap` role and database
```

M0 creates `pyproject.toml`, `uv.lock`, `Dockerfile`, `docker-compose.yml`,
`docker/initdb.sh`, `Makefile`, `.env.example`, `.gitignore`, `alembic.ini`,
`migrations/env.py` (no versions), `docs/DECISIONS.md`, and
`recap/{__init__,settings,log,db,api,worker,cli}.py`. It also creates
`tests/{test_settings,test_log,test_healthz,test_db_role,test_architecture}.py`.

### 1. Tenant scoping is a database fact

- Every table has `tenant_id uuid NOT NULL DEFAULT app_tenant_id()` and a FORCEd RLS
  policy:
  `USING (tenant_id = app_tenant_id() OR current_setting('app.scope', true) = 'system')`.
- `app_tenant_id()` is
  `nullif(current_setting('app.tenant_id', true), '')::uuid`.
- `db.tenant_scope(tid, read_only=False)` opens one transaction and runs
  `set_config('app.tenant_id', tid, true)`. The setting is transaction-local, so it
  is safe with a connection pool. It also binds `tenant_id` into the log context.
- Application code never writes or filters `tenant_id`. The column default stamps
  it, and `WITH CHECK` rejects a wrong one.
- A session opened outside a scope reads zero rows and cannot insert. It fails
  closed.
- Raw `text()` SQL, full-text search and bulk statements are scoped the same way.
- The second door is `db.system_scope()`. An AST test allows it in only two modules:
  `tenancy.py` (resolution, creation, the active-tenant list) and `queue.py` (claim).
- `TenantDb` and `SystemDb` are distinct `NewType`s, and pyright in `make lint`
  checks them.
- RLS is the guarantee. The types make the guarantee visible in signatures.
- RLS is skipped for superusers and `BYPASSRLS` roles. `assert_rls_effective()`
  makes api and worker refuse to start as either. `docker/initdb.sh` creates the
  plain `recap` role, and the app connects as that role and also owns the tables.
  `FORCE` covers the owner.
- An isolation test walks `Base.metadata` and fails for any table without
  `relrowsecurity` and `relforcerowsecurity`.
- `export` uses `tenant_scope(..., read_only=True)`, so the public read surface is
  read-only as a Postgres fact.

There are no per-table repository classes. They would be pass-through wrappers
around `select()`. Under RLS, the repository layer that CLAUDE.md asks for is
`TenantDb`. Named queries live in the module that owns the table.

### 2. Webhook path: one transaction, three statements

- `verified_body` is the single signature dependency. It reads the raw body, calls
  `retell.verify`, and returns `VerifiedBody` (a `bytes` subclass only it builds).
  The parsers accept nothing else.
- With `DEV_SKIP_SIGNATURE=1` and `APP_ENV=dev`, it skips the check. `Settings`
  refuses that combination in prod.
- `calls.record_event` runs three statements in the handler's transaction:
  - `INSERT webhook_events ... ON CONFLICT (event, call_id) DO NOTHING RETURNING id`.
    No row back means a duplicate, so it stops.
  - A fill-NULLs-only upsert of `calls`, written as
    `COALESCE(calls.col, EXCLUDED.col)`.
  - `queue.enqueue`.
- Store and enqueue commit together, so a crash replays cleanly on Retell's retry.
- Only `call_ended` and `call_analyzed` are parsed. `retell.parse_event` returns
  `None` for every other kind and for bodies without a call, so `transcript_updated`
  never writes a row.
- An unknown `agent_id` logs IDs, stores nothing, and returns 204 (decision 10).
- Postgres triggers make `webhook_events` reject UPDATE and DELETE. They also make
  `calls` raw columns reject a change to a non-NULL value. Fill-once stays allowed,
  so `call_ended` and `call_analyzed` commute.
- Nightly reconcile calls the same `record_event`, so there is one ingestion path.
- An import test keeps `api.py` and `calls.py` from importing `llm`, `extract`,
  `notify`, `digest` and `patterns`.
- Another test asserts every `/retell/*` route depends on `verified_body`.
- Inbound (`/retell/inbound`) is read-only (`tenant_scope(read_only=True)`) with a pure
  `build_reply`. Any exception after verification returns 200 with defaults.

### 3. The queue carries idempotency for everything downstream

- `Task` is a discriminated union: `Extract | Alert | Reconcile | Summary`.
- Each member derives its own `dedupe_key`:
  - `Extract`: `extract:{call_id}:v{version}`.
  - `Alert`: `alert:{call_id}`.
  - `Reconcile`: `reconcile:{for_date}`.
  - `Summary`: `summary:{for_date}`, where `for_date` is the tenant-local day before.
- The key is unique per `(tenant_id, dedupe_key)` and permanent. That one constraint
  gives one alert per call, one reconcile and one summary per local date across
  restarts and DST, and one extraction per call and version.
- `run_after` doubles as the lease. `claim()` sets `running` and
  `run_after = now() + 10 min` using `FOR UPDATE SKIP LOCKED`, so a dead worker's task
  reappears with no reaper.
- Alerts sort first.
- Retries back off up to 5 attempts, then the task stays `failed`. `recap queue failed`
  lists those jobs across tenants (`queue.failed`, a `system_scope` read). It shows the
  dedupe key and the exception type, never a message.
- `worker.HANDLERS` maps every `Task` member to one handler. A test asserts the key
  set equals the union's members, and the worker refuses to start otherwise.
- The scheduler is a pure `due(now_utc, tenant) -> list[Task]` with no state. It
  re-offers every minute, and the key turns repeats into no-ops.

### 4. Extraction: two type families, one pure function

- `Model*` types are untrusted and set `extra="forbid"`. They have no timestamp field,
  so "timestamps come from code" holds because there is nowhere to put one.
- The model never sees a UUID (decision 2). The roster is shown as
  `E1 stop: Copper Run Distillery (aka Copper Run)` and open items as `O1: ...`.
  `ModelEntity.ref` is `str | None`. A made-up ref is a missing dict key, so it becomes
  an `entity_candidates` row. A ref whose kind does not match is treated the same way.
- `record.*` types are trusted and form the v1.0 contract. Only `finalize` builds
  them.
- `EntityRef` validates `resolved == (entity_id is not None)` and has two
  constructors, `to_roster` and `unresolved`. There is no way to express a guessed
  name.
- The recap arrives as cited lines: `list[RecapLine(text, utterances)]` (decision 3).
  `finalize` drops each line or event that cites an off-the-record utterance. Names
  heard only in off-record utterances never become candidates.
- If dropping lines leaves the recap empty, `regenerate_masked` makes one more call,
  on a transcript where the off-record utterances read
  `[left out at caller's request]`. The model never sees that text.

Pure functions, all in `extract.py`:

| Function | Type |
| --- | --- |
| `number_utterances` | `Sequence[Utterance] -> dict[int, Utterance]` (numbering defined once) |
| `evidence_for` | `(tuple[int, ...], utterances) -> Evidence` (drops bad numbers; seconds from word timings) |
| `resolve_entity` | `(ModelEntity, refs) -> EntityRef` (`finalize` drops unknown kinds first) |
| `off_record_numbers` | `(ranges, utterances) -> frozenset[int]` |
| `report_date` | `(datetime, ZoneInfo) -> date` |
| `finalize` | `(ModelOutput, Context) -> Finalized` (total: drops and counts, never raises) |
| `to_record` | `(Finalized, Context, Provenance, new_id) -> record.Record` |
| `build_prompt` | `Context -> Prompt` (renders `prompts/extract.md`, returns `prompt_sha`) |

- An event with no valid evidence is kept, with `confidence` capped at 0.5.
- `extraction_version` is a per-call counter (decision 4). The first run is 1, and
  `recap extract rerun` enqueues `current + 1`.
- `write_capture` flips the old capture to `is_current = false`, then inserts the new
  one with `is_current = true` and `supersedes_id` set, in one transaction. That order
  is required: a partial unique index allows one current capture per call.
- `capture_events` and `event_entities` are projections of `captures.record`. They
  are written in the same transaction and never edited.
- Open-item status and candidate mention counts are views over current captures
  (decision 5):
  - `v_open_items`: an item is open while its opening capture is current and no
    current capture closes it. A capture closes an item by listing the item's UUID
    (as a string) in `record.open_items.closed`. M3's `record.py` must keep that path.
  - `v_entity_candidates` counts current unresolved mentions.
- Re-extraction needs no repair code, because a superseded capture stops counting.
- An injury event enqueues `Alert(call_id)`. That is the same key the webhook uses for
  `incident_reported`, so the alert is sent once.
- Alerting goes through `profile.is_alerting(event)`, never a hardcoded string.

### 5. Profiles: data, pinned per tenant

- Open vocabulary is YAML data: entity kinds, subtypes, coverage keys, post-call
  fields, alert rules, section order and agent tuning. Code only compares values
  against the profile.
- Closed vocabulary is enums in `profile.py`: `EventType`, `SectionKey` and
  `Trigger`. A YAML that needs a new value fails validation, rather than half-working.
- `test_no_profile_vocabulary_in_code` fails if any profile's kind, subtype or
  coverage key appears as a string constant in the package.
- Profile tests are parametrized over `profiles/*.yaml`, so a new profile is tested
  by being added.
- To add a profile, copy an existing file to `profiles/<key>.yaml`, then change `key`,
  the vocabulary and the agent wording. Add a fictional `demo_seed` if you want a demo
  tenant, then run `make test`. A kind, subtype or coverage key that matches a string
  constant in code fails the vocabulary test. Rename it in the YAML (M7 used
  `site_conditions` and `machine`, because `safety` and `equipment` are event types).
- Pinning (decision 11): `tenants.profile` (jsonb) holds the validated profile
  snapshot. It is written by `tenant create` and refreshed only by `retell sync`,
  together with the Retell agent. Extraction, the digest and inbound read the
  snapshot, never the file. So the agent and extraction always agree, and no old
  YAML versions need to be kept.

### 6. Guardrails as structure

- **No per-person patterns.** The patterns skill reads `recap export --no-caller`,
  which drops the `caller` field and `record.speaker` from every line, and replaces any
  roster person's full or first name in free text with `[staff]` (recaps say "Dana
  drove ..."). A test proves the output carries no caller name, role or person ID. The
  skill also refuses an export with caller fields, and forbids findings about a person.
- **Export line shapes** (`recap/export.py`). Records:
  `{call_id, report_date, caller: {first_name, role} | null, record}`, where `record` is
  the stored v1.0 record. Open items:
  `{item_id, text, subject: {kind, name} | null, opened_on, age_days, call_id, caller}`.
  Candidates: `{candidate_id, kind, heard_as, status, mention_count, first_report_date,
  first_call_id}`. `--no-caller` removes `caller` and `speaker`. `--profile` prints the
  tenant's pinned profile snapshot as one JSON object, so a skill sees the vocabulary
  and section order the records were made under.
- **Offboarding is one transaction.** `tenancy.offboard(tid)` deletes every row the
  tenant owns, the tenant row last. `calls` and `webhook_events` reject DELETE, so it
  switches their user triggers off and back on inside that same transaction, as their
  owner. No other session sees them off. The test fixtures use the same function.
- **No PII in logs.** The API is `log.info(event, **fields)`:
  - `event` is a static dotted name.
  - Field values must be IDs, numbers, bools, dates or ID-shaped strings. Anything
    else becomes `[redacted]`.
  - Exceptions log the type and frames, never the message, because psycopg puts row
    values in error detail.
  - An AST test bans `print` and bare `logging` calls outside `log.py` and `cli.py`.
- **Agents read records, not transcripts.** `recap export` emits current v1.0
  records only. Off-the-record lines were already dropped by `finalize`, superseded
  captures are excluded, and there is no transcript field to leak.
- **One voice boundary.** Shared types live in `voice.py`. Only `retell.py` imports
  `retell`. There is no Protocol with a single implementation.
- **No audio in the app** (decision 9). The transcript comes from Retell. Recordings
  stay in Retell, so there is no download, no retention job and no audio volume.

### Interface depth

A contributor learns six names: `tenant_scope`, `queue.enqueue`, `Task`,
`record.Record`, `Profile`, `log.info`. Behind them sit RLS policies and the role
check, transaction lifetime, lease and backoff, dedupe, every post-processing rule,
and log redaction. SQLAlchemy `select()` stays exposed in domain modules on purpose.
Once the tenant filter is gone, hiding it buys nothing.

## Synthesis decision

The base is **fable**, chosen independently by the orchestrator and by a
fable-family cross-judge, which scored it 30 against 25, 22 and 14. It is the only
candidate where tenancy fails closed: a scopeless session sees nothing, and a
superuser role refuses to start. It already carried decisions 3 and 4, its invariants
ship as M0 tests, and its gaps were leaf-level.

Grafts:

- **opus:** the E1/O1 refs (`build_input`, `ModelEntity.ref`). Also
  `v_open_items` and `v_entity_candidates`, which replace fable's hand-repaired
  `closed_on`. Also the template-only digest and `Rule(name, sql)` patterns.
- **sonnet:** raw-immutability triggers, and the test that every `/retell` route
  depends on the signature.
- **haiku:** profile pinning, reworked as a snapshot on the tenant row rather than a
  `(key, version)` file lookup. Also the worker refusing to start when a task lacks a
  handler.

Removed from fable: the digest lead model call, all audio paths, the 60-second
tenant cache (a paused tenant would lag), and storing ignored event kinds. Not taken:
sonnet's ban on `sqlalchemy.text` (conflicts with SQL patterns), sonnet and haiku's
always-rerun off-record pass, and haiku's app-only tenancy.

## Tradeoffs accepted

- We accept a Postgres-only test suite and a dedicated non-superuser role, in exchange
  for isolation that no query can bypass.
- We accept that foreign keys do not include `tenant_id`, because RI checks bypass
  RLS, in exchange for a simpler schema. Foreign IDs come only from the model, and
  `resolve_entity` validates them against tenant-scoped data.
- We accept sync SQLAlchemy and sync handlers in exchange for one database style
  across api, worker and CLI.
- We accept at-least-once email in exchange for no outbox table. A duplicate injury
  alert beats a missing one.
- We accept one no-op insert per tenant per task per minute in exchange for a
  stateless scheduler.
- We accept utterance-granular off-the-record removal in exchange for a rule code can
  apply exactly. A recap made of cited lines reads slightly more like a list than
  free prose.
- We accept a plainer, template digest in exchange for zero cost, zero hallucination
  and exact tests.
- We accept queue rows kept forever, for dedupe, until a prune is decided.

## Alternatives considered

- **A repository class per aggregate, each method taking `tenant_id`.** The interface
  is wide and shallow, every new query is a fresh chance to omit the filter, and raw
  SQL and full-text search sit outside it.
- **An ORM-level filter (`with_loader_criteria` in `do_orm_execute`).** It misses
  `text()`, Core bulk statements and views, and fails open when the hook is not
  registered.
- **Schema or database per tenant.** Alembic migrations would fan out per tenant.
  This is too heavy for "one stack, several businesses".
- **A webhook that stores only the raw event, with a worker that upserts `calls`.**
  `calls` would lag, and the M2 check ("simulate leaves one calls row") would depend
  on the worker.
- **Claim, run and complete in one transaction.** This holds a transaction across a
  30-second model call.
- **Staged pipeline modules (`load`, `validate`, `postprocess`, `save`).** This is
  temporal decomposition: four files sharing one representation.

## Implementation reconciliation

- **M0** uses the module map as written. `make test` runs pytest in the api image
  against the compose database. `make lint` runs ruff and pyright through `uv` on
  the host.
- **M1** follows section 1, with these details:
  - `tenants.tenant_id` is a generated column equal to `id`, so the one policy from
    `tenant_rls_ddl` covers `tenants` too. A tenant scope sees only its own tenant row.
  - The views, `app_tenant_id()` and the triggers are SQL in
    `migrations/versions/0001_initial_schema.py`, not in `models.py`. Views use
    `security_invoker`, so the underlying tables' RLS applies to them.
  - The `calls` trigger is generic: every column except `status` is fill-once, and
    DELETE is rejected. `webhook_events` rejects UPDATE and DELETE.
  - Seed data: each profile's `demo_seed` gives one demo tenant (since M7: Example Bourbon
    Tours on `limo_tours`, Example Ridgeline Builders on `construction_eod`). The second
    `limo_tours` tenant comes from `fixtures/demo_second_tenant.yaml`.
  - `roster.py` reads the tenant's entity kinds straight from the `tenants.profile`
    snapshot, because importing `profile` from it would create an import cycle
    (`profile` uses roster's row types for `demo_seed`).

- **M2** follows sections 2 and 3, with these details (all are in `DECISIONS.md`):
  - `VerifiedBody` is defined in `voice.py` so `retell.py` can take one without an
    import cycle. Only `api.verified_body` constructs it.
  - `tenancy.by_number(to_number)` sits next to `by_agent`, and both return active
    tenants only.
  - `calls.precall` loads plain values into a `Precall`, and the pure
    `calls.build_reply` turns them into a `voice.InboundReply`. `retell.inbound_response`
    writes the wire JSON.
  - Every `HANDLERS` entry is a placeholder that raises `NotImplementedError` until its
    milestone lands, so jobs stay queued instead of being marked done.
  - The worker loop logs and survives a failed claim.

- **M3** follows section 4, with these details (all are in `DECISIONS.md`):
  - `write_capture(db, call_id, record)` flips the old capture, inserts the new one with
    `supersedes` filled in, then writes `capture_events`, `event_entities`, `open_items` and
    `entity_candidates`. `run` enqueues `Alert` in the same transaction.
  - `regenerate_masked` reuses `prompts/extract.md` on a masked transcript. There is no
    `prompts/recap_masked.md`.
  - `llm.text()` is left for M7, its first caller.
  - `profile.is_alerting(type, subtype)` takes values, not an event.
  - `recap simulate call` waits for the capture and prints a one-line summary.

- **M4** (details in `DECISIONS.md`):
  - `retell.desired(profile, business_name, public_base_url, voice_id) -> Desired` is pure:
    three dicts of SDK keyword arguments (`llm`, `agent`, `phone`). `retell.sync` applies
    them and returns `(llm_id, agent_id)`. With an agent ID it edits the latest draft, and
    first calls `agent.create_version` when the latest is published.
  - `tenancy.retell_sync` loads the tenant, calls Retell with no transaction open, then
    stores the IDs and re-pins the profile snapshot in one `tenant_scope`.
  - Numbers bind to the agent's `prod` tag. `publish` moves `staging`, `promote` copies
    `staging` to `prod`.

- **M5** (details in `DECISIONS.md`):
  - `worker.due(now_utc, tenancy.Active)` is pure. It offers `Reconcile(for_date)` from 03:00
    tenant-local, and only to a tenant with a Retell agent. `worker.tick` runs it every 60
    seconds over `tenancy.active()`.
  - `worker.reconcile` is the handler: `retell.ended_call_ids` (36 hours, every page), then
    `calls.unanalyzed`, then `retell.fetch_analyzed` and `calls.record_event` per call.
    "Missing" means no stored `call_analyzed`, which is wider than spec 5.5's "missing from
    `calls`".

- **M7** (details in `DECISIONS.md`):
  - `profiles/construction_eod.yaml` is the second profile. It needs no code. Its
    vocabulary joins `test_no_profile_vocabulary_in_code` on its own.
  - `due` also offers `Summary(for_date=yesterday)` from 04:00 tenant-local to every
    active tenant, agent or not. `worker.summarize` logs one `tenant.daily_summary` line
    of counts: calls, captures, events, alerts, open items, failed jobs.
  - `recap queue failed`, `recap tenant offboard`, and `recap export --profile`.

## Open questions and risks

- Coolify: the app's own Compose file runs Postgres, so `docker/initdb.sh` creates the
  plain `recap` role. Coolify turns a repo-relative bind mount with no `content:` key
  into a directory, so the script may not run there. `docs/RUNBOOK.md` checks for the
  role after the first deploy and creates it by hand if it is missing. The startup check
  refuses a superuser either way.
- Should an exact, case-insensitive alias match count as resolved when the model
  returned no ref? This design says no: only a valid model ref resolves.
- Retell `[check]` items for spec 5.1 to 5.3 were confirmed in M2, 5.4 in M4 and 5.5 in
  M5. Each is recorded in `DECISIONS.md`.
- The digest and ask-the-records skills see caller first names, because every item
  keeps who said it. Only the patterns skill is barred from them, by `--no-caller`.
- Skills run outside the app, so their rules are prompt rules. Code guarantees only
  what the export contains.

## Next implementation step

M8: the open-source launch (`docs/TASKS.md`).
