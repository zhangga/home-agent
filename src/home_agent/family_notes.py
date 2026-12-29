"""Shared reference material lives only in the homeagent OpenViking namespace."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import tempfile
import threading
from contextlib import contextmanager
from datetime import date
from itertools import islice
from pathlib import Path

from .family_openviking import Conflict, FamilyOpenViking, Missing, family_directory
from .home_store import local_now

CATEGORIES = ("general", "study", "dictation")
NOTE_ID = r"[0-9a-f]{32}"
REVISION = r"[0-9a-f]{64}"
_FIELDS = ("category", "title", "content", "note_date")
_INVALID = "家庭 OpenViking 返回的资料格式异常，请核对原记录。"
_PENDING = ".family-notes-migration.{}.pending"


class NoteConflict(RuntimeError):
    """A newer version exists than the one confirmed by the client."""


class _FamilySpace(FamilyOpenViking):
    def __init__(self, ovsa_dir: Path):
        super().__init__(ovsa_dir)
        self.root = f"{self.user_root}/resources/family-notes"

    def read(self, note_id: str) -> str | None:
        try:
            raw = self.request("GET", "content/read", uri=self.uri(note_id), raw="true")["result"]
        except Missing:
            return None
        if not isinstance(raw, str):
            raise RuntimeError(_INVALID)
        return raw

    def uri(self, note_id: str) -> str:
        return f"{self.root}/{_check_id(note_id)}.md"

    def grep(self, pattern: str) -> list[str]:
        matches = self.request("POST", "search/grep", {
            "uri": self.root, "pattern": pattern, "strict": True, "files_with_matches": True,
            "case_insensitive": True, "node_limit": None,
        })["result"]
        if not isinstance(matches, dict) or not isinstance(matches.get("files"), list):
            raise RuntimeError(_INVALID)
        return matches["files"]

    def candidates(self, query: str, count: int, *, semantic: bool):
        if semantic:
            related = self.request("POST", "search/find", {
                "target_uri": self.root, "query": query, "level": 2,
                "limit": max(count, 50), "score_threshold": 0.35,
            })["result"]
            for hit in related["resources"]:
                yield hit["uri"]
            return
        if query:
            # Exact text is available immediately, even while OV is embedding a new note.
            terms = "|".join(re.escape(t) for t in query.split())
            yield from self.grep(terms)
            return

        offset = 0
        while True:
            page = self.request("GET", "fs/ls", uri=self.root, output="original",
                                sort_by="mtime", sort_order="desc", limit=100, offset=offset)
            for item in page["result"]:
                if not item.get("isDir"):
                    yield item["uri"]
            if not page.get("has_more") or not page["result"]:
                return
            offset += len(page["result"])


def _check_id(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(NOTE_ID, value):
        raise ValueError("请指定有效的家庭资料编号。")
    return value


def _check_revision(value: str):
    if not isinstance(value, str) or not re.fullmatch(REVISION, value):
        raise ValueError("请先查询并带回原记录的版本 revision。")


def _revision(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def migration_lock_path(ovsa_dir: Path | None, database: str) -> Path:
    return family_directory(ovsa_dir) / _PENDING.format(hashlib.sha256(database.encode()).hexdigest())


def note_fields(record) -> dict:
    """The exact fields that identify equivalent material, including legacy rows."""
    return {key: record[key] for key in _FIELDS}


def _content_id(record) -> str:
    key = json.dumps(list(note_fields(record).values()), ensure_ascii=False)
    return hashlib.sha256(key.encode()).hexdigest()[:32]


def _date(value: str) -> str:
    try:
        if isinstance(value, str) and date.fromisoformat(value).isoformat() == value:
            return value
    except ValueError:
        pass
    raise ValueError("note_date 必须为有效的 YYYY-MM-DD 日期")


def _validate(note: dict) -> dict:
    if not isinstance(note, dict) or note.keys() - {*_FIELDS, "id", "revision"}:
        raise ValueError("家庭资料仅支持类别、标题、正文、原日期及更正编号和版本。")
    if note.get("category") not in CATEGORIES:
        raise ValueError("资料类别应为 general、study 或 dictation。")
    clean = dict(note)
    for key, label, cap in (("title", "标题", 120), ("content", "正文", 1200)):
        value = note.get(key)
        if not isinstance(value, str) or not 1 <= len(value.strip()) <= cap:
            raise ValueError(f"家庭资料{label}需要 1–{cap} 字。")
        clean[key] = value.strip()
    if "id" in note:
        _check_id(note["id"])
        _check_revision(note.get("revision"))
    elif "revision" in note:
        raise ValueError("更正资料时请同时提供原编号 id 和版本 revision。")
    if "note_date" in note:
        _date(note["note_date"])
    return clean


def _encode(note: dict) -> str:
    metadata = {k: note[k] for k in ("category", "note_date", "source", "added_by", "created_at", "title")}
    return f'<!-- home-agent {json.dumps(metadata, ensure_ascii=False)} -->\n\n{note["content"]}'


def _decode(note_id: str, raw: str) -> dict:
    header, _, content = raw.partition("\n\n")
    try:
        if not header.startswith("<!-- home-agent ") or not header.endswith(" -->"):
            raise ValueError
        meta = json.loads(header[len("<!-- home-agent "):-4])
        note = _validate(dict(id=note_id, revision=_revision(raw), category=meta["category"], note_date=meta["note_date"],
                              title=meta["title"], content=content))
        for key in ("source", "added_by", "created_at"):
            if not isinstance(meta[key], str):
                raise ValueError
            note[key] = meta[key]
        return note
    except (KeyError, TypeError, ValueError):
        raise RuntimeError(_INVALID) from None


class FamilyNotes:
    def __init__(self, ovsa_dir: str | Path | None = None):
        self.ovsa_dir = family_directory(ovsa_dir)
        self._owner = threading.local()

    def mutation_stamp(self) -> int:
        """Invalidate short-lived speaker playback across local writers without copying notes."""
        try:
            fd = os.open(self.ovsa_dir / ".family-notes.lock", os.O_RDONLY | os.O_NOFOLLOW)
        except FileNotFoundError:
            return 0
        try:
            # A writer between validation and confirmation makes replay unsafe.
            # Never hold up speech or a withdrawal while waiting for this lock.
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            return os.fstat(fd).st_mtime_ns
        finally:
            os.close(fd)

    @contextmanager
    def mutation(self):
        """Serialize local MCP, admin and migration writes. No memory is kept in the lock."""
        if getattr(self._owner, "pid", None) == os.getpid():
            yield
            return
        try:
            fd = os.open(self.ovsa_dir / ".family-notes.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        except OSError:
            raise RuntimeError("无法锁定家庭 OpenViking 资料，请检查实例目录。") from None
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                os.utime(fd)
            except OSError:
                raise RuntimeError("无法锁定家庭 OpenViking 资料，请检查实例目录。") from None
            self._owner.pid = os.getpid()
            yield
        finally:
            self._owner.pid = None
            os.close(fd)

    @contextmanager
    def migration_batch(self, source: str, records: list[dict]):
        """Protect only an unconfirmed legacy batch, even if the process dies.

        The temporary interlock contains operation IDs only. It is never used
        for lookup, deduplication or answering a query. On failure keep it
        until the migration retries and commits the legacy cleanup.
        """
        with self.mutation():
            pending = migration_lock_path(self.ovsa_dir, source)
            if records:
                with tempfile.NamedTemporaryFile(dir=self.ovsa_dir, delete=False) as tmp:
                    tmp.write("".join(_content_id(n) + "\n" for n in records).encode("ascii"))
                Path(tmp.name).replace(pending)
            yield
            pending.unlink(missing_ok=True)

    def _check_migration(self, record: dict) -> None:
        for pending in self.ovsa_dir.glob(_PENDING.format("*")):
            if _content_id(record) in pending.read_text(encoding="ascii").splitlines():
                raise RuntimeError("该资料的迁移尚未核验完成，请先重试迁移，再更正或撤回。")

    def save(self, notes: list[dict], *, added_by: str, source: str) -> list[str]:
        return list(self.save_verified(notes, added_by=added_by, source=source))

    def save_verified(self, notes: list[dict], *, added_by: str, source: str) -> dict[str, str]:
        """Return IDs and revisions of the exact bytes confirmed in the family space."""
        with self.mutation():
            return self._save(notes, added_by=added_by, source=source)

    def check_revisions(self, revisions: dict[str, str]) -> None:
        space = _FamilySpace(self.ovsa_dir)
        for note_id, revision in revisions.items():
            raw = space.read(note_id)
            if raw is None or _revision(raw) != revision:
                raise NoteConflict("资料已撤回或变更，请重新核对，不能自动补写原文。")

    def _current_ids(self, space, notes):
        # An edit keeps its original URI. Find current content directly in OV,
        # including legacy files, without waiting for a semantic reindex.
        titles = {json.dumps(n["title"], ensure_ascii=False) for n in notes}
        try:
            candidates = space.grep("|".join(re.escape(title) for title in titles))
        except Missing:
            return {}  # First write to this collection.
        return {_content_id(n): n["id"] for n in self._read_matches(space, candidates, None, None, "")}

    def _save(self, notes: list[dict], *, added_by: str, source: str) -> dict[str, str]:
        if not isinstance(notes, list) or not 1 <= len(notes) <= 50:
            raise ValueError("每次请提供 1–50 条家庭资料。")
        validated = [_validate(n) for n in notes]
        space = _FamilySpace(self.ovsa_dir)
        current = self._current_ids(space, validated)
        now = local_now()
        operations = {}
        saved = {}
        revisions = {}
        for note in validated:
            note_id = note.get("id")
            if note_id is None:
                note.setdefault("note_date", now.date().isoformat())
                key = _content_id(note)
                note_id = current.get(key, key)
            raw = space.read(note_id)
            old = _decode(note_id, raw) if raw is not None else None
            if "id" in note and not old:
                raise ValueError("更正的资料已不存在，请先查证。")
            if "id" in note and note["revision"] != old["revision"]:
                raise NoteConflict("家庭资料已变化，请重新查询后再更正。")
            if old:
                note.setdefault("note_date", old["note_date"])
            values = note_fields(note)
            if current.setdefault(_content_id(values), note_id) != note_id:
                raise ValueError("已存在相同内容的家庭资料，请先核对两条资料的编号。")
            if note_id in saved:
                if saved[note_id] != values:
                    raise ValueError("同一份资料有多处冲突的更正。")
                continue
            saved[note_id] = values
            if old and note_fields(old) == values:
                revisions[note_id] = old["revision"]
                continue
            if old and "id" not in note:
                raise ValueError("该资料已有更正，请按编号核对，不能用旧内容覆盖。")
            if old:
                self._check_migration(old)
            record = dict(values, added_by=added_by, source=source, created_at=now.isoformat(timespec="microseconds"))
            guard = {"expected_sha256": note["revision"]} if old else {"if_absent": True}
            operations[note_id] = dict(uri=space.uri(note_id), mode="upsert", content=_encode(record), **guard)
            revisions[note_id] = _revision(operations[note_id]["content"])

        if operations:
            try:
                space.request("POST", "fs/mkdir", {"uri": space.root})
            except Conflict:
                pass  # Already created by another call or instance.
            try:
                space.request("POST", "content/batch-write", {
                    "root_uri": space.root, "operations": list(operations.values()), "wait": False,
                })
                # OV persists content before returning, but builds the semantic index asynchronously.
                for note_id, op in operations.items():
                    if space.read(note_id) != op["content"]:
                        raise RuntimeError(_INVALID)
            except Conflict as exc:
                raise NoteConflict("家庭资料已变化，请重新查询后再更正。") from exc
            except RuntimeError as exc:
                # A timeout can follow a successful commit. Retry verification
                # once, never replay a write that could undo a withdrawal.
                try:
                    self.check_revisions(revisions)
                except RuntimeError:
                    raise RuntimeError("家庭 OpenViking 写入未完全确认，请查询后重试。") from exc
        return revisions

    def get(self, note_id: str) -> dict | None:
        _check_id(note_id)
        raw = _FamilySpace(self.ovsa_dir).read(note_id)
        return _decode(note_id, raw) if raw is not None else None

    def find(self, *, category: str | None = None, query: str | None = None,
             note_date: str | None = None, limit: int = 20, offset: int = 0) -> list[dict]:
        if category is not None and category not in CATEGORIES:
            raise ValueError("不支持该资料类别。")
        if note_date is not None:
            _date(note_date)
        if query is not None and (not isinstance(query, str) or len(query) > 200):
            raise ValueError("查询词应为不超过 200 字的文字。")
        if type(limit) is not int or not 1 <= limit <= 51 or type(offset) is not int or not 0 <= offset < 2**31:
            raise ValueError("请核对查询数量和起始位置。")
        space = _FamilySpace(self.ovsa_dir)
        text = (query or "").strip()
        try:
            # A precise lookup (e.g. one dictation word) should not be diluted
            # by loosely related items. Try semantic recall if no literal hit survives.
            for semantic in (False, True) if text else (False,):
                candidates = space.candidates(text, offset + limit, semantic=semantic)
                results = self._read_matches(space, candidates, category, note_date, "" if semantic else text)
                matches = list(islice(results, offset + limit))
                if matches:
                    return matches[offset:]
        except Missing:
            return []  # No collection yet.
        except (KeyError, AttributeError, TypeError):
            raise RuntimeError(_INVALID) from None
        return []

    @staticmethod
    def _read_matches(space, candidates, category, note_date, text):
        seen = set()
        terms = text.casefold().split()
        for uri in candidates:
            # Never follow paths outside this collection or trust stale index excerpts.
            if not isinstance(uri, str) or not uri.startswith(space.root + "/") or uri in seen:
                continue
            match = re.fullmatch(f"({NOTE_ID})[.]md", uri[len(space.root) + 1:])
            if not match:
                continue
            seen.add(uri)
            note_id = match[1]
            raw = space.read(note_id)
            if raw is None:
                continue
            note = _decode(note_id, raw)
            if category and note["category"] != category and not (category == "study" and note["category"] == "dictation"):
                continue
            if note_date and note["note_date"] != note_date:
                continue
            body = (note["title"] + " " + note["content"]).casefold()
            if not terms or any(t in body for t in terms):
                yield note

    def delete(self, note_id: str, *, revision: str) -> bool:
        _check_id(note_id)
        _check_revision(revision)
        with self.mutation():
            space = _FamilySpace(self.ovsa_dir)
            raw = space.read(note_id)
            if raw is None:
                return False
            if revision != _revision(raw):
                raise NoteConflict("家庭资料已变化，请重新查询后再撤回。")
            self._check_migration(_decode(note_id, raw))
            return space.delete_and_confirm(space.uri(note_id))
