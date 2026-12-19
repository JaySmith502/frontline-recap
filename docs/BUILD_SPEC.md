# Build spec: Frontline Voice Recap v1

Written 2026-12-17 for a Claude Code build.

> Since 2026-12-18, sections 10 (digest), 11 (patterns), 12 (MCP) and points 3 and 4
> of section 17 are superseded by `docs/DECISIONS.md` "open-source direction": they
> become agent skills over `recap export`.

## 1. What we are building

Frontline staff at a small service business make a two to three minute phone
call after a job, or a five to eight minute call at the end of the day. A
friendly voice agent asks how it went and listens. The call becomes a record.
From those records the owner gets:

1. **A morning digest**: what happened yesterday, what needs a decision today,
   which follow-ups are owed.
2. **A weekly pattern report**: things mentioned repeatedly, open items that
   are aging, first mentions of something new.
3. **An MCP server** so the owner's own AI assistant can ask questions about
   what staff have reported.

The first profile is a bourbon tour limo company: drivers call after each tour.
The design must let a construction contractor or a retail location use the
same code with a different profile.

### Decisions already made

| Decision | Detail |
| --- | --- |
| Voice layer | Retell AI. It owns the phone line, transcription, turn-taking and voice. |
| Language | Python |
| Deployment | Docker Compose. One stack per deployment. |
| Hosting | Managed first (one operator runs one stack for several businesses). Client-owned later (the same stack in a client's environment with their own Retell workspace). |
| First profile | Bourbon tour limo company |
| Storage | PostgreSQL. No graph database in v1. |

### Not in v1

Web UI, booking-system integrations, SMS nudges, outbound calls, other voice
providers, per-person analytics of any kind.

## 2. Architecture

```
caller ──phone──> Retell AI ──(1) inbound webhook──> api  ──> Postgres
                      │                                ▲
                      └──(2) call event webhooks───────┘
                                                       │
                              worker <── job queue ────┘
                                │
                                ├─ extraction (Anthropic API)
                                ├─ alerts
                                ├─ morning digest
                                ├─ weekly patterns
                                └─ nightly reconcile (Retell API)

owner's AI assistant ──MCP over HTTP──> api (/mcp, read-only)
```

Three containers:

- **api**: FastAPI. Two Retell webhook endpoints, the MCP server, a health
  check, a small token-protected admin API.
- **worker**: one process. Pulls jobs from a Postgres-backed queue and runs a
  once-a-minute scheduler tick. No Redis.
- **db**: PostgreSQL 16.

Retell must reach the api over public HTTPS. In production the stack sits
behind a TLS reverse proxy (for example Coolify and Traefik). In development use a
tunnel.

### One Retell workspace per deployment

v1 assumes a single Retell API key per deployment, set in the environment.

- Managed: the operator's workspace, with one agent and one phone number per tenant.
- Client-owned: a separate deployment with the client's key and usually one
  tenant.

Tenant resolution: the inbound webhook resolves the tenant from `to_number`.
Call event webhooks resolve it from `agent_id`.

## 3. Configuration

`.env.example` must list every variable. Minimum set:

```
APP_ENV=dev                      # dev | prod
PUBLIC_BASE_URL=https://...      # what Retell calls
DATABASE_URL=postgresql+psycopg://...
RETELL_API_KEY=                  # the key flagged as the webhook key
ANTHROPIC_API_KEY=
EXTRACTION_MODEL=                # see section 8.2
DIGEST_MODEL=
ADMIN_TOKEN=                     # for the admin API and CLI against a remote stack
SMTP_HOST= SMTP_PORT= SMTP_USER= SMTP_PASSWORD= SMTP_FROM=
DELIVERY_MODE=log                # log | smtp
AUDIO_DIR=/data/audio
DEV_SKIP_SIGNATURE=0             # must cause a startup failure when APP_ENV=prod
```

## 4. Data model

All tables carry `id` (UUID), `tenant_id`, `created_at`. Times are stored in
UTC. Local dates are computed from the tenant's IANA time zone.

| Table | Purpose | Key columns |
| --- | --- | --- |
| `tenants` | One business | `name`, `timezone`, `profile_key`, `profile_version`, `retell_agent_id`, `retell_llm_id`, `phone_numbers[]`, `digest_recipients[]`, `alert_recipients[]`, `digest_local_time`, `retain_audio_days`, `status` |
| `people` | Callers | `name`, `phone_e164` (unique per tenant), `role`, `active` |
| `entities` | The roster: anything staff talk about | `kind` (per profile: `stop`, `vehicle`, `organizer`, `sub`, `jobsite` ...), `name`, `aliases[]`, `active` |
| `jobs` | Optional job context for a call | `external_id`, `person_id`, `title`, `starts_at`, `ends_at`, `details` (jsonb), `source` |
| `webhook_events` | Dedupe and raw audit | `event`, `call_id`, `payload` (jsonb), unique on `(event, call_id)` |
| `calls` | One per Retell call | `retell_call_id` (unique), `person_id` (nullable), `job_id` (nullable), `from_number`, `to_number`, `started_at`, `ended_at`, `duration_ms`, `disconnection_reason`, `transcript` (text), `transcript_object` (jsonb), `recording_url`, `audio_path`, `retell_analysis` (jsonb), `call_cost` (jsonb), `status` |
| `captures` | The record of a call | `call_id`, `person_id`, `job_id`, `report_date` (local date), `recap_md`, `record` (jsonb, the full contract in section 8.1), `schema_version`, `extraction_version`, `supersedes_id`, `is_current` |
| `capture_events` | Typed, dated items | `capture_id`, `type`, `subtype`, `text`, `needs_action`, `evidence_start_s`, `evidence_end_s`, `confidence`, `occurred_on` |
| `event_entities` | Link events to the roster | `capture_event_id`, `entity_id` (nullable), `kind`, `heard_as`, `resolved` |
| `open_items` | Things that carry forward | `subject_entity_id` (nullable), `text`, `opened_on`, `last_mentioned_on`, `closed_on`, `opened_by_capture_id` |
| `entity_candidates` | Unresolved names for the owner to confirm | `kind`, `heard_as`, `first_capture_id`, `mention_count`, `status` |
| `digests` | What was sent | `for_date`, `body_md`, `delivered_at`, `delivery_status` |
| `pattern_findings` | Output of the weekly job | `period_start`, `period_end`, `rule`, `summary`, `evidence` (jsonb) |
| `queue_jobs` | The job queue | `kind`, `payload` (jsonb), `run_after`, `attempts`, `status`, `last_error`, `dedupe_key` (unique, nullable) |
| `mcp_tokens` | Read access for the owner's assistant | `token_hash`, `label`, `last_used_at`, `revoked_at` |

Rules:

- `calls`, `webhook_events` and the raw fields on them are write-once.
- A re-extraction inserts a new `captures` row with a higher
  `extraction_version`, sets `supersedes_id`, and flips `is_current`. Its
  events replace the old ones for reads; the old rows stay.
- No table and no query may aggregate events by `person_id` for the purpose of
  comparing people. `person_id` exists for provenance and for pre-call context.

## 5. Retell integration

Facts marked **[verified]** were checked against docs.retellai.com on
2026-12-17. Facts marked **[check]** were not; confirm them before coding.

### 5.1 Inbound call webhook (pre-call context)

`POST /retell/inbound`, set as `inbound_webhook_url` on each phone number.

**[verified]** Request body:

```json
{
  "event": "call_inbound",
  "event_timestamp": 1780012672105,
  "call_inbound": {
    "call_id": "call_12345",
    "agent_id": "agent_12345",
    "agent_version": 1,
    "from_number": "+12137771234",
    "to_number": "+12137771235"
  }
}
```

**[verified]** Retell allows 10 seconds per attempt and makes up to 3 attempts.
`call_id` is preallocated and stays the same across retries and into the call
object.

**[verified]** Response, all fields optional, HTTP 2xx:

```json
{
  "call_inbound": {
    "dynamic_variables": { "caller_name": "Dana" },
    "metadata": { "tenant_id": "...", "person_id": "...", "job_id": "..." },
    "agent_override": { "agent": { "boosted_keywords": ["Copper Run"] } }
  }
}
```

**[verified]** Dynamic variables are string key-value pairs.
`agent_override.agent` accepts `boosted_keywords`, `responsiveness`,
`interruption_sensitivity`, `enable_backchannel`, `max_call_duration_ms`,
`end_call_after_silence_ms` and others.

Handler behavior:

1. Verify the signature (5.3). On failure return 401.
2. Resolve tenant from `to_number`. Unknown number: return 200 with an empty
   `call_inbound` object and log it.
3. Resolve the person from `from_number`.
4. Pick job context: the most recent `jobs` row for that person that ended in
   the last 6 hours and has no capture. None is normal.
5. Return these dynamic variables, every value a short string:

| Variable | Value |
| --- | --- |
| `caller_name` | First name, or `there` |
| `business_name` | Tenant name |
| `agent_name` | From the profile |
| `call_status` | `FIRST_CALL`, `RETURNING`, or `UNKNOWN_CALLER` |
| `job_context` | One or two sentences about the job, or `none` |
| `open_items` | Up to three open items as one short string, or `none` |
| `last_recap` | Two lines from the person's last recap, or `none` |
| `today_local` | For example `Thursday, December 17` |

6. Put `tenant_id`, `person_id`, `job_id`, `profile_version` in `metadata`.
7. Put up to 100 roster names in `agent_override.agent.boosted_keywords`.
   **[check]** the current limit on boosted keywords.

Budget: one indexed lookup per step, under 300 ms total. Any exception returns
200 with defaults (`call_status` = `UNKNOWN_CALLER`) so the call still works.
The agent's `default_dynamic_variables` must make a call with no webhook
response behave sensibly.

### 5.2 Call event webhook

`POST /retell/events`, set as the agent-level `webhook_url`.

**[verified]** Events include `call_started`, `call_ended`, `call_analyzed`,
`transcript_updated` and transfer events. The body is
`{"event": "...", "call": {...}}`. Docs show returning 204 on success.

**[verified]** `call_analyzed` carries the full call object: `transcript`,
`transcript_object` (utterances with `role`, `content`, and `words` with
`start` and `end` in seconds), `recording_url`, `metadata`,
`retell_llm_dynamic_variables`, `start_timestamp`, `end_timestamp`,
`disconnection_reason`, `call_cost`, and `call_analysis` with `call_summary`,
`user_sentiment`, `call_successful` and `custom_analysis_data`.
`call_ended` does not include `call_analysis`.

**[check]** Timeout and retry policy for call event webhooks. The maintainer's
reference notes say deliveries retry up to 3 times on non-2xx within a 10-second window.
Treat it as true and confirm.

Handler behavior:

1. Verify the signature. 401 on failure.
2. Insert into `webhook_events`. On unique violation return 204 and do nothing.
3. `call_ended`: upsert the `calls` row with what is available.
4. `call_analyzed`: upsert the full `calls` row, then enqueue `extract` with
   `dedupe_key = extract:{call_id}:v{EXTRACTION_VERSION}`. If
   `custom_analysis_data.incident_reported` is true, also enqueue `alert`.
5. Ignore other events. Return 204.

No LLM call, no outbound HTTP, in this handler.

### 5.3 Signature verification

**[verified]** Use the SDK helper with the raw body:

```python
raw_body = (await request.body()).decode("utf-8")
ok = retell.verify(
    raw_body,
    api_key=settings.retell_api_key,
    signature=request.headers.get("X-Retell-Signature", ""),
)
```

**[verified]** Only the API key carrying the webhook badge verifies webhooks.
Retell publishes a source IP (`100.20.5.228`) that can be allow-listed at the
proxy as a second layer.

Implement this once as a FastAPI dependency used by both endpoints. The dev
bypass (`DEV_SKIP_SIGNATURE=1`) exists only so `make simulate` can post
fixtures. The app must refuse to start with the bypass on when `APP_ENV=prod`.

### 5.4 Provisioning: `recap retell sync --tenant <key>`

Creates or updates the tenant's Retell objects from its profile, and stores the
IDs on the tenant row. It is safe to run repeatedly.

**[verified]** Shape of the calls (from the SDK docs, TypeScript shown there;
confirm the Python equivalents):

- `llm.create` or update: `general_prompt`, `begin_message`, `start_speaker`,
  `general_tools` including `{ "type": "end_call", "name": "end_call", ... }`,
  `default_dynamic_variables`, and model settings via `model_config`
  (`model` is deprecated).
- `agent.create` or update: `response_engine: { type: "retell-llm", llm_id }`,
  `voice_id`, `language`, `max_call_duration_ms`, `end_call_after_silence_ms`,
  `webhook_url`.
- Phone number update: `inbound_webhook_url`, `inbound_agents`.
- Publish: `POST /publish-agent-version/{agent_id}` with a `version`.

**[check]** Exact parameter names for `post_call_analysis_data`,
`boosted_keywords`, `enable_backchannel`, `responsiveness`,
`interruption_sensitivity`, `data_storage_setting`, `opt_in_signed_url`, and
how version tags (`staging`, `prod`) are created and bound to a phone number.

Versioning practice to follow: create `staging` and `prod` tags, bind the live
number to `prod`, publish and test on `staging`, then move the tag. `sync`
updates the draft only. Publishing and moving tags are separate, explicit
commands: `recap retell publish` and `recap retell promote`.

Agent settings for a listening agent, all set from the profile:

- Single Prompt agent with one tool, `end_call`.
- A small, fast model from Retell's hosted roster.
- Backchannel on. Lower responsiveness and interruption sensitivity than the
  defaults, so the agent waits through pauses. Start values go in the profile
  and get tuned on test calls.
- `max_call_duration_ms`: 20 minutes. `end_call_after_silence_ms`: 45 seconds.

Post Call Extraction fields in Retell, kept deliberately small:

| Field | Type | Use |
| --- | --- | --- |
| `incident_reported` | boolean | True if the caller reported an injury or a serious safety incident. Triggers the alert job. |
| `recap_given` | boolean | False for hang-ups and wrong numbers, so they do not produce an empty capture. |

Everything else is extracted by this service (section 8).

### 5.5 Nightly reconcile

**[verified]** `POST /v3/list-calls` returns calls without transcripts or
recording links; fetch each missing call with the Get Call endpoint.
**[check]** The current path and version of Get Call, and the
`filter_criteria` fields for agent and start time.

Job: for each tenant, list calls from the last 36 hours for its agent. For any
call that has ended and is missing from `calls`, fetch it and run the same
path as `call_analyzed`. A missed webhook must not mean a missed day.

### 5.6 Audio

If `tenants.retain_audio_days` is greater than zero, the `extract` job
downloads `recording_url` to `AUDIO_DIR/{tenant}/{call_id}.wav` and stores the
path. A daily job deletes audio past its retention.
**[verified]** With signed URLs enabled on the agent, recording links expire
after 24 hours, so download promptly.

## 6. Profiles

A profile is a YAML file in `profiles/`. It is configuration, not code. See
`profiles/limo_tours.yaml`. Loading a profile validates it against a Pydantic
model and fails loudly on unknown keys.

A profile defines: the agent's name and voice, the opener, the coverage
checklist, entity kinds, which event types and subtypes are in use, alert
rules, digest sections, and Retell tuning values.

The prompt lives in `retell/agent_prompt.md` as a template. `sync` renders it
with the profile's values. Retell's own `{{variables}}` are left intact for
call time.

### Universal event types

Fixed across all profiles. A profile may switch types off or add subtypes. It
may not add new top-level types.

| Type | Meaning | Example subtypes |
| --- | --- | --- |
| `job_fact` | What happened, neutrally | `completed`, `late_start`, `route_change` |
| `problem` | Something that went wrong or got in the way | `delay`, `vendor`, `access` |
| `customer_signal` | What a customer or guest said or showed | `compliment`, `complaint`, `request`, `buying_intent` |
| `equipment` | Condition of a vehicle, tool or site asset | `fault`, `maintenance_due`, `damage` |
| `staffing` | Attendance and crew matters reported as facts | `no_show`, `short_staffed` |
| `safety` | Observations, near misses, injuries | `observation`, `near_miss`, `injury` |
| `market_intel` | Competitors, prices, demand | `competitor`, `pricing`, `demand` |
| `idea` | A suggestion from the caller | |
| `follow_up` | Something someone now owes | `owner`, `office`, `caller` |

## 7. The call experience

Defined by `retell/agent_prompt.md`. The essentials the code depends on:

- The greeting discloses that the call is recorded and written up.
- `call_status` drives the opening. `UNKNOWN_CALLER` asks for a name and which
  job this is about.
- The agent tracks coverage silently and asks only about what has not come up.
- If a caller says something is off the record, the agent acknowledges it.
  Extraction must then exclude that span (section 8.3).

## 8. From call to record

### 8.1 The record contract

Stored whole in `captures.record`. `schema_version` starts at `"1.0"`. This
shape is the product's contract with every downstream store. Change it only
with a version bump and a note in `docs/DECISIONS.md`.

```json
{
  "capture_id": "uuid",
  "schema_version": "1.0",
  "tenant": "example-bourbon-tours",
  "profile": "limo_tours@1",
  "speaker": { "person_id": "uuid-or-null", "role": "driver", "resolved": true },
  "job": { "job_id": "uuid-or-null", "title": "string-or-null" },
  "occurred_at": "2026-12-17T16:42:00-05:00",
  "report_date": "2026-12-17",
  "call": { "retell_call_id": "...", "duration_s": 172, "channel": "phone" },
  "recap_md": "Short Markdown recap, 120 words or fewer.",
  "events": [
    {
      "type": "customer_signal",
      "subtype": "buying_intent",
      "text": "Organizer asked about booking a second day in the spring.",
      "needs_action": true,
      "entities": [
        { "kind": "organizer", "entity_id": null, "heard_as": "Priya", "resolved": false }
      ],
      "evidence": { "utterances": [4, 5], "start_s": 61.2, "end_s": 78.9 },
      "confidence": 0.9
    }
  ],
  "open_items": { "opened": [], "closed": [] },
  "provenance": {
    "extraction_version": 1,
    "extraction_model": "...",
    "prompt_sha": "...",
    "retell_agent_version": 3
  },
  "supersedes": null
}
```

### 8.2 Extraction job

Input: the `calls` row, the tenant's profile, the active roster, and the
caller's open items.

1. Number the utterances in `transcript_object`. Build a compact transcript:
   `[n] role: content`.
2. Call the Anthropic API once with a JSON schema for the output (structured
   output or a single forced tool call; confirm the current SDK pattern).
   The model returns the recap, events, entity references, opened and closed
   items, and any off-the-record utterance ranges.
3. Validate with Pydantic. On invalid output retry once, then fail the job with
   the raw output saved.
4. Post-process in code:
   - **Evidence.** For each event, compute `start_s` and `end_s` from the word
     timings of the utterances it cites. Drop any cited utterance number that
     does not exist. An event with no valid evidence is kept with
     `confidence` capped at 0.5.
   - **Entities.** An `entity_id` returned by the model is accepted only if it
     exists in this tenant's roster and its kind matches. Otherwise set it to
     null, `resolved` to false, and upsert an `entity_candidates` row.
   - **Off the record.** Remove any event whose evidence overlaps an
     off-the-record range, and regenerate the recap if it drew on one.
   - **Report date.** The local date of `start_timestamp` in the tenant's time
     zone.
5. Write `captures`, `capture_events`, `event_entities`, update `open_items`,
   in one transaction.
6. If any event is `safety/injury`, enqueue `alert` (deduped with the one from
   the webhook).

Model IDs come from the environment. Suggested defaults: a Sonnet-class model
for extraction and a Haiku-class model for the digest. Look up the current
Anthropic model IDs before setting defaults; do not hardcode from memory.

The extraction prompt lives in `recap/prompts/extract.md` and is covered by
tests that run against saved model outputs, plus an opt-in live test.

### 8.3 What the model must not do

Stated in the prompt and enforced in tests:

- No timestamps. Utterance numbers only.
- No invented names. If a name is not in the roster list it was given, return
  it as heard with no ID.
- No judgments about the caller or about any named employee. Staffing events
  state what was reported, for example "the second driver did not arrive".
- Nothing from an off-the-record span.

## 9. Alerts

`alert` job: email `tenants.alert_recipients` immediately with the caller's
name, the time, the relevant recap lines, and a link or ID for the call.
Idempotent per call. Used for `safety/injury` and for the Retell
`incident_reported` flag. The digest also repeats it.

## 10. Morning digest

Scheduler: for each active tenant, when local time passes
`digest_local_time` and no digest exists for yesterday's local date, enqueue
`digest`.

The job gathers current captures for that date and composes from **events and
recaps, not raw transcripts**. Sections, in order, from the profile:

1. Needs a decision today (`needs_action` events, alerts)
2. What happened (one or two lines per capture)
3. Follow-ups owed and by whom
4. Open items carried forward, with age
5. New names heard that are not in the roster (from `entity_candidates`)
6. Coverage: yesterday's jobs that have no recap recorded, listed by job with
   no commentary. Skipped when the tenant has no job data.

A day with no captures still sends a two-line digest saying so.

Delivery: `DELIVERY_MODE=smtp` sends Markdown rendered to simple HTML.
`log` writes to `./out/digests/` for development.

## 11. Weekly patterns

Rules first, model second.

Rules over the last 14 and 28 days of `capture_events`:

- The same entity with the same event type three or more times in 14 days
- Open items older than 7 days
- First mention of a new entity or candidate
- A subtype whose count doubled week over week, with a minimum of 4

The job writes `pattern_findings` rows with the evidence (event IDs), then
asks the model for a one-page summary that may only cite those findings.
Delivered like the digest.

No rule may group by `person_id`.

## 12. MCP server

Mounted at `/mcp` using the official MCP Python SDK over Streamable HTTP.
Confirm the current SDK's recommended way to mount in FastAPI and to
authenticate requests.

Auth: `Authorization: Bearer <token>`. Tokens are created with
`recap mcp token create --tenant <key> --label <text>`, shown once, stored
hashed. The token determines the tenant. Every tool is read-only and
tenant-scoped.

| Tool | Arguments | Returns |
| --- | --- | --- |
| `list_recaps` | `start_date`, `end_date`, `person?`, `job?`, `limit?` | Date, caller first name, job title, recap |
| `get_recap` | `capture_id` | Recap, events, evidence times |
| `search_recaps` | `query`, `start_date?`, `end_date?`, `limit?` | Matching recaps and events (Postgres full-text search) |
| `list_events` | `type?`, `subtype?`, `entity?`, `start_date?`, `end_date?` | Events with their source capture |
| `list_open_items` | `older_than_days?` | Open items with age |
| `get_patterns` | `period_end?` | Latest pattern findings |

Tool descriptions must tell the assistant that items are reports from staff,
each with a source and date, not verified facts. Raw transcripts and audio are
not exposed through MCP in v1.

## 13. CLI

A `recap` command (Typer), run inside the api container:

```
recap tenant create --profile limo_tours --name "..." --timezone America/Kentucky/Louisville
recap roster import --tenant <key> --file roster.csv     # people and entities
recap jobs import --tenant <key> --file jobs.csv
recap retell sync | publish | promote --tenant <key>
recap mcp token create | revoke
recap simulate inbound | call --fixture fixtures/...     # dev only
recap extract rerun --tenant <key> --since 2026-12-01    # bumps extraction version
recap digest send --tenant <key> --date 2026-12-17       # manual run
```

## 14. Testing

- **Unit:** signature rejection (missing, wrong), dedupe on repeated events,
  inbound defaults for unknown number, unknown caller and database error,
  evidence mapping from word timings, entity acceptance and rejection,
  off-the-record removal, report date across midnight and across DST,
  digest composition with a stub model, each pattern rule.
- **Tenant isolation:** with two seeded tenants, every repository method and
  every MCP tool returns nothing from the other tenant.
- **End to end, no phone:** `make simulate` posts `fixtures/call_inbound.json`
  and `fixtures/call_analyzed.json` to the running stack and asserts a capture,
  events and a digest file exist.
- **Live, opt-in:** one test that calls the Anthropic API on
  `fixtures/sample_recap_limo_01.txt`, skipped unless `RUN_LIVE=1`.

All fixtures are fictional.

## 15. Security and privacy

- Signatures required on both webhooks.
- Admin API behind `ADMIN_TOKEN`. MCP behind per-tenant tokens.
- No transcript text, names or phone numbers in logs.
- Audio retention per tenant, default 0 days (do not keep).
- Guest and customer details: the extraction prompt keeps to what the business
  needs (first name of an organizer, the occasion). No addresses, payment
  details or health details in recaps or events.
- Database backups: a documented `pg_dump` cron in the runbook for v1.

## 16. Observability

- `/healthz` checks the database.
- A `/metrics`-free v1: structured logs plus a daily worker log line per tenant
  with counts of calls, captures, failed jobs.
- Failed queue jobs retry with backoff up to 5 attempts, then stay `failed`
  and are listed by `recap queue failed`.

## 17. Definition of done for v1

1. `make up && make seed && make simulate` passes on a clean machine.
2. A real phone call to a Retell test number produces a capture within two
   minutes of hanging up.
3. The next morning's digest arrives by email for that call.
4. Claude, connected to `/mcp` with a tenant token, answers "what did drivers
   report this week?" from real captures.
5. A second tenant on a different profile runs in the same stack and neither
   can see the other's data.

## 18. Later

SMS nudge when a job ends with no call. Booking and job-system connectors.
A second voice provider behind the `voice` adapter. Client-owned
export of the record contract to their own database or file store. A graph
view once owners ask questions that cross several entity kinds.

## Reference links

- Retell inbound webhook: https://docs.retellai.com/features/inbound-call-webhook
- Retell webhook overview: https://docs.retellai.com/features/webhook-overview
- Retell webhook security: https://docs.retellai.com/features/secure-webhook
- Retell post-call analysis: https://docs.retellai.com/features/post-call-analysis-overview
- Retell create agent with SDK: https://docs.retellai.com/get-started/create-agent-with-sdk
- Retell versioning: https://docs.retellai.com/agent/version
- Retell list calls: https://docs.retellai.com/api-references/list-calls
