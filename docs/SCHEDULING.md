# Scheduling the agent skills

The morning digest, the weekly patterns and owner questions are agent skills in `skills/`.
They are not part of the worker. A cron job on the host exports records with
`recap export`, runs a skill with `claude -p`, and emails the output with
`recap notify send`.

The agent reads export files only. It gets no database credentials and no shell, so tenant
isolation, off-the-record removal and `--no-caller` stay enforced in code.

## One-time setup

1. Install Claude Code on the host and sign it in, or set `ANTHROPIC_API_KEY` for the cron
   user.
2. Make an agent working directory whose project skills are this repo's `skills/`. Claude
   Code loads project skills from `.claude/skills/<name>/SKILL.md`:

   ```
   mkdir -p ~/recap-agent/.claude
   ln -s /srv/frontline-recap/skills ~/recap-agent/.claude/skills
   ```

3. Set `DELIVERY_MODE=smtp` and the `SMTP_*` values in `.env`, then `make up`. With
   `DELIVERY_MODE=log`, `recap notify send` logs the recipient count and sends nothing.
4. Give the tenant digest recipients (`recap tenant create --digest-to`). `notify send`
   uses them unless you pass `--to`.

## The run script

Save this as `~/recap-agent/run-skill.sh` and make it executable. It takes the tenant key
and the skill name.

```sh
#!/bin/sh
# Usage: run-skill.sh <tenant-key> morning-digest|weekly-patterns
set -eu
TENANT=$1
SKILL=$2
REPO=/srv/frontline-recap
OUT=$(mktemp -d)
trap 'rm -rf "$OUT"' EXIT

recap() { docker compose --project-directory "$REPO" exec -T api recap "$@"; }

case "$SKILL" in
  morning-digest)
    recap export --tenant "$TENANT" --last 1 > "$OUT/records.jsonl"
    recap export --tenant "$TENANT" --open-items > "$OUT/open_items.jsonl"
    SUBJECT="Morning digest" ;;
  weekly-patterns)
    recap export --tenant "$TENANT" --last 28 --no-caller > "$OUT/records.jsonl"
    recap export --tenant "$TENANT" --open-items --no-caller > "$OUT/open_items.jsonl"
    SUBJECT="Weekly patterns" ;;
  *) echo "unknown skill $SKILL" >&2; exit 2 ;;
esac
recap export --tenant "$TENANT" --candidates > "$OUT/candidates.jsonl"
recap export --tenant "$TENANT" --profile > "$OUT/profile.json"

cd ~/recap-agent
claude -p "/$SKILL $OUT" --add-dir "$OUT" --allowedTools Read --max-turns 15 \
  | recap notify send --tenant "$TENANT" --subject "$SUBJECT"
```

- `--last N` means the N tenant-local days before today, so a 05:30 run covers yesterday
  in the tenant's time zone whatever the host's zone is.
- `--allowedTools Read` lets the agent read the export without asking. In print mode it
  cannot run anything else.
- `--add-dir` gives the agent the export directory, which lives outside its working
  directory.
- `notify send` refuses empty input, so a failed agent run sends no blank email.
- `--profile` prints the tenant's pinned profile snapshot. Each tenant's digest uses its
  own profile's sections and wording, and the script is the same for every profile.

## Cron

Times are the host's. Set `CRON_TZ` (cronie) or convert to the tenant's zone. The digest
runs after nightly reconcile (03:00 tenant-local) has backfilled any missed call.

```
CRON_TZ=America/Kentucky/Louisville
30 5 * * *   ~/recap-agent/run-skill.sh example-bourbon-tours morning-digest
0 6 * * MON  ~/recap-agent/run-skill.sh example-bourbon-tours weekly-patterns

CRON_TZ=America/Denver
0 5 * * *    ~/recap-agent/run-skill.sh example-ridgeline-builders morning-digest
```

Add one cron line per tenant and skill. You choose the time. The profile's
`digest.local_time` is only a suggestion, and the code does not read it.

## Owner questions

`ask-the-records` runs on demand. Export the dates the question needs, then ask:

```
recap export --tenant example-bourbon-tours --last 7 > /tmp/q/records.jsonl
cd ~/recap-agent && claude -p "/ask-the-records /tmp/q What did drivers report this week?" \
  --add-dir /tmp/q --allowedTools Read
```

## Exports by hand

```
recap export --tenant <key> --since 2026-12-01 --until 2026-12-07   # records, inclusive
recap export --tenant <key> --last 28 --no-caller                   # no caller identity
recap export --tenant <key> --open-items                            # v_open_items
recap export --tenant <key> --candidates                            # v_entity_candidates
recap export --tenant <key> --profile                               # pinned profile, JSON
```
