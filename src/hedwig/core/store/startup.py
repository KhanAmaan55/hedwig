"""The gate every start passes before anything reads the database (HRD-01, docs/30 §4).

Three steps, in this order, each refusing to start rather than guessing:

1. **Is the file sound?** `PRAGMA quick_check`. A corrupt database is never repaired in place
   (docs/05 §9): HEDWIG names the newest backup that passes its check and stops.
2. **Is it from this version or an older one?** A database written by a newer HEDWIG is refused
   (`SchemaTooNewError`, raised by the migration runner) without being touched.
3. **Migrate**, with the pre-migration backup the runner always takes first.

```
open ──► quick_check ──fail──► refuse: "hedwig restore <newest sound backup>"
              │ ok
              ▼
        newer schema? ──yes──► refuse: "install the newer HEDWIG, or restore"
              │ no
              ▼
        backup, then apply pending migrations ──► ready
```

The steps live here rather than in `wiring.py` so the order is readable in one place and
testable without building the whole application.
"""

from __future__ import annotations

from pathlib import Path

from hedwig.core.errors import HedwigError
from hedwig.core.logging import fields, get_logger
from hedwig.core.ports import Clock
from hedwig.core.store.backups import newest_sound
from hedwig.core.store.database import Database
from hedwig.core.store.migrations import Migration, MigrationRunner

logger = get_logger(__name__)


class DatabaseCorruptError(HedwigError):
    """The database failed its startup check. HEDWIG does not start on it."""

    code = "database_corrupt"
    http_status = 500


def open_database(
    database: Database,
    migrations: Path,
    *,
    clock: Clock,
    backups_dir: Path | None,
) -> list[Migration]:
    """Check, refuse or migrate. Returns the migrations applied, newest last."""
    problems = _first_lines(database.quick_check())
    if problems:
        backup = newest_sound(backups_dir) if backups_dir is not None else None
        remedy = (
            f"To go back to the newest sound backup, stop HEDWIG and run "
            f"`hedwig restore {backup.name}`."
            if backup is not None
            else "No sound backup was found. See docs/05 §9 before trying anything else."
        )
        logger.error(
            "database failed its startup check",
            extra=fields(problems=problems, backup=backup.name if backup else None),
        )
        raise DatabaseCorruptError(
            f"The database failed its check ({'; '.join(problems)}), so HEDWIG will not "
            f"start on it. Nothing was changed. {remedy}",
            problems=problems,
            backup=backup.name if backup is not None else None,
        )
    return MigrationRunner(database, migrations, clock=clock, backup_dir=backups_dir).run()


def _first_lines(problems: list[str], keep: int = 2, width: int = 160) -> list[str]:
    """SQLite reports damage as one string of many lines; a person needs the first two."""
    lines = [
        line.strip()
        for problem in problems
        for line in problem.splitlines()
        if line.strip() and not line.startswith("***")
    ]
    return [line[:width] for line in lines[:keep]]
