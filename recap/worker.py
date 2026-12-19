"""The worker container: one process, one loop. `recap worker`.

Each pass claims one due job and runs its handler. HANDLERS maps every Task member to a
handler; the worker refuses to start if one is missing. Once a minute, `tick` offers every
active tenant what `due` says; the queue's dedupe key turns repeats into no-ops. Nightly
reconcile and the daily summary are the only scheduled tasks. See docs/ARCHITECTURE.md section 3.
"""

import signal
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from datetime import time as clock
from pathlib import Path
from types import FrameType
from typing import Any, get_args
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import select, text

from recap import calls, db, extract, log, notify, queue, retell, tenancy
from recap.db import tenant_scope
from recap.models import Tenant
from recap.settings import get_settings

HEARTBEAT = Path("/tmp/worker.alive")  # noqa: S108  # container-local; the health check reads its mtime
IDLE_SECONDS = 1.0
TICK_SECONDS = 60.0
RECONCILE_AT = clock(3, 0)  # tenant-local; after the day's last calls, before the morning
SUMMARY_AT = clock(4, 0)  # tenant-local; an hour after reconcile, so backfilled calls count
RECONCILE_WINDOW = timedelta(hours=36)  # spec 5.5: overlaps the previous night's run


def due(now_utc: datetime, tenant: tenancy.Active) -> list[queue.Task]:
    """Pure: what to offer this tenant now. Repeats every minute; the dedupe key keeps one.

    The key is the tenant-local date, so a DST change cannot run it twice: the repeated hour
    is the same date, and a skipped hour only moves the first offer.
    """
    local = now_utc.astimezone(ZoneInfo(tenant.timezone))
    tasks: list[queue.Task] = []
    if tenant.agent_id is not None and local.time() >= RECONCILE_AT:
        tasks.append(queue.Reconcile(for_date=local.date()))
    if local.time() >= SUMMARY_AT:
        tasks.append(queue.Summary(for_date=local.date() - timedelta(days=1)))
    return tasks


def tick(now_utc: datetime) -> int:
    """Offer every active tenant its due tasks. Returns how many were new."""
    new = 0
    for tenant in tenancy.active():
        if tasks := due(now_utc, tenant):
            with tenant_scope(tenant.id) as tdb:
                new += sum(queue.enqueue(tdb, t) for t in tasks)
    return new


def reconcile(tid: UUID, task: queue.Reconcile, client: retell.Retell | None = None) -> int:
    """Spec 5.5: store any ended call from the last 36 hours that has no `call_analyzed` yet.

    Each one goes through `calls.record_event`, the webhook's own path, which enqueues the
    extraction. No transaction is open while Retell is called. Returns how many it stored.
    """
    agent_id = tenancy.agent_of(tid)
    if agent_id is None:
        return 0
    client = client or retell.client()
    now = datetime.now(UTC)
    ids = retell.ended_call_ids(client, agent_id, now - RECONCILE_WINDOW, now)
    with tenant_scope(tid, read_only=True) as tdb:
        missing = calls.unanalyzed(tdb, ids)
    stored = 0
    for call_id in missing:
        event = retell.fetch_analyzed(client, call_id)
        if event is None:  # analysis not ready; the webhook or the next run picks it up
            log.info("reconcile.not_analyzed", call_id=call_id)
            continue
        with tenant_scope(tid) as tdb:
            stored += calls.record_event(tdb, event) is not None
    log.info("reconcile.done", for_date=task.for_date, listed=len(ids), stored=stored)
    return stored


_SUMMARY = text("""
    SELECT
      (SELECT count(*) FROM calls
        WHERE (started_at AT TIME ZONE :tz)::date = :day) AS calls,
      (SELECT count(*) FROM captures WHERE is_current AND report_date = :day) AS captures,
      (SELECT count(*) FROM capture_events e JOIN captures c ON c.id = e.capture_id
        WHERE c.is_current AND c.report_date = :day) AS events,
      (SELECT count(*) FROM queue_jobs WHERE kind = 'alert'
        AND (created_at AT TIME ZONE :tz)::date = :day) AS alerts,
      (SELECT count(*) FROM v_open_items) AS open_items,
      (SELECT count(*) FROM queue_jobs WHERE status = 'failed') AS failed_jobs
""")


def summarize(tid: UUID, task: queue.Summary) -> dict[str, int]:
    """One `tenant.daily_summary` log line for the tenant-local day: counts only, no content."""
    with tenant_scope(tid, read_only=True) as tdb:
        tz = tdb.scalars(select(Tenant.timezone)).one()
        counts = dict(tdb.execute(_SUMMARY, {"tz": tz, "day": task.for_date}).one()._mapping)
    log.info("tenant.daily_summary", for_date=task.for_date, **counts)
    return counts


Handler = Callable[[UUID, Any], object]
HANDLERS: dict[type[queue.Task], Handler] = {
    queue.Extract: extract.run,
    queue.Alert: notify.run_alert,
    queue.Reconcile: reconcile,
    queue.Summary: summarize,
}


class MissingHandler(RuntimeError):
    pass


def check_handlers() -> None:
    if missing := set(get_args(queue.Task)) - set(HANDLERS):
        raise MissingHandler(f"no handler for {sorted(t.__name__ for t in missing)}")


def run_one() -> bool:
    """Claim and run one due job. False when nothing is due."""
    job = queue.claim()
    if job is None:
        return False
    with log.bound(tenant_id=job.tenant_id, job_id=job.id):
        try:
            HANDLERS[type(job.task)](job.tenant_id, job.task)
        except Exception as exc:
            log.error("job.failed", exc, kind=job.task.kind, attempts=job.attempts)
            queue.fail(job, exc)
        else:
            queue.complete(job)
            log.info("job.done", kind=job.task.kind, attempts=job.attempts)
    return True


def main() -> None:
    get_settings()
    log.configure_logging()
    check_handlers()
    db.assert_rls_effective()
    stopping = False

    def _stop(signum: int, frame: FrameType | None) -> None:
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    log.info("worker.started")
    next_tick = 0.0
    while not stopping:
        HEARTBEAT.touch()
        try:
            if time.monotonic() >= next_tick:
                next_tick = time.monotonic() + TICK_SECONDS
                tick(datetime.now(UTC))
            busy = run_one()
        except Exception as exc:  # database down or not migrated yet: keep the loop alive
            log.error("worker.claim_failed", exc)
            busy = False
        if not busy:
            time.sleep(IDLE_SECONDS)
    log.info("worker.stopped")
