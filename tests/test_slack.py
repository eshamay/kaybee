"""Synthetic Slack responses. No installed app or workspace is required."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from kaybee import store
from kaybee.connectors import Failure, collect
from kaybee.ingest import ingest
from kaybee.slack import Slack
from tests.test_connectors import exercise


ROOT = "123.000001"
REPLY = "124.000002"
PARENT = b'{"type":"message","ts":"123.000001","thread_ts":"123.000001","text":"Visit?"}'
FIRST = (b'{ "type" : "message", "ts":"124.000002","thread_ts":"123.000001",'
         b' "text":"Caf\\u00e9 opens Friday. ] }", "user":"U1" }')
SECOND = (b'{"type":"message","ts":"124.000002","thread_ts":"123.000001",'
          b'"text":"Caf\\u00e9 opens Saturday.","edited":{"ts":"126.000002"}}')


def page(*messages, cursor="", **flags):
    # The nested key and non-ASCII text catch substring-based raw object slicing.
    prefix = ' { "ok":true, "other":{"messages":["café"]}, "messages" : [\n'.encode()
    rest = dict(response_metadata={"next_cursor": cursor}, **flags)
    return prefix + b",\n ".join(messages) + b"\n], " + json.dumps(rest).encode()[1:]


class Host:
    def __init__(self, *pages):
        self.pages = pages
        self.requests = []

    def __call__(self, url, params):
        self.requests.append((url, params))
        reply = self.pages[1 if "cursor" in params else 0]
        if isinstance(reply, Exception):
            raise reply
        return reply


class Conversation(unittest.TestCase):
    def test_discover_configured_thread_only(self):
        get = Host(page(PARENT, cursor="private-cursor"), page(PARENT, FIRST, is_limited=True))
        reader = Slack(get, "T1", "C1", ROOT)
        refs, gaps = reader.discover()
        self.assertEqual(refs, (reader.ref(ROOT), reader.ref(REPLY)))
        self.assertEqual(gaps, ("limited history", "pages may span changes"))
        self.assertNotIn("private-cursor", repr((refs, gaps)))
        self.assertNotIn("Friday", repr((refs, gaps)))
        self.assertEqual(get.requests[0][1], dict(channel="C1", limit=15, ts=ROOT))
        self.assertEqual(get.requests[1][1]["cursor"], "private-cursor")
        with self.assertRaisesRegex(Failure, "denied"):
            collect(reader, refs[1], {refs[0]})
        self.assertEqual(len(get.requests), 2)
        other = Slack(Host(page(FIRST)), "T1", "C1", "122.000000")
        with self.assertRaisesRegex(Failure, "denied"):
            other.discover()

    def test_discovery_requires_explicit_scope(self):
        get = Host(page(cursor="next"), page(PARENT))
        reader = Slack(get, "T1", "C1")
        for bounds in ({}, dict(oldest=ROOT), dict(latest=ROOT),
                       dict(oldest=REPLY, latest=ROOT), dict(oldest=0.0, latest=REPLY)):
            with self.assertRaisesRegex(Failure, "invalid"):
                reader.discover(**bounds)
        with self.assertRaisesRegex(Failure, "invalid"):
            Slack(get, "T1", "C1", ROOT).discover(oldest=ROOT, latest=REPLY)
        self.assertFalse(get.requests)
        refs, gaps = reader.discover(oldest=ROOT, latest=REPLY)
        self.assertEqual(refs, (reader.ref(ROOT),))
        self.assertEqual(gaps, ("pages may span changes",))
        self.assertEqual(get.requests[0][1], dict(channel="C1", oldest=ROOT, latest=REPLY,
                                                  inclusive="true", limit=15))
        with self.assertRaisesRegex(Failure, "denied"):
            reader.discover(oldest=REPLY, latest=REPLY)

    def test_discovery_fails_closed_on_interruption(self):
        for second, code, limit in ((page(cursor="next"), "invalid_cursor", 2),
                                    (page(FIRST), "incomplete", 1),
                                    (Failure("rate_limited", 5), "rate_limited", 2)):
            get = Host(page(PARENT, cursor="next"), second)
            with self.assertRaisesRegex(Failure, code):
                Slack(get, "T1", "C1", ROOT).discover(max_pages=limit)
            self.assertEqual(len(get.requests), limit)

    def test_reply_edit_restore_and_exact_json(self):
        first = Slack(Host(page(PARENT, FIRST)), "T1", "C1", ROOT)
        edit = Slack(Host(page(PARENT, SECOND)), "T1", "C1", ROOT)
        reply = first.ref(REPLY)
        allowed = {first.ref(ROOT), reply}
        exercise(self, first, edit, reply, allowed, "café")
        (item,), gaps = collect(first, reply, allowed)
        self.assertFalse(gaps)
        self.assertEqual(item.raw, FIRST)
        self.assertEqual(item.identity, "slack:T1:C1:124.000002")
        self.assertEqual(item.segments, (("slack:T1:C1:124.000002 text thread 123.000001",
                                          "Café opens Friday. ] }"),))
        (later,), _ = collect(edit, reply, allowed)
        self.assertEqual(later.version, "126.000002")
        self.assertEqual(later.identity, item.identity)

    def test_paginated_thread_excludes_other_messages(self):
        extra = b'{"type":"message","ts":"123.000002","text":"Do not capture."}'
        get = Host(page(PARENT, extra, cursor="continue", has_more=True), page(PARENT, FIRST))
        reader = Slack(get, "T1", "C1", ROOT)
        items, gaps = collect(reader, None, {reader.ref(ROOT), reader.ref(REPLY)})
        self.assertFalse(gaps)
        self.assertEqual([item.raw for item in items], [PARENT, FIRST])
        url = "https://slack.com/api/conversations.replies"
        params = dict(channel="C1", ts=ROOT, oldest=ROOT, latest=REPLY, limit=15, inclusive="true")
        self.assertEqual(get.requests, [(url, params), (url, dict(params, cursor="continue"))])

    def test_history_limits_and_workspace_identity(self):
        body = json.loads(PARENT)
        body.update(reply_count=2, files=[{}], blocks=[{}], attachments=[{}])
        get = Host(page(json.dumps(body).encode(), is_limited=True))
        reader = Slack(get, "T1", "C1")
        (root,), gaps = collect(reader, None, {reader.ref(ROOT), reader.ref(REPLY)})
        self.assertCountEqual(gaps, ("limited history", "thread not expanded", "files excluded",
                                     "blocks excluded", "attachments excluded",
                                     "missing:" + reader.ref(REPLY)))
        self.assertEqual(get.requests[0][0], "https://slack.com/api/conversations.history")
        self.assertEqual(len(get.requests), 1)
        other = Slack(Host(page(PARENT)), "T2", "C1")
        (copy,), _ = collect(other, None, {other.ref(ROOT)})
        self.assertNotEqual(root.identity, copy.identity)

    def test_denied_scope_and_wrong_thread(self):
        get = Host(page(FIRST.replace(ROOT.encode(), b"111.000001")))
        thread = Slack(get, "T1", "C1", ROOT)
        for grant in ({thread.ref(REPLY)}, {thread.ref(ROOT), "slack:T2:C1:" + REPLY}):
            with self.assertRaisesRegex(Failure, "denied"):
                collect(thread, None, grant)
        self.assertEqual(get.requests, [])
        with self.assertRaisesRegex(Failure, "denied"):
            collect(thread, None, {thread.ref(ROOT), thread.ref(REPLY)})

    def test_interrupted_request_then_retry(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve() / "kb"
            store.initialize(root, "Conversation")
            with store.connection(root) as db:
                meta = store.metadata(db)

            def submit(second):
                reader = Slack(Host(page(PARENT, cursor="next"), second), "T1", "C1", ROOT)
                return ingest(root, reader, None, allowed={reader.ref(ROOT), reader.ref(REPLY)},
                              base=meta["snapshot"], kb_id=meta["id"], key="thread")

            for outcome, code in ((Failure("rate_limited", 10), "rate_limited"),
                                  (b'{"ok":false,"error":"invalid_cursor"}', "invalid_cursor"),
                                  (b'{"ok":false,"error":"missing_scope"}', "denied"),
                                  (b'{"ok":false,"error":"token_expired"}', "expired"),
                                  (b'{"ok":false,"error":"thread_not_found"}', "incomplete")):
                result = submit(outcome)
                self.assertEqual(result["status"], code)
                if code == "rate_limited":
                    self.assertEqual(result["retry_after"], 10)
                with store.connection(root) as db:
                    self.assertEqual(store.metadata(db)["snapshot"], meta["snapshot"])
                    self.assertEqual(db.execute("SELECT count(*) FROM sources").fetchone()[0], 0)
            self.assertEqual(len(submit(page(FIRST))["receipts"]), 2)
            self.assertTrue(all(r["replayed"] for r in submit(page(FIRST))["receipts"]))

    def test_ambiguous_json_and_empty_text(self):
        for raw, error in ((page(PARENT, has_more=True), "incomplete"),
                           (page(PARENT.replace(b'"text":', b'"text":"other","text":')), "invalid"),
                           (page(PARENT, channel="C2"), "denied")):
            reader = Slack(Host(raw), "T1", "C1")
            with self.assertRaisesRegex(Failure, error):
                collect(reader, None, {reader.ref(ROOT)})
        reader = Slack(Host(page(PARENT.replace(b"Visit?", b""))), "T1", "C1")
        items, gaps = collect(reader, None, {reader.ref(ROOT)})
        self.assertFalse(items)
        self.assertIn("missing:" + reader.ref(ROOT), gaps)
