"""Synthetic review decisions and private buffer checks. No human verdict."""

from copy import deepcopy
from hashlib import sha256
from io import BytesIO
from pathlib import Path
import platform
import sqlite3
import sys
import unittest

from kaybee.local import Invalid, gate, policy, query
from kaybee.local.viewer import Viewer
from tests.museum import FIXTURES, workspace
from tests.test_local_check import clause, fingerprint, premise, render, seal, selection
from tests.test_local_store import approve, inventory, request


HALL = "North Hall plans to open Friday."
CASE = "Case 4 should stay covered."
CATALOG = "An undated catalog places Bowl 7 in Case 4."
WARNING = "We cannot promise a view of Bowl 7."
GAP = "Placement date and sighting unknown"

# Each key names a distinct mapped statement. The same restrictions apply
# even to a table cell or a claim promoted to a heading.
TEXT = {
    "hall": HALL, "case": CASE, "catalog": CATALOG, "view": WARNING,
    "ask": "Check with a guide before visiting.",
    "plan": "Avoid advertising a guaranteed sighting.",
    "design": "Keep the visibility warning in the café kiosk preview.",
}
PARTS = {
    "visitor": ("Hello,", " ", "hall", " ", "case", "\n", "view"),
    "visitor-edit": ("case", "\n", "view"),
    "tutorial": ("#", " ", "hall", "\r\n", "catalog", " ", "case", " ", "view", "\r\n", "ask"),
    "tutorial-edit": ("#", " ", "case", "\n", "view", " ", "ask"),
    "executive": ("hall", "\n", "case", " ", "view", "\n", "plan"),
    "executive-edit": ("case", " ", "view", " ", "plan"),
    "engineering": ("|", "hall", "|", "case", "|", "\n", "|", "catalog", "|", "view", "|",
                    "\n", "design"),
    "engineering-edit": ("case", "\n", "view", "\n", "design"),
}


def decision(form, record):
    return True


def requirement(packet, key, wording, *, missing=(), counter=()):
    return dict(id=key, conclusions=["view"], decisive=True, scope=packet["scope"],
                reason=wording, counter=list(counter), missing=list(missing), wordings=[wording])


def variant(packet, form="visitor", **edits):
    text = TEXT | edits
    parts, statements = [], []
    for key in PARTS[form]:
        if key not in text:
            role = "separator" if key.isspace() else "greeting" if key == "Hello," else "layout"
            parts.append((None, role, key))
            continue
        parts.append((key, None, text[key]))
        if key == "view":
            item = clause(packet, key, "inference", premise(statement="case"), premise(2))
            item.update(rationale="Placement does not prove visibility.",
                        qualifications=["case", "view"], issues=[GAP])
        elif key in ("hall", "case", "catalog"):
            item = clause(packet, key, "report", premise(("hall", "case", "catalog").index(key)))
        else:
            item = clause(packet, key, "proposal", premise(statement="view", role="basis"))
            item["rationale"] = "Visitors may rely on the published wording."
        statements.append(item)
    return render(packet, parts, statements, [
        dict(id=key, wording=key, omission=None) for key in ("case", "view")])


@unittest.skipUnless(sys.platform == "darwin" and platform.machine() == "arm64"
                     and sys.implementation.name == "cpython" and sys.version_info[:3] == (3, 14, 6)
                     and sqlite3.sqlite_version == "3.53.4", "K1 requires the pinned Mac runtime")
class LocalViewer(unittest.TestCase):
    def setUp(self):
        temp = workspace()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / ".kaybee-synthetic"
        self.now = 100
        gate.provision(self.root, "Guidance", expires=200, operations=policy.OPERATIONS,
                       synthetic=True, clock=lambda: self.now)
        with self.lock("create") as session:
            session.submit(session.grant(None, None, approve))

    def lock(self, op="check-draft"):
        return gate.locked(self.root, op, clock=lambda: self.now)

    def add(self, source, raw, scope="exhibit", predecessor=None):
        op = "add" if predecessor is None else "correct"
        pairs = request(operation=op, source=source, origin=source, raw=raw, scope=scope,
                        predecessor=predecessor)
        with self.lock(op) as session:
            handle = session.grant(source, pairs, approve)
            return session.submit(handle)["receipt"]["revision"]

    def exhibit(self):
        self.notice = self.add("Notice", FIXTURES["S2"])
        catalog = self.add("Catalog", FIXTURES["S3"])
        with self.lock() as session:
            view = query.view(session.selected)
            packet = selection(view, session.pin, [
                query.cite(view, self.notice, 0, 24), query.cite(view, self.notice, 25, 46),
                query.cite(view, catalog, 0, 20)])
        packet["exclusions"] = ["No visitor testimony"]
        packet["requirements"] = [requirement(packet, "case", CASE),
                                  requirement(packet, "view", WARNING, missing=[GAP])]
        return packet

    def test_one_packet_eight_copies_and_separate_support(self):
        packet = self.exhibit()
        approved = []

        def review(form, record):
            if form == "packet":
                self.assertEqual(record["exclusions"], ["No visitor testimony"])
                self.assertEqual([c["text"] for c in record["citations"]],
                                 ["North Hall opens Friday.", "Case 4 stays covered.",
                                  "Bowl 7 is in Case 4."])
                self.assertEqual([r["wordings"] for r in record["requirements"]], [[CASE], [WARNING]])
            else:
                self.assertEqual(record["packet"], packet)
                self.assertFalse(record["delivery_checked"])
                self.assertIn(CASE, record["draft"])
                self.assertIn(WARNING, record["draft"])
            approved.append(form)
            return True

        with self.lock() as session:
            before = inventory(session.selected.root)
            viewer = Viewer(session, packet, review)
            copies = {}
            for form in PARTS:
                with self.subTest(form=form):
                    draft, mapping = variant(packet, form)
                    output = BytesIO()
                    result = viewer.deliver(session, form, draft, mapping, output)
                    data = copies[form] = output.getvalue()
                    self.assertEqual(data, draft.encode())
                    self.assertEqual(result["draft_sha256"], sha256(data).hexdigest())
                    self.assertEqual(result["packet_sha256"], fingerprint(packet))
                    self.assertEqual(result["map_sha256"], mapping["map_sha256"])
                    self.assertEqual(result["ranges"], mapping["ranges"])
                    self.assertEqual(result["snapshot"], packet["snapshot"])
                    self.assertEqual(result["citations"], packet["citations"])
                    self.assertEqual(result["form"], form)
                    self.assertIs(result["delivery_checked"], True)
                    self.assertIs(result["meaning_checked"], False)
                    if form.endswith("-edit"):
                        self.assertLess(len(data), len(copies[form.removesuffix("-edit")]))
            self.assertEqual(copies["visitor-edit"], b"Case 4 should stay covered.\n"
                             b"We cannot promise a view of Bowl 7.")
            self.assertEqual(len(set(copies.values())), 8)
            self.assertEqual(approved, ["packet", *PARTS])
            self.assertEqual(inventory(session.selected.root), before)

    def test_fake_approval_changed_review_and_disguised_fact(self):
        packet = self.exhibit()
        with self.lock() as session:
            for fake in (None, True, lambda *_: 1, lambda *_: False):
                with self.assertRaises(Invalid):
                    Viewer(session, packet, fake)

            def alter(form, record):
                record["requirements"].clear()
                return True

            with self.assertRaises(Invalid):
                Viewer(session, packet, alter)

            reviewed = []

            def reject_claim(form, record):
                reviewed.append(form)
                return form == "packet" or "Everyone saw" not in record["draft"]

            viewer = Viewer(session, packet, reject_claim)
            output = BytesIO()
            with self.assertRaises(Invalid):
                viewer.deliver(session, "visitor", *variant(packet, hall="Everyone saw Bowl 7."), output)
            self.assertEqual(reviewed, ["packet", "visitor"])
            self.assertEqual(output.getvalue(), b"")

    def test_rehashed_packet_cannot_replace_approval(self):
        packet = self.exhibit()
        with self.lock() as session:
            original = deepcopy(packet)
            viewer = Viewer(session, packet, decision)
            packet["requirements"].pop()
            packet["exclusions"].clear()
            draft, mapping = variant(packet)
            mapping["qualifications"].pop()
            mapping["statements"][-1]["qualifications"].pop()
            with self.assertRaises(Invalid):
                viewer.deliver(session, "visitor", draft, seal(mapping), BytesIO())
            result = viewer.deliver(session, "visitor", *variant(original), BytesIO())
            self.assertEqual(result["packet"], original)

    def test_bad_ranges_dependencies_and_omissions(self):
        packet = self.exhibit()
        with self.lock() as session:
            viewer = Viewer(session, packet, decision)
            output = BytesIO()
            draft, original = variant(packet, "engineering")
            for field, change in (
                ("ranges", lambda r: r.pop(0)),
                ("ranges", lambda r: r[1].update(statement=None, role="layout")),
                ("statements", lambda s: s[-2].update(issues=[])),
                ("statements", lambda s: s[-2].update(premises=[premise(statement="view")])),
                ("statements", lambda s: s[-1].update(premises=[premise(1)])),
                ("qualifications", lambda q: q[0].update(wording=None, omission="No room")),
            ):
                mapping = deepcopy(original)
                change(mapping[field])
                with self.assertRaises(Invalid):
                    viewer.deliver(session, "engineering", draft, seal(mapping), output)
            data = draft.encode()
            split = data.index("é".encode()) + 1
            last = original["ranges"][-1]
            tail = data[split:]
            original["ranges"].append(dict(last, start=split, statement="tail",
                                            sha256=sha256(tail).hexdigest()))
            original["statements"].append(dict(original["statements"][-1], id="tail"))
            last.update(end=split, sha256=sha256(data[last["start"]:split]).hexdigest())
            with self.assertRaises(Invalid):
                viewer.deliver(session, "engineering", draft, seal(original), output)
            for form, edit in (("chat", {}), ("visitor", dict(view="We promise a view."))):
                with self.assertRaises(Invalid):
                    viewer.deliver(session, form, *variant(packet, **edit), output)
            self.assertEqual(output.getvalue(), b"")

    def test_no_delivery_status_for_changed_or_partial_copy(self):
        class Reformat(BytesIO):
            def write(self, data):
                return super().write(data.replace(b"cannot", b"can   "))

        class Partial(BytesIO):
            def write(self, data):
                return super().write(data[:-1])

        packet = self.exhibit()
        with self.lock() as session:
            viewer = Viewer(session, packet, decision)
            for output in (Reformat(), Partial(), BytesIO(b"Other text")):
                with self.assertRaises(Invalid):
                    viewer.deliver(session, "visitor", *variant(packet), output)

    def test_expiry_at_approval(self):
        packet = self.exhibit()

        def expire(form, record):
            if form != "packet":
                self.now = 200
            return True

        with self.lock() as session:
            viewer = Viewer(session, packet, expire)
            output = BytesIO()
            with self.assertRaises(Invalid):
                viewer.deliver(session, "visitor", *variant(packet), output)
            self.assertEqual(output.getvalue(), b"")

    def test_no_verified_result_if_expired_at_flush(self):
        class Delayed(BytesIO):
            def flush(buffer):
                self.now = 200

        packet = self.exhibit()
        with self.lock() as session:
            viewer = Viewer(session, packet, decision)
            with self.assertRaises(Invalid):
                viewer.deliver(session, "visitor", *variant(packet), Delayed())

    def test_wrong_operation_or_audience_and_sensitive_input(self):
        packet = self.exhibit()
        with self.lock("status") as session, self.assertRaises(Invalid):
            Viewer(session, packet, decision)
        with self.lock() as session:
            for changed in (dict(audience="trial"), dict(exclusions=["Restricted"])):
                with self.assertRaises(Invalid):
                    Viewer(session, packet | changed, decision)
            viewer = Viewer(session, packet, decision)
            output = BytesIO()
            with self.assertRaises(Invalid):
                viewer.deliver(session, "visitor", *variant(packet, hall="Restricted"), output)
            self.assertEqual(output.getvalue(), b"")

    def test_revocation_at_approval(self):
        packet = self.exhibit()

        def withdraw(form, record):
            if form != "packet":
                session.freeze()
            return True

        with self.lock() as session:
            viewer = Viewer(session, packet, withdraw)
            output = BytesIO()
            with self.assertRaises(Invalid):
                viewer.deliver(session, "visitor", *variant(packet), output)
            self.assertEqual(output.getvalue(), b"")

    def test_session_loss_unrelated_addition_and_correction(self):
        packet = self.exhibit()
        with self.lock() as old:
            viewer = Viewer(old, packet, decision)
        with self.lock() as new:
            for session in (old, new):
                with self.assertRaises(Invalid):
                    viewer.deliver(session, "visitor", *variant(packet), BytesIO())
        self.add("Cafe", b"Cafe opens Monday.")
        with self.lock() as session:
            with self.assertRaises(Invalid):
                Viewer(session, packet, decision)
            view = query.view(session.selected)
            packet.update(tip=session.selected.tip, cutoff=view.cutoff, snapshot=view.pin,
                          authority=session.pin)
            packet["citations"] = [query.cite(view, c["revision"], c["start"], c["end"])
                                   for c in packet["citations"]]
            Viewer(session, packet, decision)
        self.add("Notice", b"Case 4 opens Friday at noon.", predecessor=self.notice)
        with self.lock() as session:
            with self.assertRaises(Invalid):
                Viewer(session, packet, decision)

    def test_refused_correction_blocks_even_a_fresh_packet(self):
        packet = self.exhibit()
        with self.assertRaises(Invalid):
            self.add("Notice", b"", predecessor=self.notice)
        with self.lock() as session:
            packet["authority"] = session.pin
            with self.assertRaises(Invalid):
                Viewer(session, packet, decision)

    def test_conflict_requires_counter_and_missing_placement(self):
        notice = self.add("Notice", b"Case 4 stays covered.")
        tour = self.add("Tour", b"Case 4 will be visible.")
        with self.lock() as session:
            view = query.view(session.selected)
            self.assertEqual(query.search(view, "Bowl")["hits"], [])
            packet = selection(view, session.pin, [query.cite(view, notice, 0, 21),
                                                  query.cite(view, tour, 0, 23)])
            warning = "Reports conflict about the case."
            gap = "Bowl 7 placement is unknown."
            packet["requirements"] = [requirement(packet, "conflict", warning, counter=[1]),
                                      requirement(packet, "location", gap, missing=["Placement"])]
            viewer = Viewer(session, packet, decision)
            conflict = clause(packet, "conflict", "inference", premise(0), premise(1))
            conflict["rationale"] = "The tour promises visibility despite the planned cover."
            item = clause(packet, "view", "inference", premise(0), premise(1, role="counter"))
            item.update(rationale="Neither source places the bowl.",
                        qualifications=["conflict", "location"], issues=["Placement"])

            def deliver():
                parts = [("conflict", None, warning), (None, "separator", " "), ("view", None, gap)]
                links = [dict(id="conflict", wording="conflict", omission=None),
                         dict(id="location", wording="view", omission=None)]
                draft, mapping = render(packet, parts, [conflict, item], links)
                return viewer.deliver(session, "visitor", draft, mapping, BytesIO())

            self.assertEqual(deliver()["draft"], warning + " " + gap)
            item["premises"].pop()
            with self.assertRaises(Invalid):
                deliver()
            item["premises"] = [premise(1, role="counter")]
            with self.assertRaises(Invalid):
                deliver()

    def test_agricultural_units_site_and_stitched_negation(self):
        raw = "Lot A is not below 5 °C.".encode()
        first = self.add("Silo", raw, scope="North farm")
        second = self.add("Barn", raw + b" Barn log.", scope="South farm")
        with self.lock() as session:
            view = query.view(session.selected)
            packet = selection(view, session.pin, [
                query.cite(view, first, 0, len(raw)), query.cite(view, second, 0, len(raw)),
                query.cite(view, first, 0, 8), query.cite(view, first, 13, len(raw))])
            viewer = Viewer(session, packet, decision)
            for index, text in ((0, raw.decode()), (1, raw.decode()), (0, "Lot A is not below 5 °F.")):
                draft, mapping = render(packet, [("lot", None, text)],
                                        [clause(packet, "lot", "quote", premise(index))], [])
                if index == 0 and text == raw.decode():
                    self.assertEqual(viewer.deliver(session, "engineering", draft, mapping,
                                                    BytesIO())["draft"], text)
                else:
                    with self.assertRaises(Invalid):
                        viewer.deliver(session, "engineering", draft, mapping, BytesIO())
            parts = [("a", None, "Lot A is"), (None, "separator", " "), ("b", None, "below 5 °C.")]
            quotes = [clause(packet, "a", "quote", premise(2)),
                      clause(packet, "b", "quote", premise(3))]
            with self.assertRaises(Invalid):
                viewer.deliver(session, "engineering", *render(packet, parts, quotes, []), BytesIO())
