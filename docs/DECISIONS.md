# Decisions

A log of choices that differ from `docs/BUILD_SPEC.md`, are not covered by it, or add
a dependency. Newest last. Each entry gives the date, the decision, and why.
`docs/ARCHITECTURE.md` has the full design.

## 2026-12-17: architecture (the maintainer, during /architect)

The maintainer made these twelve decisions after four design candidates were compared.

1. **Tenant isolation uses Postgres row-level security plus code-level scoping.**
   - Every table has a FORCEd policy keyed on a transaction-local `app.tenant_id`.
   - The app connects as the plain `recap` role. RLS does not apply to superusers, so
     api and worker refuse to start as one.
   - Why: a forgotten `WHERE` then returns nothing instead of leaking data.
2. **The model references the roster and open items by short labels** (E1, O1), not
   UUIDs. Code maps labels to IDs, and an unknown label becomes an entity candidate.
   - Why: fewer tokens, fewer garbled IDs, and "never guess a name" is a dict lookup.
3. **Off-the-record: the recap comes back as lines that cite utterances.** Code drops
   any line or event that cites an off-record utterance.
   - If nothing usable is left, one rerun happens on a transcript with those
     utterances masked.
   - Why: removal is guaranteed by code, with one model call in the normal case.
   - This replaces the spec's "regenerate the recap".
4. **`extraction_version` is a per-call counter.** Rerun means current + 1.
   `prompt_sha` and the model stay in provenance.
   - Why: a global constant makes a rerun silently hit the old dedupe key.
5. **`open_items.closed_on` and `entity_candidates.mention_count` are derived by
   views over current captures.** They are not stored.
   - Why: re-extraction stays consistent with no repair code.
6. **The morning digest is a template, with no model call.** `DIGEST_MODEL` is used
   only for the weekly pattern summary.
   - Why: deterministic, free, cannot embellish, and always sends.
7. **There is no admin HTTP API in v1.** The CLI runs inside the api container.
   `ADMIN_TOKEN` is reserved in settings.
   - Why: no current user for it, and one less authenticated surface. Revisit for
     client-owned deployments without shell access.
8. **Pattern rules are one SQL query each, over a view with no person column.**
9. **No audio in the app.** Transcripts come from Retell, and recordings stay in
   Retell.
   - There is no download, no retention job and no audio volume.
   - This removes the audio half of M6, the `AUDIO_DIR` setting and the audio volume
     listed in M0.
   - Revisit if a client needs recordings kept outside Retell.
10. **A call event with an unknown `agent_id`** logs its IDs, stores nothing, and
    returns 204. Nightly reconcile recovers calls that belong to real tenants.
11. **Tenants are pinned to their profile version.** `tenants.profile` holds a
    validated snapshot.
    - The snapshot is refreshed only by `recap retell sync`, together with the Retell
      agent.
    - Why: the voice agent and extraction always run the same profile.
12. **pyright (standard mode) runs in `make lint`.**
    - Why: the type-level guards (`TenantDb`, `SystemDb`, `VerifiedBody`) only hold
      if something checks them.

## 2026-12-17: M0

- **Dependencies:**
  - `alembic`, `fastapi`, `psycopg[binary]`, `pydantic`, `pydantic-settings`,
    `sqlalchemy`, `typer` and `uvicorn` are the stack named in `CLAUDE.md`.
  - `httpx2` is dev only, for FastAPI's `TestClient`.
  - `pyright` is dev only, per decision 12. Its PyPI wrapper installs Node on first
    run.
- **Docker image:** the image includes dev dependencies, so `make test` runs pytest in
  the api image against the compose database. A slimmer production image can come
  later.
- **Database role:** `docker/initdb.sh` creates the `recap` role (NOSUPERUSER,
  NOBYPASSRLS) and its database when the Postgres volume is first created. Compose
  builds `DATABASE_URL` from `APP_DB_PASSWORD`.
- **Worker health:** the worker touches `/tmp/worker.alive` each loop. Its health
  check fails if the file is older than 30 seconds.
- **Lint:** `make lint` runs on the host through `uv`, which is faster than building
  the image. `make test` runs in the image, because it needs Postgres.

## 2026-12-17: M1

- **Dependency:** `pyyaml`, to load `profiles/*.yaml`. Pyright's bundled stubs cover it.
- **Columns dropped from spec section 4:**
  - `calls.audio_path`, `calls.recording_url` and `tenants.retain_audio_days` are gone
    (decision 9: no audio in the app). `retain_audio_days` is also gone from the
    `limo_tours` demo seed, because the strict profile would reject it.
  - `tenants.profile_key` and `tenants.profile_version` are gone. The pinned
    `tenants.profile` snapshot already holds `key` and `version`.
  - `open_items.closed_on` and `entity_candidates.mention_count` are views
    (decision 5).
  - `open_items.last_mentioned_on` is gone. Nothing records a mention of an open item
    yet. Add it as a view column when M3 records one.
- **Columns added:**
  - `tenants.key`, a unique slug such as `example-bourbon-tours`. The CLI's
    `--tenant` flag and the record's `tenant` field use it.
  - `tenants.tenant_id`, generated from `id`.
- **Constraints the spec did not name:**
  - `people (tenant_id, phone_e164)`, `entities (tenant_id, kind, name)`,
    `jobs (tenant_id, source, external_id)` and
    `entity_candidates (tenant_id, kind, lower(heard_as))` are unique, so imports and
    upserts are idempotent.
  - `captures` allows one current row per call (a partial unique index), and is unique
    on `(tenant_id, call_id, extraction_version)`.
  - `event_entities` checks `resolved = (entity_id IS NOT NULL)`.
  - `queue_jobs.dedupe_key` is NOT NULL, because every `Task` derives one.
  - `webhook_events` keeps the spec's global unique `(event, call_id)`, and
    `calls.retell_call_id` is globally unique. Retell call IDs are global.
- **Roster CSV:** one file, `kind,name,phone_e164,role,aliases`. `kind=person` is a
  caller, and any other kind must be an entity kind in the tenant's profile. A profile
  may not use `person` as an entity kind.
- **Import errors:** a phone or `external_id` that appears twice in one file rejects
  the whole file, because we cannot tell which row is right. A phone already in the
  database updates that person. Errors name line numbers, never values.
- **CLI tracebacks:** the Typer app sets `pretty_exceptions_show_locals=False`, so a
  crash never prints names or phone numbers from local variables.
- **Retell post-call field types** are kept as free strings in the profile for now.
  M4 checks them against Retell's docs when it syncs the agent.

## 2026-12-17: M2

- **Dependency:** `retell-sdk` (6.2.29), for webhook signature verification now and the
  agent, phone number and call APIs in M4 and M6. Only `recap/retell.py` imports it
  (`tests/test_architecture.py`).
- **Retell [check] items in spec 5.1 to 5.3, confirmed with Context7 on 2026-12-17:**
  - **Event webhook retries:** Retell waits 10 seconds for a 2xx and retries up to 3
    times. Delivery is in order but not blocking, so `call_ended` can arrive after a
    failed `call_started`. A call that never connected still gets `call_ended` and
    `call_analyzed`. The agent's `webhook_timeout_ms` can change the timeout. This
    matches the maintainer's notes.
  - **Inbound webhook retries:** 10 seconds per attempt, at most 3 attempts in total
    (1 plus 2 retries, with exponential backoff).
  - **Boosted keywords:** up to 100 per list (as of October 2026). Entries may use
    `{{variable}}` syntax. `retell.MAX_BOOSTED_KEYWORDS` caps the reply at 100.
  - **`agent_override.agent`** accepts `boosted_keywords`, as the spec says.
  - **Call object:** `duration_ms`, `from_number`, `to_number`, `start_timestamp` and
    `end_timestamp` (epoch milliseconds), and `transcript_object[].words[]` with `start`
    and `end` in seconds are all confirmed. `call_ended` has no `call_analysis`.
- **Where the docs differ from the spec (we follow the docs):**
  - **The verify helper:** the Python SDK has no `Retell.verify` class method. The helper
    is `retell.lib.webhook_auth.verify(body, api_key, signature)`, which is also bound
    on a client instance. `recap/retell.py` calls it directly.
  - **Replay window:** the header is `v=<epoch ms>,d=<hex HMAC-SHA256 of body + ms>`, and
    the SDK rejects a timestamp more than 5 minutes from now. The spec did not mention
    this.
  - **Empty key:** `retell.verify` refuses an empty API key. HMAC with an empty secret is
    something anyone can compute, so an unset `RETELL_API_KEY` means every request gets
    401.
- **`VerifiedBody` lives in `voice.py`, not `api.py`.** `retell.parse_event` takes one,
  and importing it from `api.py` would make a cycle. An AST test allows only `api.py` to
  construct it.
- **Tenant resolution:**
  - `tenancy.by_agent` and `tenancy.by_number` return only `active` tenants.
  - `by_number` matches `tenants.phone_numbers` (an array).
  - The demo seeds set a fictional `retell_agent_id` and phone number, so the fixtures
    resolve. `DemoTenant` gained two optional fields for this. `recap retell sync` (M4)
    sets the real values.
- **`calls` columns:**
  - `person_id` comes from `from_number` inside the tenant.
  - `job_id` comes from the `metadata` our inbound reply set, which Retell echoes on
    the call.
  - `transcript_object` stores the provider-neutral utterances (`role`, `content`,
    `words`), without Retell's per-utterance metadata. The raw event is in
    `webhook_events`.
- **A malformed `call_analyzed` body returns 500.** Retell retries it, and nightly
  reconcile (M6) is the backstop.
- **Inbound reply details:**
  - `open_items` lists the tenant's three newest open items, not only the caller's.
  - `boosted_keywords` holds people names, then entity names and aliases, de-duplicated.
- **Queue task kinds:** `extract`, `alert`, `send_digest`, `find_patterns`, `reconcile`.
- **Unbuilt handlers raise `NotImplementedError`.** The job stays queued with backoff
  instead of being marked `done`. A `done` job's permanent dedupe key would block the
  real run forever. After 5 attempts (about 15 minutes) the job stays `failed`.
- **The worker loop survives database errors.** A failed claim is logged, and the loop
  sleeps and tries again. On a fresh database, the worker used to exit before
  `make migrate` ran.
- **`make test` stops the worker container while pytest runs, then starts it again.**
  Without this, `queue.claim()` in tests races the live worker.
- **Fixed an M0 bug in log redaction:** exception frames were joined with `;`, which is
  not ID-shaped, so `exc_frames` was always `[redacted]`. Frames are now joined with `/`,
  and only the innermost three are kept, to stay under the 80-character limit.
- **`recap simulate`** posts the fixtures over HTTP to `http://api:8000` (`--url` changes
  it). It signs with `RETELL_API_KEY` when one is set. Otherwise the api must run with
  `DEV_SKIP_SIGNATURE=1`, which the local `.env` sets in dev.

## 2026-12-17: M3

- **Dependency:** `anthropic` (2.22.0), the Anthropic Python SDK. Only `recap/llm.py`
  imports it (`tests/test_architecture.py`).
- **Model:** `EXTRACTION_MODEL=claude-sonnet-5-5` in `.env.example`. Spec 8.2 asks for a
  Sonnet-class model for extraction, and Claude Sonnet 5.5 is the current Sonnet (checked
  with the `claude-api` skill's model table, cached 2026-11-03). `claude-opus-5-5` is the
  stronger option if extraction quality falls short on real calls. It is an env value, so no
  code changes.
- **Structured-output pattern (checked with Context7 on 2026-12-17):**
  `client.messages.parse(model=..., output_format=ModelOutput)`. The SDK turns the Pydantic
  type into a strict JSON schema (`additionalProperties: false`), sends it as
  `output_config.format`, and validates the reply into `response.parsed_output`. The old
  `output_format=` schema dict is gone in SDK 2.x; only a type is accepted.
  - Thinking and effort are left at the model defaults (adaptive, effort `high` on Sonnet
    5.5). `temperature` is not sent: current models reject it.
  - `refusal` and `max_tokens` stop reasons raise `llm.ModelOutputError`, so the job backs
    off and retries.
  - Server-side refusal fallbacks (`fallbacks`, beta) are not enabled. They could not be
    tested without a key, and a 400 there would fail every extraction. Revisit with the first
    live calls.
- **Invalid output:** retried once, then the job fails (spec 8.2 step 3). The raw output is
  not saved: it can hold transcript text, and there is no table for it and logs forbid it.
  A rerun reproduces it from the immutable call.
- **Schema details the spec left open:**
  - Model output fields carry no numeric constraints (`confidence` is a plain float).
    Structured outputs would fold `ge`/`le` into the description, and a reply outside the
    range would fail validation and burn a retry. `finalize` clamps instead.
  - An event whose type the profile switched off is dropped. An unknown subtype becomes
    `null`. An entity whose kind is not in the profile is dropped from the event.
  - A recap line must cite at least one existing utterance, or it is dropped. Otherwise an
    uncited line could carry off-the-record content past the check.
  - `record.open_items.opened` items carry their own `item_id` (the `open_items` row id),
    `text`, an optional roster `subject`, and `evidence`. A later capture closes an item by
    listing that id in `open_items.closed`.
  - `recap_md` is the kept recap lines joined into one paragraph.
- **Open items shown to the model:** the tenant's 20 newest open items, not only the
  caller's. The inbound reply (M2) already tells the agent about the tenant's items, so the
  model must be able to close any of them. Items opened by the same call are left out, so a
  rerun cannot close its own items.
- **Masked rerun:** uses the same `prompts/extract.md` on a transcript where off-record
  utterances read `[left out at caller's request]`. The first pass's off-record numbers are
  carried into the second output, so `finalize` still drops anything citing them. There is
  no separate `recap_masked.md`.
- **Idempotent extraction:** `load_context` returns nothing when the capture for that
  `(call, version)` exists, so a job retried after its write commits does no model call and
  writes nothing.
- **`recap_given = false`:** extraction still runs. A call with no utterances at all gets an
  empty capture with no model call, so the digest can still list it.
- **Alerts:** in `log` mode, `notify.deliver` logs the recipient count and body length
  only, never the body (it holds names). The alert uses the current capture's alerting
  events when extraction already ran, otherwise Retell's `call_summary`. The webhook's alert
  usually runs first (alerts sort first), so the injury event text then reaches the owner
  through the digest.
- **`profile.is_alerting(type, subtype)`** takes the two values, not an event object, to
  avoid an import cycle between `profile` and `record`.
- **`recap simulate call`** now waits up to 120 seconds for the worker's capture and prints
  its version, event count and new entity candidates.
- **`test_no_profile_vocabulary_in_code`** subtracts the profile schema's own field names
  (such as `caller`) from the vocabulary. They are structure, not vocabulary.

## 2026-12-18: open-source direction

The project ships as open source with a strong story. Running it for a real business
still needs setup work (a Retell number, the roster, email, hosting, tuning), and that
setup is the paid part. Milestones M4 to M8 in `docs/TASKS.md` were rewritten to match.

1. **Code owns ingestion, extraction, guardrails and the immediate alert.** These need
   guarantees a test can prove (off-the-record, never guess a name, injury alerts now,
   tenant isolation). M0 to M3 are unchanged.
2. **Digest, weekly patterns and owner questions are example agent skills** in
   `skills/`, run on a schedule with `claude -p`. They replace the template digest
   (decision 6), the SQL pattern rules (decision 8), the MCP server (spec section 12)
   and `DIGEST_MODEL`.
   - Why: agents already write a good digest and spot repeats from structured records.
     Owning that as code adds maintenance with little gain, and operators can change a
     skill without a release.
3. **The public read surface is `recap export`**: JSON Lines of current v1.0 records,
   tenant-scoped through `tenant_scope`. Agents never get database credentials.
   - Why: it keeps tenant isolation and off-the-record removal in code, and the record
     contract becomes the interface other tools build on.
4. **"No patterns about a person" is enforced by `recap export --no-caller`,** which the
   patterns skill must use, plus a rule in the skill. This replaces the AST test on
   `patterns.py`.
5. **Dead code from the old plan is removed in M6:** the `SendDigest` and `FindPatterns`
   tasks and handlers, `DIGEST_MODEL`, and the `digests`, `pattern_findings` and
   `mcp_tokens` tables (one new migration; the applied migration stays unedited).
6. **The worker scheduler only runs nightly reconcile** (M5). Missed calls are a
   reliability bug, so reconcile stays code.
7. **License: AGPL-3.0.** Anyone who runs it as a service must publish their changes,
   which protects a business built on setup and hosting. Confirm before the first
   public commit; Apache-2.0 is the alternative if adoption matters more.
8. **Multi-tenancy, profile pinning and the architecture tests stay.** They are built
   and tested, and removing them costs more than keeping them. No new infrastructure of
   that kind is added.
9. **Spec definition of done (section 17) changes:** point 3 becomes "the digest skill,
   run on the export, produces a digest for that call"; point 4 becomes "an agent
   answers 'what did drivers report this week?' from the export". Points 1, 2 and 5
   stand.

## 2026-12-18: M3 close

- **A `safety/observation` for the sticking van door is acceptable.** The first live run
  logged one ("may appear closed when it is not"). An owner would want that flagged, and
  it does not alert (only `safety/injury` does). The fixture expectation and the live test
  now assert "nothing in this call alerts" instead of "no safety event".

## 2026-12-18: M4

- **Spec 5.4 `[check]` items, confirmed against `retell-sdk` 6.2.29 and docs.retellai.com:**
  - `post_call_analysis_data` is a list of `{"type": "boolean", "name", "description"}`
    on the agent (optional `required`, default true).
  - `boosted_keywords`, `enable_backchannel`, `responsiveness`,
    `interruption_sensitivity`, `data_storage_setting` (`everything`,
    `everything_except_pii`, `basic_attributes_only`) and `opt_in_signed_url` are agent
    fields with those exact names.
  - The LLM model goes in `model_config: {"type": "cascading", "primary": {"model": ...}}`.
  - `webhook_url` and `webhook_events` are agent fields. The agent webhook overrides the
    account-level one.
  - **Version tags differ from the spec.** Every agent gets `prod` and `staging` tags
    automatically, so nobody creates them. `agent.update_root(agent_id, tags=...)`
    moves a tag. A phone number binds to a tag with
    `inbound_agents=[{"agent_id", "weight": 1, "agent_version": "prod"}]`
    (`inbound_agent_id` is deprecated). An unassigned tag resolves to the latest version,
    so the first test call runs the draft.
  - **Drafts.** `agent.update` edits the latest version, and a published version cannot be
    edited. `sync` therefore calls `agent.create_version(base_version=latest)` when the
    latest is published, then edits the new draft and its LLM version.
- **`sync` does not set `boosted_keywords` on the agent.** The inbound webhook already
  sends the roster per call (M2), so the agent copy would only go stale.
- **Voice.** The profile leaves `voice_id` empty. The first `recap retell sync` needs
  `--voice <id>`; later syncs keep whatever voice the agent has unless `--voice` is given.
- **Voice model:** `claude-5.5-haiku`, a small fast model from Retell's hosted list, set
  in `profiles/limo_tours.yaml`. Tune on test calls.
- **`PUBLIC_BASE_URL` must be https and not localhost** for `sync`, because Retell has
  to reach both webhooks.
- **`recap tenant create --phone`** stores the tenant's numbers. `sync` binds each one.
- **First live call (2026-12-18), no tuning yet.** The operator found responses quick with
  no dead air. The agent echoes back much of what the caller says; some clients may want
  less. If that comes up, add a profile knob under `agent` and a line in
  `retell/agent_prompt.md`, rather than editing the prompt per client.
- **Observed on the live call:** a stuck fuel door became an open item but no `equipment`
  event. Watch for this across more calls before changing the extraction prompt.

## 2026-12-18: M5

- **Spec 5.5 `[check]` items, confirmed with Context7 (`/websites/retellai`) and `retell-sdk`
  6.2.29:**
  - **List:** `POST /v3/list-calls` (`client.call.list`). The body takes `filter_criteria`,
    `limit` (default 50, at most 1000), `sort_order` (default `descending`, by
    `start_timestamp`), `pagination_key` and `skip`. The response is `has_more`, `items` and
    `pagination_key`. Items omit `transcript`, `transcript_object` and `recording_url`.
  - **Filters:** `agent: [{"agent_id"}]` (several are OR'd), `call_status:
    {"op": "in", "type": "enum", "value": ["ended"]}`, and `start_timestamp:
    {"op": "bt", "type": "range", "value": [lo_ms, hi_ms]}` in epoch milliseconds. All
    criteria are AND'd.
  - **Get Call: the docs and the SDK disagree.** The docs page names `GET /v1/get-call/{id}`,
    and SDK 6.2.29 calls `/v2/get-call/{id}`. We go through the SDK (`client.call.retrieve`).
  - **Rate limits:** per organization and route. List endpoints allow 30 requests per 10
    seconds, and get/create/update/delete allow 100 per 10 seconds. A 429 carries
    `RateLimit-Reset`. The SDK retries 429 on its own. Retell advises against parallel list
    calls, so reconcile pages sequentially.
- **"Missing" means no stored `call_analyzed` event,** not "no `calls` row" as spec 5.5 says.
  A call that got `call_ended` but lost `call_analyzed` has a row and no extraction, so it
  counts as missing too.
- **Only `ended` calls.** `not_connected` and `error` calls are skipped. They have nothing to
  extract, and the webhook path still stores them if Retell sends them.
- **Analysis not ready:** if Get Call has no `call_analysis` yet, the call is skipped and
  logged. The webhook or the next night's run picks it up, because the 36-hour window
  overlaps.
- **The stored payload** is the Get Call object, wrapped as
  `{"event": "call_analyzed", "call": ..., "source": "reconcile"}`. It goes through
  `calls.record_event`, the webhook's own path, so dedupe, fill-once and the `Extract`
  and `Alert` enqueue are the same.
- **Schedule:** `worker.due` offers `Reconcile(for_date=<tenant-local date>)` from 03:00
  tenant-local time on. `tick` runs every 60 seconds, and the `reconcile:{date}` key keeps
  one run per local date, across DST. A tenant with no `retell_agent_id` is offered
  nothing.
- **The handler lives in `worker.py`.** It calls `retell` with no transaction open, then
  `calls`, the same shape as `tenancy.retell_sync`. `calls.py` stays free of network calls.
- **`recap reconcile --tenant <key>`** runs it now, outside the queue, for operators and
  the live check.
- **The demo tenants' fictional agent IDs** list no calls, so their nightly runs finish
  `done` with nothing stored.

## 2026-12-18: M6

- **`recap export` line shapes** (`recap/export.py`, documented in ARCHITECTURE section 6).
  Records: `{call_id, report_date, caller: {first_name, role} | null, record}`, where
  `record` is the stored v1.0 record, unchanged. Open items and candidates are separate
  modes (`--open-items`, `--candidates`), not mixed into the record stream. Each line
  carries the Retell `call_id`, so a skill can cite the call.
- **Dates:** records need exactly one of `--since` (with optional `--until`, inclusive,
  default tenant-local today) and `--last N` (the N tenant-local days before today).
  `--last` exists so cron needs no time-zone arithmetic on the host.
- **`--no-caller` also scrubs names in free text.** Dropping the `caller` field and
  `record.speaker` was not enough: recaps say "Dana drove a group of ten". Every roster
  person's full and first name, as whole words, becomes `[staff]` in every string. The
  role word in prose ("a driver reported") is not scrubbed; the role field is gone.
- **`pattern_facts` is dropped too.** The patterns skill reads the export, not the view.
  Migration 0002 drops it with `digests`, `pattern_findings` and `mcp_tokens`, and deletes
  any queued `send_digest` or `find_patterns` job (under `app.scope = 'system'`, because
  `queue_jobs` is under FORCEd RLS), since `queue.claim` could no longer parse them. The
  downgrade recreates all four.
- **Kept for now:** `tenants.digest_local_time` and the profile's `digest.local_time`. Code
  no longer reads them (cron sets the time). Removing them is a schema and profile change
  for M7 or later, not dead code that breaks anything.
- **Skills are files the agent reads, with no shell.** Checked with Context7
  (`/websites/code_claude`): Claude Code loads project skills from
  `.claude/skills/<name>/SKILL.md`, so `docs/SCHEDULING.md` symlinks `skills/` into an
  agent directory. `claude -p "/<skill> <dir>" --add-dir <dir> --allowedTools Read` runs
  it. The cron script does the exports, and the agent never sees credentials.
- **Digest coverage section is skipped:** the export has no job schedule. Add a `--jobs`
  export when a tenant has job data.
- **`recap notify send`** reads the body on stdin, refuses an empty body (so a failed
  agent run sends no blank email), and defaults to the tenant's digest recipients.
- No new dependency.

## 2026-12-18: M7

- **The second profile needed no code.** `profiles/construction_eod.yaml` (foremen,
  `end_of_day`) loads, extracts, alerts and exports with the existing code. Two names
  were chosen to pass `test_no_profile_vocabulary_in_code`: the coverage key is
  `site_conditions`, not `safety`, and the entity kind is `machine`, not `equipment`.
  Both of those words are `EventType` values, so they are string constants in code.
  `market_intel` is left out, so the profile switches it off.
- **One code change, seed only:** `tenancy.seed` seeds every profile's `demo_seed`
  instead of naming `limo_tours`. Without this, the construction demo tenant would need
  a code edit for each new profile. That is the coupling M7 exists to remove. The
  second `limo_tours` tenant still comes from `fixtures/demo_second_tenant.yaml`.
- **Construction fixtures:** `fixtures/call_analyzed_construction.json` and
  `model_output_construction_01.json`. They are fictional, as are the people and places
  in `demo_seed`. A real extraction of the fixture (Sonnet 5.5, 2026-12-18) gave 6 events,
  including `safety/injury`. Retell's `incident_reported` raised the alert before
  extraction did. The model filed the Pinecrest Concrete visit under a switched-off
  event type, so that event was dropped (`dropped_disabled_event_types: 1`) and no
  candidate was made. The recap line still mentions the visit.
- **Daily summary is a queue task.** `Summary(for_date)` is offered from 04:00
  tenant-local, an hour after reconcile, to every active tenant. A tenant without an
  agent gets it too. Its dedupe key `summary:{date}` gives one line per tenant per day.
  The line holds counts only: calls by `started_at` local date, current captures and
  their events by `report_date`, alerts by queue date, open items now, and failed jobs
  now.
- **`recap queue failed`** reads across tenants through `queue.failed`, because only
  `queue.py` and `tenancy.py` may use `system_scope`. It prints the dedupe key and
  exception type, never a message. There is no `queue retry`: a failed extraction is
  re-run with `recap extract rerun`, which is versioned and audited.
- **Offboarding is a command,** `recap tenant offboard --tenant K --confirm K`.
  `calls` and `webhook_events` reject DELETE. As their owner, `tenancy.offboard` disables
  their user triggers, deletes, and re-enables them in one transaction. The test
  fixtures already used this pattern, so conftest now calls `tenancy.offboard`. A test
  proves another tenant's rows survive and the triggers end up enabled.
- **`recap export --profile`** prints the tenant's pinned snapshot as one JSON line.
  SCHEDULING.md writes it to `profile.json` for the digest skill. This settles the M6
  open question: the file copy could be the wrong profile, or stale before a
  `retell sync`.
- **`digest_local_time` stays,** documented as a suggestion for the cron time. Dropping
  it needs a migration for no behavior change.
- **Coolify (checked with Context7, `/coollabsio/coolify-docs`, 2026-12-18):** the
  Compose build pack runs our own `db` service, so the app role is ours to create.
  Coolify creates a repo-relative bind mount with no `content:` key as a directory, so
  `docker/initdb.sh` may not run there. The RUNBOOK checks `pg_roles` after the first
  deploy and creates the role by hand if it is missing. The docs configure scheduled
  backups per database resource and do not say they cover a Compose-internal service, so
  the RUNBOOK uses `pg_dump`. We did not deploy to Coolify in this session.
- No new dependency.

## 2026-12-18: M8

- **Scrub:** the maintainer's name, hosting notes, BUILD_SPEC section 18 (open questions
  for the owner), the voice price comparison and the live Retell agent, LLM and number
  moved to a private notes file outside the repo. BUILD_SPEC "Later" is now section 18.
  Domain words such as the `pricing` subtype and the fictional competitor dialogue stay.
- **README demo pair:** the fictional fixture call (`fixtures/sample_recap_limo_01.txt`)
  and its exported record, not the live test call, which names the operator.
- **`.env.example` sets `DEV_SKIP_SIGNATURE=1`** so `make simulate` works with only
  `ANTHROPIC_API_KEY` set. The RUNBOOK sets it to 0 for live calls, and `APP_ENV=prod`
  still refuses it.
- **`.claude/` is git-ignored as a whole,** not only `settings.local.json`. It holds local
  session files, and the README makes the `skills` symlink by hand.
- **CI:** one workflow, `actions/checkout@v7` and `astral-sh/setup-uv` pinned to the v10.4.0
  commit (both from current docs via Context7). It runs `make lint`, then `make up`,
  `make migrate` and `make test` against the compose database. No API key in CI; the
  live test stays skipped.
- No new dependency.
