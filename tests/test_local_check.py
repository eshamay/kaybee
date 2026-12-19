"""Temporary draft and citation checks against synthetic K1 stores."""

from copy import deepcopy
from dataclasses import replace
from hashlib import sha256
import json
from pathlib import Path
import platform
import sqlite3
import sys
import unittest

from kaybee.local import Invalid, apply, check, cite, create, view
from tests.museum import FIXTURES, workspace
from tests.test_local_store import approve, inventory, request


AUTHORITY = "e" * 64
GAP = "Placement date unknown"
LONG = "North Hall plans to open Friday, but Case 4 is due to stay covered."
SHORT = "Case 4 should stay covered."
WARNING = "We cannot promise a view of Bowl 7."


def fingerprint(value):
    return sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                             separators=(",", ":")).encode()).hexdigest()


def seal(mapping):
    mapping.pop("map_sha256", None)
    mapping["map_sha256"] = fingerprint(mapping)
    return mapping


def selection(snap, authority, citations):
    return dict(version=1, kb=snap.selected.kb, instance=snap.selected.instance,
                tip=snap.selected.tip, snapshot=snap.pin, cutoff=snap.cutoff,
                authority=authority, purpose=snap.selected.purpose, audience="synthetic",
                format="plain", scope=citations[0]["scope"], effective=None,
                citations=json.loads(json.dumps(citations)), exclusions=[], requirements=[])


def premise(index=None, *, statement=None, role="support"):
    return dict(role=role, span=index, statement=statement)


def clause(packet, key, kind, *premises):
    return dict(id=key, kind=kind, scope=packet["scope"], effective=packet["effective"],
                premises=list(premises), qualifications=[], issues=[], rationale=None)


def render(packet, parts, statements, qualifications):
    data, ranges = b"", []
    for key, role, text in parts:
        chunk = text.encode()
        ranges.append(dict(start=len(data), end=len(data) + len(chunk),
                           sha256=sha256(chunk).hexdigest(), statement=key, role=role))
        data += chunk
    mapping = dict(packet_sha256=fingerprint(packet), draft_sha256=sha256(data).hexdigest(),
                   draft_bytes=len(data), ranges=ranges, statements=statements,
                   qualifications=qualifications)
    return data.decode(), seal(mapping)


def quotation(view, authority, citation):
    packet = selection(view, authority, [citation])
    quote = clause(packet, "notice", "quote", premise(0))
    return packet, *render(packet, [("notice", None, citation["text"])], [quote], [])


def visitor(packet, short=False):
    parts = [("cover", None, SHORT if short else "but Case 4 is due to stay covered."),
             (None, "separator", "\n"), ("view", None, WARNING)]
    statements = [clause(packet, "cover", "report", premise(1))]
    if not short:
        parts[:0] = [("opening", None, "North Hall plans to open Friday,"), (None, "separator", " ")]
        statements.insert(0, clause(packet, "opening", "report", premise(0)))
    conclusion = clause(packet, "view", "inference", premise(statement="cover"), premise(2))
    conclusion.update(qualifications=["access", "uncertainty"], issues=[GAP],
                      rationale="A reported placement and a plan cannot establish a sighting.")
    statements.append(conclusion)
    outcomes = [dict(id="access", wording="cover", omission=None),
                dict(id="uncertainty", wording="view", omission=None)]
    return render(packet, parts, statements, outcomes)


@unittest.skipUnless(sys.platform == "darwin" and platform.machine() == "arm64"
                     and sys.implementation.name == "cpython" and sys.version_info[:3] == (3, 14, 6)
                     and sqlite3.sqlite_version == "3.53.4", "K1 requires the pinned Mac runtime")
class LocalCheck(unittest.TestCase):
    def setUp(self):
        tmp = workspace()
        self.addCleanup(tmp.cleanup)
        self.selected = create(Path(tmp.name) / "exhibit", "Visitor guidance")
        self.notice = self.add("S2", FIXTURES["S2"])
        bowl = self.add("S3", FIXTURES["S3"])
        self.snap = view(self.selected)
        self.packet = selection(self.snap, AUTHORITY, [
            cite(self.snap, self.notice, 0, 24), cite(self.snap, self.notice, 25, 46),
            cite(self.snap, bowl, 0, 20)])
        self.packet["requirements"] = [
            dict(id="access", conclusions=["view"], decisive=True, scope="exhibit",
                 reason="Case access affects visibility", counter=[], missing=[],
                 wordings=["but Case 4 is due to stay covered.", SHORT]),
            dict(id="uncertainty", conclusions=["view"], decisive=True, scope="exhibit",
                 reason="Missing visit and placement date", counter=[], missing=[GAP],
                 wordings=[WARNING])]
        self.trusted = check.retain(self.snap, self.packet, authority=AUTHORITY)

    def add(self, source, raw, **changes):
        fields = request(source=source, origin=source, raw=raw, scope="exhibit", **changes)
        receipt = apply(self.selected, self.selected.tip, self.selected.tip, fields, guard=approve)
        self.selected = replace(self.selected, tip=receipt.tip)
        return receipt.revision

    def verify(self, draft, mapping):
        return check.check_draft(self.snap, self.packet, draft, mapping, trusted=self.trusted)

    def test_reopen_full_records_and_count_uses(self):
        _, cover, bowl = self.packet["citations"]
        self.assertEqual(cover["source_sha256"],
                         "3a691146f5eb39cf596e2acc9a7a6b0c5977ced6e4430052b5dcc98b77ec65cd")
        self.assertEqual(cover["sha256"],
                         "0e9bfbcf78c54870ddfd0d921b15c7205b3a7cf120e8aa252bfb11733ee80fbe")
        self.assertEqual(bowl["sha256"],
                         "26c3363514216a8e442f06ed147047339194ccc6e1f37b5497313babeae754c9")
        result = check.check_citations(self.snap, [cover, bowl, cover])
        self.assertEqual((result["uses"], result["distinct_spans"]), (3, 2))
        self.assertFalse(result["meaning_checked"])
        for field, value in (("source", "S3"), ("current", 1), ("text", "Case 4 opens."),
                             ("sha256", "0"*64), ("source_sha256", bowl["sha256"]),
                             ("before", ""), ("start", False), ("extra", None)):
            with self.subTest(field=field), self.assertRaises(Invalid):
                check.check_citations(self.snap, [cover, bowl, cover | {field: value}])
        with self.assertRaises(Invalid):
            check.check_citations(self.snap, [])

    def test_message_and_edit_without_side_effects(self):
        before = inventory(self.selected.root)
        full = self.verify(*visitor(self.packet))
        self.assertEqual(full["draft"], LONG + "\n" + WARNING)
        self.assertEqual(len(full["draft"].encode()), 103)
        self.assertEqual(full["ranges"][3]["start"], 67)
        self.assertEqual(full["draft_sha256"],
                         "9eacba0ac24e670cee5c6c5bb001b5d45eddb31c6ebeeba522c934b8f0aeaf9a")
        self.assertTrue(check.confirm_delivery(full, full["draft"].encode()))
        for edit in ("can", "will"):
            with self.assertRaises(Invalid):
                check.confirm_delivery(full, full["draft"].replace("cannot", edit).encode())
        short = self.verify(*visitor(self.packet, short=True))
        self.assertEqual(short["draft"], SHORT + "\n" + WARNING)
        self.assertEqual((short["uses"], short["distinct_spans"]), (2, 2))
        self.assertEqual(short["packet_sha256"], full["packet_sha256"])
        self.assertNotEqual(short["map_sha256"], full["map_sha256"])
        self.assertFalse(short["meaning_checked"] or short["delivery_checked"])
        self.assertEqual(inventory(self.selected.root), before)

    def test_missing_review_and_rehashed_replacement(self):
        draft, mapping = visitor(self.packet)
        for fake in (None, self.packet, self.trusted.packet_sha256):
            with self.assertRaises(Invalid):
                check.check_draft(self.snap, self.packet, draft, mapping, trusted=fake)
        with self.assertRaises(Invalid):
            check.retain(self.snap, self.packet, authority="f" * 64)
        mapping["map_sha256"] = "f" * 64
        with self.assertRaises(Invalid):
            self.verify(draft, mapping)
        self.packet["requirements"].pop()
        mapping["qualifications"].pop()
        mapping["statements"][-1]["qualifications"].pop()
        mapping["packet_sha256"] = fingerprint(self.packet)
        with self.assertRaises(Invalid):
            self.verify(draft, seal(mapping))

    def test_caveat_cannot_be_dropped_or_reassigned(self):
        draft, mapping = visitor(self.packet)
        for change in (dict(wording=None, omission="Too long"), dict(wording="opening")):
            with self.subTest(change=change), self.assertRaises(Invalid):
                mapping["qualifications"][0].update(omission=None)
                mapping["qualifications"][0].update(change)
                self.verify(draft, seal(mapping))
        _, mapping = visitor(self.packet, short=True)
        altered = [("cover", None, SHORT), (None, "separator", "\n"),
                   ("view", None, WARNING.replace("cannot", "can"))]
        with self.assertRaises(Invalid):
            self.verify(*render(self.packet, altered, mapping["statements"], mapping["qualifications"]))

    def test_no_holes_hidden_claims_or_changed_line_endings(self):
        draft, original = visitor(self.packet)
        with self.assertRaises(Invalid):
            self.verify(draft.replace("\n", "\r\n"), original)
        for index in (0, 3, 4):
            mapping = deepcopy(original)
            mapping["ranges"].pop(index)
            with self.assertRaises(Invalid):
                self.verify(draft, seal(mapping))
        for role in ("separator", "layout", "greeting"):
            parts = [("cover", None, SHORT), (None, role, "\n- Everyone entered.\n"),
                     ("view", None, WARNING)]
            _, mapping = visitor(self.packet, short=True)
            with self.assertRaises(Invalid):
                self.verify(*render(self.packet, parts, mapping["statements"], mapping["qualifications"]))

    def test_dependencies_and_qualifications(self):
        draft, original = visitor(self.packet)
        bad = [dict(issues=[]), dict(qualifications=[]), dict(rationale=None),
               dict(scope="elsewhere"), dict(kind="decision"),
               dict(premises=[premise(1, role="context")]),
               dict(premises=[premise(1), premise(1)]),
               dict(premises=[premise(statement="unknown")]),
               dict(premises=[premise(1), premise(statement="view", role="counter")]),
               dict(premises=[premise(1), premise(1, role="entry")])]
        for changes in bad:
            mapping = deepcopy(original)
            mapping["statements"][-1].update(changes)
            with self.subTest(changes=changes), self.assertRaises(Invalid):
                self.verify(draft, seal(mapping))
        self.packet["requirements"][0].update(decisive=False, counter=[0])
        self.trusted = check.retain(self.snap, self.packet, authority=AUTHORITY)
        original["packet_sha256"] = fingerprint(self.packet)
        original["qualifications"][0].update(wording=None, omission="In separate caption")
        with self.assertRaises(Invalid):
            self.verify(draft, seal(original))
        original["statements"][-1]["premises"].append(premise(0, role="counter"))
        self.assertEqual(self.verify(draft, seal(original))["uses"], 4)

    def test_utf8_quote_must_match_one_span(self):
        raw = "Café is not open.".encode()
        revision = self.add("food", raw)
        snap = view(self.selected)
        packet, draft, mapping = quotation(snap, AUTHORITY, cite(snap, revision, 0, len(raw)))
        review = check.retain(snap, packet, authority=AUTHORITY)
        check.check_draft(snap, packet, draft, mapping, trusted=review)
        bad = deepcopy(mapping)
        bad["ranges"][0].update(end=4, sha256=sha256(raw[:4]).hexdigest())
        with self.assertRaises(Invalid):
            check.check_draft(snap, packet, draft, seal(bad), trusted=review)
        fragments = selection(snap, AUTHORITY, [cite(snap, revision, 0, 8),
                                                 cite(snap, revision, 13, len(raw))])
        review = check.retain(snap, fragments, authority=AUTHORITY)
        for parts, clauses in [
                ([("claim", None, "Café is open.")],
                 [clause(fragments, "claim", "quote", premise(0), premise(1))]),
                ([("first", None, "Café is"), (None, "separator", " "), ("last", None, "open.")],
                 [clause(fragments, "first", "quote", premise(0)),
                  clause(fragments, "last", "quote", premise(1))])]:
            with self.assertRaises(Invalid):
                check.check_draft(snap, fragments, *render(fragments, parts, clauses, []), trusted=review)

    def test_visible_cut_cannot_hide_negation(self):
        revision = self.add("hours", b"Cafe is not open.")
        snap = view(self.selected)
        packet = selection(snap, AUTHORITY, [cite(snap, revision, 0, 7),
                                             cite(snap, revision, 12, 17)])
        review = check.retain(snap, packet, authority=AUTHORITY)
        for middle in [(None, "cut", " […] "), (None, "layout", "[...]"),
                       (None, "separator", "\n"), ("gap", None, " […] ")]:
            parts = [("first", None, "Cafe is"), middle, ("last", None, "open.")]
            statements = [clause(packet, "first", "quote", premise(0)),
                          clause(packet, "last", "quote", premise(1))]
            if middle[0]:
                statements.append(clause(packet, "gap", "report", premise(0)))
            draft, mapping = render(packet, parts, statements, [])
            with self.subTest(middle=middle), self.assertRaises(Invalid):
                check.check_draft(snap, packet, draft, mapping, trusted=review)

    def test_correction_invalidates_old_assembly_and_displaced_support(self):
        draft, mapping = visitor(self.packet)
        self.add("S2", b"Case 4 opens at noon.", operation="correct", predecessor=self.notice)
        with self.assertRaises(Invalid):
            self.verify(draft, mapping)
        latest = view(self.selected)
        with self.assertRaises(Invalid):
            check.check_draft(latest, self.packet, draft, mapping, trusted=self.trusted)
        historic = view(self.selected, 2)
        span = cite(historic, self.notice, 25, 46)
        old = check.check_citations(historic, [span])["citations"][0]
        self.assertTrue(old["eligible"])
        self.assertEqual(old["warning"], "Superseded")
        packet, draft, mapping = quotation(latest, AUTHORITY, cite(latest, self.notice, 25, 46))
        review = check.retain(latest, packet, authority=AUTHORITY)
        with self.assertRaises(Invalid):
            check.check_draft(latest, packet, draft, mapping, trusted=review)

    def test_retelling_after_indirect_origin_correction(self):
        summary = self.add("summary", b"Planned cover.", derivations=(("derived", self.notice),))
        latest = self.add("leaflet", b"Cover expected.", derivations=(("derived", summary),))
        self.add("S2", b"Case 4 opens at noon.", operation="correct", predecessor=self.notice)
        snap = view(self.selected)
        packet, draft, mapping = quotation(snap, AUTHORITY, cite(snap, latest, 0, 15))
        review = check.retain(snap, packet, authority=AUTHORITY)
        with self.assertRaises(Invalid):
            check.check_draft(snap, packet, draft, mapping, trusted=review)

    def test_proposal_basis_and_time(self):
        first = "2026-01-01T00:00:00Z"
        last = "2026-02-01T00:00:00Z"
        rev = self.add("schedule", b"Open at noon.", effective_from=first, effective_until=last)
        snap = view(self.selected)
        packet = selection(snap, AUTHORITY, [cite(snap, rev, 0, 13)])
        for when in (first, last):
            packet["effective"] = when
            review = check.retain(snap, packet, authority=AUTHORITY)
            statement = clause(packet, "visit", "proposal", premise(0, role="basis"))
            statement["rationale"] = "Plan around the stated opening time."
            parts = [(None, "layout", "#"), (None, "separator", " "),
                     ("visit", None, "Consider an afternoon visit.")]
            args = render(packet, parts, [statement], [])
            if when == first:
                check.check_draft(snap, packet, *args, trusted=review)
            else:
                with self.assertRaises(Invalid):
                    check.check_draft(snap, packet, *args, trusted=review)
