"""Safe, actionable intake diagnostics without contacting any service."""

from functools import partial
from pathlib import Path
import sqlite3
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from kaybee import actions, store
from kaybee.connectors import Failure, Page
from kaybee.ingest import ingest, lookup
from kaybee.web import Web
from tests.museum import workspace
from tests.test_connectors import A, ONE, Paged, Single


class IntakeErrors(unittest.TestCase):
    def setUp(self):
        tmp = workspace()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "kb"
        store.initialize(self.root, "Check capture errors")
        with store.connection(self.root) as db:
            info = store.metadata(db)
        self.options = dict(allowed=ONE, key="visit", base=info["snapshot"], kb_id=info["id"])

    def submit(self, reader=None, ref="a", **options):
        return ingest(self.root, reader or Single(A), ref, **(self.options | options))

    def check(self, result, status, code, retryable=False, effect="none"):
        self.assertNotIn("sensitive", repr(result))
        self.assertEqual(result["status"], status)
        self.assertEqual(result["code"], code)
        self.assertIs(result["retryable"], retryable)
        self.assertEqual(result["effect"], effect)
        self.assertEqual(result["receipts"], [])

    def test_wrong_target_and_bad_input_do_not_read(self):
        reader = Single(A)
        self.check(self.submit(reader, kb_id="other"), "invalid", "wrong_kb")
        self.check(self.submit(reader, key=""), "invalid", "invalid_input")
        self.check(self.submit(reader, key="Bearer sensitive"), "invalid", "credential_blocked")
        self.check(self.submit(reader, allowed=set()), "denied", "denied")
        self.assertEqual(reader.calls, [])

    def test_withdrawal_conflict_and_replay(self):
        first = self.submit()
        self.assertEqual(first["effect"], "committed")
        self.assertEqual(self.submit()["effect"], "replay")
        self.check(self.submit(key="edit"), "conflict", "conflict")
        base = first["snapshot"]
        changes = [dict(type="withdraw", id="end", source_id=first["receipts"][0]["source_id"],
                        text="Retired", basis="Collection policy")]
        with store.connection(self.root, write=True) as db:
            digest = actions.propose(db, "stop", base, changes)["digest"]
            base = actions.owner(db, "stop", base, changes, digest, digest)["committed_snapshot"]
        self.check(self.submit(key="edit", base=base), "invalid", "withdrawn")
        with store.connection(self.root) as db:
            self.assertEqual(store.metadata(db)["snapshot"], base)

    def test_transient_and_unknown_failures(self):
        for error, code, retry in ((Failure("rate_limited", 3), "rate_limited", True),
                                   (Failure("retry"), "transport", True),
                                   (RuntimeError("sensitive"), "provider", False)):
            with self.subTest(code=code):
                result = self.submit(Paged({None: error}))
                self.check(result, "rate_limited" if code == "rate_limited" else "retry",
                           code, retry)
                self.assertEqual(result["retry_after"], 3 if code == "rate_limited" else None)
        url = "https://example.invalid/"
        reader = Web(Mock(side_effect=RuntimeError("sensitive")))
        self.check(self.submit(reader, url, allowed={url}), "retry", "provider")
        self.check(self.submit(Paged({None: Page()})), "partial", "partial")

    def test_storage_errors_before_commit(self):
        for number, status, code in ((5, "retry", "contention"), (13, "invalid", "disk"),
                                     (11, "invalid", "store")):
            error = sqlite3.OperationalError("sensitive")
            error.sqlite_errorcode = number
            with patch.object(store, "seal", side_effect=error), \
                    patch("kaybee.ingest.sqlite3", SimpleNamespace(Error=sqlite3.Error)):
                self.check(self.submit(), status, code, code == "contention")
            with store.connection(self.root) as db:
                self.assertEqual(store.metadata(db)["snapshot"], self.options["base"])

    def test_lost_commit_acknowledgment_requires_lookup(self):
        class Interrupted(sqlite3.Connection):
            def commit(self):
                super().commit()
                if self.total_changes:
                    raise OSError("sensitive")

        with patch.object(sqlite3, "connect", partial(sqlite3.connect, factory=Interrupted)):
            self.check(self.submit(), "invalid", "disk", effect="unknown")
        result = lookup(self.root, "visit", self.options["kb_id"])
        self.assertEqual(result["effect"], "replay")
        self.assertEqual(len(result["receipts"]), 1)
