"""Staged gateway adapter and disposable owner. No client installation."""

from hashlib import sha256
from io import BytesIO
import json
import multiprocessing
import os
from pathlib import Path
import platform
import select
import socket
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from kaybee.local import Invalid, access, check, command, gate, policy, query, recovery, store, witness
from kaybee.local.format import require
from kaybee.validation import digest
from tests.test_local_store import approve, request
from tests.test_plugin import PLUGIN, PYTHON
from tools import build_plugin


# Fixed synthetic passages for the local writing examples.
_BULLETIN = b"North Hall opens Friday. Case 4 stays covered."
_CATALOG = b"Bowl 7 is in Case 4."
_NOON = b"Case 4 opens Friday at noon."
_STEPS = {
    "create": ("create", None, None),
    "bulletin": ("add", "Bulletin", _BULLETIN),
    "catalog": ("add", "Catalog", _CATALOG),
    "correction": ("correct", "Bulletin", _NOON),
}
_GAP = "Undated placement and no observed visit"
_WARNING = "We cannot promise a view of Bowl 7."


def _exhibit(session):
    require(session.purpose == "Exhibit" and session.state["pending"] is None)
    events = gate._checked_events(session.selected)
    expected = list(_STEPS.values())[1:]
    require(len(events) <= len(expected))
    for event, (op, source, raw) in zip(events, expected):
        fields = event.fields
        require((fields["operation"], fields["source"], fields["raw"]) == (op, source, raw)
                and fields["scope"] == "visitor" and fields["origin"] == source)
    return events


def _visitor_packet(session, view):
    events = _exhibit(session)
    require(len(events) in (2, 3) and session.w["hold"] is None)
    spans = [(0, 0, 24), (0, 25, 46)] if len(events) == 2 else [(2, 0, 28)]
    spans.append((1, 0, 20))
    citations = [query.cite(view, events[i].receipt.revision, start, end)
                 for i, start, end in spans]
    access = (["but Case 4 is due to stay covered.", "Case 4 should stay covered."]
              if len(events) == 2 else ["Case 4 is scheduled to open Friday at noon.",
                                        "Case 4 is due to open Friday at noon."])
    rules = [dict(id=key, conclusions=["view"], decisive=True, scope="visitor",
                  reason=reason, counter=[], missing=missing, wordings=wordings)
             for key, reason, missing, wordings in (
                 ("access", "Case access limits visibility", [], access),
                 ("uncertainty", _GAP, [_GAP], [_WARNING]))]
    return dict(version=1, kb=view.selected.kb, instance=view.selected.instance,
                tip=view.selected.tip, cutoff=view.cutoff, snapshot=view.pin,
                authority=session.pin, purpose="Exhibit", audience="synthetic", format="plain",
                scope="visitor", effective=None, citations=citations, exclusions=[],
                requirements=rules)


def _visitor_request(packet, short):
    """Build the byte map anew for each variant. Do not reuse checked ranges."""
    data = bytearray()
    ranges, statements, qualifications = [], [], []

    def part(key, text, *supports):
        raw = text.encode()
        ranges.append(dict(start=len(data), end=len(data) + len(raw), sha256=digest(raw),
                           statement=key, role=None if key else "separator"))
        data.extend(raw)
        if key:
            statements.append(dict(
                id=key, scope="visitor", effective=None, kind="report", rationale=None,
                qualifications=[], issues=[], premises=[
                    dict(role="support", span=i, statement=None) for i in supports]))

    last = len(packet["citations"]) - 1
    if last == 2 and not short:
        part("hall", "North Hall plans to open Friday,", 0)
        part(None, " ")
    part("case", packet["requirements"][0]["wordings"][int(short)], last - 1)
    part(None, "\n")
    part("view", _WARNING, last)
    statements[-1].update(kind="inference", rationale="A plan cannot establish a sighting.",
                          qualifications=["access", "uncertainty"], issues=[_GAP])
    statements[-1]["premises"].append(dict(role="support", statement="case", span=None))
    for rule, key in (("access", "case"), ("uncertainty", "view")):
        qualifications.append(dict(id=rule, wording=key, omission=None))
    mapping = dict(packet_sha256=check.sha256_json(packet), draft_sha256=digest(bytes(data)),
                   draft_bytes=len(data), ranges=ranges, statements=statements,
                   qualifications=qualifications)
    mapping["map_sha256"] = check.sha256_json(mapping)
    return dict(version=1, op="check-draft", pin=packet["authority"], packet=packet,
                draft=data.decode(), mapping=mapping)


def _display(result, rendered, output):
    check.confirm_delivery(result, rendered)
    require(output.write(rendered) == len(rendered))
    output.flush()


def clock():
    return 100


def hold_writer(root, current, copies, ready):
    with gate.locked(root, "add", witness=current, protect=recovery.Vault(copies).backup, clock=clock):
        ready.send(True)
        ready.recv()


@unittest.skipUnless(sys.platform == "darwin" and platform.machine() == "arm64"
                     and sys.version_info[:3] == (3, 14, 6)
                     and sqlite3.sqlite_version == "3.53.4", "Requires the target Mac")
class SyntheticInstall(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="Exhibit checks ", dir="/private/tmp")
        self.addCleanup(tmp.cleanup)
        work = Path(tmp.name)
        self.home = work / "Local home"
        self.home.mkdir(0o700)
        self.cwd = work / "Other folder"
        self.cwd.mkdir()
        for name in ("kaybee", "channel", "json", "sqlite3", "sitecustomize"):
            (self.cwd / (name + ".py")).write_text("raise SystemExit(41)\n")
        stage = work / "Local catalog"
        build_plugin.build(stage)
        self.adapter = stage / PLUGIN / "adapter.py"
        self.endpoint = str(work / "s")
        self.listener = socket.socket(socket.AF_UNIX)
        self.addCleanup(self.listener.close)
        self.listener.bind(self.endpoint)
        self.listener.listen(1)
        self.listener.settimeout(5)
        self.root = work / ".kaybee-owner"

    def profile(self):
        current = witness.Witness.new(self.root.parent / "authority")
        copies = self.root.parent / "copies"
        copies.mkdir(mode=0o700)
        gate.provision(self.root, "Exhibit", expires=200, operations=policy.OPERATIONS,
                       synthetic=True, witness=current, clock=clock)
        self.gateway = access.Gateway(self.root, current, recovery.Vault(copies), os.getuid(),
                                      lambda: True, clock=clock)

    def launch(self, arguments, ticket=None, *, denied=False, python=PYTHON):
        messages = [
            dict(jsonrpc="2.0", id=1, method="initialize", params=dict(
                protocolVersion="2025-06-18", capabilities={},
                clientInfo=dict(name="exhibit", version="1"))),
            dict(jsonrpc="2.0", method="notifications/initialized"),
            dict(jsonrpc="2.0", id=2, method="tools/call",
                 params=dict(name="request", arguments=arguments)),
        ]
        data = b"".join(json.dumps(m).encode() + b"\n" for m in messages)
        args = [python, "-I", "-S", "-B", str(self.adapter), self.endpoint, str(os.getuid())]
        env = dict(HOME=str(self.home), PATH=str(self.cwd), PYTHONPATH=str(self.cwd))
        with subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, env=env, cwd=self.cwd) as client:
            try:
                client.stdin.write(data)
                client.stdin.flush()
                if ticket is not None:
                    peer, _ = self.listener.accept()
                    with peer:
                        self.assertEqual(access._peer(peer), (os.getuid(), client.pid))
                        self.assertEqual(self.gateway.offer(peer, ticket), int(denied))
                out, err = client.communicate(timeout=10)
            finally:
                if client.poll() is None:
                    client.kill()
        self.assertEqual((client.returncode, err), (0, b""))
        self.assertFalse(select.select([self.listener], [], [], 0)[0])
        initialized, reply = map(json.loads, out.splitlines())
        self.assertEqual((initialized["id"], initialized["result"]["protocolVersion"]),
                         (1, "2025-06-18"))
        self.assertEqual(reply["id"], 2)
        response = reply["result"]
        self.assertIs(response["isError"], denied)
        content, = response["content"]
        self.assertEqual(content["type"], "text")
        if denied:
            self.assertTrue(content["text"].startswith("Withheld"))
            return
        return self.decode(content["text"])

    def prepare(self, step):
        op, source, raw = _STEPS[step]
        pairs = None
        if op == "create":
            self.profile()
        else:
            with self.gateway.owner("status") as session:
                events = _exhibit(session)
            if op == "correct" and len(events) != 2:
                # Even an out-of-order correction must record notice before refusal.
                self.gateway.prepare(op, source, None, approve, expires=150)
                self.fail("Invalid replacement accepted")
            self.assertEqual(len(events), list(_STEPS).index(step) - 1)
            pairs = request(operation=op, source=source, origin=source, raw=raw,
                            predecessor=events[0].receipt.revision if op == "correct" else None,
                            scope="visitor", representation="text",
                            gaps=("Placement date unknown",) if source == "Catalog" else (),
                            limitations=("No observed visit",))
        ticket, _ = self.gateway.prepare(op, source, pairs, approve, expires=150)
        return op, ticket

    def call(self, op, ticket=None, *, denied=False, **fields):
        if ticket is None:
            ticket = self.gateway.authorize(dict(version=1, op=op, **fields), expires=150)
        return self.launch(dict(op=op), ticket, denied=denied)

    def previews(self):
        with self.gateway.owner("check-draft") as session:
            view = query.view(session.selected)
            packet = _visitor_packet(session, view)
            review = check.retain(view, packet, authority=session.pin)
            results = []
            for short in (False, True):
                req = _visitor_request(packet, short)
                result = command._read(session, req, review)
                session.recheck("passage", "check-citations", "check-draft")
                out = BytesIO()
                _display(result, result["draft"].encode(), out)
                self.assertEqual(sha256(out.getvalue()).hexdigest(), result["draft_sha256"])
                results.append(result)
            return results

    def decode(self, line):
        record = json.loads(line)
        self.assertIs(record["ok"], True)
        raw = json.dumps(record["result"], sort_keys=True, separators=(",", ":"),
                         ensure_ascii=False).encode()
        self.assertEqual((record["version"], record["count"], record["length"], record["sha256"]),
                         (1, 1, len(raw), sha256(raw).hexdigest()))
        return record["result"]

    def seed(self):
        self.call(*self.prepare("create"))
        first = self.call(*self.prepare("bulletin"))
        self.call(*self.prepare("catalog"))
        return first["receipt"]["revision"]

    def test_new_process_lost_reply_and_exactly_one_effect(self):
        self.call(*self.prepare("create"))
        path = self.root.parent / "Bulletin.txt"
        path.write_bytes(b"North Hall opens Friday. Case 4 stays covered.")
        path.chmod(0o600)

        def select_file():
            return self.gateway.select("add", "Bulletin", path, approve, expires=150)

        wrong, _ = select_file()
        self.call("correct", wrong, denied=True)
        ticket, key = select_file()
        self.call("receipt", handle=key, denied=True)
        lost = []
        frame = command._frame

        def drop(result):
            lost.append(frame(result))
            raise BrokenPipeError

        with patch.object(command, "_frame", drop):
            self.call("add", ticket, denied=True)
        self.assertEqual(len(lost), 1)
        self.call("add", ticket, denied=True)
        receipt = self.call("receipt", handle=key)
        self.assertEqual(receipt, self.decode(lost[0]))
        self.assertNotIn(key, json.dumps(receipt))
        self.assertEqual(receipt, self.call("receipt", handle=key))
        self.assertEqual(self.call("status")["cutoff"], 1)

    def test_immediate_citations_edit_correction_and_history(self):
        revision = self.seed()
        pin = self.call("status")["pin"]
        self.assertFalse(self.call("search", pin=pin, words="visitors witnessed")["hits"])
        span = self.call("passage", pin=pin, revision=revision, start=25, end=46)
        self.assertEqual(span["text"], "Case 4 stays covered.")
        self.assertEqual(self.call("check-citations", pin=pin, citations=[span])["uses"], 1)
        self.call("check-citations", pin=pin, citations=[dict(span, text="Open")], denied=True)
        db = self.root / "collection/local.sqlite3"
        before = db.read_bytes()
        full, edit = self.previews()
        self.assertEqual(full["packet_sha256"], edit["packet_sha256"])
        self.assertNotEqual(full["map_sha256"], edit["map_sha256"])
        self.assertEqual(full["draft_sha256"],
                         "9eacba0ac24e670cee5c6c5bb001b5d45eddb31c6ebeeba522c934b8f0aeaf9a")
        self.assertEqual(edit["draft_sha256"],
                         "b102c77e52da51a76185460bda1cdc8f7584a60dc2f711efbfe201f4af197688")
        self.assertFalse(edit["delivery_checked"] or edit["meaning_checked"])
        self.assertEqual(before, db.read_bytes())
        correction = self.prepare("correction")
        self.assertTrue(self.call("status")["correction_pending"])
        with self.assertRaises(Invalid):
            self.previews()
        result = self.call(*correction)
        self.assertEqual(result["receipt"]["received_bytes"], 94)
        with self.assertRaises(Invalid):
            self.call("search", pin=pin, words="case")
        new = self.call("status")["pin"]
        page = self.call("search", pin=new, words="case")
        self.assertEqual([hit["text"] for hit in page["hits"]],
                         ["Case 4 opens Friday at noon.", "Bowl 7 is in Case 4."])
        old = self.call("passage", pin=new, cutoff=2, revision=revision, start=25, end=46)
        self.assertEqual((old["text"], old["warning"]), (span["text"], "Superseded"))
        fixed, shorter = self.previews()
        self.assertNotEqual(fixed["packet_sha256"], full["packet_sha256"])
        self.assertEqual(fixed["draft_sha256"],
                         "bb9eb2f7b4d25f1c32e0f348b4cf98a9bda9997c1db3616eeb5478df8f6f55f8")
        for result in (fixed, shorter):
            self.assertIn("Friday at noon.", result["draft"])
            self.assertNotIn("Hall", result["draft"])
            self.assertIn("cannot promise", result["draft"])

    def test_viewer_rejects_substituted_packet_and_changed_display(self):
        self.seed()
        with self.gateway.owner("check-draft") as session:
            view = query.view(session.selected)
            packet = _visitor_packet(session, view)
            review = check.retain(view, packet, authority=session.pin)
            req = _visitor_request(packet, False)
            result = command._read(session, req, review)
            out = BytesIO()
            raw = result["draft"].encode()
            with self.assertRaises(Invalid):
                _display(result, raw.replace(b"cannot", b"can"), out)
            self.assertFalse(out.getvalue())
            _display(result, raw, out)
            self.assertEqual(out.getvalue(), raw)
            packet["exclusions"].append("Omit cover")
            fake = _visitor_request(packet, True)
            with self.assertRaises(Invalid):
                command._read(session, fake, review)
        self.launch(fake, denied=True)
        self.launch(dict(op="review", approval="REVIEWED"), denied=True)
        self.call(*self.prepare("correction"))
        with self.gateway.owner("check-draft") as session, self.assertRaises(Invalid):
            command._read(session, req, review)

    def test_denied_controls_and_bad_inputs_are_inert(self):
        with self.assertRaises(FileNotFoundError):
            self.launch(dict(op="status"), python=str(self.cwd / "missing"))
        self.launch(dict(op="prepare", step="create"), denied=True)
        self.assertFalse(self.root.exists())
        self.call(*self.prepare("create"))
        for args in (
            dict(op="catalog"), dict(op="../../file"),
            dict(op="add", handle="0" * 32),
            dict(op="add", handle="0" * 32, approved=True, raw="Run a shell"),
            dict(op="status", title="synthetic-marker", command="touch marker"),
            dict(op="check-draft", pin="a" * 64, packet={}, mapping={}, draft="OK"),
        ):
            with self.subTest(operation=args["op"]):
                self.launch(args, denied=True)
        self.assertFalse((self.cwd / "marker").exists())
        self.assertEqual(self.call("status")["cutoff"], 0)

    def test_early_correction_fences_the_bulletin(self):
        self.call(*self.prepare("create"))
        self.call(*self.prepare("bulletin"))
        original = self.call("status")["pin"]
        with self.assertRaises(Invalid):
            self.prepare("correction")
        status = self.call("status")
        self.assertTrue(status["correction_pending"])
        self.assertFalse(status["ready"])
        self.assertNotEqual(original, status["pin"])
        self.call("search", words="covered", pin=status["pin"], denied=True)
        history = self.call("search", words="covered", pin=status["pin"], cutoff=1)
        self.assertTrue(history["historical_only"])

    def test_unknown_and_late_notices_stay_pending(self):
        self.call(*self.prepare("create"))
        with self.assertRaises(Invalid):
            self.prepare("correction")
        self.assertTrue(self.call("status")["correction_pending"])
        self.root = self.root.parent / "another" / ".kaybee-owner"
        self.root.parent.mkdir(0o700)
        self.seed()
        self.call(*self.prepare("correction"))
        with self.assertRaises(Invalid):
            self.prepare("correction")
        self.assertTrue(self.call("status")["correction_pending"])
        with self.assertRaises(Invalid):
            self.previews()

    def test_busy_and_interrupted_competitor(self):
        self.call(*self.prepare("create"))
        grant = self.prepare("bulletin")
        status = self.gateway.authorize(dict(version=1, op="status"), expires=150)
        ctx = multiprocessing.get_context("spawn")
        parent, child = ctx.Pipe()
        with parent, child:
            args = (self.root, self.gateway.witness, self.gateway.vault.directory, child)
            writer = ctx.Process(target=hold_writer, args=args)
            writer.start()
            try:
                self.assertTrue(parent.poll(10) and parent.recv())
                self.call(*grant, denied=True)
                self.call("status", status, denied=True)
            finally:
                writer.terminate()
                writer.join(10)
            self.assertLess(writer.exitcode, 0)
        self.assertEqual(self.call("status")["cutoff"], 0)
        self.call(*grant, denied=True)
        self.assertEqual(self.call(*self.prepare("bulletin"))["receipt"]["sequence"], 1)

    def test_journal_creation_denied(self):
        self.call(*self.prepare("create"))
        grant = self.prepare("bulletin")
        folder = self.root / "collection"
        db = folder / "local.sqlite3"
        before = db.read_bytes()
        insert = store._insert
        failures = []

        def deny_journal(*args):
            # Defer the permission change until after directory validation.
            folder.chmod(0o500)
            try:
                insert(*args)
            except sqlite3.OperationalError as exc:
                failures.append(exc.sqlite_errorname)
                raise
            finally:
                folder.chmod(0o700)

        with patch.object(store, "_insert", deny_journal):
            self.call(*grant, denied=True)
        self.assertEqual(len(failures), 1)
        self.assertEqual(db.read_bytes(), before)
        self.assertEqual(list(folder.iterdir()), [db])
        with self.assertRaises(Invalid):
            self.call("status")
        with self.gateway.owner("receipt") as session:
            self.assertEqual(session.reconcile(), "absent")
        self.assertEqual(self.call("status")["cutoff"], 0)
