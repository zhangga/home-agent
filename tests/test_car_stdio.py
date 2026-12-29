"""MCP client-side approval is separate from all model-controlled tool arguments."""

import json
import os
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from home_agent.plugins import car_stdio


class CarInputTests(unittest.TestCase):
    def setUp(self):
        read, write = os.pipe()
        self.source = self.enterContext(os.fdopen(read, "rb"))
        self.sender = self.enterContext(os.fdopen(write, "wb", buffering=0))
        self.service = SimpleNamespace(confirm_climate=None)
        self.out = Mock()
        self.channel = car_stdio.CarInput(self.service, self.source, self.out)
        self.lines = iter(self.channel)

    def send(self, **msg):
        self.sender.write((json.dumps({"jsonrpc": "2.0", **msg}) + "\n").encode())

    def initialize(self, caps):
        self.send(id=1, method="initialize", params={"capabilities": caps})
        self.assertEqual(json.loads(next(self.lines))["id"], 1)
        self.send(id=2, method="tools/call", params={"name": "car_climate"})
        self.assertEqual(json.loads(next(self.lines))["id"], 2)

    def test_explicit_form_capability_is_required(self):
        for caps in ({}, {"elicitation": {"url": {}}}, {"elicitation": 1}, {"elicitation": {"form": False}}):
            self.initialize(caps)
            self.assertIsNone(self.service.confirm_climate)
        for caps in ({"elicitation": {}}, {"elicitation": {"form": {}}}):
            self.initialize(caps)
            self.assertIsNotNone(self.service.confirm_climate)
        self.out.write.assert_not_called()

    def test_only_matching_accept_and_boolean_true_permit_one_action(self):
        self.initialize({"elicitation": {"form": {}}})
        seen = set()
        for action, approve, expected in (
            ("accept", False, False), ("accept", "true", False), ("accept", 1, False),
            ("decline", True, False), ("cancel", True, False), ("accept", True, True),
        ):
            def reply(line):
                request = json.loads(line)
                self.assertEqual(request["method"], "elicitation/create")
                self.assertEqual(request["params"]["message"], "仅此一次")
                self.assertNotIn(request["id"], seen)
                seen.add(request["id"])
                self.send(id=request["id"], result=dict(action=action, content=dict(approve=approve)))

            self.out.write.side_effect = reply
            self.assertIs(self.channel.confirm("仅此一次"), expected)

    def test_timeout_late_approval_mismatch_and_cancel_do_not_count(self):
        self.initialize({"elicitation": {}})
        accepted = {"action": "accept", "content": {"approve": True}}
        with patch.object(car_stdio, "TIMEOUT", 0):
            self.assertFalse(self.channel.confirm("开机"))
        expired = json.loads(self.out.write.call_args.args[0])["id"]
        self.send(id=expired, result=accepted)
        self.send(id=3, method="tools/call", params={"name": "car_climate"})
        self.assertEqual(json.loads(next(self.lines))["id"], 3)
        self.send(id=expired, result=accepted)
        self.assertFalse(self.channel.confirm("调温"))
        self.send(method="notifications/cancelled", params={"requestId": 3})
        self.assertFalse(self.channel.confirm("调温"))
        self.sender.close()
        self.assertFalse(self.channel.confirm("调温"))

    def test_other_calls_cannot_confirm_or_queue_behind_a_prompt(self):
        self.initialize({"elicitation": {}})
        self.send(id=10, method="ping")
        self.send(id=11, method="tools/call", params={"name": "car_climate", "arguments": {"approve": True}})
        self.send(method="notifications/cancelled", params={"requestId": 2})
        self.assertFalse(self.channel.confirm("开机"))
        _, pong, error = (json.loads(c.args[0]) for c in self.out.write.call_args_list)
        self.assertEqual((pong["id"], pong["result"]), (10, {}))
        self.assertEqual((error["id"], error["error"]["code"]), (11, -32000))
