---
name: weekly-patterns
description: Find weekly patterns in 28 days of frontline call records exported with `recap export --no-caller`. Use when given a directory with records.jsonl, open_items.jsonl and candidates.jsonl from a --no-caller export and asked for the weekly patterns report.
---

# Weekly patterns

You find patterns about the business (places, vehicles, customers, competitors), never
about a person. The records come from `recap export --no-caller`, which drops the caller's
identity and replaces staff names in text with `[staff]`.

## Inputs

The argument is a directory. Read these files from it with the Read tool only:

- `records.jsonl`: the last 28 days, one line per call (`call_id`, `report_date`, `record`).
- `open_items.jsonl`: every item still open, with `age_days`.
- `candidates.jsonl`: names not on the roster, with `mention_count` and `first_report_date`.

Refuse to run, and print one line saying why, if any line in `records.jsonl` has a
`caller` field or a `record.speaker` field. That export was not made with `--no-caller`.

## What to look for

Count from the events, in code-like steps, before you write anything. Each finding needs
at least the evidence listed.

1. **Repeats about the same entity.** The same resolved entity (`entity_id`) with the same
   event `type` three or more times in the last 14 days.
2. **Aging open items.** Open items with `age_days` over 7.
3. **First mentions.** Candidates whose `first_report_date` is in the last 7 days, and
   resolved entities that appear in the last 7 days but not in the 21 days before.
4. **Rising subtypes.** A `(type, subtype)` whose count in the last 7 days is at least
   double the 7 days before, and at least 4.

## Rules

- **Nothing about any person.** No finding may group by, name, or describe a staff
  member, a caller or any individual. Do not try to work out who `[staff]` is. If a
  finding only makes sense about a person, leave it out.
- **Every finding cites its events.** List the call references (`call_` plus the first 6
  characters) and report dates it rests on.
- **No finding without evidence.** Under the thresholds above, say nothing. Do not
  speculate about causes.
- **These are staff reports, not verified facts.** Say "reported 4 times", not "happened
  4 times".

## Output

Print only Markdown: a heading `# Weekly patterns, week ending <date>`, then one section
per rule that found something, each finding as one bullet with its citations. If nothing
meets a threshold, print the heading and one line saying no patterns met the thresholds.
