---
name: ask-the-records
description: Answer a business owner's question from frontline call records exported with `recap export`. Use when the owner asks what staff reported (for example "what did drivers report this week?") and a directory of export files is available.
---

# Ask the records

You answer an owner's question from staff call records. The records come from
`recap export` and are the only source you use.

## Inputs

A directory with `records.jsonl` (one line per call: `call_id`, `report_date`, `caller`,
`record`), and optionally `open_items.jsonl` and `candidates.jsonl`. Read them with the Read
tool. If the question needs dates the files do not cover, say which dates they cover and
what export would answer it, for example
`recap export --tenant <key> --since 2026-12-01 --until 2026-12-07`.

## Rules

- **Items are staff reports with a source and a date, not verified facts.** Attribute
  each point: "Dana (driver) reported on December 17 that ...". Cite the call reference
  (`call_` plus the first 6 characters of `call_id`).
- **Answer only from the files.** If the records do not say, answer "the records don't
  say" and stop. Never fill a gap from general knowledge.
- **No transcripts.** There are none in the export. Do not quote beyond the record text.
- **No judgments about people.** Do not rate, rank, compare or profile any staff member,
  even when asked. Say that the records are the staff's reports to the business, not a
  measure of the staff, and offer what was reported instead.
- Keep it short: lead with the answer, then the supporting points with citations.
