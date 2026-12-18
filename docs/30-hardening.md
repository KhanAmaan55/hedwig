# 30 — Phase 8: Hardening

**Status:** Design · planned 2026-12-18; decisions D1–D4 taken; HRD-01 and HRD-03 built (2026-12-18) · **Depends on:** [05](05-data-model-and-database.md), [17](17-backend-architecture.md), [20](20-testing-strategy.md), [21](21-security-privacy-ethics.md), [22](22-roadmap.md) §3 Phase 8 · **Stories:** HRD-01 … HRD-08 in [29](29-backlog.md) §4.14

---

## 1. Purpose

The roadmap's Phase 8 asks for "something that can be relied on for years". The features exist:
every story in the backlog is done except COG-03, which is deferred on purpose. Phase 8 does
not add features. It makes what exists:

- **installable:** one command on a clean machine, with upgrades that cannot lose data;
- **bounded:** a year of use stays under 1 GB, and no table grows without limit;
- **measured:** evals run every night against recorded baselines, and latency is known on
  real hardware;
- **true to its documents:** every doc matches the code, and a test catches drift.

This document is the design. The stories in [29](29-backlog.md) §4.14 are what gets built.

---

## 2. Where Phase 8 starts

Surveyed against the code on 2026-12-18, `main` at `c99f251`.

| Roadmap deliverable ([22](22-roadmap.md) §3) | State today | Evidence |
|---|---|---|
| Backup, restore, `hedwig doctor` | **Done** (SEC-03) | `core/store/backups.py`, `doctor.py`, `test_backups_and_doctor.py` |
| Compaction | **Partial.** Nightly `incremental_vacuum`; no weekly compact job, and the retention policies in [05](05-data-model-and-database.md) §7 are not built. Only `span` is pruned (30 days) | `core/tracing.py` `RETENTION`; no prune for `event`, `working_set_log`, `memory_access`, `emotion_history`, `llm_call` |
| Packaging: `uv tool install` | **Broken.** `MIGRATIONS_DIR` is found relative to the source checkout (`wiring.py:97`). An installed wheel has no `migrations/` folder, so a fresh install cannot create its database | `wiring.py`, `pyproject.toml` `[tool.hatch.build.targets.wheel]` |
| Service install | **Missing.** Designed as `hedwig install-service` ([17](17-backend-architecture.md) §10), not built. In production Electron always spawns `hedwig serve`, so it would clash with a running service | `electron/main.ts` `startBackend` |
| Upgrade path with migration backups | **Partial.** A pre-migration backup is taken (`pre-NNNN-…`). A database *newer* than the code is not refused: unknown applied versions are ignored | `core/store/migrations.py` `pending()` |
| Startup integrity check | **Missing.** `Database.integrity_check()` says HEDWIG refuses to start on a corrupt database, but nothing calls it at startup | `core/store/database.py:222` |
| Token in the OS keychain | **Missing**, as ADR-0022 planned. The token is a `0600` file | `core/token.py` |
| Optional SQLCipher | **Deferred by design.** [21](21-security-privacy-ethics.md) §5 recommends full-disk encryption; trigger is a user request or a shared machine | — |
| Full eval suite in nightly CI with baselines | **Partial.** Recall runs on recorded vectors in every PR. Honesty, model fitness and corrections are live scripts run by hand. No nightly workflow, no baselines file. Several evals in [20](20-testing-strategy.md) §7 do not exist yet | `tests/evals/`, `scripts/eval_*.py`, `.github/workflows/ci.yml` |
| Long-horizon soak | **Partial.** Unit tests simulate a year of scheduling and drift. No whole-system year | `test_scheduler.py`, `test_personality_drift.py` |
| Performance pass | **Not started.** OBS-01 spans and metrics give the measurement tools | `core/tracing.py`, `/v1/metrics` |
| Documentation review | **Not started.** Known drift: the backlog's capability table (voice row) | [29](29-backlog.md) §3.2 |

The two surprises are real bugs that block the exit criterion "a fresh install on a clean
machine works from one command": the missing migrations and the unrefused newer database.

---

## 3. Design overview

Phase 8 adds no new subsystem. It adds four thin pieces around modules that exist, each
replaceable on its own.

```mermaid
graph TB
    subgraph install["Install and upgrade (HRD-01, HRD-02)"]
        W["wheel with migrations inside"] --> B["startup gate<br/><small>quick_check · schema not newer · migrate with backup</small>"]
        S["hedwig install-service<br/><small>launchd · systemd --user</small>"] --> B
        E["Electron"] -->|"API answers? attach<br/>else spawn"| B
    end

    subgraph bounded["Bounded growth (HRD-03, HRD-04)"]
        R["core/store/retention.py<br/><small>policy per table · arch test</small>"] --> C["storage.retention · nightly"]
        H1["bus · scheduler: trim old rows"] -.->|"registered hook"| C
        H2["emotion: thin the timeline"] -.->|"registered hook"| C
        Y["soak: one simulated year"] -->|"asserts"| R
    end

    subgraph measured["Measured (HRD-05, HRD-07)"]
        EV["tests/evals · baselines.json"] --> N["nightly.yml<br/><small>recorded evals + soak</small>"]
        EV --> L["scripts/evals.py --live<br/><small>release gate, on your machine</small>"]
        P["scripts/bench.py"] -->|"reads spans"| T[("span · llm_call")]
    end

    subgraph secured["Secured (HRD-06)"]
        SS["SecretStore port"] --> K["keychain"]
        SS --> F["0600 file · fallback"]
    end

    D["docs check (HRD-08)<br/><small>links · status headers · ADR index</small>"]
```

Rules this design keeps:

- **No new infrastructure.** Everything runs in the one process and the one SQLite file. The
  nightly workflow uses free GitHub-hosted runners (the repository is public).
- **Each module owns its own data's retention.** The compact job runs policies; it does not
  know what a memory access or a mood is. Modules hand it hooks at wiring time, by composition.
- **Decisions that needed the user** are listed in §6, with what was decided on 2026-12-18.

---

## 4. Stories

### HRD-01 — Installable and upgradable from one command · P0 · M · **Built 2026-12-18**

**Why first:** the wheel is broken without it, and every other install story builds on it.

1. **Migrations ship inside the package.** `git mv migrations src/hedwig/migrations`, found with
   `importlib.resources.files("hedwig") / "migrations"`. Checksums are of file contents, so
   moving the files changes no recorded checksum. Scripts and tests use the one constant.
2. **The startup gate** (in `wiring.py`, before anything subscribes):
   - `PRAGMA quick_check` → on failure, refuse to start and name the newest good backup
     ([05](05-data-model-and-database.md) §9). The full `integrity_check` stays nightly, in the
     backup task, because on a year-old database it takes seconds.
   - **Refuse a database newer than the code**: an applied version this build does not have
     means a downgrade. Say which version is needed; never touch the file.
   - Migrate, with the pre-migration backup as today.
3. **`hedwig --version`** prints the package version and the schema version.
4. **A fresh-install CI job:** `uv build`, install the wheel into a clean virtual environment
   outside the checkout, point HEDWIG at a throwaway data folder, then run `hedwig doctor`
   (Ollama missing is expected and reported) and `hedwig serve` until `/v1/health` answers.
5. **An upgrade test:** a database made at the previous release's schema, opened by the new
   code. A pre-migration copy exists and every migration applied.

```mermaid
sequenceDiagram
    participant U as hedwig serve
    participant G as startup gate
    participant DB as hedwig.db
    participant BK as backups/
    U->>G: open
    G->>DB: PRAGMA quick_check
    alt corrupt
        G-->>U: refuse · "restore backups/hedwig-2026-12-17.db"
    end
    G->>DB: applied versions
    alt newer than this build
        G-->>U: refuse · "this database needs HEDWIG with migration 0031"
    end
    G->>BK: pre-0025-… (only if migrations are pending)
    G->>DB: apply pending, one transaction each
    G-->>U: ready
```

**Tradeoff:** `quick_check` skips index-to-table consistency, which the full check covers. The
full check still runs nightly before a backup is kept, so at worst a fault is found within a day.

#### As built

All five points above, plus three things the build turned up:

- **Configuration had the same flaw as the migrations.** `config/` and `.env` were found next to
  the source tree, so an installed copy had nowhere to put its settings, and looked for a `.env`
  inside its install folder. A copy not run from a checkout (`FROM_CHECKOUT`) now reads
  `~/.hedwig/hedwig.local.toml` and no `.env`. The checked-in `config/hedwig.toml` only restates
  the defaults in code; a test keeps the two equal, so its absence changes nothing.
- **`/v1/health` never filled in `schema_version`** ("null until the store lands"). It now
  reports the newest migration applied, by a read-only query, since health is polled.
- **"Untouched" means the same schema and rows, not the same bytes.** Opening a WAL database
  moves SQLite's file-change counter in the header (bytes 24–27, 92–95), so the newer-schema
  test compares a full SQL dump.

A refused start ends `hedwig serve` with exit status 1 and the gate's own words. The fresh
install check is `scripts/check_install.py`, run by the CI job "Fresh install"; it needs no model,
because HEDWIG answers health with a 503 when Ollama is unreachable, which counts as started.
Tests: `tests/integration/test_startup_gate.py` (13), and the health test now checks the schema.

### HRD-02 — Runs as a service, and the app attaches to it · P1 · M · Depends on HRD-01

- `hedwig install-service` / `uninstall-service` write a **launchd agent** (macOS,
  `~/Library/LaunchAgents`) or a **systemd user unit** (Linux, `~/.config/systemd/user`). The
  file is generated from a template, never needs root, and runs `hedwig serve` from the
  installed path. Windows is out of scope ([01](01-vision-and-scope.md) §7 names a Mac or Linux host).
- `hedwig doctor` reports whether the service is installed and running.
- **Electron attaches first.** In production it asks `/v1/health`. If HEDWIG answers, the window
  attaches and does not own the backend's life; if not, it spawns `hedwig serve` as today.
  Without this, a running service makes the spawned backend fail on the port and the app quit.

**Tradeoff:** generated unit files rather than a cross-platform service library: no new
dependency, two small templates to keep right, both tested by rendering and parsing.

### HRD-03 — Bounded growth: retention and nightly trimming · P0 · L · **Built 2026-12-18**

The policies in [05](05-data-model-and-database.md) §7, built and enforced.

- **`core/store/retention.py`** declares a policy for **every** table, like
  `privacy/tables.py` does for purge. An architecture test fails when a migration adds a table
  without one, so a new module cannot grow forever by accident. Policy kinds:

  | Kind | Meaning | Examples (draft) |
  |---|---|---|
  | `KEEP` | The record is the product, or tiny | `message`, `turn`, `belief`, `goal`, `purge_receipt` |
  | `LIFECYCLE` | Bounded by its owner's own rules | `episode` (decay, forgetting), `memory_embedding` |
  | `PRUNE(days)` | Rows older than N days are deleted | `working_set_log` 90, `span` 30, `task_run` 90, `processed_event` 90 |
  | `HOOK(owner)` | The owning module reduces them | `memory_access` → aggregate after 30 d; `emotion_history` → hourly after 30 d, daily after a year |

- **Events.** `event` rows older than 90 days are removed once every durable subscriber has
  processed them. Dead-lettered events are kept until resolved. They are deleted, not
  archived (decision D3).
- **`llm_call` prompts** older than 7 days lose their `prompt_ref` blob; the row (model, tokens,
  timings) is kept for metrics.
- **`storage.compact`**, a weekly scheduled job: run every policy in batches, yielding between
  batches as reflection does (`lease.should_yield()`), then `incremental_vacuum`. It records
  before and after sizes in `task_run`; `hedwig doctor` shows the last result.
- **Purge interplay:** pruning only removes rows, so purge stays complete (ADR-0024). No new
  place holds user content (D3).

```mermaid
graph LR
    J["storage.compact · weekly"] --> P["generic PRUNE policies<br/><small>batched DELETE by age</small>"]
    J --> H["owner hooks<br/><small>memory · emotion</small>"]
    J --> EV["events: processed by all durable subscribers, > 90 d"]
    P & H & EV --> V["incremental_vacuum"] --> R["task_run: bytes before / after"]
```

**Tradeoff:** hooks owned by memory and emotion rather than SQL in one place: the compact job
stays ignorant of their schemas, so either module can be replaced; the price is two small
interfaces to test.

#### As built

Recorded in [ADR-0027](adr/0027-every-table-declares-its-retention.md); policies in
[05](05-data-model-and-database.md) §7. Where it differs from the design above, and why:

- **Nightly, not weekly** (`storage.retention`): batches of 500 are cheap, the nightly backup
  already vacuums, and "older than N days" then holds to within a day.
- **Owners are bus, emotion and scheduler**, not memory. `memory_access` needs no rollup: each
  access already updates the memory's count and last-access time, so its rows are a pure log,
  pruned at 30 days by the generic policy.
- **The mood timeline keeps a recorded state per hour or day, not an average**: it stays made of
  states HEDWIG was in, and needs no new `cause` in the schema. A state a message cites
  (`message.emotion_ref`) is never removed.
- **`llm_call` is kept whole**: `/v1/metrics` counts it and a counter must never go down; it
  holds no prompts. Audits (`tool_call`, `egress_log`) are kept whole too.
- **`span` keeps its own 30-day job**, named as its `lifecycle` bound rather than moved.
- **Migration 0025 adds four indexes** so the "is anything still pointing at this?" checks do
  not scan whole tables at a year's size. Indexes only, no data change.
- The job stops between batches when the user starts talking; the run is recorded incomplete and
  the next tick resumes. `hedwig doctor` shows the last pass and warns after eight days without
  one.

Tests: `tests/integration/test_retention.py` (8; each guard confirmed to fail its test when
removed) and an architecture test that every table has a policy.

### HRD-04 — One simulated year · P1 · L · Depends on HRD-03

A scenario test, `tests/soak/`, marked `soak` and kept out of the PR run:

- `FakeClock`, `RecordedProvider` and deterministic vectors drive **20 turns a day for 365 days**
  through the real turn graph, scheduler, reflection, maintenance, backup and compact jobs.
- It asserts the exit criteria in [22](22-roadmap.md) §3 Phase 8:
  - hot database under 1 GB, and the row count of every `PRUNE` table flat in the last quarter;
  - recall on facts planted in month one not below the baseline;
  - every personality trait within its caps;
  - every scheduled job ran, none dead-lettered;
  - backup → corrupt the live file → restore → the year's data is back.
- **The real 30-day install** cannot be simulated. `hedwig doctor --report` appends one line a
  day (sizes, row counts, p95 latencies from spans) to a local file in the data folder. Thirty
  days of it is the evidence; nothing leaves the machine.

**Tradeoff:** a year in recorded replies tests growth and lifecycle, not model quality. Model
quality is HRD-05's job.

### HRD-05 — Evals with baselines, every night · P1 · L

- **`tests/evals/baselines.json`** holds each eval's last accepted score and its gate from
  [20](20-testing-strategy.md) §7. A run compares and reports; a gate failure fails the run.
- **Two tiers:**
  - **Recorded** (deterministic, no model): recall and held-out recall, honesty judges, the
    injection corpus, offline (INV-7), merge precision on labelled pairs, summary fidelity by
    entity overlap on recorded summaries, the soak. Runs in **`.github/workflows/nightly.yml`**
    on a `schedule:` trigger, free on GitHub-hosted runners.
  - **Live** (needs Ollama): honesty adversarial, model fitness, corrections, personality
    adherence, sycophancy, latency. One runner, `scripts/evals.py --live`, folds the existing
    `eval_*.py` scripts together; run on your machine as the release gate. Where it runs is
    decision D1.
- **Missing evals to add:** a 60-document injection red-team corpus (zero gate; today's
  coverage is unit tests), the offline test, merge precision, summary fidelity. Persona
  consistency and sycophancy are trend reports, not gates ([20](20-testing-strategy.md) §7.1).

```mermaid
graph LR
    subgraph nightly["GitHub nightly · free · no model"]
        R1["recorded evals"] --> G1{"gates vs baselines.json"}
        S1["soak (HRD-04)"] --> G1
    end
    subgraph release["your machine · before a release"]
        L1["scripts/evals.py --live<br/><small>Ollama</small>"] --> G2{"gates · zero gates"}
    end
    G1 & G2 --> B[("baselines.json<br/><small>updated only by a reviewed commit</small>")]
```

**Tradeoff:** live evals outside CI means a model regression is caught at release, not
overnight. It avoids slow, flaky CPU runs in CI and a self-hosted runner (D1).

### HRD-06 — The token in the OS keychain · P2 · M · Opt-in (decision D2)

- A **`SecretStore` port** (named in `core/config.py` but not built) with two adapters:
  `KeychainSecretStore` (the `keyring` library: macOS Keychain, Windows Credential Manager,
  Linux Secret Service) and `FileSecretStore` (today's `0600` file, unchanged).
- Chosen by `security.token_store = "file" | "keychain"`. Moving between them migrates the
  token and removes the old copy.
- The backend caches the token in memory. A mismatch triggers a re-read at most once a second,
  so `hedwig token rotate` still takes effect without a restart, and wrong tokens cannot
  hammer the keychain.
- The CLI and Electron already get the token through `hedwig token show`; they do not change.
- `hedwig doctor` says where the token lives.

**Tradeoff and risk:** on macOS a keychain item is tied to the program that created it. After
an upgrade of the Python interpreter, the keychain may ask "allow access?", and a launchd
service has no screen to ask on, so it would fail to start. That is why D2 recommends
keychain as an option, not the default, until the 30-day install shows it behaves.

### HRD-07 — Performance pass · P2 · M · Depends on HRD-04

Measure first; fix only what the numbers show.

- **`scripts/bench.py`** builds a year-scale database with the HRD-04 generator, then runs a
  fixed set of live turns against Ollama on your machine and reads the spans.
- **Targets** ([01](01-vision-and-scope.md) §6, [17](17-backend-architecture.md) §7): p95 first
  token ≤ 2 s idle and ≤ 2.5 s with background work running; retrieval p95 < 100 ms (the
  sqlite-vec revisit trigger in [05](05-data-model-and-database.md) §8); nightly reflection and
  compaction within their `max_runtime`.
- Results and the reference hardware are written into [19](19-observability.md). Each target
  missed becomes its own story with the measurement attached.

### HRD-08 — Documents match the code · P1 · M · Last

- **Automated, in `tests/architecture/test_docs.py`:**
  - every relative link and `file:line` reference resolves;
  - every doc has a `**Status:**` header;
  - every ADR file is listed in `docs/adr/README.md`;
  - every module in `src/hedwig` appears in the README's implementation-status table.
- **A human pass** over every document's status header and diagrams, ADRs current, and the
  backlog's capability table reassessed.

---

## 5. Sequencing

```mermaid
graph LR
    H1["HRD-01 install + gate"] --> H2["HRD-02 service"]
    H3["HRD-03 retention"] --> H4["HRD-04 simulated year"]
    H4 --> H5["HRD-05 nightly evals"]
    H4 --> H7["HRD-07 performance"]
    H6["HRD-06 keychain"]
    H2 & H5 & H6 & H7 --> H8["HRD-08 docs"]
```

Order to build: **HRD-01 → HRD-03 → HRD-04 → HRD-05 → HRD-02 → HRD-07 → HRD-06 → HRD-08.**
HRD-01 and HRD-03 fix things that are wrong today; the soak then proves them; the nightly
workflow keeps them proven.

---

## 6. Decisions

Under the project's guardrails these are not decided by the architect alone.

| # | Decision | Options | Decided (2026-12-18, by the user: the recommended option each time) |
|---|---|---|---|
| **D1** | Where live-model evals run | (a) your machine, by hand, as the release gate · (b) GitHub-hosted runners with Ollama on CPU, free but slow (a 4B model on 4 vCPUs) and likely flaky · (c) a self-hosted runner on your Mac: fast, but on a public repository it can be made to run code from other people's pull requests unless locked down | **(a)**, with recorded evals nightly in GitHub |
| **D2** | Keychain support | add `keyring` (MIT) as a dependency, keychain opt-in · keychain by default · not now | **Opt-in**, file stays the default |
| **D3** | Old events | delete processed events after 90 days · archive them to `archive/events-YYYY-MM.jsonl.gz` as [05](05-data-model-and-database.md) §7 says | **Delete.** Messages and turns already keep the raw record; an archive would be a second place holding user content that purge must also reach. Changes a documented decision, so [05](05-data-model-and-database.md) §7 would be updated |
| **D4** | Desktop app distribution | Phase 8 delivers `uv tool install` + service, the app runs from the checkout · also build an unsigned `.dmg` (adds a build dependency) · signed and notarised app (needs a paid Apple Developer membership) | **The first.** A packaged app waits for a trigger (§8) |

SQLCipher is **not** proposed: [21](21-security-privacy-ethics.md) §5 recommends full-disk
encryption and sets the trigger (a user request or a shared machine). Neither has happened.

---

## 7. Tradeoffs

| Decision | Gained | Given up | Revisit if |
|---|---|---|---|
| Retention declared per table, with an architecture test | A new table cannot grow forever unnoticed | Every migration must also pick a policy | Never; it is the point |
| Owner hooks for aggregate and downsample | Compact job stays schema-ignorant; modules replaceable | Two small interfaces | A third owner needs the same shape → generalise then |
| `quick_check` at startup, full check nightly | Start stays fast on a large file | Index faults found within a day, not at start | Start time has headroom with the full check |
| Live evals on your machine | No flaky CI, no self-hosted runner risk | Regressions found at release, not overnight | A trusted GPU runner exists |
| Simulated year with recorded replies | Fast, deterministic, nightly | Says nothing about model quality | — |
| Keychain opt-in | No surprise prompts that stop a headless service | The file remains the common case | The 30-day install shows no prompt issues → make it the default on macOS |
| Delete old events (D3) | One place for content; purge stays simple | No event replay beyond 90 days | Re-derivation from events is ever needed |

---

## 8. Not in Phase 8

| Item | Trigger |
|---|---|
| SQLCipher at-rest encryption | User request or a shared-machine install ([21](21-security-privacy-ethics.md)) |
| Packaged, signed desktop app | Someone other than the developer installs HEDWIG |
| Windows service install | A Windows user |
| Encrypted export, import | Users move or share exports ([21](21-security-privacy-ethics.md) §7) |
| COG-03 approvals | The first tool with a side effect |

---

## 9. Future improvements

- **Make the keychain the macOS default** once the 30-day install shows no prompts.
- **A trend view of nightly results** in the inspector's telemetry tab, read from the
  baselines history in git.
- **Auto-tuning retention** from the 30-day report, if real growth differs from the
  [05](05-data-model-and-database.md) §7 estimates.
- **`hedwig upgrade`** that installs the new version and runs the gate in one step, once there are
  releases to upgrade between.
