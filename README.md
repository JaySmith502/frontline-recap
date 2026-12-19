# Frontline Voice Recap

Frontline staff see what the office never does: the guest who wants to book again, the
van door that sticks, the competitor parked at the same stop, the knee that got twisted
on the job. Most of it is lost because nobody writes a report after a long shift.

This service gives each employee a phone number. They call it at the end of a job and
talk for two minutes. A voice agent ([Retell AI](https://www.retellai.com)) handles the
call. This repo turns the call into a record the business can use: what happened, what
needs a decision, which open items stay open, and which names it has never heard before.

It is the employee's voice to the business, not a way to watch them. Code and tests
enforce four rules:

- **Off the record means off the record.** If a caller says something is off the
  record, that part is excluded from the recap and the events. The raw transcript is
  kept unchanged, and it is never exported.
- **No guessed names.** A place, vehicle or customer either matches the business's
  roster or is stored as "heard as" and flagged as a new name.
- **Injuries alert right away.** A reported injury sends an alert as soon as the call
  is processed. It never waits for the morning digest.
- **No profiling of individuals.** Nothing scores, ranks or tracks a caller's
  behavior. `recap export --no-caller` removes who said what before any pattern
  analysis.

## What a call becomes

A fictional call, from `fixtures/sample_recap_limo_01.txt`:

```
User: ...Old Limestone was the rough one though. We got there on time and still waited,
      I want to say thirty-five minutes, because they'd double booked the two o'clock slot.
...
User: The side door on the second Sprinter is sticking again. You have to slam it.
...
User: Off the record, I think the new guy at the Old Limestone front desk has no idea
      what he's doing. Don't write that down.
```

Part of the record that `recap export` prints for it (trimmed):

```json
{"type": "problem", "subtype": "delay", "needs_action": true,
 "text": "The group waited about thirty-five minutes at Old Limestone despite arriving on time because the two o'clock slot was double booked.",
 "entities": [{"kind": "stop", "heard_as": "Old Limestone", "resolved": true}],
 "evidence": {"utterances": [4], "start_s": 24.64, "end_s": 42.26}}
{"type": "equipment", "subtype": "fault", "needs_action": true,
 "text": "The side door on the second Sprinter is sticking again and has to be slammed to close, so it may look closed when it is not.",
 "entities": [{"kind": "vehicle", "heard_as": "the second Sprinter", "resolved": true}],
 "evidence": {"utterances": [10], "start_s": 83.66, "end_s": 91.76}}
```

Each event carries who reported it and the seconds in the call it came from. The front
desk remark appears nowhere in the export. The sticking door becomes an open item that
stays in the digest until a later call closes it.

The morning digest, weekly patterns and owner questions are not in this service. They
are example [Claude Code](https://code.claude.com) skills in `skills/` that read the
export files. Swap them for your own agent, or read the JSON Lines yourself.

## Quick start

You need Docker and an [Anthropic API key](https://console.anthropic.com). No Retell
account is needed for the local demo.

```
cp .env.example .env          # then set ANTHROPIC_API_KEY
make up                       # api, worker and Postgres
make migrate
make seed                     # three fictional demo businesses
make simulate                 # posts the fixture call through both webhooks
```

`make simulate` ends with a line like `capture v1: 8 events, 2 new entity candidates`.
Then look at the record and run the digest skill on it:

```
mkdir -p out/demo
docker compose exec -T api recap export --tenant example-bourbon-tours --last 30 > out/demo/records.jsonl
docker compose exec -T api recap export --tenant example-bourbon-tours --open-items > out/demo/open_items.jsonl
docker compose exec -T api recap export --tenant example-bourbon-tours --candidates > out/demo/candidates.jsonl
mkdir -p .claude && ln -sfn ../skills .claude/skills
claude -p "/morning-digest out/demo" --add-dir out/demo --allowedTools Read
```

`make test` runs the test suite against the compose database, and `make lint` runs
ruff and pyright.

## Running it for a real business

- **A Retell AI account,** with an API key and one phone number per business.
  `recap retell sync` creates the agent from the business's profile.
- **A host with public HTTPS** for the two webhooks Retell calls. `docs/RUNBOOK.md`
  covers a Coolify deploy.
- **A profile** in `profiles/`: the business's event types, entity kinds and digest
  sections. Two ship with the repo, a bourbon tour limo company and a construction
  crew's end-of-day call.
- **A roster:** staff, places, vehicles and other names the agent should know, imported
  from CSV.
- **SMTP** for injury alerts and the digest.
- **A cron host with Claude Code** (or another agent) for the digest and weekly
  patterns. See `docs/SCHEDULING.md`.

`docs/RUNBOOK.md` walks through a first live call and a full client setup, from Retell
to backups and offboarding.

## Docs

- `docs/ARCHITECTURE.md`: the design and the record contract.
- `docs/DECISIONS.md`: why things are the way they are.
- `docs/RUNBOOK.md`: operating it.
- `docs/SCHEDULING.md`: the agent skills on a schedule.
- `CONTRIBUTING.md`: the rules for changes.

## License

AGPL-3.0. If you run a modified version as a service, publish your changes. See
`LICENSE`.
