"""`recap`: the operator's entry point, run inside the api container.

Each command is argument parsing plus one call into the module that owns the behavior.
Commands for later milestones are added by those milestones.
"""

import json
import sys
import time
import urllib.error
import urllib.request
from datetime import date, datetime
from pathlib import Path
from typing import Annotated

import typer

from recap import export as export_module
from recap import extract, notify, queue, retell, roster, tenancy
from recap import worker as worker_module
from recap.settings import get_settings

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures"

# Locals in a traceback can hold names and phone numbers; never print them.
app = typer.Typer(no_args_is_help=True, pretty_exceptions_show_locals=False)
tenant_app = typer.Typer(no_args_is_help=True, help="Businesses.")
roster_app = typer.Typer(no_args_is_help=True, help="People and entities.")
jobs_app = typer.Typer(no_args_is_help=True, help="Optional job context.")
app.add_typer(tenant_app, name="tenant")
app.add_typer(roster_app, name="roster")
app.add_typer(jobs_app, name="jobs")
extract_app = typer.Typer(no_args_is_help=True, help="Extraction.")
app.add_typer(extract_app, name="extract")

TenantKey = Annotated[str, typer.Option("--tenant", help="Tenant key, e.g. example-bourbon-tours")]
CsvFile = Annotated[Path, typer.Option("--file", exists=True, dir_okay=False, readable=True)]


@app.command()
def worker() -> None:
    """Run the worker loop."""
    worker_module.main()


@app.command()
def seed() -> None:
    """Load the fictional demo tenants. Safe to run twice."""
    typer.echo(f"seeded tenants {[str(t) for t in tenancy.seed()]}")


@tenant_app.command("offboard")
def tenant_offboard(
    tenant: TenantKey,
    confirm: Annotated[str, typer.Option(help="Type the tenant key again")],
) -> None:
    """Delete the tenant and every row it owns, calls included. Cannot be undone."""
    if confirm != tenant:
        raise typer.BadParameter("--confirm must repeat the tenant key")
    deleted = tenancy.offboard(tenancy.require(tenant))
    typer.echo(f"deleted {sum(deleted.values())} rows: {deleted}")


@tenant_app.command("create")
def tenant_create(
    profile: Annotated[str, typer.Option(help="Profile key, a file in profiles/")],
    name: Annotated[str, typer.Option()],
    timezone: Annotated[str, typer.Option(help="IANA zone, e.g. America/Kentucky/Louisville")],
    key: Annotated[str | None, typer.Option(help="Defaults to a slug of --name")] = None,
    digest_to: Annotated[list[str] | None, typer.Option(help="Digest recipient; repeat")] = None,
    alert_to: Annotated[list[str] | None, typer.Option(help="Alert recipient; repeat")] = None,
    phone: Annotated[list[str] | None, typer.Option(help="Retell number, E.164; repeat")] = None,
) -> None:
    """Create a tenant pinned to the profile's current version."""
    tid = tenancy.create(
        profile_key=profile,
        name=name,
        timezone=timezone,
        key=key,
        digest_recipients=digest_to or [],
        alert_recipients=alert_to or [],
        phone_numbers=phone or [],
    )
    typer.echo(f"created tenant {tid}")


retell_app = typer.Typer(no_args_is_help=True, help="The tenant's Retell agent.")
app.add_typer(retell_app, name="retell")


@retell_app.command("sync")
def retell_sync(
    tenant: TenantKey,
    voice: Annotated[
        str | None, typer.Option(help="Retell voice ID; needed on the first sync")
    ] = None,
) -> None:
    """Create or update the LLM, agent and phone numbers from the current profile file."""
    llm_id, agent_id = tenancy.retell_sync(tenant, voice, retell.client())
    typer.echo(f"synced llm {llm_id} agent {agent_id}")


@retell_app.command("publish")
def retell_publish(tenant: TenantKey) -> None:
    """Freeze the latest draft and point the staging tag at it."""
    typer.echo(f"published version {tenancy.retell_publish(tenant, retell.client())} to staging")


@retell_app.command("promote")
def retell_promote(tenant: TenantKey) -> None:
    """Point the prod tag, which live calls use, at staging's version."""
    typer.echo(f"promoted version {tenancy.retell_promote(tenant, retell.client())} to prod")


@app.command()
def reconcile(tenant: TenantKey) -> None:
    """Run nightly reconcile now: store ended calls from the last 36 hours the webhook missed."""
    tid = tenancy.require(tenant)
    stored = worker_module.reconcile(tid, queue.Reconcile(for_date=date.today()))
    typer.echo(f"reconcile stored {stored} missed call(s)")


@app.command()
def export(
    tenant: TenantKey,
    since: Annotated[datetime | None, typer.Option(formats=["%Y-%m-%d"])] = None,
    until: Annotated[datetime | None, typer.Option(formats=["%Y-%m-%d"])] = None,
    last: Annotated[
        int | None, typer.Option(min=1, help="The N tenant-local days before today")
    ] = None,
    no_caller: Annotated[
        bool, typer.Option("--no-caller", help="Drop caller identity from every line")
    ] = False,
    open_items: Annotated[bool, typer.Option("--open-items", help="Open items instead")] = False,
    candidates: Annotated[
        bool, typer.Option("--candidates", help="Unconfirmed names instead")
    ] = False,
    pinned_profile: Annotated[
        bool, typer.Option("--profile", help="The tenant's pinned profile, one JSON line")
    ] = False,
) -> None:
    """Write current records (report dates --since to --until, inclusive) as JSON Lines."""
    modes: dict[export_module.What, bool] = {
        "open_items": open_items,
        "candidates": candidates,
        "profile": pinned_profile,
    }
    chosen: list[export_module.What] = [m for m, on in modes.items() if on]
    if len(chosen) > 1:
        raise typer.BadParameter("choose one of --open-items, --candidates and --profile")
    if not chosen and (since is None) == (last is None):
        raise typer.BadParameter("records need exactly one of --since and --last")
    what: export_module.What = chosen[0] if chosen else "records"
    for line in export_module.export(
        tenancy.require(tenant),
        what,
        since=since.date() if since else None,
        until=until.date() if until else None,
        last=last,
        no_caller=no_caller,
    ):
        typer.echo(line)


notify_app = typer.Typer(no_args_is_help=True, help="Email delivery.")
app.add_typer(notify_app, name="notify")


@notify_app.command("send")
def notify_send(
    tenant: TenantKey,
    subject: Annotated[str, typer.Option()],
    to: Annotated[
        list[str] | None, typer.Option(help="Recipient; repeat. Default: digest recipients")
    ] = None,
) -> None:
    """Email the text on stdin, for example a skill's output (DELIVERY_MODE log or smtp)."""
    body = sys.stdin.read()
    if not body.strip():
        typer.echo("nothing on stdin; not sent", err=True)
        raise typer.Exit(1)
    sent = notify.send(tenancy.require(tenant), subject, body, to or [])
    typer.echo(f"sent to {sent} recipient(s)", err=True)


queue_app = typer.Typer(no_args_is_help=True, help="The job queue.")
app.add_typer(queue_app, name="queue")


@queue_app.command("failed")
def queue_failed(
    tenant: Annotated[str | None, typer.Option("--tenant", help="Default: every tenant")] = None,
) -> None:
    """Jobs that used up their attempts. Error types only; details are in the worker log."""
    jobs = queue.failed(tenant)
    for j in jobs:
        typer.echo(
            f"{j.created_at:%Y-%m-%d %H:%M}  {j.tenant_key}  {j.dedupe_key}  "
            f"attempts={j.attempts}  {j.last_error or '-'}  job={j.id}"
        )
    typer.echo(f"{len(jobs)} failed job(s)", err=True)


@roster_app.command("import")
def roster_import(tenant: TenantKey, file: CsvFile) -> None:
    """Upsert people and entities from roster.csv (columns: kind,name,phone_e164,role,aliases)."""
    people, entities = roster.import_roster(tenancy.require(tenant), file)
    typer.echo(f"imported {people} people, {entities} entities")


@jobs_app.command("import")
def jobs_import(tenant: TenantKey, file: CsvFile) -> None:
    """Upsert jobs from jobs.csv (columns: external_id,phone_e164,title,starts_at,ends_at,...)."""
    typer.echo(f"imported {roster.import_jobs(tenancy.require(tenant), file)} jobs")


@extract_app.command("rerun")
def extract_rerun(
    tenant: TenantKey,
    call: Annotated[str, typer.Option("--call", help="Retell call ID")],
) -> None:
    """Queue the next extraction version for a call. The old capture stays, superseded."""
    task, queued = extract.rerun(tenancy.require(tenant), call)
    typer.echo(f"extract v{task.version} {'queued' if queued else 'already queued'}")


simulate_app = typer.Typer(no_args_is_help=True, help="Post fixture webhooks (dev only).")
app.add_typer(simulate_app, name="simulate")
ApiUrl = Annotated[str, typer.Option("--url", help="Base URL of the api")]


def _post(base_url: str, route: str, fixture: str) -> None:
    """Sign with RETELL_API_KEY when set; otherwise the api must run with the dev bypass."""
    raw = (FIXTURES / fixture).read_bytes()
    headers = {"Content-Type": "application/json"}
    if key := get_settings().retell_api_key.get_secret_value():
        headers["X-Retell-Signature"] = retell.sign(raw, key)
    if not base_url.startswith(("http://", "https://")):
        raise typer.BadParameter("--url must be http(s)")
    request = urllib.request.Request(f"{base_url}{route}", data=raw, headers=headers)  # noqa: S310  # scheme checked above
    try:
        with urllib.request.urlopen(request, timeout=10) as response:  # noqa: S310
            status, body = response.status, response.read().decode()
    except urllib.error.HTTPError as exc:
        typer.echo(f"{fixture} -> {route}: {exc.code} (set RETELL_API_KEY or DEV_SKIP_SIGNATURE=1)")
        raise typer.Exit(1) from None
    typer.echo(f"{fixture} -> {route}: {status} {body}".rstrip())


@simulate_app.command("inbound")
def simulate_inbound(url: ApiUrl = "http://api:8000") -> None:
    """Post fixtures/call_inbound.json and print the pre-call reply."""
    _post(url, "/retell/inbound", "call_inbound.json")


@simulate_app.command("call")
def simulate_call(
    url: ApiUrl = "http://api:8000",
    wait: Annotated[int, typer.Option(help="Seconds to wait for the worker's capture")] = 120,
) -> None:
    """Post call_ended then call_analyzed, then wait for the worker to write the capture."""
    for fixture in ("call_ended.json", "call_analyzed.json"):
        _post(url, "/retell/events", fixture)
    call = json.loads((FIXTURES / "call_analyzed.json").read_text())["call"]
    tid = tenancy.by_agent(call["agent_id"])
    if tid is None:
        raise typer.Exit(1)
    deadline = time.monotonic() + wait
    while (found := extract.current_capture(tid, call["call_id"])) is None:
        if time.monotonic() > deadline:
            typer.echo(f"no capture after {wait}s; check `docker compose logs worker`")
            raise typer.Exit(1)
        time.sleep(2)
    version, events, candidates = found
    typer.echo(f"capture v{version}: {events} events, {candidates} new entity candidates")
