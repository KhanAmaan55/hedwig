# ADR-0027 — Every table declares how long it keeps rows; old rows are deleted, not archived

**Status:** Accepted
**Date:** 2026-12-18
**Affects:** docs/05 §7, docs/30 §4 (HRD-03), `core/store/retention.py`, `core/bus/in_process.py`, `emotion/store.py`, `core/scheduler/scheduler.py`, `doctor.py`, migration 0025

## Context

docs/05 §7 set a target, under 1 GB of hot database after a year, and a policy for each large
table. None of it was built except the 30-day span job. Every log table grew without limit,
and nothing would notice a new one doing the same.

docs/05 §7 also said old events would be archived to monthly compressed files. Since then
ADR-0024 made erasure one sweep over a classified schema, verified against the file. An archive
outside the database is a second place holding the user's words that erasure would have to reach
and verify.

## Decision

1. **Every table declares a policy** in `core/store/retention.py`: `keep`, `lifecycle` (bounded
   by its owner's existing rules, which are named), `prune(days, column)`, or `owned(owner)`. An
   architecture test fails on a table without one, the same way `privacy/tables.py` makes every
   table classified for purge.
2. **Simple logs are pruned by the retention job**: `memory_access` after 30 days, because counts
   and last access already live on the memory; `working_set_log` after 90, the window *Why?*
   answers for.
3. **Rules that need a module's knowledge stay with that module.** The bus removes events after 90
   days with their delivery records, keeping any event an open dead letter holds. Emotion thins
   its timeline to one recorded state an hour after 30 days and one a day after a year, never
   removing a state a message cites. The scheduler trims runs after 90 days, keeping each task's
   newest run and its resume point. Each owner hands the job a `RetentionHook` at wiring time, so
   the job knows no schema but its own registry.
4. **Old rows are deleted, not archived** (decision D3, taken by the user on 2026-12-18). The
   message and turn records are kept for good, so nothing that can be re-derived is lost.
5. **The job runs nightly** (`storage.retention`), in batches of 500, stops when the user starts
   talking, then runs `incremental_vacuum` and records rows removed and bytes before and after.
   The doctor shows the last pass.

## Consequences

- Growth is bounded by rule, and a new table must take a position on it.
- *Why?* for a reply older than 90 days no longer lists the memories recalled; the reply, its
  citations and the mood it was written in remain.
- The mood timeline is coarser with age. It is still made of states HEDWIG was actually in, not
  computed averages, so a thinned row needs no new cause in the schema.
- `llm_call` is kept whole: `/v1/metrics` counts it, and a Prometheus counter must never go
  down. It stores no prompts (the 7-day prompt rule in docs/05 §7 had nothing to act on).
- Audits (`tool_call`, `egress_log`) are kept whole on purpose.

## Alternatives

- **Archive old events to files (docs/05 §7 as written).** Rejected: a second home for user
  content outside the purge sweep and its verification, for a replay nobody needs beyond the
  24-hour recovery window.
- **One central SQL list of all deletions.** Rejected: the retention job would have to know how
  emotion cites messages and how the scheduler resumes, coupling it to every owner's schema.
- **Hourly averages for the mood timeline (docs/05 §7 as written).** Rejected: averages are
  states HEDWIG was never in, and storing them needs a schema change for a new cause.
- **A weekly job, as first planned (docs/30).** Rejected for nightly: batches are cheap, the
  nightly backup already vacuums, and "older than N days" then holds to within a day.

**Revisit if** a year-scale database (HRD-04) is still over 1 GB, or a reader needs a pruned
table further back than its window.
