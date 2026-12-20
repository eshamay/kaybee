"""Authority, atomicity and recovery checks on disposable collections."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import unittest
from unittest.mock import Mock, patch

from kaybee import actions, integrity, store
from kaybee.evidence import Invalid
from tests.museum import ROOT, call, workspace


def inventory(root):
    """Observe committed rows after restart, independently of application readers."""
    path = (root / store.DATABASE).as_uri()
    with closing(sqlite3.connect(path + "?mode=ro", uri=True)) as db:
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        return {table: db.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()
                for table in ("kb", "sources", "actions", "dependencies")}


class ActionTests(unittest.TestCase):
    def setUp(self):
        tmp = workspace()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.root = self.folder / "active"
        self.file = self.folder / "changes.json"
        store.initialize(self.root, "Reconciliation tests")
        note = self.root / "owner.txt"
        original = b"Independent note.\r\n"
        note.write_bytes(original)
        self.addCleanup(lambda: self.assertEqual(note.read_bytes(), original))
        with store.connection(self.root, write=True) as db:
            data = b"Crate 6 stays sealed."
            self.receipt = store.receive(db, data, "Notice", "first", store.metadata(db)["snapshot"])
            self.base = store.metadata(db)["snapshot"]
            cite = store.passage(db, self.receipt["revision"], 0, len(data))["citation"]
        self.draft = [
            dict(type="subject", id="box", scope="depot", name="Crate 6",
                 description="Storage crate", aliases=["Parcel"]),
            dict(type="observation", id="notice", citation=cite),
            dict(type="claim", id="c1", claim="seal", scope="depot", kind="report",
                 subject="box", predicate="state", value="sealed", text=cite["text"],
                 support=["notice"]),
            dict(type="issue", id="gap", scope="depot", text="When?", affected=["c1"]),
        ]
        self.decision = dict(type="decision", id="choice", scope="depot",
                             text="Keep it here.\r\nCafé", basis="Local review")
        self.file.write_text(json.dumps(self.draft), encoding="utf-8")

    def proposal(self, key, changes):
        with store.connection(self.root) as db:
            return actions.propose(db, key, self.base, changes)["digest"]

    def commit(self, key, changes, *, protected=False):
        digest = self.proposal(key, changes)
        with store.connection(self.root, write=True) as db:
            if protected:
                receipt = actions.owner(db, key, self.base, changes, digest, digest)
            else:
                receipt = actions.apply(db, key, self.base, changes, digest)
            self.base = store.metadata(db)["snapshot"]
            self.assertEqual(receipt["committed_snapshot"], self.base)
            return receipt

    def test_caught_receipt_failure_is_atomic(self):
        before = inventory(self.root)
        digest = self.proposal("batch", self.draft)
        with store.connection(self.root, write=True) as db:
            index = integrity.validate(db), integrity.fingerprint(db)
            with patch.object(actions, "receipt", side_effect=Invalid("late receipt")):
                with self.assertRaisesRegex(Invalid, "late receipt"):
                    actions.apply(db, "batch", self.base, self.draft, digest)
        self.assertEqual(inventory(self.root), before)
        with store.connection(self.root) as db:
            self.assertEqual((integrity.validate(db), integrity.fingerprint(db)), index)
            with self.assertRaisesRegex(Invalid, "Unknown action"):
                actions.receipt(db, "batch")
        self.assertFalse(self.commit("batch", self.draft)["replayed"])
        after = inventory(self.root)
        self.assertEqual([r[1] for r in after["actions"]], ["batch"])
        self.assertEqual(after["sources"], before["sources"])
        self.assertEqual(set(after["dependencies"]), {("notice", "source", self.receipt["revision"]),
                                                     ("c1", "support", "notice")})

    def test_indexed_identities_and_reverse_edges_must_be_complete(self):
        with store.connection(self.root) as db:
            cite = store.passage(db, self.receipt["revision"], 0, 7)["citation"]
        draft = self.draft + [dict(self.draft[1], id="other", citation=cite)]
        self.commit("batch", draft)
        path = store.location(self.root)
        before = path.read_bytes()
        for route in ("sourceswherereceipt_key=?", "sourceswhererevision=?", "sourceswherereceipt_id=?",
                      "actionswherekey=?", "whereref=?"):
            class Missing(sqlite3.Connection):
                def execute(self, sql, params=()):
                    if route in "".join(sql.lower().split()):
                        return super().execute(sql + (" LIMIT 1" if route == "whereref=?" else " LIMIT 0"),
                                               params)
                    return super().execute(sql, params)

            with self.subTest(route=route), closing(Missing(path)) as db:
                db.row_factory = sqlite3.Row
                db.execute("BEGIN IMMEDIATE")
                with self.assertRaises(Invalid):
                    integrity.validate_primary(db)
                for key in ("first", "unrelated"):
                    with self.assertRaises(Invalid):
                        store.receive(db, b"Different", "Notice", key, self.base)
                db.commit()
            self.assertEqual(path.read_bytes(), before)

    def test_preview_binds_key_content_and_base(self):
        args = ["--key", "batch", "--input", self.file, "--base", self.base]
        before = inventory(self.root)
        digest = call(self.root, "propose", *args)["result"]["digest"]
        self.assertNotEqual(self.proposal("other", self.draft), digest)
        self.assertEqual(self.proposal("batch", self.draft), digest)
        call(self.root, "apply", *args, "--digest", "0" * 64, fail=True)
        changed = [dict(self.draft[0], name="Modified")]
        self.file.write_text(json.dumps(changed), encoding="utf-8")
        call(self.root, "apply", *args, "--digest", digest, fail=True)
        self.assertEqual(inventory(self.root), before)
        self.file.write_text(json.dumps(self.draft), encoding="utf-8")
        applied = call(self.root, "apply", *args, "--digest", digest)
        self.assertNotEqual(applied["snapshot"], self.base)
        self.assertFalse(applied["result"]["replayed"])
        after = inventory(self.root)
        self.file.write_text(json.dumps(changed), encoding="utf-8")
        call(self.root, "apply", *args, "--digest", digest, fail=True)
        self.assertEqual(inventory(self.root), after)

    def test_malformed_inputs_do_not_write(self):
        before = inventory(self.root)
        with self.assertRaises(Invalid):
            actions.parse(b'[{"id":"a","type":"decision","type":"subject"}]')
        for change in (dict(self.decision, text=["Approved"]),
                       dict(self.decision, basis={"owner": True}),
                       dict(self.decision, id={"name": "choice"}),
                       dict(self.decision, type=["decision"]),
                       dict(self.draft[-1], affected=[None])):
            with self.assertRaises(Invalid):
                self.proposal("bad", [change])
        self.assertEqual(inventory(self.root), before)

    def test_fabricated_authority_and_stale_confirmation(self):
        before = inventory(self.root)
        changes = [self.decision]
        digest = self.proposal("review", changes)
        with store.connection(self.root, write=True) as db:
            with self.assertRaises(Invalid):
                actions.apply(db, "review", self.base, changes, digest)
            with self.assertRaises(Invalid):
                actions.owner(db, "review", self.base, changes, digest, "confirmed")
        for forged in ([dict(self.draft[0], owner=True)], self.draft + changes,
                       self.draft[:2] + [dict(self.draft[2], kind="decision")],
                       self.draft[:3] + [dict(self.draft[3], status="closed")]):
            with self.assertRaises(Invalid):
                self.proposal("fake", forged)
        self.file.write_text(json.dumps(changes), encoding="utf-8")
        # Piping a known digest must never count as an interactive confirmation.
        proc = subprocess.run(
            [sys.executable, "-B", "-m", "kaybee", "owner", "--kb", self.root,
             "--key", "review", "--input", self.file, "--base", self.base, "--digest", digest],
            input=digest + "\n", cwd=ROOT, capture_output=True, encoding="utf-8", timeout=10)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("error", json.loads(proc.stderr))
        self.assertEqual(inventory(self.root), before)
        old = self.base
        self.commit("batch", self.draft)
        for base in (old, self.base):
            with store.connection(self.root, write=True) as db, self.assertRaises(Invalid):
                actions.owner(db, "review", base, changes, digest, digest)
        with store.connection(self.root) as db:
            self.assertNotIn("choice", actions.records(db))

    def test_owner_text_is_immutable_and_closure_is_scoped(self):
        self.commit("batch", self.draft)
        close = dict(id="resolve", type="close", issue="gap", scope="depot",
                     text="No date available.", basis="Notice lacks a date")
        with self.assertRaises(Invalid):
            self.proposal("wrong", [dict(close, scope="elsewhere")])
        for change in (self.decision, close):
            key = change["id"]
            digest = self.proposal(key, [change])
            with store.connection(self.root, write=True) as db, self.assertRaises(Invalid):
                actions.apply(db, key, self.base, [change], digest)
            self.commit(key, [change], protected=True)
        for change in (dict(self.decision, text="Override"),
                       dict(self.draft[0], id="choice"), dict(close, id="again")):
            with self.assertRaises(Invalid):
                self.proposal("replace", [change])
        with store.connection(self.root) as db:
            records = actions.records(db)
            self.assertEqual(records["choice"], self.decision)
            self.assertEqual(records["resolve"], close)
            self.assertEqual(records["gap"], self.draft[-1])

    def test_unsubstantiated_proposal_cannot_displace_a_report(self):
        self.commit("batch", self.draft)
        unsupported = dict(self.draft[2], kind="proposal", id="c2", previous="c1",
                           reason="Possible correction", support=[], value="open",
                           text="The crate may be open.")
        with self.assertRaises(Invalid):
            self.proposal("override", [unsupported])

    def test_terminal_preview_releases_lock_and_rechecks_snapshot(self):
        from kaybee import __main__ as cli

        changes = [self.decision]
        self.file.write_text(json.dumps(changes), encoding="utf-8")

        def confirm(interleave):
            digest = self.proposal("review", changes)
            args = cli.parser().parse_args(["owner", "--kb", str(self.root),
                                            "--key", "review", "--input", str(self.file),
                                            "--base", self.base, "--digest", digest])
            terminal = Mock()
            terminal.isatty.return_value = True

            def respond():
                self.assertIn(digest, "".join(c.args[0] for c in terminal.write.call_args_list))
                if interleave:
                    self.commit("competing", self.draft)
                return digest + "\n"

            terminal.readline.side_effect = respond
            with patch.object(sys, "stdin", terminal), patch.object(sys, "stderr", terminal):
                return cli.run(args)

        with self.assertRaises(Invalid):
            confirm(True)
        with store.connection(self.root) as db:
            self.assertIn("gap", actions.records(db))
            self.assertNotIn("choice", actions.records(db))
        self.assertEqual(confirm(False)["result"]["route"], "owner")

    def test_withdrawal_keeps_history_and_blocks_successors(self):
        self.commit("batch", self.draft)
        with store.connection(self.root, write=True) as db:
            second = store.receive(db, b"Crate 6 moved.", "Notice", "later", self.base,
                                   source_id=self.receipt["source_id"],
                                   predecessor=self.receipt["revision"])
            self.base = store.metadata(db)["snapshot"]
        changes = [dict(type="withdraw", id="remove", source_id=self.receipt["source_id"],
                        text="No longer in use.", basis="Retired notice")]
        digest = self.proposal("remove", changes)
        with store.connection(self.root, write=True) as db, self.assertRaises(Invalid):
            actions.apply(db, "remove", self.base, changes, digest)
        self.commit("remove", changes, protected=True)
        with store.connection(self.root, write=True) as db, self.assertRaises(Invalid):
            store.receive(db, b"Crate 6 returned.", "Notice", "next", self.base,
                          source_id=self.receipt["source_id"], predecessor=second["revision"])
        self.assertFalse(call(self.root, "search", "--query", "Crate")["result"]["hits"])
        earlier = call(self.root, "search", "--query", "Crate", "--as-of", second["received"])
        self.assertEqual(earlier["result"]["hits"][0]["citation"]["revision"], second["revision"])
        old = call(self.root, "search", "--query", "Crate", "--history")["result"]["hits"]
        self.assertEqual(len(old), 2)
        with store.connection(self.root) as db:
            self.assertEqual(store.original(db, self.receipt["revision"]), b"Crate 6 stays sealed.")

        cite = self.draft[1]["citation"]
        self.file.write_text(json.dumps({"claims": [{"claim": "same", "evidence": [cite, cite]}]}))
        check = call(self.root, "verify-citations", "--input", self.file,
                     "--base", self.base, "--as-of", self.receipt["received"])
        self.assertEqual(check["result"]["verified_citations"], 2)
        self.assertEqual(check["standing"]["distinct_spans"], 1)
        detail = check["standing"]["spans"][0]
        self.assertEqual(detail["uses"], 2)
        self.assertTrue(detail["requested"]["eligible"])
        self.assertIn("withdrawn", detail["current"]["reasons"])
        self.assertIn("superseded", detail["current"]["reasons"])
        self.assertIn(second["revision"], detail["current"]["successors"])
        self.assertIn("withdrawn", " ".join(check["warnings"]))
        issues = call(self.root, "issues", "--scope", "depot", "--base", self.base)
        stale = next(i for i in issues["result"]["items"] if i["type"] == "stale")
        self.assertEqual(stale["missing_reasons"]["notice"], ["withdrawn", "superseded"])
        self.assertTrue(all("withdrawn" in h["standing"]["current"]["reasons"] for h in old))
        result = call(self.root, "passage", "--revision", cite["revision"], "--bytes",
                      f"0:{cite['end']}", "--through", "0")["result"]
        self.assertEqual(result["citation"], cite)
        self.assertIn("after_cutoff", result["standing"]["requested"]["reasons"])

    def test_crash_and_identical_retry(self):
        before = inventory(self.root)
        digest = self.proposal("batch", self.draft)
        for stage in ("before", "after"):
            proc = subprocess.run([sys.executable, "-B", "-m", "tests.action_interrupt",
                                   self.folder, self.base, digest, stage], cwd=ROOT)
            self.assertEqual(proc.returncode, 71)
            call(self.root, "validate")
            if stage == "before":
                self.assertEqual(inventory(self.root), before)
                call(self.root, "action", "--key", "batch", fail=True)
        after = inventory(self.root)
        self.assertTrue(after["dependencies"])
        self.assertEqual(after["sources"], before["sources"])
        result = call(self.root, "action", "--key", "batch")["result"]
        self.assertEqual(result["digest"], digest)
        replay = call(self.root, "apply", "--key", "batch", "--input", self.file,
                      "--base", self.base, "--digest", digest)["result"]
        self.assertTrue(replay["replayed"])
        self.assertEqual(result["committed_snapshot"], replay["committed_snapshot"])
        self.assertEqual(inventory(self.root), after)

    def test_failure_caught_inside_writer_rolls_back_entire_batch(self):
        digest = self.proposal("batch", self.draft)
        before = inventory(self.root)
        with store.connection(self.root, write=True) as db:
            db.execute("""CREATE TEMP TRIGGER stop BEFORE UPDATE ON kb
                          BEGIN SELECT RAISE(ABORT, 'interrupted seal'); END""")
            with self.assertRaisesRegex(sqlite3.IntegrityError, "interrupted seal"):
                actions.apply(db, "batch", self.base, self.draft, digest)
        self.assertEqual(inventory(self.root), before)
        self.commit("batch", self.draft)

    def test_competing_batches(self):
        def attempt(item):
            key, changes, digest = item
            with store.connection(self.root, write=True) as db:
                try:
                    actions.apply(db, key, self.base, changes, digest)
                except Invalid:
                    return False
                return True

        attempts = []
        for key in ("a", "b"):
            changes = [dict(self.draft[0], id=key)]
            attempts.append((key, changes, self.proposal(key, changes)))
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertCountEqual(pool.map(attempt, attempts), [True, False])
        with store.connection(self.root) as db:
            integrity.validate(db)
            self.assertEqual(len(actions.records(db)), 1)

    def test_rebuild_restore_and_stale_owner_digest(self):
        self.commit("batch", self.draft)
        self.commit("review", [self.decision], protected=True)
        changes = [dict(self.decision, id="pending")]
        digest = self.proposal("pending", changes)
        original = inventory(self.root)
        with store.connection(self.root, write=True) as db:
            db.execute("DROP TABLE search_index")
        call(self.root, "rebuild", "--base", self.base)
        self.assertEqual(inventory(self.root), original)
        backup, restored = self.folder / "backup", self.folder / "restored"
        result = call(self.root, "backup", "--destination", backup, "--base", self.base)["result"]
        call(backup, "restore", "--destination", restored, "--base", self.base,
             "--digest", result["sha256"])
        restored_rows = inventory(restored)
        for table in ("sources", "actions", "dependencies"):
            self.assertEqual(restored_rows[table], original[table])
        self.assertFalse((restored / "owner.txt").exists())
        with store.connection(restored, write=True) as db:
            self.assertEqual(actions.records(db)["choice"], self.decision)
            with self.assertRaises(Invalid):
                actions.owner(db, "pending", self.base, changes, digest, digest)
        self.assertEqual(inventory(restored), restored_rows)

    def test_missing_dependency_blocks_reseal_and_backup(self):
        self.commit("batch", self.draft)
        with store.connection(self.root, write=True) as db:
            self.assertGreater(db.execute("DELETE FROM dependencies").rowcount, 0)
        damaged = inventory(self.root)
        call(self.root, "validate", fail=True)
        call(self.root, "rebuild", "--base", self.base, fail=True)
        backup = self.folder / "backup"
        call(self.root, "backup", "--base", self.base, "--destination", backup, fail=True)
        self.assertFalse(backup.exists())
        self.assertEqual(inventory(self.root), damaged)

    def test_tampered_owner_text_blocks_new_writes(self):
        self.commit("review", [self.decision], protected=True)
        with store.connection(self.root, write=True) as db:
            db.execute("UPDATE actions SET payload=replace(payload, 'Local review', 'Forged')")
        damaged = inventory(self.root)
        call(self.root, "validate", fail=True)
        with self.assertRaises(Invalid), store.connection(self.root, write=True) as db:
            store.receive(db, b"New notice.", "Notice", "next", self.base)
        self.assertEqual(inventory(self.root), damaged)
