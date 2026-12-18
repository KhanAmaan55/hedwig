"""Bounded growth: every table's retention policy, held to by the nightly job (HRD-03, docs/05 §7).

Each test plants rows either side of a policy's line on a real migrated database and runs the
real job or the owner's hook, so what is asserted is what a year-old database would see. The
foreign keys are on throughout: an owner that removed a row before what points at it would
fail here, not in a user's file.
"""

from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path

import pytest

from hedwig.core.bus.in_process import InProcessBus
from hedwig.core.clock import FakeClock
from hedwig.core.config import Config, load_config
from hedwig.core.scheduler.scheduler import AsyncTaskScheduler
from hedwig.core.store import Database, MigrationRunner
from hedwig.core.store.retention import POLICIES, Kind, Retention, RetentionHook
from hedwig.doctor import run_checks
from hedwig.emotion.store import EmotionStore
from hedwig.wiring import MIGRATIONS_DIR


def _ago(clock: FakeClock, **delta: float) -> str:
    return (clock.now() - timedelta(**delta)).isoformat(timespec="milliseconds")


def _count(database: Database, sql: str, *args: object) -> int:
    row = database.query_one(sql, args)
    return int(row[0]) if row else 0


class _Nothing:
    def trim(self, now: object, *, limit: int) -> int:
        return 0


def _retention(database: Database, clock: FakeClock, **hooks: RetentionHook) -> Retention:
    owners = {"bus": _Nothing(), "emotion": _Nothing(), "scheduler": _Nothing()}
    return Retention(database, clock=clock, hooks={**owners, **hooks}, batch=2)


# -- the registry ------------------------------------------------------------------------------


def test_every_prune_policy_names_a_real_column(database: Database) -> None:
    for table, policy in POLICIES.items():
        if policy.kind is Kind.PRUNE:
            columns = {str(row["name"]) for row in database.query(f"PRAGMA table_info({table})")}
            assert policy.column in columns, f"{table}.{policy.column} does not exist"


def test_an_owner_without_a_hook_is_a_wiring_error(database: Database, clock: FakeClock) -> None:
    with pytest.raises(ValueError, match="emotion"):
        Retention(database, clock=clock, hooks={"bus": _Nothing(), "scheduler": _Nothing()})


# -- prune policies, run by the job ------------------------------------------------------------


async def test_logs_past_their_window_go_in_batches_and_newer_rows_stay(
    database: Database, clock: FakeClock
) -> None:
    for index, days in enumerate([31, 40, 50, 60, 70, 29]):  # five past 30 days: three batches
        database.execute(
            "INSERT INTO memory_access (id, memory_id, memory_kind, accessed_at) "
            "VALUES (?, 'ep_1', 'episode', ?)",
            (f"acc_{index}", _ago(clock, days=days)),
        )
    for name, days in [("old", 91), ("recent", 89)]:
        database.execute(
            "INSERT INTO working_set_log (id, query, policy, items, token_count, dropped_count, "
            "created_at) VALUES (?, '[]', '{}', '[]', 0, 0, ?)",
            (name, _ago(clock, days=days)),
        )

    stats = await _retention(database, clock).run()

    assert stats["removed"] == {"memory_access": 5, "working_set_log": 1}
    assert stats["rows"] == 6 and stats["yielded"] is False
    assert [r["id"] for r in database.query("SELECT id FROM memory_access")] == ["acc_5"]
    assert [r["id"] for r in database.query("SELECT id FROM working_set_log")] == ["recent"]


async def test_the_job_stops_while_the_user_is_talking_and_says_so(
    database: Database, clock: FakeClock
) -> None:
    database.execute(
        "INSERT INTO memory_access (id, memory_id, memory_kind, accessed_at) "
        "VALUES ('acc', 'ep_1', 'episode', ?)",
        (_ago(clock, days=60),),
    )

    async def talking() -> bool:
        return True

    retention = Retention(
        database,
        clock=clock,
        hooks={"bus": _Nothing(), "emotion": _Nothing(), "scheduler": _Nothing()},
        busy=talking,
    )
    stats = await retention.run()

    assert stats["yielded"] is True and stats["rows"] == 0
    assert _count(database, "SELECT COUNT(*) FROM memory_access") == 1


# -- the bus: old events and what points at them ----------------------------------------------


def _event(database: Database, event_id: str, occurred_at: str) -> None:
    database.execute(
        "INSERT INTO event (id, type, occurred_at, source, correlation_id, payload) "
        "VALUES (?, 'memory.episode.stored', ?, 'memory', 'c', '{}')",
        (event_id, occurred_at),
    )
    database.execute(
        "INSERT INTO processed_event (subscription, event_id, status, processed_at) "
        "VALUES ('memory.embed', ?, 'ok', ?)",
        (event_id, occurred_at),
    )


async def test_old_events_go_with_their_pointers_unless_a_dead_letter_is_open(
    database: Database, clock: FakeClock, bus: InProcessBus
) -> None:
    _event(database, "evt_old", _ago(clock, days=120))
    _event(database, "evt_resolved", _ago(clock, days=120))
    _event(database, "evt_open", _ago(clock, days=120))
    _event(database, "evt_recent", _ago(clock, days=10))
    for letter, event_id, resolved in [
        ("dl_resolved", "evt_resolved", _ago(clock, days=100)),
        ("dl_open", "evt_open", None),
    ]:
        database.execute(
            "INSERT INTO event_dead_letter (id, subscription, event_id, attempts, error, "
            "created_at, resolved_at) VALUES (?, 'memory.embed', ?, 5, 'boom', ?, ?)",
            (letter, event_id, _ago(clock, days=119), resolved),
        )

    stats = await _retention(database, clock, bus=bus).run()

    assert {r["id"] for r in database.query("SELECT id FROM event")} == {"evt_open", "evt_recent"}
    assert {r["event_id"] for r in database.query("SELECT event_id FROM processed_event")} == {
        "evt_open",
        "evt_recent",
    }, "an event held by an open dead letter keeps its delivery record too"
    assert [r["id"] for r in database.query("SELECT id FROM event_dead_letter")] == ["dl_open"]
    assert stats["removed"]["bus"] == 2 + 2 + 1  # two events, their two deliveries, one letter
    assert database.foreign_key_check() == []


# -- emotion: the timeline thinned, never what a reply cites -----------------------------------


def _state(database: Database, entry_id: str, at: str, appraisal: str | None = None) -> None:
    database.execute(
        "INSERT INTO emotion_history (id, recorded_at, dims, cause, appraisal_id) "
        "VALUES (?, ?, '{}', 'decay', ?)",
        (entry_id, at, appraisal),
    )


def _appraisal(database: Database, appraisal_id: str, at: str) -> None:
    database.execute(
        "INSERT INTO appraisal (id, event_type, created_at, dims, deltas) "
        "VALUES (?, 'turn.completed', ?, '{}', '{}')",
        (appraisal_id, at),
    )


async def test_the_mood_timeline_is_thinned_but_a_cited_mood_is_kept(
    database: Database, clock: FakeClock
) -> None:
    hour = clock.now() - timedelta(days=40)
    day = clock.now() - timedelta(days=400)
    _appraisal(database, "apr_cited", hour.isoformat(timespec="milliseconds"))
    _appraisal(database, "apr_lone", hour.isoformat(timespec="milliseconds"))
    _appraisal(database, "apr_recent", _ago(clock, days=5))
    # one hour, 40 days ago: four states, one cited by a reply
    for minute, entry in [(5, "h_cited"), (20, "h_a"), (40, "h_b"), (55, "h_last")]:
        _state(
            database,
            entry,
            (hour.replace(minute=minute)).isoformat(timespec="milliseconds"),
            "apr_cited" if entry == "h_cited" else None,
        )
    # one day, 400 days ago: three states in different hours
    for hours, entry in [(1, "d_a"), (5, "d_b"), (9, "d_last")]:
        _state(database, entry, (day.replace(hour=hours)).isoformat(timespec="milliseconds"))
    _state(database, "recent_a", _ago(clock, days=3, minutes=10))
    _state(database, "recent_b", _ago(clock, days=3, minutes=5))
    database.execute(
        "INSERT INTO session (id, started_at, created_at, updated_at) VALUES ('s', 't', 't', 't')"
    )
    database.execute(
        "INSERT INTO message (id, session_id, seq, role, text, created_at, emotion_ref) "
        "VALUES ('m', 's', 1, 'hedwig', 'Hello.', 't', 'h_cited')"
    )

    stats = await _retention(database, clock, emotion=EmotionStore(database, clock=clock)).run()

    kept = {r["id"] for r in database.query("SELECT id FROM emotion_history")}
    assert kept == {"h_cited", "h_last", "d_last", "recent_a", "recent_b"}
    appraisals = {r["id"] for r in database.query("SELECT id FROM appraisal")}
    assert appraisals == {"apr_cited", "apr_recent"}, "kept while a kept state points at it"
    assert stats["removed"]["emotion"] == 2 + 2 + 1
    assert database.foreign_key_check() == []


# -- the scheduler: history trimmed, what it reads back kept ----------------------------------


def _run(database: Database, run_id: str, task: str, queued: str, **extra: str | None) -> None:
    database.execute(
        "INSERT INTO task_run (id, task_name, trigger, status, queued_at, finished_at, cursor, "
        "correlation_id) VALUES (?, ?, 'schedule', ?, ?, ?, ?, 'c')",
        (run_id, task, extra.get("status", "completed"), queued, queued, extra.get("cursor")),
    )


async def test_old_runs_go_but_each_task_keeps_its_newest_and_its_resume_point(
    database: Database, clock: FakeClock
) -> None:
    _run(database, "a_old", "nightly", _ago(clock, days=200))
    _run(database, "a_cursor", "nightly", _ago(clock, days=150), cursor="stage:merge")
    _run(database, "a_older_cursor", "nightly", _ago(clock, days=160), cursor="stage:judge")
    _run(database, "a_newest", "nightly", _ago(clock, days=1))
    _run(database, "b_only", "yearly", _ago(clock, days=300))
    _run(database, "c_stuck", "stuck", _ago(clock, days=300), status="running")
    _run(database, "c_newest", "stuck", _ago(clock, days=2))

    stats = await _retention(
        database, clock, scheduler=AsyncTaskScheduler(database, clock=clock)
    ).run()

    kept = {r["id"] for r in database.query("SELECT id FROM task_run")}
    assert kept == {"a_cursor", "a_newest", "b_only", "c_stuck", "c_newest"}
    assert stats["removed"]["scheduler"] == 2


async def test_the_run_task_state_points_at_is_kept_while_its_successor_runs(
    database: Database, clock: FakeClock
) -> None:
    # Retention itself after a long gap: its newest row is the running one, and the previous
    # run, far past the window, is still what task_state.last_run_id points at.
    _run(database, "r_before", "storage.retention", _ago(clock, days=120))
    _run(database, "r_previous", "storage.retention", _ago(clock, days=100))
    _run(database, "r_now", "storage.retention", _ago(clock, minutes=1), status="running")
    database.execute(
        "INSERT INTO task_state (task_name, last_run_id, updated_at) VALUES (?, ?, ?)",
        ("storage.retention", "r_previous", _ago(clock, days=100)),
    )

    stats = await _retention(
        database, clock, scheduler=AsyncTaskScheduler(database, clock=clock)
    ).run()

    kept = {r["id"] for r in database.query("SELECT id FROM task_run")}
    assert kept == {"r_previous", "r_now"}
    assert stats["removed"]["scheduler"] == 1
    assert database.foreign_key_check() == []


def test_a_bus_batch_costs_the_same_whatever_the_backlog(tmp_path: Path) -> None:
    """One batch reads its own events by index, not every old event (review of PR 3)."""
    import time

    def batch_seconds(backlog: int) -> float:
        database = Database(tmp_path / f"bus-{backlog}.db")
        clock = FakeClock("2026-12-18T03:00:00+00:00")
        MigrationRunner(database, MIGRATIONS_DIR, clock=clock).run()
        old = _ago(clock, days=200)
        database.execute_many(
            "INSERT INTO event (id, type, occurred_at, source, correlation_id, payload) "
            "VALUES (?, 't', ?, 's', 'c', '{}')",
            [(f"e{i:06}", old) for i in range(backlog)],
        )
        database.execute_many(
            "INSERT INTO processed_event (subscription, event_id, status, processed_at) "
            "VALUES (?, ?, 'ok', ?)",
            [(s, f"e{i:06}", old) for i in range(backlog) for s in ("a", "b")],
        )
        bus = InProcessBus(database, clock=clock)
        start = time.perf_counter()
        for _ in range(5):
            assert bus.trim(clock.now(), limit=500) == 500 * 3
        elapsed = (time.perf_counter() - start) / 5
        database.close()
        return elapsed

    small, large = batch_seconds(5_000), batch_seconds(50_000)
    assert large < small * 3 + 0.02, (small, large)


# -- what the doctor says ----------------------------------------------------------------------


def test_the_doctor_reports_the_last_pass(tmp_path: Path) -> None:
    config = load_config(runtime={"data_dir": str(tmp_path)}, api={"port": 9})
    database = Database(config.database_path)
    MigrationRunner(database, MIGRATIONS_DIR, clock=FakeClock("2026-12-17T03:00:00+00:00")).run()
    _finished(database, "r", "2026-12-17T03:00:02", {"rows": 1204}, full=True)
    database.close()

    status, detail = _finding(config, date(2026, 12, 18))
    late, _ = _finding(config, date(2027, 1, 5))

    assert status == "ok" and detail.startswith("last full pass 2026-12-17, 1,204 rows removed")
    assert late == "warn"


def test_the_doctor_does_not_count_a_run_that_stopped_early(tmp_path: Path) -> None:
    config = load_config(runtime={"data_dir": str(tmp_path)}, api={"port": 9})
    database = Database(config.database_path)
    MigrationRunner(database, MIGRATIONS_DIR, clock=FakeClock("2026-12-17T03:00:00+00:00")).run()
    # Stored as completed, but it yielded: last_success_at never moved.
    _finished(database, "y", "2026-12-17T03:00:02", {"rows": 10, "yielded": True}, full=False)
    database.close()

    status, detail = _finding(config, date(2026, 12, 18))

    assert status == "warn" and detail.startswith("no full pass yet")

    database = Database(config.database_path)
    _finished(database, "f", "2026-12-01T03:00:02", {"rows": 5}, full=True)
    _finished(database, "y2", "2026-12-17T03:00:02", {"yielded": True}, full=False)
    database.close()

    status, detail = _finding(config, date(2026, 12, 18))

    assert status == "warn", "a string of early stops still ends in the eight-day warning"
    assert detail.startswith("last full pass 2026-12-01, 5 rows removed")


def _finished(
    database: Database, run_id: str, at: str, stats: dict[str, object], *, full: bool
) -> None:
    database.execute(
        "INSERT INTO task_run (id, task_name, trigger, status, queued_at, finished_at, stats, "
        "correlation_id) VALUES (?, 'storage.retention', 'schedule', 'completed', ?, ?, ?, 'c')",
        (run_id, at, at, json.dumps(stats)),
    )
    database.execute(
        "INSERT INTO task_state (task_name, last_success_at, last_run_id, updated_at) "
        "VALUES ('storage.retention', ?, ?, ?) ON CONFLICT (task_name) DO UPDATE SET "
        "last_run_id = excluded.last_run_id, last_success_at = "
        "CASE WHEN ? THEN excluded.last_success_at ELSE last_success_at END",
        (at if full else None, run_id, at, 1 if full else 0),
    )


def _finding(config: Config, today: date) -> tuple[str, str]:
    found = {f.name: f for f in run_checks(config, migrations=MIGRATIONS_DIR, today=today)}
    return found["retention"].status, found["retention"].detail
