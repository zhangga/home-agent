"""Shared reference material lives only in the homeagent OpenViking namespace."""

from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import date
from http.client import HTTPConnection, HTTPException, HTTPSConnection
from itertools import islice
from pathlib import Path
from urllib.parse import urlencode, urlsplit

from .home_delivery import DEFAULT_OVSA_DIR
from .home_store import local_now
from .ovsa_status import read_ovsa_agents

CATEGORIES = ("general", "study", "dictation")
NOTE_ID = r"[0-9a-f]{32}"
_FIELDS = ("category", "title", "content", "note_date")
_UNAVAILABLE = "无法访问家庭 OpenViking，请核对麦克的连接配置和服务状态。"
_INVALID = "家庭 OpenViking 返回的资料格式异常，请核对原记录。"


class _Missing(RuntimeError):
    pass


class _Conflict(RuntimeError):
    pass


class _FamilySpace:
    """Resolve only Mike's connection, never the calling agent's OV credentials."""

    def __init__(self, ovsa_dir: Path):
        try:
            agent = read_ovsa_agents(ovsa_dir).get("homeagent", {})
            path = Path(agent.get("ovConfig", "data/homeagent/ov.conf")).expanduser()
            if not path.is_absolute():
                path = ovsa_dir / path
            config = json.loads(path.read_text(encoding="utf-8"))
            url = urlsplit(config["url"])
            if (url.scheme not in ("http", "https") or not url.hostname or url.username
                    or url.password or url.query or url.fragment):
                raise ValueError
            if url.scheme == "http" and url.hostname not in ("localhost", "127.0.0.1", "::1"):
                raise ValueError
            self.host, self.port = url.hostname, url.port
            self.connection = HTTPSConnection if url.scheme == "https" else HTTPConnection
            self.prefix = url.path.rstrip("/") + "/api/v1/"
            self.headers = {"Accept": "application/json", "Content-Type": "application/json"}
            for key, header in (("api_key", "X-API-Key"), ("account", "X-OpenViking-Account"),
                                ("user", "X-OpenViking-User"), ("agent", "X-OpenViking-Agent")):
                if config.get(key):
                    self.headers[header] = config[key].strip()
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            raise RuntimeError(_UNAVAILABLE) from None
        status = self.request("GET", "system/status")["result"]
        user = status.get("user") if isinstance(status, dict) else None
        if (not isinstance(user, str) or not re.fullmatch(r"[a-zA-Z0-9_@.-]+", user)
                or user in (".", "..") or status.get("initialized") is False):
            raise RuntimeError(_UNAVAILABLE)
        self.root = f"viking://user/{user}/resources/family-notes"

    def request(self, method: str, route: str, body: dict | None = None, **params) -> dict:
        # Direct connections prevent ambient proxy config or redirects forwarding a family key.
        conn = self.connection(self.host, self.port, timeout=10)
        try:
            path = self.prefix + route + ("?" + urlencode(params) if params else "")
            data = json.dumps(body, ensure_ascii=False).encode() if body is not None else None
            conn.request(method, path, body=data, headers=self.headers)
            response = conn.getresponse()
            payload = json.loads(response.read())
            if not isinstance(payload, dict):
                raise RuntimeError(_UNAVAILABLE)
            if response.status == 404 and (payload.get("error") or {}).get("code") == "NOT_FOUND":
                raise _Missing("未找到该家庭资料。")
            if response.status == 409:
                raise _Conflict("家庭资料同时发生了变化，请重新查询后再试。")
            if response.status != 200 or payload.get("status") != "ok" or payload.get("result") is None:
                raise RuntimeError(_UNAVAILABLE)
            return payload
        except (HTTPException, OSError, ValueError, TypeError, AttributeError):
            raise RuntimeError(_UNAVAILABLE) from None
        finally:
            conn.close()

    def read(self, note_id: str) -> str | None:
        try:
            raw = self.request("GET", "content/read", uri=self.uri(note_id), raw="true")["result"]
        except _Missing:
            return None
        if not isinstance(raw, str):
            raise RuntimeError(_INVALID)
        return raw

    def uri(self, note_id: str) -> str:
        return f"{self.root}/{_check_id(note_id)}.md"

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
            matches = self.request("POST", "search/grep", {
                "uri": self.root, "pattern": terms, "strict": True, "files_with_matches": True,
                "case_insensitive": True, "node_limit": None,
            })["result"]
            yield from matches["files"]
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


def _date(value: str) -> str:
    try:
        if isinstance(value, str) and date.fromisoformat(value).isoformat() == value:
            return value
    except ValueError:
        pass
    raise ValueError("note_date 必须为有效的 YYYY-MM-DD 日期")


def _validate(note: dict) -> dict:
    if not isinstance(note, dict) or note.keys() - {*_FIELDS, "id"}:
        raise ValueError("家庭资料仅支持类别、标题、正文、原日期及更正编号。")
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
        note = _validate(dict(id=note_id, category=meta["category"], note_date=meta["note_date"],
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
        self.ovsa_dir = Path(ovsa_dir or os.getenv("HOME_AGENT_OVSA_DIR") or DEFAULT_OVSA_DIR).expanduser()

    def save(self, notes: list[dict], *, added_by: str, source: str) -> list[str]:
        if not isinstance(notes, list) or not 1 <= len(notes) <= 50:
            raise ValueError("每次请提供 1–50 条家庭资料。")
        validated = [_validate(n) for n in notes]
        space = _FamilySpace(self.ovsa_dir)
        now = local_now()
        operations = {}
        saved = {}
        for note in validated:
            note_id = note.get("id")
            if note_id is None:
                note.setdefault("note_date", now.date().isoformat())
                key = json.dumps([note[k] for k in _FIELDS], ensure_ascii=False)
                note_id = hashlib.sha256(key.encode()).hexdigest()[:32]
            raw = space.read(note_id)
            old = _decode(note_id, raw) if raw is not None else None
            if "id" in note and not old:
                raise ValueError("更正的资料已不存在，请先查证。")
            if old:
                note.setdefault("note_date", old["note_date"])
            values = {k: note[k] for k in _FIELDS}
            if note_id in saved:
                if saved[note_id] != values:
                    raise ValueError("同一份资料有多处冲突的更正。")
                continue
            saved[note_id] = values
            if old and all(old[k] == v for k, v in values.items()):
                continue
            if old and "id" not in note:
                raise ValueError("该资料已有更正，请按编号核对，不能用旧内容覆盖。")
            record = dict(values, added_by=added_by, source=source, created_at=now.isoformat(timespec="seconds"))
            guard = {"expected_sha256": hashlib.sha256(raw.encode()).hexdigest()} if old else {"if_absent": True}
            operations[note_id] = dict(uri=space.uri(note_id), mode="upsert", content=_encode(record), **guard)

        if operations:
            try:
                space.request("POST", "fs/mkdir", {"uri": space.root})
            except _Conflict:
                pass  # Already created by another call or instance.
            try:
                space.request("POST", "content/batch-write", {
                    "root_uri": space.root, "operations": list(operations.values()), "wait": False,
                })
                # OV persists content before returning, but builds the semantic index asynchronously.
                for note_id, op in operations.items():
                    if space.read(note_id) != op["content"]:
                        raise RuntimeError(_INVALID)
            except RuntimeError as exc:
                raise RuntimeError("家庭 OpenViking 写入未完全确认，请查询后重试。") from exc
        return list(saved)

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
        except _Missing:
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

    def delete(self, note_id: str) -> bool:
        _check_id(note_id)
        space = _FamilySpace(self.ovsa_dir)
        try:
            result = space.request("DELETE", "fs", uri=space.uri(note_id), recursive="false", wait="true")["result"]
        except _Missing:
            return False
        if not isinstance(result, dict) or result.get("uri") != space.uri(note_id):
            raise RuntimeError(_INVALID)
        return result.get("estimated_deleted_count") != 0
