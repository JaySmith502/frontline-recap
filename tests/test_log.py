import json
import logging
from uuid import uuid4

import pytest

from recap import log


@pytest.fixture
def lines(caplog: pytest.LogCaptureFixture) -> list[dict[str, object]]:
    caplog.set_level(logging.INFO, logger="recap")
    out: list[dict[str, object]] = []
    formatter = log._JsonFormatter()  # pyright: ignore[reportPrivateUsage]
    caplog.handler.emit = lambda record: out.append(json.loads(formatter.format(record)))  # type: ignore[method-assign]
    return out


def test_ids_pass_and_pii_is_redacted(lines: list[dict[str, object]]) -> None:
    tid = uuid4()
    log.info(
        "call.seen",
        tenant_id=tid,
        call_id="call_12345",
        phone="+15025550101",
        name="Dana Whitfield",
        bare_digits="5025550101",
        count=3,
    )
    (line,) = lines
    assert line["event"] == "call.seen"
    assert line["tenant_id"] == str(tid)
    assert line["call_id"] == "call_12345"
    assert line["count"] == 3
    assert line["phone"] == log.REDACTED
    assert line["name"] == log.REDACTED
    assert line["bare_digits"] == log.REDACTED


def test_bound_ids_appear_on_every_line(lines: list[dict[str, object]]) -> None:
    with log.bound(job_id="job_1"):
        log.info("a")
    log.info("b")
    assert lines[0]["job_id"] == "job_1"
    assert "job_id" not in lines[1]


def test_exception_message_is_never_logged(lines: list[dict[str, object]]) -> None:
    try:
        raise ValueError("Dana Whitfield +15025550101")
    except ValueError as exc:
        log.error("job.failed", exc)
    (line,) = lines
    assert line["exc_type"] == "ValueError"
    assert "Dana" not in json.dumps(line)
    assert str(line["exc_frames"]).startswith("test_log.py:")  # where, never what
