"""Minimal OV HTTP double for household tools. No live connection."""

import hashlib
import json
import re
from unittest.mock import Mock, patch
from urllib.parse import parse_qsl, urlsplit

from home_agent.family_notes import FamilyNotes


class FamilyOV:
    user = "family.test"
    root = "viking://user/family.test/resources/family-notes"
    memory_root = "viking://user/family.test/memories/"

    def __init__(self, test, folder):
        self.test = test
        self.files = {}
        self.semantic = []
        self.requests = []
        self.fail = None
        self.drop = False
        conf = folder / "mike.json"
        conf.write_text(json.dumps(dict(url="http://127.0.0.1:10001", user="family.test", account="house",
                                        api_key="fixture-home", agent="mike")))
        (folder / "config.json").write_text(json.dumps({"agents": [
            {"id": "homeagent", "ovConfig": str(conf)}, {"id": "alice", "ovConfig": "private.json"},
        ]}))
        self.notes = FamilyNotes(folder)
        self.http = test.enterContext(patch("home_agent.family_openviking.HTTPConnection"))
        self.http.return_value.request.side_effect = self._request

    def _request(self, method, path, body=None, headers=None):
        self.test.assertEqual(self.http.call_args.args, ("127.0.0.1", 10001))
        self.test.assertEqual(headers["X-API-Key"], "fixture-home")
        self.test.assertEqual(headers["X-OpenViking-Account"], "house")
        self.test.assertEqual(headers["X-OpenViking-User"], "family.test")
        self.test.assertEqual(headers["X-OpenViking-Agent"], "mike")
        req = urlsplit(path)
        route = req.path.removeprefix("/api/v1/")
        args = json.loads(body) if body else dict(parse_qsl(req.query))
        self.requests.append((method, route, args))
        uri = args.get("uri") or args.get("root_uri") or args.get("target_uri")
        memory = uri and uri.startswith(self.memory_root)
        if memory:
            self.test.assertRegex(uri[len(self.memory_root):],
                                  r"^(preferences|entities|events)/auto-capture/ac_[a-f0-9]{12}\.md$")
        elif uri and uri != self.root:
            self.test.assertRegex(uri, "^" + re.escape(self.root) + r"/[a-f0-9]{32}\.md$")
        res = Mock()
        self.http.return_value.getresponse.return_value = res

        def reply(result=None, code=200, **kw):
            res.status = code
            res.read.return_value = json.dumps(dict(status="ok" if code == 200 else "error",
                                                   result=result, **kw)).encode()

        if self.fail == route:
            return reply(code=503, error={"message": "private server details"})
        if route == "system/status":
            return reply({"user": self.user, "initialized": True})
        if route == "fs/mkdir":
            return reply({"uri": self.root}) if not self.files else reply(code=409)
        if route == "content/read":
            verifying_delete = len(self.requests) >= 2 and self.requests[-2][0] == "DELETE"
            self.test.assertEqual(args["raw"], "false" if memory and not verifying_delete else "true")
            if uri in self.files:
                return reply(self.files[uri])
            return reply(code=404, error={"code": "NOT_FOUND"})
        if (method, route) == ("POST", "content/write"):
            self.test.assertTrue(memory)
            self.test.assertEqual(args["mode"], "replace")
            if not self.drop:
                self.files[uri] = args["content"].rstrip()
            return reply({"uri": uri})
        if route == "content/batch-write":
            self.test.assertEqual(args["root_uri"], self.root)
            for op in args["operations"]:
                dest = op["uri"]
                if dest in self.files:
                    self.test.assertEqual(op["expected_sha256"], hashlib.sha256(self.files[dest].encode()).hexdigest())
                else:
                    self.test.assertTrue(op["if_absent"])
                if not self.drop:
                    self.files[dest] = op["content"]
            return reply({"root_uri": self.root})
        if route == "fs/ls":
            offset = int(args["offset"])
            page = list(reversed(self.files))[offset:offset + 2]
            return reply([{"uri": f} for f in page], has_more=len(self.files) > offset + len(page))
        if route == "search/grep":
            return reply({"files": [f for f, text in self.files.items() if re.search(args["pattern"], text)]})
        if route == "search/find":
            self.test.assertEqual(args["target_uri"], self.root)
            return reply({"resources": [{"uri": f, "abstract": "过时的摘要"} for f in self.semantic]})
        if (method, route) == ("DELETE", "fs"):
            self.test.assertEqual(args["recursive"], "false")
            self.test.assertEqual(args["wait"], "true")
            if self.drop:
                return reply({"uri": uri, "estimated_deleted_count": 0})
            return reply({"uri": uri, "estimated_deleted_count": int(self.files.pop(uri, None) is not None)})
        self.test.fail(f"unexpected OV request {method} {route}")
