# Contributing

Thanks for helping. This service records what frontline staff tell their employer, so
some rules here are about trust, not code style. A change that breaks one of them will
not be merged, however useful it is.

## Guardrails

- This is the employee's voice to the business. Do not build anything that scores,
  ranks or profiles an individual caller, and do not add patterns about a person's
  behavior. If a feature seems to need that, open an issue first.
- Every extracted item keeps who said it and when.
- A reported injury raises an immediate alert. It never waits for the digest.
- If a caller says something is off the record, that span is excluded from the recap
  and from events. The raw transcript is still stored unchanged.

## Hard rules

- **Check current docs before coding against an external API** (Retell, Anthropic).
  Never invent an API field. If the docs disagree with `docs/ARCHITECTURE.md`, follow
  the docs and add a line to `docs/DECISIONS.md`.
- **Webhook handlers verify, store, enqueue and return.** They never call an LLM or
  any slow service inline.
- **Signature verification uses the raw request body.** An unsigned or badly signed
  request gets 401, except under the local `DEV_SKIP_SIGNATURE` bypass, which refuses
  to start when `APP_ENV=prod`.
- **Every webhook is idempotent** on `(event, call_id)`.
- **Every table has `tenant_id`, and every query is tenant-scoped.** Go through
  `tenant_scope` in `recap/tenancy.py`. Postgres row-level security backs this up, and
  `tests/test_architecture.py` checks which modules may open a system scope.
- **Raw records are immutable.** Extraction is re-runnable and versioned. Corrections
  supersede, they never overwrite.
- **Timestamps come from code, never from the model.** The model points at utterances,
  and code computes seconds from Retell's word timings.
- **Never guess a name.** An entity resolves to a roster ID or is stored as unresolved
  with what was heard.
- **No speech, telephony or audio processing.** Retell does that. Keep the `voice`
  adapter boundary thin.
- **No secrets in the repo.** `.env` is git-ignored. Keep `.env.example` current.
- **No transcript text, phone numbers or names in logs.** Log IDs only.
- **Fixtures use fictional people, businesses and places only.**

## Conventions

- Python 3.12, type hints everywhere, Pydantic models at every boundary.
- One Alembic migration per schema change. Never edit a migration that has been
  released; add a new one.
- Structured JSON logs with `tenant_id`, `call_id` and `job_id` where known.
- A new dependency needs a line in `docs/DECISIONS.md` saying why.
- Tests ship with the code they cover.
- Digest and pattern logic belongs in agent skills over `recap export`, not in the
  service.

## Running the checks

```
cp .env.example .env      # ANTHROPIC_API_KEY is only needed for make simulate
make up
make migrate
make lint                 # ruff check, ruff format --check, pyright
make test                 # pytest inside the api image, against the compose database
```

`make test` stops the worker while it runs and starts it again after. The live
extraction test is skipped unless you set `RUN_LIVE=1`. CI runs `make lint` and
`make test` on every pull request.

## Adding a profile

A profile is one YAML file in `profiles/`. It sets the caller roles, the agent's
opener and questions, the entity kinds, the event types and subtypes, the alert rules,
the digest sections and an optional fictional `demo_seed`. Adding one should need no
code changes. `profiles/construction_eod.yaml` is a good model.

1. Copy an existing profile and change `key`, `description` and the vocabulary.
2. Give it a `demo_seed` with fictional people and places. `make seed` creates a demo
   tenant from it.
3. Run `make test`. `tests/test_profile.py` loads every profile and checks it. Profile
   vocabulary must not reuse a word the code already uses as a fixed type, such as an
   event type name.
4. Add a fictional call fixture and a test like `tests/test_construction.py` that
   extracts, alerts and exports for a tenant on the new profile.

If the profile does need a code change, say why in `docs/DECISIONS.md`.
