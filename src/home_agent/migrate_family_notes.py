"""Move already-shared legacy SQLite notes into the family's OpenViking space."""

from __future__ import annotations

import argparse
import os
import sqlite3
import sys
from contextlib import closing
from itertools import groupby
from pathlib import Path

from .family_notes import FamilyNotes, migration_lock_path, note_fields
from .home_store import DEFAULT_DB_PATH


def _migrate(db: sqlite3.Connection, notes: FamilyNotes) -> int:
    db.row_factory = sqlite3.Row
    # Take the snapshot under the same lock as all other writers, including
    # another migration. Never hold a SQLite transaction over network I/O.
    with notes.mutation():
        database = db.execute("PRAGMA database_list").fetchone()["file"]
        rows = db.execute("SELECT * FROM family_notes ORDER BY added_by, source, id").fetchall()
        if not rows:
            # A crash between the last SQL commit and releasing the pending batch.
            with notes.migration_batch(database, []):
                return 0
        for (author, source), group in groupby(rows, lambda r: (r["added_by"], r["source"])):
            entries = list(group)
            for start in range(0, len(entries), 50):
                batch = entries[start:start + 50]
                records = [note_fields(row) for row in batch]
                with notes.migration_batch(database, records):
                    ids = notes.save(records, added_by=author, source=source)
                    for note_id, note in zip(ids, records, strict=True):
                        saved = notes.get(note_id)
                        if not saved or note_fields(saved) != note:
                            raise RuntimeError("家庭资料回读核验失败")
                    _retire_verified_batch(db, batch)
    return len(rows)


def _retire_verified_batch(db: sqlite3.Connection, batch: list[sqlite3.Row]) -> None:
    # A later failure must never leave verified rows available for replay.
    with db:
        for row in batch:
            deleted = db.execute(
                """DELETE FROM family_notes WHERE id=:id AND category=:category
                   AND title=:title AND content=:content AND note_date=:note_date
                   AND added_by=:added_by AND source=:source AND created_at=:created_at""",
                dict(row),
            )
            if deleted.rowcount != 1:
                raise RuntimeError("旧资料已变更")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="核对旧版 SQLite 共享资料数量，默认只读。")
    parser.add_argument("--db", type=Path, default=os.getenv("HOME_AGENT_DB", DEFAULT_DB_PATH))
    parser.add_argument("--ovsa-dir", type=Path)
    parser.add_argument("--apply", action="store_true", help="迁入家庭 OpenViking，逐条核验后删除旧行")
    args = parser.parse_args(argv)
    path = args.db.expanduser().resolve()
    mode = "rw" if args.apply else "ro"
    try:
        with closing(sqlite3.connect(f"{path.as_uri()}?mode={mode}", uri=True)) as db:
            exists = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='family_notes'"
            ).fetchone()
            count = db.execute("SELECT COUNT(*) FROM family_notes").fetchone()[0] if exists else 0
            if not args.apply or not exists or (not count and not migration_lock_path(args.ovsa_dir, str(path)).exists()):
                print(f"旧版家庭共享资料共 {count} 条，未做修改。")
            else:
                moved = _migrate(db, FamilyNotes(ovsa_dir=args.ovsa_dir))
                print(f"已迁入家庭 OpenViking 并核验 {moved} 条，已清理对应旧记录。")
    except (sqlite3.Error, OSError, ValueError, RuntimeError, KeyError, IndexError):
        print("核对或迁移失败，未核验的旧记录已保留。请检查数据库和家庭 OpenViking 后重试。",
              file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
