# Runbook

How to run `recap` against a real Retell workspace. "First live test call" runs on a
laptop. "Client setup" deploys for a real business and covers backups, key rotation,
adding a tenant, re-running extraction and offboarding.

Commands starting with `recap` run inside the api container:
`docker compose run --rm api recap ...`.

## First live test call

You need a Retell account, a phone, and about 20 minutes. Use your own name and number
for the test roster. Nothing here touches a client.

### 1. In the Retell dashboard

1. **API key.** Settings, then API Keys. Create a key, or use the existing one, and make
   sure it is the one marked as the webhook key. Retell signs every webhook with that
   key, and `recap` verifies with the same value.
2. **Phone number.** Phone Numbers, then buy a number. Leave its agent unset; `sync`
   binds it.
3. **Voice.** Voices: pick one and copy its voice ID (for example `11labs-Adrian`).

You do not create `staging` or `prod` tags. Retell gives every agent both tags.

### 2. A public URL for your laptop

Retell must reach both webhooks over https. Run a tunnel to the api port:

```
cloudflared tunnel --url http://localhost:8000
```

Copy the `https://....trycloudflare.com` URL it prints. Any tunnel that gives an https
URL works (ngrok, Tailscale Funnel).

### 3. `.env`

```
RETELL_API_KEY=key_...              # the webhook key from step 1
PUBLIC_BASE_URL=https://....trycloudflare.com
DEV_SKIP_SIGNATURE=0                # real calls carry real signatures
DELIVERY_MODE=log                   # alerts are logged, not emailed
```

Then restart so the containers read it: `make up`.

### 4. A test tenant and roster

Use a fictional business name, your real mobile number as a driver, and the Retell
number from step 1.

```
recap tenant create --profile limo_tours --name "Test Tours" \
  --timezone America/New_York --phone +1XXXXXXXXXX
```

Write `~/recap-test/roster.csv`, outside the project so real numbers never reach git:

```
kind,name,phone_e164,role,aliases
person,Your Name,+1YOURMOBILE,driver,
stop,Copper Run Distillery,,,Copper Run
vehicle,Sprinter 2,,,the second Sprinter;van two
```

The containers do not mount your files, so pass it in:

```
docker compose run --rm -v ~/recap-test/roster.csv:/tmp/roster.csv:ro api \
  recap roster import --tenant test-tours --file /tmp/roster.csv
```

### 5. Sync the agent

```
recap retell sync --tenant test-tours --voice <voice id from step 1>
recap retell sync --tenant test-tours
```

The second run must print the same agent and LLM IDs as the first. In the dashboard
there is one agent named "Test Tours recap", one LLM, and the number points at that
agent's `prod` tag with the inbound webhook set to `PUBLIC_BASE_URL/retell/inbound`.

### 6. Call

Call the Retell number from the mobile on the roster.

- The agent should greet you by first name and say the call is recorded.
- Talk about a made-up tour for two or three minutes. Mention a stop, a vehicle
  problem, and one thing "off the record".
- Hang up, or let the agent end the call.

### 7. Check the capture

Within two minutes:

```
docker compose logs worker | grep extract.written
```

The line shows the capture ID, the event count and the candidate count. Logs carry IDs
only, never what was said.

What to note for tuning, before changing anything:

- Did the agent wait through your pauses, or cut in?
- Did it ask only about topics you had not covered?
- Did it leave the off-the-record part alone?
- Did the greeting use your name?

`responsiveness`, `interruption_sensitivity` and `enable_backchannel` are in
`profiles/limo_tours.yaml` under `agent`. Change them, run `recap retell sync` again,
and call again.

### 8. Publishing

`sync` only edits the draft. The number follows the `prod` tag, which follows the
latest draft until something is published.

```
recap retell publish --tenant test-tours    # publishes the draft, points staging at it
recap retell promote --tenant test-tours    # points prod at staging's version
```

After a publish, the next `sync` creates a new draft from the published version. Calls
keep using `prod` until you promote again.

## Client setup

Do the first live test call once before you set up a client. These steps assume it
worked. Every number, name and transcript belongs to the client, so keep roster files
and exports off your laptop once you are done with them.

### 1. Deploy on Coolify

1. **Create the resource.** Add a resource from this repository and choose the
   **Docker Compose** build pack with `docker-compose.yml`. Coolify runs all three
   services (`db`, `api`, `worker`) from that file.
2. **Set the environment variables** under **Environment Variables**:

   ```
   APP_ENV=prod
   PUBLIC_BASE_URL=https://recap.<client-domain>
   POSTGRES_PASSWORD=<long random>      # the superuser; init and backups only
   APP_DB_PASSWORD=<long random>        # the app's plain role
   RETELL_API_KEY=<the webhook key>
   ANTHROPIC_API_KEY=<key>
   EXTRACTION_MODEL=claude-sonnet-5-5
   DELIVERY_MODE=smtp
   SMTP_HOST=...  SMTP_PORT=587  SMTP_USER=...  SMTP_PASSWORD=...  SMTP_FROM=...
   DEV_SKIP_SIGNATURE=0
   ```

   `APP_ENV=prod` with `DEV_SKIP_SIGNATURE=1` refuses to start, by design.
3. **Give the `api` service the domain**, on port 8000. Retell reaches both webhooks
   there.
4. **Deploy.**
5. **Check the database role.** Coolify creates a repository-relative bind mount that
   has no `content:` key as a directory. So `docker/initdb.sh` may not have reached the
   `db` container, and the `recap` role may not exist. Open the `db` container's
   **Terminal** and run:

   ```
   psql -U postgres -d postgres -c "select rolname, rolsuper, rolbypassrls from pg_roles where rolname = 'recap'"
   ```

   You need one row with `f` and `f`. If there is no row, run the two statements
   from `docker/initdb.sh` by hand, with the `APP_DB_PASSWORD` value:

   ```
   psql -U postgres -d postgres -c "CREATE ROLE recap LOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB NOCREATEROLE PASSWORD '<APP_DB_PASSWORD>'"
   psql -U postgres -d postgres -c "CREATE DATABASE recap OWNER recap"
   ```

   Then redeploy. Never point `DATABASE_URL` at `postgres`. Row-level security does not
   apply to a superuser, so the api and the worker refuse to start as one. The log line
   says so.
6. **Migrate.** In the `api` container's Terminal, run `alembic upgrade head`.
7. **Check health.** Both containers go healthy. `https://<domain>/healthz` answers.

From here on, run each `recap ...` command in the `api` container's Terminal.

### 2. Retell number and agent

Follow "First live test call" steps 1, 5 and 8 for the client's workspace or yours.
Use the client's business name, and set `PUBLIC_BASE_URL` to the deployed domain. Do
one real test call before you promote to `prod`.

### 3. The tenant

Pick the profile that fits: `limo_tours` (a call after each job) or `construction_eod`
(one call at the end of the day). For a new kind of business, add a profile file;
the "add a profile" notes are in `docs/ARCHITECTURE.md` section 5.

```
recap tenant create --profile construction_eod --name "Client Name" \
  --timezone America/Denver --phone +1RETELLNUMBER \
  --digest-to owner@client.example --alert-to owner@client.example --alert-to office@client.example
recap retell sync --tenant client-name --voice <voice id>
```

### 4. Roster and jobs

`roster.csv` lists the people who call and the names they mention. Use the profile's
`entity_kinds` in the `kind` column. Separate aliases with `;`.

```
kind,name,phone_e164,role,aliases
person,Ana Pruitt,+17205550101,foreman,
site,Juniper Street Duplex,,,Juniper Street;the duplex
supplier,Quarry Lane Lumber,,,Quarry Lane
```

`jobs.csv` is optional. With it, the agent can say which job the caller was on. The
columns are `external_id,phone_e164,title,starts_at,ends_at`, with ISO times and a UTC
offset. Any other column is kept as job detail.

Copy each file into the `api` container. In its Terminal, run `cat > /tmp/roster.csv`,
paste the file, and press Ctrl-D. Then:

```
recap roster import --tenant client-name --file /tmp/roster.csv
recap jobs import --tenant client-name --file /tmp/jobs.csv
rm /tmp/roster.csv /tmp/jobs.csv
```

Import again whenever the roster changes. People are keyed on phone number, and
entities on kind and name.

### 5. Email

Alerts go to the tenant's `--alert-to` addresses as soon as a call reports an injury.
Check delivery before the first real call:

```
echo "Test from recap" | recap notify send --tenant client-name --subject "Recap test" --to you@example.com
```

With `DELIVERY_MODE=log`, nothing is sent. The worker log shows the delivery instead.

### 6. Digest and weekly patterns

These are agent skills. They run on a machine with Claude Code, not in the stack. Set
them up with `docs/SCHEDULING.md`. The script reads each tenant's pinned profile, so
one script serves every profile.

### 7. Daily checks

- Each tenant logs one `tenant.daily_summary` line at 04:00 its time. The line covers
  yesterday: calls, captures, events, alerts, open items and failed jobs. It holds counts
  only. To see the lines, open the worker's logs in Coolify, or run
  `docker compose logs worker | grep tenant.daily_summary` locally.
- `recap queue failed` lists jobs that used up their five attempts, for every tenant or
  for one (`--tenant`). It shows the job's key and the error type. The worker log has
  the `job.failed` line for that `job_id`.

### 8. Backups

The database holds raw transcripts and phone numbers. Treat every dump as client data:
encrypt it, and keep it off laptops.

Coolify's scheduled backups are set per database resource. The documentation does not
say they cover a Postgres service inside a Compose resource. Until you have checked that
on your Coolify version, dump with `pg_dump`. Use a Coolify scheduled task on the `db`
container, or a host cron:

```
docker exec <db container> pg_dump -U postgres -Fc recap > /srv/backups/recap-$(date +%F).dump
```

Copy the dumps off the server, and keep them for as long as your agreement with the
client says. Restore into a scratch database once, to prove the dumps work:

```
docker exec <db container> createdb -U postgres -O recap recap_restore_test
docker exec -i <db container> pg_restore -U postgres -d recap_restore_test --no-owner --role=recap < recap-YYYY-MM-DD.dump
```

### 9. Rotating keys

- **Retell.** Retell signs webhooks with the key marked as the webhook key, and `recap`
  verifies with `RETELL_API_KEY`. While the two differ, webhooks get 401. Rotate in a
  quiet hour:
  1. Create the new key in Retell.
  2. Mark it as the webhook key.
  3. Set `RETELL_API_KEY` in Coolify and redeploy.
  4. Delete the old key.

  If a call ends while the keys differ, nightly reconcile (03:00 tenant-local, a
  36-hour window) stores it.
- **Anthropic.** Set `ANTHROPIC_API_KEY` and redeploy. Extractions that failed in the
  meantime show in `recap queue failed`. Re-run them as in step 11.
- **Database passwords.** For the app role, run
  `ALTER ROLE recap PASSWORD '...'` as `postgres`. Then set `APP_DB_PASSWORD` and
  redeploy.

### 10. Adding a tenant

Each business is one tenant in the same stack. Repeat steps 2 to 6 for it. Each tenant
gets its own Retell agent and numbers. A phone number belongs to one tenant, and a
person's phone is unique within a tenant only. Row-level security keeps every query
inside one tenant, and `recap export` reads one tenant at a time.

### 11. Re-running extraction

After a prompt fix, a roster correction, or a failed extraction:

```
recap extract rerun --tenant client-name --call call_...
```

This queues the next version. The old capture stays, marked superseded, and the export
shows only the new one. Take the Retell call ID from `recap export` or the Retell
dashboard.

### 12. Offboarding a tenant

This deletes the client's data from the database. It cannot be undone. Do the steps in
this order:

1. **Hand over a final export,** if the client wants one. Run `recap export` with
   `--since <first day>`, then `--open-items`, then `--candidates`, and send the files
   securely.
2. **Remove the cron lines** for the tenant from the skills machine.
3. **In Retell,** release or rebind the numbers, and delete the agent and its LLM.
   Retell keeps recordings and transcripts under its own data storage setting, so delete
   those calls there too. `recap` never deletes anything in Retell.
4. **Delete the tenant:**

   ```
   recap tenant offboard --tenant client-name --confirm client-name
   ```

   It deletes every row the tenant owns, including the raw `calls` and `webhook_events`.
   Those tables reject DELETE. The command switches that guard off and on again inside
   its own transaction, so no other session sees the tables unguarded.
5. **Backups** still hold the data until they age out. Tell the client when that is,
   or delete the dumps that hold the tenant.

## Troubleshooting

- **Inbound webhook returns 401.** `RETELL_API_KEY` is not the key marked as the webhook
  key, or `DEV_SKIP_SIGNATURE` handling differs from what you expect. Check
  `docker compose logs api`.
- **The agent says "Hey there" instead of your name.** Your mobile is not on the roster
  in E.164 form, or the inbound webhook did not answer within Retell's timeout.
- **No `extract.written` line.** `docker compose logs worker` shows the job's error.
  A missing `ANTHROPIC_API_KEY` or `EXTRACTION_MODEL` is the usual cause.
- **`sync` refuses `PUBLIC_BASE_URL`.** It must be https and not localhost.
