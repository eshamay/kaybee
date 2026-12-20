"""Reader compatibility checks on disposable stores.

For the optional historical matrix, extract trusted archives of the four public
revisions in the README into ARCHIVES/v1 through ARCHIVES/v4, each containing
kaybee/. Run python3 -B -m tests.test_compatibility ARCHIVES from this checkout.
Only verified package sources are copied into the disposable workspace and run.
The normal unittest suite uses this checkout alone.
"""

from contextlib import closing
import hashlib
from importlib import import_module
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import unittest
from unittest.mock import patch

from kaybee import store
from kaybee.evidence import Invalid
from tests.museum import ROOT, call, workspace


def files(root):
    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in root.iterdir()}


class Compatibility(unittest.TestCase):
    def setUp(self):
        tmp = workspace()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "collection"
        self.path = self.root / store.DATABASE
        store.initialize(self.root, "Reader tests")

    def test_reader_version(self):
        version = subprocess.check_output([sys.executable, "-B", "-m", "kaybee", "--version"],
                                          cwd=ROOT, text=True)
        self.assertIn(store.READER_VERSION, version)
        status = call(self.root, "status")
        self.assertEqual(status["version"], 1)
        self.assertEqual(status["result"]["schema"], 4)
        self.assertEqual(status["result"]["reader_version"], store.READER_VERSION)

    def test_marker_and_layout_damage_refused_before_write_access(self):
        # Damaged current databases. Genuine historical stores are tested separately.
        for change, expected in [
            ("PRAGMA user_version = 3", "84590a2"),
            ("PRAGMA user_version = 99", "schema 99"),
            ("PRAGMA user_version = 4; DROP TABLE actions", "layout"),
        ]:
            with self.subTest(change=change):
                with closing(sqlite3.connect(self.path)) as db:
                    db.executescript(change)
                before = files(self.root)
                with patch.object(sqlite3, "connect", wraps=sqlite3.connect) as connect:
                    with self.assertRaisesRegex(store.SchemaError, expected):
                        with store.connection(self.root, write=True):
                            self.fail("Incompatible writer opened")
                    opened = [c.args[0] for c in connect.call_args_list if c.args[0] != ":memory:"]
                    self.assertTrue(opened)
                    for uri in opened:
                        self.assertIn("mode=ro", uri)
                self.assertEqual(files(self.root), before)

    def test_recheck_schema_and_identity_under_writer_lock(self):
        connect = sqlite3.connect
        for change, expected in [("PRAGMA user_version = 3", "schema 3"),
                                 ("UPDATE kb SET id='different'", "identity")]:
            with self.subTest(change=change):
                with closing(connect(self.path)) as db:
                    db.execute("PRAGMA user_version = 4")

                def replace_before_write(database, **options):
                    if "mode=rw" in database:
                        with closing(connect(self.path)) as replacement:
                            replacement.executescript(change)
                    return connect(database, **options)

                with patch.object(sqlite3, "connect", replace_before_write):
                    with self.assertRaisesRegex(Invalid, expected):
                        with store.connection(self.root, write=True):
                            self.fail("Changed store accepted")


# SHA-256 over sorted package filenames and their binary SHA-256 digests.
ARCHIVES = {
    1: ("7b2ff25", "211c1b966cb906d3a8a01d070189432d73856039ded9ac36f1c7a3fa5d46d19a"),
    2: ("b0a2562", "db38e17c82cab01623692596c46541e812c39be9d6256d4e6ee28ba09bafe0e2"),
    3: ("84590a2", "bb0b7dc7dd87e945a69f8af85858779c8d4234373cec04fae7669a084f7bbf6c"),
    4: ("33f6f8a", "406a294f4082331b2e86f81fafe487031ff80d130112d994efb2b7aa6c4d297a"),
}


def digest(data):
    return hashlib.sha256(data).hexdigest()


def load_readers(archives, folder):
    readers = []
    for schema, (revision, expected) in ARCHIVES.items():
        package = archives / f"v{schema}" / "kaybee"
        data = {p.name: p.read_bytes() for p in package.glob("*.py")}
        source = b"".join(k.encode() + b"\0" + hashlib.sha256(data[k]).digest()
                          for k in sorted(data))
        if digest(source) != expected:
            raise ValueError(f"Expected clean Kaybee sources for {revision} in {package}")
        dest = folder / f"kaybee_{revision}"
        dest.mkdir()
        for name, content in data.items():
            (dest / name).write_bytes(content)
        readers.append(import_module(dest.name + ".store"))
    return readers


def inventory(root, schema):
    tables = ["kb", "sources"]
    if schema >= 3:
        tables.append("captures")
    if schema == 4:
        tables.extend(["actions", "dependencies"])
    uri = (root / "kaybee.sqlite3").as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        if (db.execute("PRAGMA user_version").fetchone() != (schema,) or
                db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]):
            raise AssertionError("Incorrect or damaged historical database")
        db.row_factory = sqlite3.Row
        return {t: [dict(row) for row in db.execute(f"SELECT * FROM {t} ORDER BY rowid")]
                for t in tables}


NOTICE = "Museum café opens Friday.\r\n".encode()
CARDS = (("A", b"Card A: Bronze.", "Bronze."), ("B", b"Card B: Glass.", "Glass."))


def connected(writer, root, kb_id, base):
    api = import_module(writer.__package__ + ".connectors")
    ingest = import_module(writer.__package__ + ".ingest")

    class Cards:
        api = 1
        listing = True

        def read(self, ref, cursor, allowed):
            return api.Page(tuple(
                api.Capture(name, "card:" + name, "Register", "text/plain", raw, "card/1",
                            (("line 1", text),), omissions=("reverse",))
                for name, raw, text in CARDS))

    return ingest.ingest(root, Cards(), None, allowed={"A", "B", "C"},
                         key="cards", kb_id=kb_id, base=base)


def encode(data):
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def journal(writer, db, receipts, check):
    actions = writer.actions
    cite = writer.passage(db, receipts[0]["revision"], 0, len(NOTICE))["citation"]
    claim = dict(type="claim", id="first", claim="opening", scope="tour", subject="museum",
                 predicate="opens", kind="report", text="Opens Friday.", support=["notice"])
    review = [
        dict(type="subject", id="museum", scope="tour", name="Museum", aliases=[],
             description="Public building"),
        dict(type="review", id="review", scope="tour", citation=cite),
        dict(type="observation", id="notice", citation=cite), claim,
        dict(claim, id="clarified", previous="first", reason="Specify venue",
             text="The museum café opens Friday."),
    ]
    choices = [dict(type="decision", id="keep", scope="tour",
                    text="Retain both dates.", basis="Two corrections."),
               dict(type="withdraw", id="remove", source_id=receipts[-1]["source_id"],
                    text="Retire this card.", basis="Duplicate entry.")]
    expected = []
    for key, changes in [("draft", review), ("owner", choices)]:
        base = writer.metadata(db)["snapshot"]
        args = (db, key, base, changes)
        value = actions.propose(*args)["digest"]
        request = dict(kb_id=writer.metadata(db)["id"], base=base, key=key,
                       route=key, changes=changes)
        check.assertEqual(value, digest(encode(request).encode()))
        if key == "draft":
            receipt = actions.apply(*args, value)
        else:
            # Exercise only the synthetic library fixture. No terminal input.
            receipt = actions.owner(*args, value, value)
        receipt.pop("replayed")
        expected.append(dict(receipt, payload=encode(changes), digest=value, base=base,
                             route=key, key=key, watermark=len(receipts), sequence=len(expected) + 1))
    return expected


def build(writer, root, check):
    schema = writer.SCHEMA
    writer.initialize(root, "Museum")
    texts = [NOTICE]
    if schema in (2, 4):
        texts.append(b"Museum opens Saturday.")
    if schema == 4:
        texts.append(b"Museum opens Sunday.")
    receipts = []
    with writer.connection(root, write=True) as db:
        kb_id = writer.metadata(db)["id"]
        for i, data in enumerate(texts):
            links = {} if i == 0 else dict(source_id=receipts[0]["source_id"],
                                          predecessor=receipts[0]["revision"])
            receipts.append(writer.receive(db, data, "Bulletin", f"print-{i}",
                                           writer.metadata(db)["snapshot"], **links))
        base = writer.metadata(db)["snapshot"]
    if schema >= 3:
        batch = connected(writer, root, kb_id, base)
        check.assertEqual(batch["status"], "partial")
        check.assertEqual(batch["omissions"], ["missing:C", "reverse"])
        check.assertEqual(len(batch["receipts"]), 2)
        receipts.extend(batch["receipts"])
        texts.extend(text.encode() for _, _, text in CARDS)
        base = batch["snapshot"]
    if schema == 4:
        with writer.connection(root, write=True) as db:
            expected = journal(writer, db, receipts, check)
            base = writer.metadata(db)["snapshot"]
    saved = inventory(root, schema)
    check.assertEqual(saved["kb"][0]["id"], kb_id)
    check.assertEqual(saved["kb"][0]["snapshot"], base)
    for row, receipt, data in zip(saved["sources"], receipts, texts, strict=True):
        check.assertEqual((row["content"], row["sha256"]), (data, digest(data)))
        check.assertEqual(row["receipt_key"], receipt["key"])
        for field in row.keys() - {"receipt_key", "content", "sha256"}:
            check.assertEqual(row[field], receipt[field])
    if schema >= 3:
        for i, (capture, (_, raw, text)) in enumerate(zip(saved["captures"], CARDS, strict=True)):
            check.assertEqual(capture["revision"], receipts[-2 + i]["revision"])
            check.assertEqual((capture["raw"], capture["raw_sha256"]), (raw, digest(raw)))
            meta = json.loads(capture["metadata"])
            check.assertEqual(meta["locations"], [[0, len(text), "line 1"]])
            check.assertEqual(meta["omissions"], ["reverse"])
            check.assertEqual(meta["batch_omissions"], batch["omissions"] if not i else [])
            check.assertEqual(receipts[-2 + i]["committed_snapshot"], batch["snapshot"])
    if schema == 4:
        check.assertEqual(saved["actions"], expected)
        check.assertEqual(saved["dependencies"], [
            dict(dependent="review", role="source", ref=receipts[0]["revision"]),
            dict(dependent="notice", role="source", ref=receipts[0]["revision"]),
            dict(dependent="first", role="support", ref="notice"),
            dict(dependent="clarified", role="support", ref="notice")])
    return saved


def check_read(reader, root, saved, check):
    with reader.connection(root) as db:
        check.assertEqual(dict(reader.metadata(db)), saved["kb"][0])
        for row in saved["sources"]:
            data, revision = row["content"], row["revision"]
            cite = reader.passage(db, revision, 0, len(data))["citation"]
            check.assertEqual(cite["text"].encode(), data)
            check.assertEqual(cite["sha256"], digest(data))
            answer = {"claims": [{"claim": "Museum record", "evidence": [cite]}]}
            check.assertEqual(reader.verify(db, answer)["verified_citations"], 1)
            if row["origin"] == "Register":
                capture = next(c for c in saved["captures"] if c["revision"] == revision)
                check.assertEqual(reader.original(db, revision), capture["raw"])
                check.assertEqual(cite["locator"], "line 1")
                check.assertEqual(cite["omissions"], ["reverse"])
        if reader.SCHEMA in (2, 4):
            earlier = reader.search(db, "Museum", 12, 0, through=1)
            check.assertEqual([h["citation"]["text"] for h in earlier["hits"]], [NOTICE.decode()])
            current = reader.search(db, "Museum", 12, 0)
            check.assertCountEqual([h["citation"]["revision"] for h in current["hits"]],
                                   [r["revision"] for r in saved["sources"] if r["predecessor"]])
        if reader.SCHEMA == 4:
            check.assertFalse(reader.search(db, "Glass", 12, 0)["hits"])
            for row in saved["actions"]:
                receipt = reader.actions.receipt(db, row["key"])
                check.assertEqual(receipt, {k: v for k, v in row.items() if k != "payload"})


def copies(writer, root, saved, check):
    recovery = import_module(writer.__package__ + ".recovery")
    backup = root.with_name(root.name + "-backup")
    with writer.connection(root) as db:
        info = recovery.copy(db, root, backup)
    check.assertEqual(files(backup)["kaybee.sqlite3"], info["sha256"])
    check.assertEqual(json.loads((backup / "manifest.json").read_bytes()), info)
    check.assertEqual(inventory(backup, writer.SCHEMA), saved)
    check_read(writer, backup, saved, check)
    if writer.SCHEMA == 4:
        restored = root.with_name(root.name + "-restored")
        with writer.connection(backup) as db:
            result = recovery.copy(db, backup, restored, restore_digest=info["sha256"])
        restored_rows = inventory(restored, 4)
        check.assertEqual(files(restored)["kaybee.sqlite3"], result["restored_sha256"])
        meta = restored_rows["kb"][0]
        check.assertNotEqual(meta["snapshot"], saved["kb"][0]["snapshot"])
        check.assertEqual(meta["snapshot"], result["restored_snapshot"])
        rotated = dict(saved["kb"][0], snapshot=meta["snapshot"], state_digest=meta["state_digest"])
        check.assertEqual(restored_rows, dict(saved, kb=[rotated]))
        for reader in (writer, store):
            check_read(reader, restored, restored_rows, check)


def matrix(archives, folder):
    check = unittest.TestCase()
    readers = load_readers(archives, folder)
    print("Python", sys.version.split()[0], "SQLite", sqlite3.sqlite_version)
    for schema, writer in enumerate(readers, 1):
        check.assertEqual(writer.SCHEMA, schema)
        root = folder / f"museum-{schema}"
        saved = build(writer, root, check)
        original = files(root)
        for reader in [*readers, store]:
            if reader.SCHEMA == schema:
                check_read(reader, root, saved, check)
            else:
                for write in (False, True):
                    with check.assertRaisesRegex(reader.Invalid, "Unsupported KB schema"):
                        with reader.connection(root, write=write):
                            check.fail("Incompatible reader accepted")
                    check.assertEqual(files(root), original)
            check.assertEqual(inventory(root, schema), saved)
        if schema < 4:
            for operation in ("status", "rebuild"):
                error = call(root, operation, "--base", saved["kb"][0]["snapshot"], fail=True)
                for detail in [f"schema {schema}", "schema 4", ARCHIVES[schema][0],
                               store.READER_VERSION]:
                    check.assertIn(detail, error["error"])
                check.assertEqual(files(root), original)
        if schema in (2, 4):
            copies(writer, root, saved, check)
        check.assertEqual(files(root), original)
        print("Verified schema", schema, ARCHIVES[schema][0], original["kaybee.sqlite3"])


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit("Usage: python3 -B -m tests.test_compatibility ARCHIVES")
    with workspace() as folder:
        sys.path.insert(0, folder)
        matrix(Path(sys.argv[1]), Path(folder))
