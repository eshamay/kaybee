"""Exercise the synthetic owner's backup and activation paths on fresh profiles."""

from contextlib import closing
from dataclasses import replace
from hashlib import sha256
import json
from pathlib import Path
import platform
import sqlite3
import sys
import unittest
from unittest.mock import patch

from kaybee.local import Invalid, check, command, gate, policy, query, recovery, store
from tests.museum import workspace
from tests.test_local_check import quotation
from tests.test_local_gate import addition
from tests.test_local_store import approve

TARGET = (sys.platform == "darwin" and platform.machine() == "arm64"
          and sys.version_info[:3] == (3, 14, 6) and sqlite3.sqlite_version == "3.53.4")
REFUSED = (Invalid, OSError, sqlite3.Error)
OLD = "Café opens Sunday.\r\n".encode()
GUIDE = b"Garden guide."
NEW = "Café garden opens Monday.\r\n".encode()


def digest(data):
    return sha256(data).hexdigest()


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def records(selected):
    """Read every committed row independently, without opening a writer."""
    path = selected.root / store.DATABASE
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        return {name: db.execute(f"SELECT * FROM {name} NOT INDEXED ORDER BY rowid").fetchall()
                for name in ("events", "originals", "windows", "positions", "edges")}


class Profile:
    def setUp(self):
        tmp = workspace()
        self.addCleanup(tmp.cleanup)
        self.parent = Path(tmp.name)
        self.root = self.parent / ".kaybee-synthetic"
        self.copies = self.parent / "copies"
        self.copies.mkdir(mode=0o700)
        self.vault = recovery.Vault(self.copies)
        self.now = 100
        gate.provision(self.root, "Garden", expires=200, operations=policy.OPERATIONS,
                       synthetic=True, clock=self.clock)
        with self.owner("create") as session:
            self.initial = session.grant(None, None, approve)
            self.created = session.submit(self.initial)

    def clock(self):
        return self.now

    def owner(self, op="status", **options):
        return gate.locked(self.root, op, clock=self.clock, protect=self.vault.backup, **options)

    def grant(self, pairs):
        item = dict(pairs)
        with self.owner(item["operation"]) as session:
            return session.grant(item["source"], pairs, approve)

    def add(self, pairs):
        key = self.grant(pairs)
        with self.owner(dict(pairs)["operation"]) as session:
            return session.submit(key)["receipt"]

    def state(self):
        with self.owner() as session:
            return session.selected, session.w["protection"]

    def read(self, op, *, fail=False, trusted=None, **kwargs):
        frames = []
        code = command.serve(self.root, canonical(dict(version=1, op=op, **kwargs)),
                             frames.append, trusted=trusted, clock=self.clock)
        self.assertEqual(code, int(fail), op)
        frame, = frames
        reply = json.loads(frame)
        self.assertIs(reply["ok"], not fail)
        if not fail:
            self.assertEqual(reply["sha256"], digest(canonical(reply["result"])))
            return reply["result"]

    def restore(self, consent=approve, **options):
        with self.owner(**options) as session:
            return self.vault.restore(session, consent)

    def seed(self):
        first = self.add(addition("Hours", OLD))
        guide = self.add(addition("Map", GUIDE, derivations=(("derived", first["revision"]),)))
        return first, guide


@unittest.skipUnless(TARGET, "K1 requires the pinned Mac runtime")
class Recovery(Profile, unittest.TestCase):
    def snapshot(self, originals):
        current, protection = self.state()
        self.assertFalse(protection["dirty"])
        last = protection["last"]
        key = last["id"]
        data, manifest = self.vault.read(key)
        self.assertEqual(data, (self.copies / key / store.DATABASE).read_bytes())
        self.assertEqual(digest(canonical(manifest)), last["manifest"])
        self.assertEqual(digest(data), last["sha256"])
        self.assertIs(last["encrypted"], False)
        self.assertIs(manifest["encrypted"], False)
        for field, value in (("instance", current.instance), ("tip", current.tip),
                             ("cutoff", len(originals)), ("id", key), ("sha256", digest(data))):
            self.assertEqual(last[field], value)
            self.assertEqual(manifest[field], value)
        self.assertEqual(manifest["kb"], current.kb)
        self.assertEqual(manifest["lineage"], [list(edge) for edge in current.lineage])
        registry = json.loads((self.root / "registry").read_bytes())
        self.assertEqual(manifest["receipts"], digest(canonical(registry["receipts"])))
        rows = records(current)
        self.assertEqual(records(replace(current, root=self.copies / key)), rows)
        self.assertEqual([r[1] for r in rows["originals"]], originals)
        for raw, event, record in zip(originals, rows["events"], manifest["records"], strict=True):
            self.assertEqual(record["sha256"], digest(raw))
            self.assertEqual(record["event"], digest(canonical(event)))
            self.assertEqual(record["coverage"], digest(canonical(registry["receipts"][event[1]])))
            issuer = next((name for name, end, _ in current.lineage if event[0] <= end),
                          current.instance)
            self.assertEqual(record["issuer"], issuer)
            for label, index in (("sequence", 0), ("request", 4), ("revision", 5),
                                 ("receipt", 9), ("tip", 10)):
                self.assertEqual(record[label], event[index])
        # Fixed one-window inputs. Only the Hours correction supersedes an
        # earlier head. Rank a single term including its final byte offset.
        heads, words, hits = {
            0: ([], [], []),
            1: ([1], ["café"], [[1, 1, 0, 0, 5]]),
            2: ([1, 2], ["garden"], [[1, 2, 0, 0, 6]]),
            3: ([2, 3], ["café"], [[1, 3, 0, 0, 5]]),
            4: ([2, 3, 4], ["garden"], [[1, 4, 0, 0, 6], [1, 3, 0, 0, 12], [1, 2, 0, 0, 6]]),
        }[len(originals)]
        revisions = sorted(rows["events"][i - 1][5] for i in heads)
        rank = ["distinct-desc/revision-desc/start-asc/1", revisions, words, hits, "absent0"]
        self.assertEqual(manifest["search"], digest(canonical(rank)))
        return key

    def test_lost_correction_reply_two_activations(self):
        snapshots = [self.snapshot([])]
        first = self.add(addition("Hours", OLD))
        rev = first["revision"]
        snapshots.append(self.snapshot([OLD]))
        guide = self.add(addition("Map", GUIDE, derivations=(("derived", rev),)))
        snapshots.append(self.snapshot([OLD, GUIDE]))
        parent, _ = self.state()
        pin = self.read("status")["pin"]
        view = query.view(parent)
        packet, draft, mapping = quotation(view, pin, query.cite(view, rev, 0, len(OLD)))
        trusted = check.retain(view, packet, authority=pin)
        preview = dict(packet=packet, draft=draft, mapping=mapping, trusted=trusted)
        self.read("check-draft", pin=pin, **preview)
        replacement = addition("Hours", NEW, operation="correct", predecessor=rev)
        key = self.grant(replacement)
        with self.assertRaises(BrokenPipeError), self.owner("correct") as session:
            session.submit(key)
            raise BrokenPipeError("Reply lost after commit")
        snapshots.append(self.snapshot([OLD, GUIDE, NEW]))
        parent, _ = self.state()
        before = records(parent)
        with self.owner() as session:
            epoch = session.w["policy"]["epoch"]
            old_pin = session.pin
        with self.assertRaises(Invalid):
            self.restore(lambda _: False)
        self.assertEqual(self.state()[0], parent)
        child = self.restore()
        self.assertNotEqual(child.instance, parent.instance)
        self.assertEqual(child.lineage, ((parent.instance, 3, parent.tip),))
        self.assertEqual((child.tip, records(child)), (parent.tip, before))
        with self.owner() as session:
            self.assertGreater(session.w["policy"]["epoch"], epoch)
        now = self.read("status")
        self.assertNotEqual(now["pin"], old_pin)
        self.assertEqual((now["instance"], now["cutoff"]), (child.instance, 3))
        self.read("check-draft", pin=now["pin"], fail=True, **preview)
        self.read("search", words="garden", pin=old_pin, fail=True)
        self.read("correct", handle=key, fail=True)
        answer = self.read("receipt", handle=key)
        self.assertEqual(answer["direct"], [guide["revision"]])
        self.assertEqual(self.read("receipt", handle=self.initial), self.created)
        self.assertEqual(answer["receipt"]["id"], before["events"][2][9])
        self.assertEqual((answer["receipt"]["sequence"], answer["coverage_through"]), (3, 3))
        self.assertEqual(answer["searchable"], [0, len(NEW)])
        page = self.read("search", pin=now["pin"], words="garden cafe\u0301")
        self.assertEqual([(hit["sequence"], hit["score"], hit["text"].encode())
                          for hit in page["hits"]], [(3, 2, NEW), (2, 1, GUIDE)])
        self.assertFalse(self.read("search", pin=now["pin"], words="Sunday")["hits"])
        quote = self.read("passage", pin=now["pin"], cutoff=1, revision=rev, start=0, end=len(OLD))
        self.assertEqual((quote["instance"], quote["text"].encode(), quote["sha256"]),
                         (parent.instance, OLD, digest(OLD)))
        self.assertTrue(quote["eligible"] and quote["historical"])
        self.assertFalse(quote["current"])
        self.assertEqual(quote["warning"], "Superseded")
        old_base = before["events"][2][2]
        changed = addition("Hours", b"Rewritten", operation="correct", predecessor=rev)
        for base, pairs in ((child.tip, replacement), (old_base, replacement), (old_base, changed)):
            with self.assertRaises(Invalid):
                store.apply(child, base, key, pairs, guard=approve)
        self.assertEqual(records(child), before)
        snapshots.append(self.snapshot([OLD, GUIDE, NEW]))
        recent = self.add(addition("Path", b"Garden gate."))
        self.assertEqual(recent["sequence"], 4)
        snapshots.append(self.snapshot([OLD, GUIDE, NEW, b"Garden gate."]))
        grandchild = self.restore()
        self.assertEqual(grandchild.lineage, (*child.lineage, (child.instance, 4, recent["tip"])))
        self.assertEqual(len(set(snapshots)), len(snapshots))
        self.assertEqual(self.read("receipt", handle=key), answer)
        self.assertEqual(self.read("receipt", handle=recent["key"])["receipt"], recent)
        result = query.cite(query.view(grandchild), recent["revision"], 0, 6)
        self.assertEqual((result["instance"], result["text"]), (child.instance, "Garden"))
        self.assertEqual(len(records(grandchild)["events"]), 4)
        for lineage in ((), grandchild.lineage[1:], ((parent.instance, 2, parent.tip), *grandchild.lineage[1:])):
            with self.assertRaises(Invalid):
                query.view(replace(grandchild, lineage=lineage))

    def test_protected_submit_withholds_revoked_receipt_after_commit(self):
        key = self.grant(addition("Hours", OLD))
        authorize = policy.authorize

        def limited(acl, purpose, op, now, floor):
            if op == "receipt":
                raise Invalid("Read revoked")
            authorize(acl, purpose, op, now, floor)

        with patch.object(policy, "authorize", limited):
            with self.owner("add") as session:
                with self.assertRaises(Invalid):
                    session.submit(key)
            self.read("receipt", handle=key, fail=True)
        current, protection = self.state()
        self.assertTrue(protection["dirty"])
        self.assertEqual(protection["last"]["cutoff"], 0)
        self.assertEqual(self.read("receipt", handle=key)["receipt"]["sequence"], 1)
        self.assertEqual([row[1] for row in records(current)["events"]], [key])

    def test_denied_read_fences_new_writes_until_fresh_copy(self):
        before, saved = self.state()
        with patch.object(self.vault, "read", side_effect=PermissionError("Unavailable")):
            receipt = self.add(addition("Hours", OLD))
        current, failed = self.state()
        self.assertNotEqual(before.tip, current.tip)
        self.assertTrue(failed["dirty"])
        self.assertEqual(failed["last"], saved["last"])
        status = self.read("status")
        self.assertIs(status["ready"], False)
        self.assertIs(status["warning"], True)
        self.assertIs(status["backup_pending"], True)
        self.assertEqual(status["last_verified_cutoff"], 0)
        self.assertEqual(self.read("receipt", handle=receipt["key"])["receipt"], receipt)
        with self.assertRaises(Invalid):
            self.add(addition("Map", GUIDE))
        with self.assertRaises(Invalid):
            self.restore()
        with self.owner() as session:
            self.vault.backup(session)
        self.snapshot([OLD])
        status = self.read("status")
        self.assertIs(status["ready"], True)
        self.assertIs(status["backup_pending"], False)
        self.assertEqual(status["last_verified_cutoff"], 1)
        with patch.object(self.vault, "read", side_effect=PermissionError("Unavailable")):
            with self.assertRaises(REFUSED), self.owner() as session:
                self.vault.backup(session)
        self.assertTrue(self.state()[1]["dirty"])
        self.assertEqual(records(current)["originals"][0][1], OLD)

    def test_untrusted_or_missing_latest_snapshot(self):
        stale = self.snapshot([])
        self.seed()
        current, protection = self.state()
        key = protection["last"]["id"]
        path = self.copies / key / store.DATABASE
        before = records(current)
        raw = path.read_bytes()
        path.write_bytes((self.copies / stale / store.DATABASE).read_bytes())
        with self.assertRaises(REFUSED):
            self.restore()
        path.write_bytes(raw)
        manifest = self.copies / (key + ".json")
        manifest.rename(self.parent / "omitted")
        with self.assertRaises(REFUSED):
            self.restore()
        self.assertEqual(self.state()[0], current)
        self.assertEqual(records(current), before)

    def test_equal_height_conflict_with_matching_local_file_digest(self):
        empty, genesis = self.state()
        branch = replace(empty, root=self.parent / "branch")
        branch.root.mkdir(mode=0o700)
        seed, _ = self.vault.read(genesis["last"]["id"])
        path = branch.root / store.DATABASE
        path.write_bytes(seed)
        path.chmod(0o600)
        first = self.add(addition("Hours", OLD))
        current, saved = self.state()
        before = records(current)
        original = (current.root / store.DATABASE).read_bytes()
        # Fork the empty fixture under the same issuer, base and key.
        other = store.apply(branch, empty.tip, first["key"], addition("Hours", NEW), guard=approve)
        branch = replace(branch, tip=other.tip)
        self.assertEqual((current.kb, current.instance), (branch.kb, branch.instance))
        self.assertNotEqual(branch.tip, current.tip)
        self.assertEqual(query.view(current).cutoff, 1)
        alternate = query.view(branch)
        self.assertEqual(alternate.cutoff, 1)
        self.assertEqual(query.cite(alternate, other.revision, 0, len(NEW))["text"].encode(), NEW)
        key = saved["last"]["id"]
        _, manifest = self.vault.read(key)
        data = path.read_bytes()
        manifest.update(sha256=digest(data), tip=branch.tip)
        (self.copies / key / store.DATABASE).write_bytes(data)
        (self.copies / (key + ".json")).write_bytes(canonical(manifest))
        self.assertEqual(self.vault.read(key), (data, manifest))
        with self.assertRaises(Invalid):
            self.restore()
        active, failed = self.state()
        self.assertEqual(active, current)
        self.assertEqual(failed["last"], saved["last"])
        self.assertTrue(failed["dirty"])
        with self.assertRaises(Invalid):
            self.add(addition("Path", GUIDE))
        self.assertEqual(records(active), before)
        self.assertEqual((active.root / store.DATABASE).read_bytes(), original)

    def test_charged_observation_and_individual_limits(self):
        first = self.add(addition("Hours", OLD))
        unchanged = addition("Hours", OLD, operation="observe", predecessor=first["revision"])
        same = self.add(unchanged)
        self.assertFalse(same["changed"])
        self.assertEqual(same["revision"], first["revision"])
        self.assertEqual((same["sequence"], same["received_bytes"]), (2, 2 * len(OLD)))
        current, saved = self.state()
        self.assertEqual(saved["last"]["cutoff"], 2)
        _, manifest = self.vault.read(saved["last"]["id"])
        self.assertEqual([item["receipt"] for item in manifest["records"]], [first["id"], same["id"]])
        with self.owner("observe") as session:
            self.assertEqual(session.submit(same["key"])["receipt"], same)
        self.assertEqual(self.state(), (current, saved))
        self.assertEqual(len(records(current)["originals"]), 1)

        # Each target exists, including the one beyond the edge limit.
        edges = [("derived", first["revision"])]
        for i in range(16):
            label = f"Marker {i}"
            item = self.add(addition(label, label.encode()))
            edges.append(("derived", item["revision"]))
        for count in (15, 16):
            edge = self.add(addition(f"List {count}", f"List {count}".encode(),
                                     derivations=tuple(edges[:count])))
            selected, _ = self.state()
            actual = [r[2:] for r in records(selected)["edges"] if r[0] == edge["sequence"]]
            self.assertEqual(actual, edges[:count])

        def metadata(size):
            # Independently count a framed add. Each string or tuple has a
            # five-byte prefix, None costs one and each integer costs nine.
            source = f"Metadata {size}"
            fields = ("K1", "request", "k" * 32, "i" * 32, "b" * 64, "h" * 32,
                      "local", "add", source, source, "markdown", "K1/1", "identity",
                      "garden", "supplied", "2026-01-02T00:00:00Z", "1")
            # Outer tuple, two empty payloads, three list tuples, three
            # unknowns, raw length and separate flag.
            fixed = 6 * 5 + 3 + 2 * 9 + sum(5 + len(v.encode()) for v in fields)
            width, extra = divmod(size - fixed - 16 * 5, 16)
            gaps = tuple("x" * (width + int(i < extra)) for i in range(16))
            self.assertTrue(all(0 < len(value) <= 512 for value in gaps))
            self.assertEqual(fixed + sum(5 + len(v) for v in gaps), size)
            return addition(source, source.encode(), gaps=gaps)

        for size in (8191, 8192):
            self.add(metadata(size))
        for label_bytes, size in ((511, 16383), (512, 16384)):
            source = "é" * 255 + "x" * (label_bytes - 510)
            self.assertEqual(len(source.encode()), label_bytes)
            raw = b"Garden " + b"." * (size - 7)
            event = self.add(addition(source, raw))
            active, latest = self.state()
            self.assertEqual(latest["last"]["cutoff"], event["sequence"])
            snap = query.view(active)
            for end in (4095, 4096):
                span = query.cite(snap, event["revision"], 0, end)
                self.assertEqual(span["text"].encode(), raw[:end])
                self.assertEqual(span["sha256"], digest(raw[:end]))
            with self.assertRaises(Invalid):
                query.cite(snap, event["revision"], 0, 4097)
        before = self.state()
        for field, bad in (("source", addition("é" * 256 + "x", b"Label")),
                           ("raw", addition("Extra", b"X" * 16385)),
                           ("metadata", metadata(8193)),
                           ("edges", addition("Links", b"Links", derivations=tuple(edges)))):
            with self.subTest(field=field), self.assertRaises(Invalid):
                self.grant(bad)
            self.assertEqual(self.state(), before)

    def test_activation_and_copy_cuts_leave_original(self):
        self.seed()
        current, _ = self.state()
        before = records(current)
        for obj, function in ((recovery, "_write"), (gate.Session, "_activate")):
            with patch.object(obj, function, side_effect=OSError("Stopped")) as cut:
                with self.assertRaises(REFUSED):
                    self.restore()
                self.assertTrue(cut.called)
            self.assertEqual(self.state()[0], current)
            self.assertEqual(records(current), before)
        self.assertEqual(query.view(self.restore()).cutoff, 2)

    def test_split_activation_stays_fenced(self):
        self.seed()
        parent, _ = self.state()
        before = records(parent)
        witness = (self.root / "witness").read_bytes()
        original = gate._save

        def interrupt(root, filename, value):
            if filename == "witness" and value["policy"]["epoch"] > 1:
                raise OSError("Stop after registry publication")
            return original(root, filename, value)

        with patch.object(gate, "_save", interrupt), self.assertRaisesRegex(OSError, "registry"):
            self.restore()
        registry = json.loads((self.root / "registry").read_bytes())
        child = registry["selection"]["instance"]
        self.assertNotEqual(child, parent.instance)
        self.assertEqual((self.root / "witness").read_bytes(), witness)
        self.read("status", fail=True)
        self.read("receipt", handle=self.initial, fail=True)
        with self.assertRaises(REFUSED):
            self.restore(maintenance=True)
        self.assertEqual(records(parent), before)
        self.assertEqual(records(replace(parent, root=self.parent / ("recovered-" + child))), before)

    def test_sibling_and_prior_grant_are_not_current_authority(self):
        self.seed()
        old = self.grant(addition("Path", b"Garden gate."))
        with self.assertRaises(Invalid):
            self.restore(lambda _: False)
        sibling, = self.parent.glob("recovered-*")
        active = self.restore()
        self.assertNotEqual(active.root, sibling)
        with self.owner("add") as session, self.assertRaises(Invalid):
            session.submit(old)
        before = records(active)
        saved = self.parent / "prior"
        active.root.rename(saved)
        sibling.rename(active.root)
        self.assertEqual(records(active), before)
        self.read("status", fail=True)
        with self.assertRaises(REFUSED):
            query.view(active)
        with self.assertRaises(REFUSED):
            self.restore()
        self.assertEqual(records(active), before)

    def test_no_inherited_permissions_or_backup_bypass(self):
        first, _ = self.seed()
        key = self.grant(addition("Path", b"Garden gate."))
        self.read("add", handle=key, fail=True)
        self.read("restore", fail=True)
        current, _ = self.state()
        with self.owner() as session:
            acl = dict(session.w["policy"])
            acl["operations"] = [op for op in acl["operations"] if op != "receipt"]
            acl["epoch"] += 1
            session._publish(policy=acl)
        self.read("receipt", handle=first["key"], fail=True)
        with self.assertRaises(Invalid):
            self.restore()
        self.assertEqual(self.state()[0], current)
        self.assertEqual(query.view(current).cutoff, 2)

    def test_removed_grant_cannot_be_restored_from_a_snapshot(self):
        first, _ = self.seed()
        current = self.restore()
        with self.owner() as session:
            del session.state["grants"][first["key"]]
            session._publish()
        self.read("receipt", handle=first["key"], fail=True)
        with self.assertRaises(REFUSED):
            self.restore()
        self.assertEqual(self.state()[0], current)
        self.assertEqual(records(current)["events"][0][1], first["key"])

    def test_missing_collection_requires_explicit_maintenance(self):
        self.seed()
        current, _ = self.state()
        before = records(current)
        current.root.rename(self.parent / "preserved")
        self.read("status", fail=True)
        with self.assertRaises(REFUSED):
            self.restore()
        child = self.restore(maintenance=True)
        self.assertEqual(records(child), before)

    def test_hold_and_current_authority_survive_restore(self):
        first = self.add(addition("Hours", OLD))
        with self.assertRaises(Invalid):
            self.grant(addition("Hours", b"", operation="correct", predecessor=first["revision"]))
        with self.owner() as session:
            self.vault.backup(session)
        self.assertTrue(self.read("status")["correction_pending"])
        self.restore()
        status = self.read("status")
        self.assertTrue(status["correction_pending"])
        self.read("search", pin=status["pin"], words="garden", fail=True)
        with self.owner() as session:
            session.freeze()
        self.read("receipt", handle=first["key"], fail=True)
        with self.assertRaises(Invalid):
            self.restore()

    def test_expired_consent_and_competing_controller(self):
        self.seed()
        original, _ = self.state()

        def expire(_):
            with self.assertRaises(BlockingIOError), self.owner():
                self.fail("Concurrent maintenance")
            self.now = 200
            return True

        with self.assertRaises(Invalid):
            self.restore(expire)
        self.read("status", fail=True)
        self.assertEqual(records(original)["events"][-1][-1], original.tip)
