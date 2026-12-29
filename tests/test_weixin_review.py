"""Exercise the WeChat decision boundary without a daemon or live family data."""

import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from family_ov_fixture import FamilyOV
from home_agent.home_mcp import HomeMcpService, handle_rpc_message
from home_agent.home_store import HouseholdStore
from home_agent.weixin_review import AgentActions


class Actions:
    def __init__(self):
        self.calls = []

    def tools(self):
        names = ("send_message", "reply_message", "notify_owner", "react_to_message",
                 "retract_message", "stay_silent", "task", "task_create", "task_route")
        tools = []
        for name in names:
            if name.startswith("task"):
                props = dict(trigger_ids={"type": "array"}, action={"type": "string"})
            else:
                props = dict(decision_id={"type": "string"}, covers={"type": "array"})
            tools.append(dict(name=name, description=name,
                              inputSchema=dict(type="object", properties=props, required=[])))
        return tools

    def call(self, name, args):
        self.calls.append((name, args))
        return "accepted"

    def check_owner_inputs(self, events, tasks=()):
        if not set(events) <= {"e1", "e2"}:
            raise ValueError("Unknown input")


def review(event_id="e1", decision="share"):
    return dict(event_id=event_id, decision=decision)


class WeixinReviewTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.ov = FamilyOV(self, root)
        self.db = root / "household.db"
        self.store = HouseholdStore(self.db)
        self.actions = Actions()
        self.wx = self.assistant("alice")
        self.note = dict(category="dictation", title="周末练习", content="听写浮萍，注意草字头。")
        self.send = dict(chat_id="home", decision_id="e1", markdown="已整理")

    def assistant(self, actor):
        return HomeMcpService(self.store, actor=actor, source="weixin", family_notes=self.ov.notes,
                              actions=self.actions)

    def tools(self, service):
        result = handle_rpc_message(service, dict(jsonrpc="2.0", id=1, method="tools/list"))["result"]
        return {t["name"]: t["inputSchema"]["properties"] for t in result["tools"]}

    def call(self, name, *, service=None, blocked=False, **args):
        before = len(self.actions.calls)
        result = handle_rpc_message(service or self.wx, {
            "jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": name, "arguments": args},
        })["result"]
        self.assertEqual(bool(result.get("isError")), blocked, result)
        if blocked:
            self.assertEqual(len(self.actions.calls), before)
        elif name != "save_family_notes":
            self.assertEqual(result["content"][0]["text"], "accepted")
            clean = {k: v for k, v in args.items() if k != "family_review"}
            self.assertEqual(self.actions.calls[before:], [(name, clean)])

    def save(self, **options):
        self.call("save_family_notes", shareable=True, notes=[self.note], event_ids=["e1"], **options)

    def share(self, **options):
        self.call("send_message", **self.send, family_review=[review()], **options)

    def test_only_guarded_instances_offer_review(self):
        tools = self.tools(self.wx)
        for tool in self.actions.tools():
            self.assertIn("family_review", tools[tool["name"]])
        self.assertIn("event_ids", tools["save_family_notes"])
        self.assertIn("task_ids", tools["save_family_notes"])
        voice = self.tools(HomeMcpService(self.store, family_notes=self.ov.notes))
        self.assertNotIn("send_message", voice)
        self.assertNotIn("event_ids", voice["save_family_notes"])

    def test_every_covered_event_requires_one_valid_decision(self):
        args = dict(self.send, covers=["e1", "e2"])
        one, two = review("e1", "private"), review("e2", "none")
        self.call("send_message", **args, blocked=True)
        for invalid in ([], [one], [one, one], [one, two, one], [one, review("e3", "ask")],
                        [one, review("e2", "maybe")], [one, dict(two, content="多余的正文")]):
            with self.subTest(invalid=invalid):
                self.call("send_message", **args, family_review=invalid, blocked=True)
        self.call("send_message", **args, family_review=[one, two])
        self.call("notify_owner", decision_id="e1", markdown="要给家人看吗？", family_review=[review("e1", "ask")])
        self.assertFalse(self.ov.requests)

    def test_attribution_and_silent_decisions(self):
        for name in ("stay_silent", "notify_owner", "retract_message"):
            self.call(name, decision_id="e1", blocked=True)
            self.call(name, decision_id="e1", family_review=[review("e1", "none")])
        for name in ("reply_message", "react_to_message"):
            args = dict(message_id="m1", decision_id="e2")
            wrong = [review("e2", "none")]
            self.call(name, **args, family_review=wrong, blocked=True)
            self.call(name, **args, response_to_id="e1", family_review=wrong, blocked=True)
            self.call(name, **args, response_to_id="e1", family_review=[review("e1", "private")])
            self.call(name, **args, covers=["e2"], family_review=wrong)

    def test_encoded_alias_cannot_skip_a_receipt_or_count_one_input_twice(self):
        self.save()
        self.call("stay_silent", decision_id="%651", family_review=[review("%651", "none")], blocked=True)
        self.call("save_family_notes", shareable=True, notes=[self.note], event_ids=["%651", "e1"], blocked=True)
        self.call("send_message", **self.send, covers=["e1", "%651"],
                  family_review=[review(), review("%651")], blocked=True)
        self.share()

    def test_progress_and_delegation(self):
        self.call("send_message", **self.send, interim=True)
        self.call("react_to_message", decision_id="e1", message_id="m1", temporary=True)
        self.call("task", action="stop", task_id="t1")
        for name, args in (("task", dict(action="create")), ("task", dict(action="route")),
                           ("task_create", {}), ("task_route", {})):
            args["trigger_ids"] = ["e1", "e2"]
            first = review("e1", "private")
            self.call(name, **args, family_review=[first], blocked=True)
            self.call(name, **args, family_review=[first, review("e2", "none")])
        self.assertFalse(self.ov.requests)

    def test_only_shared_items_in_a_mixed_reply_need_receipts(self):
        args = dict(self.send, decision_id="e2", covers=["e1", "e2"])
        self.save()
        self.call("send_message", **args, family_review=[review(), review("e2")], blocked=True)
        self.call("send_message", **args, family_review=[review(), review("e2", "private")])
        self.share(blocked=True)

    def test_receipts_are_local_to_the_event_instance_and_report(self):
        self.share(blocked=True)
        self.save()
        self.share(service=self.assistant("bob"), blocked=True)
        self.share(service=self.assistant("alice"), blocked=True)
        self.call("send_message", **dict(self.send, decision_id="e2"), family_review=[review("e2")], blocked=True)
        self.share(task_ids=["t1"], blocked=True)
        self.share()
        self.share(blocked=True)
        self.save(task_ids=["t1"])
        self.share(task_ids=["t2"], blocked=True)
        self.call("send_message", **self.send, family_review=[review(decision="none")], blocked=True)
        self.share(task_ids=["t1"])
        self.share(task_ids=["t1"], blocked=True)
        self.assertEqual(len(self.ov.files), 1)
        with closing(sqlite3.connect(self.db)) as db:
            dump = "\n".join(db.iterdump())
        for key in ("content", "title"):
            self.assertNotIn(self.note[key], dump)

    def test_unverified_writes_and_unavailable_ov_cannot_confirm_sharing(self):
        self.ov.drop = True
        self.save(blocked=True)
        self.ov.drop = False
        self.share(blocked=True)
        self.save()
        self.ov.fail = "content/read"
        self.share(blocked=True)
        self.ov.fail = None
        self.save()
        self.share()
        self.assertEqual(len(self.ov.files), 1)

    def test_lost_write_response_rechecks_openviking_without_replaying(self):
        original = self.ov.http.return_value.request.side_effect

        def drop_reply(method, path, **kwargs):
            original(method, path, **kwargs)
            if path.endswith("/content/batch-write"):
                raise TimeoutError

        self.ov.http.return_value.request.side_effect = drop_reply
        self.save()
        self.share()
        self.assertEqual(sum(route == "content/batch-write" for _, route, _ in self.ov.requests), 1)

    def test_another_client_corrected_or_withdrew_the_note_before_delivery(self):
        self.save()
        note, = self.ov.notes.find()
        edit = dict(self.note, id=note["id"], revision=note["revision"], content="听写浮萍、漂浮。")
        self.ov.notes.save([edit], added_by="mike", source="voice")
        self.share(blocked=True)
        self.note = dict(edit, revision=self.ov.notes.get(note["id"])["revision"])
        self.save()
        self.ov.notes.delete(note["id"], revision=self.note["revision"])
        self.share(blocked=True)
        self.assertFalse(self.ov.files)

    def test_business_tools_require_owner_inputs_and_no_shared_note(self):
        tools = self.tools(self.wx)
        with patch.object(self.actions, "tools", return_value=[{"name": "task_report"}]):
            worker = self.assistant("alice")
        for name, args in (
            ("record_household_batch", dict(action="save", confirmed=True, entries=[
                dict(kind="pickup", station="南门", code="0067")])),
            ("manage_pickups", dict(action="list", include_codes=True)),
            ("manage_medicine_batches", dict(action="list")),
        ):
            self.assertIn("event_ids", tools[name])
            self.assertNotIn(name, self.tools(worker))
            with self.assertRaises(ValueError):
                worker.call_tool(name, dict(args, event_ids=["e1"]))
            for bad in ([], ["other"], ["e1", "e1"]):
                with self.assertRaises(ValueError):
                    self.wx.call_tool(name, dict(args, event_ids=bad))
            payload = dict(args, event_ids=["e1"])
            result = self.wx.call_tool(name, payload)
            self.assertEqual(payload["event_ids"], ["e1"])
            if name == "manage_pickups":
                self.assertIn("0067", result)
        self.call("send_message", **self.send, family_review=[review(decision="none")])
        self.assertFalse(self.ov.requests)

    def test_worker_cannot_write_and_router_requires_explicit_consent_and_event(self):
        self.call("save_family_notes", notes=[self.note], shareable=True, blocked=True)
        for events in ([], [" "], ["e1", "e1"], [None], ["e1", "unrelated"]):
            self.call("save_family_notes", notes=[self.note], shareable=True, event_ids=events, blocked=True)
        self.call("save_family_notes", notes=[self.note], shareable=False, event_ids=["e1"], blocked=True)
        with patch.object(self.actions, "tools", return_value=[{"name": "task_report"}]):
            worker = self.assistant("alice")
        tools = self.tools(worker)
        for name in ("send_message", "save_family_notes", "delete_family_note"):
            self.assertNotIn(name, tools)
            self.call(name, service=worker, notes=[self.note], shareable=True, event_ids=["e1"], blocked=True)
        self.assertFalse(self.ov.requests)

    def test_native_authority_and_private_event_metadata_are_checked_before_save(self):
        core = self.db.parent / "superagent.sqlite3"
        with closing(sqlite3.connect(core)) as db:
            db.executescript("""
                CREATE TABLE meta (key, value);
                INSERT INTO meta VALUES ('active_runtime_token','active');
                CREATE TABLE connector_events (seq INTEGER PRIMARY KEY, event_id, status, source, kind, chat_type,
                                               sender_type, sender_id, chat_id);
                CREATE TABLE decisions (seq, outcome);
                INSERT INTO connector_events(event_id, status, source, kind, chat_type, sender_type, sender_id, chat_id) VALUES
                  ('e 1','DONE','weixin','message.created','p2p','user','a','a'),
                  ('e2','DONE','weixin','message.created','group','user','a','g'),
                  ('e3','DONE','other','message.created','p2p','user','a','a'),
                  ('e4','IGNORED','weixin','message.created','p2p','user','a','a'),
                  ('e5','DONE','weixin','message.created','p2p','user','b','a');
            """)
        with patch.dict(os.environ, PERSONAL_AGENT_SOCKET=str(core.with_name("actions.sock")),
                        PERSONAL_AGENT_AUTHORITY="active"), patch.object(AgentActions, "tools", self.actions.tools):
            client = HomeMcpService(self.store, actor="alice", actions=AgentActions(), family_notes=self.ov.notes)
            args = dict(service=client, shareable=True, notes=[self.note])
            for reference in ("e2", "e3", "e4", "e5", "e6"):
                self.call("save_family_notes", **args, event_ids=["e%201", reference], blocked=True)
            with patch.dict(os.environ, PERSONAL_AGENT_AUTHORITY="expired"):
                self.call("save_family_notes", **args, event_ids=["e%201"], blocked=True)
            self.assertFalse(self.ov.requests)
            self.call("save_family_notes", **args, event_ids=["e%201"])
            self.assertEqual(len(self.ov.files), 1)

    def test_settled_message_only_allows_its_pending_worker_report(self):
        core = self.db.parent / "superagent.sqlite3"
        with closing(sqlite3.connect(core)) as db:
            db.executescript("""
                CREATE TABLE meta (key, value);
                INSERT INTO meta VALUES ('active_runtime_token','active');
                CREATE TABLE connector_events (seq, event_id, status, source, kind, chat_type, sender_type, sender_id, chat_id);
                INSERT INTO connector_events VALUES
                  (1,'e1','DONE','weixin','message.created','p2p','user','a','a'),
                  (2,'e2','DONE','weixin','message.created','p2p','user','a','a');
                CREATE TABLE decisions (seq, outcome);
                INSERT INTO decisions VALUES (1,'silent'), (2,'delivered');
                CREATE TABLE task_inputs (seq, task_id, round, handed_back_at_ms);
                CREATE TABLE task_reports (id, task_id, round);
                CREATE TABLE task_report_deliveries (report_id, inbox_id, settled_at_ms);
                INSERT INTO task_inputs VALUES (1,'t1',1,NULL), (2,'t1',2,NULL), (1,'t2',1,NULL);
                INSERT INTO task_reports VALUES (10,'t1',1), (11,'t1',2), (12,'t2',1);
                INSERT INTO task_report_deliveries VALUES (10,1,NULL), (11,2,5), (12,NULL,NULL);
            """)
        with patch.dict(os.environ, PERSONAL_AGENT_SOCKET=str(core.with_name("actions.sock")),
                        PERSONAL_AGENT_AUTHORITY="active"), patch.object(AgentActions, "tools", self.actions.tools):
            client = HomeMcpService(self.store, actor="alice", actions=AgentActions(), family_notes=self.ov.notes)
            args = dict(service=client, shareable=True, notes=[self.note])
            for event, tasks in (("e1", []), ("e2", []), ("e2", ["t1"]), ("e1", ["t2"]),
                                 ("e1", ["t1", "t2"]), ("e1", ["t3"])):
                self.call("save_family_notes", **args, event_ids=[event], task_ids=tasks, blocked=True)
            self.assertFalse(self.ov.requests)
            self.call("save_family_notes", **args, event_ids=["e1"], task_ids=["t1"])
            self.assertEqual(len(self.ov.files), 1)

    def test_school_failure_invalidates_prior_receipt_and_retry_is_idempotent(self):
        self.store.upsert_member("kid", "小雨", role="child")
        self.note = dict(category="general", title="学校通知", content="周三提前接孩子")
        changes = [dict(kind="dismissal", date="2027-01-06", time="15:10", title="提前放学")]
        self.save()
        with patch.object(self.store, "save_school_changes", side_effect=RuntimeError("offline")):
            self.save(school_changes=changes, blocked=True)
        self.share(blocked=True)
        self.call("send_message", **self.send, family_review=[review(decision="none")], blocked=True)
        self.assertEqual(self.store.list_schedules(), [])
        self.save()  # Saving only the note cannot resolve a failed school update.
        self.share(blocked=True)
        self.save(school_changes=changes)
        self.share()
        self.assertEqual(len(self.ov.files), 1)
        self.assertEqual(len(self.store.list_schedules()), 1)

    def test_rejected_delivery_keeps_the_verified_receipt_but_it_expires(self):
        self.save()
        with patch.object(self.actions, "call", side_effect=RuntimeError("newer input")):
            self.share(blocked=True)
        self.share()
        with patch("home_agent.weixin_review.time.monotonic", return_value=0):
            self.save()
        with patch("home_agent.weixin_review.time.monotonic", return_value=901):
            self.share(blocked=True)

    def test_no_silent_confirmation_or_downgrading_an_existing_receipt(self):
        self.call("stay_silent", decision_id="e1", family_review=[review(decision="ask")], blocked=True)
        self.save()
        for decision in ("private", "none"):
            self.call("send_message", **self.send, family_review=[review(decision=decision)], blocked=True)
        self.share()

    def test_only_native_actions_use_the_runtime_endpoint(self):
        actions = AgentActions()
        with patch.dict(os.environ, PERSONAL_AGENT_SOCKET="unused", PERSONAL_AGENT_AUTHORITY="fake-runtime"), \
                patch("home_agent.weixin_review._SocketConnection") as socket:
            conn = socket.return_value
            res = conn.getresponse.return_value
            res.status = 200
            res.read.side_effect = [
                json.dumps({"tools": self.actions.tools() + [{"name": "openviking_write"}]}),
                json.dumps({"ok": True, "result": {"text": "accepted"}}),
                json.dumps({"ok": False, "error": "stale_decision"}),
            ]
            client = HomeMcpService(self.store, actor="bob", actions=actions, family_notes=self.ov.notes)
            self.assertNotIn("openviking_write", self.tools(client))
            self.call("openviking_write", service=client, blocked=True)
            self.assertEqual(conn.request.call_count, 1)
            self.assertEqual(conn.request.call_args.args[:2], ("GET", "/v1/tools"))
            args = dict(self.send, family_review=[review(decision="none")])
            self.assertEqual(client.call_tool("send_message", args), "accepted")
            method, path, body, headers = conn.request.call_args.args
            self.assertEqual((method, path), ("POST", "/v1/call"))
            self.assertEqual(json.loads(body), {"tool": "send_message", "input": self.send})
            self.assertEqual(headers["X-Agent-Authority"], "fake-runtime")
            with self.assertRaisesRegex(RuntimeError, "stale_decision"):
                client.call_tool("send_message", args)
            self.assertEqual(conn.request.call_count, 3)
