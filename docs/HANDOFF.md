# Handoff

Updated 2026-12-18, at the end of M8 (open-source launch). Overwrite this file at the end
of each session.

## State

- **M0 to M8 are done locally.** See `docs/TASKS.md` and `docs/DECISIONS.md`
  "2026-12-18: M8". There are no milestones after M8.
- **Nothing is committed yet.** The repo has `git init` on `main` with no commits. The
  first commit waits for the maintainer to confirm the AGPL-3.0 license.
- **CI is unverified.** `.github/workflows/ci.yml` has not run on GitHub. It needs a
  push to a GitHub repository.
- **Live test setup** (the Retell agent, LLM, number and the local `test-tours` tenant)
  is in the maintainer's private notes, `../frontline-recap-private/NOTES.md`, outside
  the repo. Those notes also have the test-tours restore steps.

## Next steps

1. The maintainer confirms the license.
2. Make the first commit from the working tree. `git add -A -n` should list 80 files
   (as of M8), with no `.env`, `.claude/`, `.venv/`, `out/` or caches.
3. Create the GitHub repository (private first), push, and check that CI is green.
4. Make it public only after CI is green and a last scrub grep passes.

## Last scrub grep (run before going public)

```
grep -rIi --exclude-dir=.venv --exclude-dir=.git --exclude=.env -E "<maintainer name>|<email>" .
grep -rIin --exclude-dir=.venv --exclude-dir=.git -E "pric" .
```

The first should print nothing. The second should match only `LICENSE`, the fictional
competitor dialogue in `fixtures/`, the `pricing` subtype in `profiles/limo_tours.yaml`
and `BUILD_SPEC.md`, the M8 lines in `docs/TASKS.md`, and this file.

## Gotchas

- `make test` stops the worker and starts it again.
- After code changes, run `make up` before `make migrate`. The next migration is `0003`.
- `.env.example` sets `DEV_SKIP_SIGNATURE=1` for the local demo. Set 0 for real calls.
  `APP_ENV=prod` refuses 1.
- An empty-database reset wipes any local tenant that is not in `make seed`.

## Open questions

- **Coolify** has not been deployed to. Check RUNBOOK Client setup step 1.5 on the first
  deploy (whether `docker/initdb.sh` reached the db container).
- **Backups:** whether Coolify's scheduled backups cover a Postgres service inside a
  Compose resource. Until then, use `pg_dump`.
- **Retell key rotation window:** what Retell does with a webhook that gets 401 is not
  verified.
- **Model choice** (Sonnet 5.5 against Opus 5.5) and refusal fallbacks: decide after more
  live calls.
- **Alias matching:** should an exact alias match with no model ref count as resolved?
- **Reconcile at scale:** pages and Get Calls run one at a time.
- **Digest coverage section** needs a jobs export.
- **Duplicate digest lines:** when one remark yields both a safety and an equipment event
  (the sticking door), the digest lists both. Deduping is a skill prompt change.
