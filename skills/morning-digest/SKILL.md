---
name: morning-digest
description: Write a business owner's morning digest from yesterday's frontline call records. Use when given a directory of `recap export` JSON Lines files (records.jsonl, open_items.jsonl, candidates.jsonl) and asked for the morning digest.
---

# Morning digest

You write the owner's morning digest from staff call records. The records come from
`recap export`. You never see transcripts, and you do not ask for them.

## Inputs

The argument is a directory. Read these files from it:

- `records.jsonl`: one line per call from yesterday. Each line has `call_id`, `report_date`,
  `caller` (`first_name`, `role`, or null), and `record` (the v1.0 record: `recap_md`,
  `events`, `open_items`, `job`, `occurred_at`).
- `open_items.jsonl`: every item still open, with `age_days`, `subject` and `call_id`.
- `candidates.jsonl`: names heard on calls that are not on the roster, with `status`,
  `mention_count` and `first_call_id`.
- `profile.json` (optional): the tenant's pinned profile, from `recap export --profile`.
  Its `digest.sections` sets the section order, and `digest.lead_with` names the event
  type shown first in "What happened".

Read the files with the Read tool only. Do not run commands.

## Sections

Use the order in `digest.sections` when `profile.json` is present. Otherwise use this order:

1. **Needs a decision today.** Every event with `needs_action: true`, and every safety
   event. One line each.
2. **What happened.** One or two lines per call, from `recap_md` and the events. Put events
   of the `lead_with` type first.
3. **Follow-ups owed.** Events of type `follow_up`, with who owes them when the record says.
4. **Open items carried forward.** From `open_items.jsonl`, oldest first, with the age in
   days.
5. **New names heard.** Candidates with `status: pending`, with the kind and how many
   mentions. Say that the owner can add them to the roster.
6. **Coverage.** Skip it. The export has no job schedule yet.

Leave out a section that has nothing in it, except "What happened".

## Rules

- **Cite the call for every line.** End each line with the call reference in brackets,
  for example `[call_8d2f41]`: the first 6 characters after `call_` of its `call_id`. An
  open item or a new name cites the call it came from.
- **No transcripts and no quotes.** Use only `recap_md`, event `text`, item `text` and
  names from the files. Never invent a detail, a time or a name.
- **These are staff reports, not verified facts.** Write "Dana reported the side door
  sticks", not "the side door sticks".
- **No judgments about people.** Report what was said happened. Do not rate, rank or
  compare staff.
- **An empty day gets a short digest.** When `records.jsonl` is empty, write two lines:
  that no calls were recorded for the date, and how many items are still open.
- Write plain Markdown. Start with a heading `# Morning digest, <weekday> <month> <day>`
  for the report date. Keep it under 300 words.

## Output

Print only the digest Markdown. No preamble and no closing remarks: the output is emailed
as it is (`docs/SCHEDULING.md`).
