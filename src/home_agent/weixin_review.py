"""Require a sharing decision on the existing SuperAgent action, before delivery.

Only the instance's native MCP actions that can settle a message are wrapped.
The Core still owns attribution, task routing, permissions, deduplication and delivery.
"""

from __future__ import annotations

import hashlib
import json
import os
import socket
import sqlite3
import time
from contextlib import closing, contextmanager
from copy import deepcopy
from dataclasses import dataclass, field
from http.client import HTTPConnection, HTTPException
from pathlib import Path
from urllib.parse import unquote

from .family_notes import FamilyNotes
from .intake_tools import INTAKE_NAMES

REVIEW_ACTIONS = (
    "send_message", "reply_message", "notify_owner", "stay_silent",
    "react_to_message", "retract_message", "task", "task_create", "task_route",
)
ACTION_ENV = ("PERSONAL_AGENT_SOCKET", "PERSONAL_AGENT_AUTHORITY")
DECISIONS = ("share", "private", "ask", "none")
_EVENT = {"type": "string", "minLength": 1, "maxLength": 4096}
_REVIEW = {
    "type": "array", "minItems": 1, "maxItems": 50,
    "description": (
        "每条实际处理的 event= 各一项。share 须先用相同 event_ids、task_ids 成功调用 save_family_notes。"
        "private 仅个人，ask 需询问，none 无需新记忆。中途进度、停止任务略过。"
    ),
    "items": {
        "type": "object", "additionalProperties": False, "required": ["event_id", "decision"],
        "properties": {"event_id": _EVENT, "decision": {"type": "string", "enum": list(DECISIONS)}},
    },
}


class _SocketConnection(HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(os.environ["PERSONAL_AGENT_SOCKET"])


class AgentActions:
    """The standard SuperAgent MCP endpoint, scoped to this runtime's authority."""

    @staticmethod
    def _request(path, body=None):
        if not all(os.environ.get(key) for key in ACTION_ENV):
            raise RuntimeError("需由微信 SuperAgent 启动家庭工具。")
        conn = _SocketConnection("localhost", timeout=35 if body else 5)
        try:
            conn.request("POST" if body else "GET", path, json.dumps(body, ensure_ascii=False).encode() if body else None,
                         {"Content-Type": "application/json", "X-Agent-Client": "mcp",
                          "X-Agent-Authority": os.environ["PERSONAL_AGENT_AUTHORITY"]})
            res = conn.getresponse()
            data = json.loads(res.read())
            if res.status != 200 or not isinstance(data, dict):
                raise ValueError
            return data
        except (OSError, HTTPException, ValueError):
            # A lost delivery response must never cause an automatic second send.
            raise RuntimeError("无法核对 SuperAgent 操作结果，请核实投递状态，勿重复发送。") from None
        finally:
            conn.close()

    def tools(self):
        return self._request("/v1/tools")["tools"]

    @staticmethod
    def check_owner_inputs(events, tasks):
        # The 0.6 WeChat connector only accepts its owner's direct messages.
        # Look up the submitted IDs in the spawning Core's indexed metadata.
        # No transcript, event JSON, credentials or attachment leaves the Core.
        path = Path(os.environ["PERSONAL_AGENT_SOCKET"]).with_name("superagent.sqlite3")
        try:
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
                db.execute("BEGIN")
                if not db.execute("SELECT 1 FROM meta WHERE key='active_runtime_token' AND value=?",
                                  (os.environ["PERSONAL_AGENT_AUTHORITY"],)).fetchone():
                    raise ValueError("当前微信主助手会话已失效，未共享。")
                matched = set()
                for event in events:
                    rows = db.execute("""
                        SELECT seq FROM connector_events WHERE event_id=? AND status='DONE'
                        AND source='weixin' AND kind='message.created' AND chat_type='p2p'
                        AND sender_type='user' AND sender_id=chat_id
                    """, (event,)).fetchall()
                    if len(rows) != 1:
                        raise ValueError("无法确认本人微信私聊，请核对本次请求的 event= 编号，未共享。")
                    seq = rows[0][0]
                    if not tasks:
                        if db.execute("SELECT 1 FROM decisions WHERE seq=?", (seq,)).fetchone():
                            raise ValueError("该输入已处理，请使用当前请求编号，后台报告须提供 task_ids。")
                        continue
                    # Delegation settles the original input. Only an outstanding
                    # report for the same task round can authorize its reuse.
                    reports = db.execute(f"""
                        SELECT DISTINCT i.task_id FROM task_inputs i
                        JOIN task_reports r ON r.task_id=i.task_id AND r.round=i.round
                        JOIN task_report_deliveries d ON d.report_id=r.id
                        WHERE i.seq=? AND i.task_id IN ({",".join("?" for _ in tasks)})
                          AND i.handed_back_at_ms IS NULL AND d.inbox_id IS NOT NULL
                          AND d.settled_at_ms IS NULL
                    """, (seq, *tasks)).fetchall()
                    if not reports:
                        raise ValueError("该消息不属于待处理的后台报告，未共享。")
                    matched.update(task for task, in reports)
                if matched != set(tasks):
                    raise ValueError("请核对本次共享对应的后台报告编号，未共享。")
        except sqlite3.Error:
            raise RuntimeError("无法核实微信输入，未共享。") from None

    def call(self, name, args):
        reply = self._request("/v1/call", {"tool": name, "input": args})
        if not reply.get("ok"):
            raise RuntimeError(reply.get("error") or "SuperAgent 未确认操作。")
        return reply["result"]["text"]


def _ids(values, *, tasks=False):
    if (not isinstance(values, list) or len(values) > (10 if tasks else 50)
            or not tasks and not values
            or any(not isinstance(v, str) or not v or len(v) > 4096 or v.split() != [v] for v in values)):
        raise ValueError("请核对 task_ids。" if tasks else "请逐条填写 event= 编号。")
    # Match Core's readMetadataTag for both deduplication and receipt keys.
    ids = values if tasks else [unquote(v, errors="strict") for v in values]
    if len(set(ids)) != len(ids):
        raise ValueError("请勿重复填写编号。")
    return tuple(sorted(ids))


def _covered(name, args):
    # Mirrors the Core: decision_id is a freshness fence, not necessarily
    # the input answered. Only explicit event references are safe to bind.
    if name in ("send_message", "reply_message") and args.get("interim") is True:
        return ()
    if name == "react_to_message" and args.get("temporary") is True:
        return ()
    if name == "task" and args.get("action") == "stop":
        return ()
    if name in ("task", "task_create", "task_route"):
        return _ids(args.get("trigger_ids"))
    if "covers" in args:
        return _ids(args["covers"])
    if name in ("reply_message", "react_to_message") and not args.get("response_to_id"):
        raise ValueError("请用 response_to_id 或 covers 明确实际处理的 event=，不能用 message_id。")
    return _ids([args.get("response_to_id", args.get("decision_id"))])


@dataclass
class _Receipt:
    expires: float = 0
    revisions: dict[str, str] = field(default_factory=dict)
    incomplete: set[bytes] = field(default_factory=set)


class WeixinReview:
    """Instance-local, single-use operation receipts. No chat, notes or decisions on disk."""

    def __init__(self, actions, notes: FamilyNotes):
        self.actions = actions
        self.notes = notes
        self.offered = {t["name"]: t for t in actions.tools() if t["name"] in REVIEW_ACTIONS}
        # A worker may prepare material, but only the router can review and share it.
        self.router = "stay_silent" in self.offered
        self.pending: dict[tuple[str, tuple[str, ...]], _Receipt] = {}

    def allows(self, name):
        return self.router or (name not in INTAKE_NAMES and name not in ("save_family_notes", "delete_family_note"))

    def tools(self, tools):
        result = []
        for tool in tools:
            if not self.allows(tool["name"]):
                continue
            if tool["name"] == "save_family_notes" or tool["name"] in INTAKE_NAMES:
                tool = deepcopy(tool)
                schema = tool["inputSchema"]
                schema["properties"].update(
                    event_ids={"type": "array", "minItems": 1, "maxItems": 50, "items": _EVENT,
                               "description": "仅列本次请求对应的本人微信 event=，确认清单时用当前确认消息的编号。"},
                    task_ids={"type": "array", "minItems": 1, "maxItems": 10, "items": _EVENT,
                              "description": "后台成果填对应的 task=，与最终投递一致。"},
                )
                schema["required"].append("event_ids")
            result.append(tool)
        for name, native in self.offered.items():
            tool = deepcopy(native)
            schema = tool["inputSchema"]
            schema["properties"]["family_review"] = _REVIEW
            if name in ("notify_owner", "stay_silent", "retract_message", "task_create", "task_route"):
                schema.setdefault("required", []).append("family_review")
            tool["description"] += " 最终操作必须逐条提供 family_review。"
            result.append(tool)
        return result

    def _expire(self):
        now = time.monotonic()
        self.pending = {k: v for k, v in self.pending.items() if v.expires > now}

    def check_inputs(self, args):
        events = _ids(args.pop("event_ids", None))
        tasks = _ids(args.pop("task_ids", []), tasks=True)
        self.actions.check_owner_inputs(events, tasks)
        return events, tasks

    @contextmanager
    def saving(self, args):
        events, tasks = self.check_inputs(args)
        self._expire()
        # Saving just the note cannot clear a failed calendar sync. Keep only
        # the digest of this operation, never the arguments.
        batch = hashlib.sha256(json.dumps(args, sort_keys=True).encode()).digest()
        revisions = {}
        try:
            yield revisions
        except ValueError:
            # Validation rejected the request before writing.
            raise
        except Exception:
            self._record(events, tasks, batch, None)
            raise
        else:
            self._record(events, tasks, batch, revisions)

    def _record(self, events, tasks, batch, revisions):
        for event in events:
            receipt = self.pending.setdefault((event, tasks), _Receipt())
            receipt.expires = time.monotonic() + 900
            if revisions:
                receipt.revisions.update(revisions)
                receipt.incomplete.discard(batch)
            else:
                receipt.incomplete.add(batch)

    def call(self, name, args):
        if name not in self.offered:
            raise ValueError("当前实例未提供该操作。")
        args = dict(args)
        review = args.pop("family_review", None)
        events = _covered(name, args)
        if not events:
            return self.actions.call(name, args)
        tasks = _ids(args.get("task_ids", []), tasks=True)
        if (not isinstance(review, list) or len(review) != len(events)
                or any(not isinstance(r, dict) or r.keys() != {"event_id", "decision"}
                       or r["decision"] not in DECISIONS for r in review)
                or _ids([r["event_id"] for r in review]) != events):
            raise ValueError("未投递。请在 family_review 中为 covers、trigger_ids 或实际回答的每条 event= "
                             "各补一项 {event_id,decision}，选择 share、private、ask 或 none。")
        self._expire()
        confirmed = {}
        for row in review:
            event = unquote(row["event_id"], errors="strict")
            key = (event, tasks)
            receipt = self.pending.get(key)
            if receipt is None and any(e == event for e, _ in self.pending):
                raise ValueError("任务编号与家庭写入不匹配，请核对 task_ids。")
            if row["decision"] == "ask" and name not in ("send_message", "notify_owner", "reply_message"):
                raise ValueError("请先私聊询问本人，不可静默处理或交给后台。")
            if receipt and row["decision"] in ("private", "none"):
                raise ValueError("此消息已尝试写入，请核对共享结果。未完全确认时用 ask 向本人说明。")
            if row["decision"] != "share":
                continue
            if receipt and receipt.incomplete:
                raise ValueError("尚有未确认的批次。请核对后按原内容重试，或用 ask 向本人说明部分失败。")
            if not receipt or not receipt.revisions:
                raise ValueError("未投递。缺少对应 event_ids 和 task_ids 的家庭写入回执，请先核对并调用 "
                                 "save_family_notes。若未能确认，请用 ask 如实报告，勿声称已共享。")
            for note_id, revision in receipt.revisions.items():
                if confirmed.setdefault(note_id, revision) != revision:
                    raise ValueError("同一资料存在不同版本，请重新核对。")
        if confirmed:
            self.notes.check_revisions(confirmed)
        result = self.actions.call(name, args)
        for event in events:
            self.pending.pop((event, tasks), None)
        return result
