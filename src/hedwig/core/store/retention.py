"""How long every table keeps its rows, and the nightly job that holds it to that (HRD-03).

A year of daily use must stay under 1 GB (docs/05 §7). That holds only if no table grows
without limit, so **every table declares a policy here** and `tests/architecture` fails on a
table without one. A new module cannot grow forever by accident.

Four kinds of policy:

* `keep` — the record is the product (messages, turns), an audit (tool calls, egress), the
  source of a counter that must never go down (`llm_call`), or too small to matter.
* `lifecycle` — bounded by its owner's own rules: decay and forgetting for memories, the span
  job for traces, purge and re-indexing for documents. Named so the bound is findable.
* `prune(days, column)` — rows older than that are deleted, here, in batches. For pure logs
  whose every reader looks back less far than the window.
* `owned(owner)` — the owning module removes rows, because doing it right needs its knowledge:
  which events are still pointed at, which moods a message cites, which run holds a resume
  point. The owner hands this job a `RetentionHook` at wiring time, so this module never learns
  their schemas and either side can be replaced.

```
storage.retention (nightly, at memory.maintenance_hour)
  ├─ prune policies ─► DELETE … WHERE column < cutoff LIMIT batch   (repeat until none)
  ├─ owner hooks ────► bus.trim · emotion.trim · scheduler.trim      (repeat until none)
  ├─ between batches: stop if the user is talking; the next tick resumes
  └─ incremental_vacuum ─► task_run.stats: rows per table, bytes before and after
```

Old rows are **deleted, not archived** (decision D3, ADR-0027): an archive would be a second
place holding the user's words that erasure must also reach, and the raw record (messages and
turns) is kept regardless.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any, Protocol

from hedwig.core.logging import fields, get_logger
from hedwig.core.ports import Clock
from hedwig.core.ports.scheduler import TaskContext, TaskResult
from hedwig.core.store.database import Database

logger = get_logger(__name__)

BATCH = 500
"""Rows per DELETE. Small enough that a turn waiting on the database waits milliseconds."""


class Kind(StrEnum):
    KEEP = "keep"
    LIFECYCLE = "lifecycle"
    PRUNE = "prune"
    OWNED = "owned"


@dataclass(frozen=True, slots=True)
class Policy:
    kind: Kind
    reason: str
    days: int | None = None
    column: str | None = None
    owner: str | None = None


def keep(reason: str) -> Policy:
    return Policy(Kind.KEEP, reason)


def lifecycle(reason: str) -> Policy:
    return Policy(Kind.LIFECYCLE, reason)


def prune(days: int, column: str, reason: str) -> Policy:
    return Policy(Kind.PRUNE, reason, days=days, column=column)


def owned(owner: str, reason: str) -> Policy:
    return Policy(Kind.OWNED, reason, owner=owner)


_FTS = "a search index: follows its table through triggers"

POLICIES: dict[str, Policy] = {
    # -- the record of what was said: kept (docs/05 §7) ------------------------------------
    "session": keep("the conversation record"),
    "message": keep("the raw record; everything else can be re-derived from it"),
    "turn": keep("one row per exchange; small, and what explains a reply"),
    # -- memory: bounded by decay, forgetting, merging and purge ---------------------------
    "episode": lifecycle("decay and forgetting keep the active set bounded (docs/06)"),
    "belief": lifecycle("merged and superseded nightly (REF-02)"),
    "entity": lifecycle("follows the memories that mention it"),
    "memory_derivation": lifecycle("edges between memories; follow them"),
    "memory_entity_link": lifecycle("follows its memory"),
    "memory_embedding": lifecycle("one vector per memory; follows its memory"),
    "tombstone": lifecycle("one per forgotten memory; what makes forgetting reversible"),
    "relationship_tally": lifecycle("cleared when its conversation ends"),
    "memory_access": prune(
        30, "accessed_at", "a log; counts and last access are kept on the memory itself"
    ),
    "working_set_log": prune(
        90, "created_at", "what a reply recalled; *Why?* answers for 90 days (docs/05 §7)"
    ),
    # -- documents: bounded by the user's folders ------------------------------------------
    "document_root": keep("the folders the user added"),
    "document": lifecycle("re-indexed from the user's folders; removed with them"),
    "document_chunk": lifecycle("follows its document"),
    "document_embedding": lifecycle("follows its chunk"),
    # -- the event bus, the scheduler, platform state --------------------------------------
    "event": owned("bus", "90 days, once nothing still needs it (open dead letters stay)"),
    "processed_event": owned("bus", "goes with its event"),
    "event_dead_letter": owned("bus", "open ones stay until resolved; resolved ones go"),
    "subscription_cursor": keep("one row per subscription"),
    "task_run": owned("scheduler", "90 days; each task keeps its newest run and resume point"),
    "task_state": keep("one row per task"),
    "state_document": keep("current platform state; small"),
    "state_history": keep("versions of platform state; small"),
    "state_snapshot": keep("taken by hand; small"),
    "blob": lifecycle("reference-counted by the storage service"),
    "schema_migration": keep("the schema's history"),
    "span": lifecycle("the telemetry.prune_spans job keeps 30 days (OBS-01)"),
    # -- models and tools: audits and counters ---------------------------------------------
    "llm_call": keep("source of counters that must never go down (OBS-01); no prompts stored"),
    "tool_call": keep("the audit of every tool HEDWIG used"),
    "egress_log": keep("the audit of everything sent to the network (docs/21)"),
    # -- emotion ---------------------------------------------------------------------------
    "emotion_state": keep("one row: the current mood"),
    "emotion_history": owned(
        "emotion", "thinned to one state an hour after 30 days, one a day after a year"
    ),
    "appraisal": owned("emotion", "30 days, unless a kept mood points at it"),
    # -- personality, goals, reflection, curiosity, initiative: small and meaningful -------
    "personality_trait": keep("ten rows"),
    "personality_history": keep("what makes a drift revertable"),
    "identity_core": keep("one row"),
    "drift_proposal": keep("each proposal and its verdict"),
    "personality_evidence": keep("the reactions drift is judged on; small"),
    "relation": keep("one row per relationship"),
    "goal": keep("the user's goals"),
    "goal_note": keep("a project's journal"),
    "gap": keep("curiosity's register; bounded by its own caps"),
    "finding": keep("what curiosity found; small"),
    "reflection_run": keep("one row a night"),
    "belief_judgement": keep("conflicts put to the user and their answers"),
    "identity_report": keep("one a month"),
    "initiative_offer": keep("at most one a day"),
    "correction_proposal": keep("each correction and its answer"),
    "purge_receipt": keep("proof an erasure happened; counts only"),
    # -- search indexes --------------------------------------------------------------------
    **{
        f"{table}_fts{suffix}": lifecycle(_FTS)
        for table in ("episode", "belief", "document_chunk")
        for suffix in ("", "_config", "_data", "_docsize", "_idx")
    },
}


class RetentionHook(Protocol):
    """What an owner hands the retention job for the tables it keeps the rules of."""

    def trim(self, now: datetime, *, limit: int) -> int:
        """Remove at most `limit` rows that have outlived their policy. 0 means done."""
        ...


Busy = Callable[[], Awaitable[bool]]


class Retention:
    """Runs every `prune` policy and every owner's hook, in batches, then reclaims space."""

    def __init__(
        self,
        database: Database,
        *,
        clock: Clock,
        hooks: Mapping[str, RetentionHook],
        busy: Busy | None = None,
        batch: int = BATCH,
    ) -> None:
        owners = {p.owner for p in POLICIES.values() if p.kind is Kind.OWNED and p.owner}
        missing = owners - set(hooks)
        if missing:
            raise ValueError(f"no retention hook for owner(s) {sorted(missing)}")
        self._db = database
        self._clock = clock
        self._hooks = dict(hooks)
        self._busy = busy
        self._batch = batch

    async def task(self, context: TaskContext) -> TaskResult:
        stats = await self.run()
        return TaskResult(stats=stats, complete=not stats["yielded"])

    async def run(self) -> dict[str, Any]:
        """One pass. Stops early, and says so, if the user starts talking."""
        now = self._clock.now()
        before = self._size()
        removed: dict[str, int] = {}
        yielded = False
        work: list[tuple[str, Callable[[], int]]] = [
            (table, self._pruner(table, policy, now))
            for table, policy in POLICIES.items()
            if policy.kind is Kind.PRUNE
        ]
        work += [(owner, self._trimmer(hook, now)) for owner, hook in sorted(self._hooks.items())]
        for name, step in work:
            while True:
                if self._busy is not None and await self._busy():
                    yielded = True
                    break
                count = step()
                if count:
                    removed[name] = removed.get(name, 0) + count
                if count < self._batch:
                    break
                await asyncio.sleep(0)  # let a waiting turn in between batches
            if yielded:
                break
        reclaimed = self._reclaim()
        stats = {
            "removed": removed,
            "rows": sum(removed.values()),
            "bytes_before": before,
            "bytes_after": self._size(),
            "vacuum": reclaimed,
            "yielded": yielded,
        }
        logger.info("retention pass", extra=fields(**stats))
        return stats

    def _pruner(self, table: str, policy: Policy, now: datetime) -> Callable[[], int]:
        assert policy.days is not None and policy.column is not None
        cutoff = (now - timedelta(days=policy.days)).isoformat(timespec="milliseconds")
        sql = (
            f"DELETE FROM {table} WHERE rowid IN "  # table and column come from POLICIES only
            f"(SELECT rowid FROM {table} WHERE {policy.column} < ? LIMIT ?)"
        )
        return lambda: self._db.execute(sql, (cutoff, self._batch))

    def _trimmer(self, hook: RetentionHook, now: datetime) -> Callable[[], int]:
        return lambda: hook.trim(now, limit=self._batch)

    def _size(self) -> int:
        if self._db.is_memory:
            return 0
        pages = self._db.query_one("PRAGMA page_count")
        size = self._db.query_one("PRAGMA page_size")
        return int(pages[0]) * int(size[0]) if pages and size else 0

    def _reclaim(self) -> str:
        """Give freed pages back to the disk, if the file is in incremental mode (SEC-03)."""
        if self._db.is_memory:
            return "memory"
        mode = self._db.query_one("PRAGMA auto_vacuum")
        if not mode or int(mode[0]) != 2:
            return "not incremental yet"  # the nightly backup switches it, once
        self._db.connection.execute("PRAGMA incremental_vacuum").fetchall()
        return "incremental"
