"""Synthetic owner maintenance for K1. No command dispatch or real custody."""

from dataclasses import replace
from hashlib import file_digest
import os
from pathlib import Path
import re

from ..validation import digest
from . import gate, query, store
from .format import project, require, tokens
from .policy import canonical, screen


def _owner(session):
    require(session.w["policy"]["audience"] == "synthetic")
    session.recheck("status", "receipt", "search", "passage")


def _directory(root):
    gate._physical(root)
    return gate._private(root.lstat(), True)


def _fresh(root):
    gate._physical(root.parent)
    root.mkdir(mode=0o700)
    gate._sync(root.parent)
    _directory(root)


def _write(path, data):
    with store.private_file(path) as output:
        require(output.write(data) == len(data))
        output.flush()
        os.fsync(output.fileno())
        require(gate._private(os.fstat(output.fileno())) == gate._private(path.lstat()))
    gate._sync(path.parent)


def _read(path, *, checksum=False):
    before = path.lstat()
    stamp = gate._private(before)
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as f:
        require(stamp == gate._private(os.fstat(f.fileno())))
        raw = file_digest(f, "sha256").hexdigest() if checksum else f.read()
        after = path.lstat()
        require(stamp == gate._private(after) and before.st_size == after.st_size
                and (checksum or len(raw) == before.st_size)
                and before.st_ctime_ns == after.st_ctime_ns)
    return raw


def _ranking(db, events):
    """Check the actual ranked query against original bytes, including a miss."""
    heads = set(query._heads(events).values())
    active = [e for e in events if e.receipt.changed and e.receipt.revision in heads]
    candidates = set()
    words = ()
    if active:
        words = (next(tokens(active[-1].fields["raw"].decode()))[0],)
    # Avoid retaining a second full set of positions for the entire collection.
    expected = []
    for event in active:
        rev = event.receipt.revision
        windows, positions = project(event.fields["raw"])
        expected.extend(query._direct([event], words, {rev: (windows, positions)}))
        candidates.update(p[1] for p in positions if p[1].startswith("absent"))
    # Choose from one more word than the number of matching folded terms.
    missing = next(word for i in range(len(candidates) + 1)
                   if (word := f"absent{i}") not in candidates)
    expected.sort(key=lambda row: (-row[0], -row[1], row[2]))
    if active:
        require(query._page(db, sorted(heads), words, 0, len(expected) + 1) == expected,
                "Ranked retrieval mismatch")
        require(not query._page(db, sorted(heads), (missing,), 0, 1), "Unexpected search hit")
    return digest(canonical([query.ORDER, sorted(heads), words, expected, missing]))


def _inventory(db, selected, session):
    events = store._verify(db, selected)
    replies = session.state["receipts"]
    grants = session.state["grants"]
    require(replies.keys() <= grants.keys(), "Missing approval record")
    creation = [k for k in replies if grants[k]["op"] == "create"]
    require(len(creation) == 1 and len(replies) == len(events) + 1)
    key = creation[0]
    require(replies[key] == session._created(selected, key, grants[key]))
    records = []
    for event in events:
        screen(event.fields)
        r = event.receipt
        require(r.key in replies, "Missing receipt")
        grant = grants[r.key]
        require(grant["request"] == r.request and grant["base"] == event.base
                and grant["op"] == event.fields["operation"] and grant["key"] == r.key
                and dict(gate._pairs(grant["fields"])) == event.fields)
        report = canonical(gate._report(events, event))
        require(report == canonical(replies[r.key]))
        records.append(dict(sequence=r.sequence, issuer=selected.issuer(r.sequence),
                            revision=r.revision, sha256=digest(event.fields["raw"]),
                            receipt=r.id, tip=r.tip, request=r.request,
                            event=digest(canonical(event.row())), coverage=digest(report)))
    return dict(kb=selected.kb, purpose=digest(selected.purpose.encode()),
                instance=selected.instance, tip=selected.tip, cutoff=len(events),
                lineage=[list(entry) for entry in selected.lineage], records=records,
                receipts=digest(canonical(replies)), search=_ranking(db, events))


def _checkpoint(manifest):
    return dict(id=manifest["id"], cutoff=manifest["cutoff"], instance=manifest["instance"],
                tip=manifest["tip"], sha256=manifest["sha256"], encrypted=False,
                manifest=digest(canonical(manifest)))


def _audit(path, selected, session):
    with store._reader(path) as db:
        return _inventory(db, selected, session)


class Vault:
    """Disposable plaintext test double. The owner keeps the witness separately."""

    def __init__(self, directory):
        self.directory = Path(directory)
        require(self.directory.name not in (".kaybee-synthetic", ".kaybee-trial")
                and not self.directory.name.startswith("recovered-"))
        self.stamp = _directory(self.directory)

    def _folder(self, snapshot_id):
        require(_directory(self.directory) == self.stamp)
        require(type(snapshot_id) is str and re.fullmatch("[a-f0-9]{32}", snapshot_id))
        return self.directory / snapshot_id

    def _check(self, session):
        _owner(session)
        require(self.directory.parent == session.root.parent
                and self.directory not in (session.root, session.selected.root)
                and session.state["pending"] is None)

    def read(self, snapshot_id):
        """Independent access boundary. Refusal here prevents certification."""
        folder = self._folder(snapshot_id)
        _directory(folder)
        manifest, _ = gate._load(folder.with_suffix(".json"))
        require(manifest.get("id") == snapshot_id and manifest.get("encrypted") is False)
        with store._locked(folder) as path:
            store._layout(path)
            data = _read(path)
            require(digest(data) == manifest.get("sha256"), "Snapshot digest mismatch")
        return data, manifest

    def backup(self, session):
        """Hold the outer controller lock from commitment through certification."""
        session.begin_backup()
        self._check(session)
        selected = session.selected
        snapshot_id = store.identity()
        folder = self._folder(snapshot_id)
        require(session._files() == session.state["files"])
        with store._locked(selected.root) as path:
            # Keep the collection lock while switching handles. Never close a
            # second file descriptor on a live SQLite read transaction.
            inventory = _audit(path, selected, session)
            data = _read(path)
            store._layout(path)
            manifest = dict(inventory, id=snapshot_id, sha256=digest(data), encrypted=False)
            _fresh(folder)
            _write(folder / store.DATABASE, data)
            del data
            _write(folder.with_suffix(".json"), canonical(manifest))
            last = _checkpoint(manifest)
            self._verify(snapshot_id, last, selected, session)
            self._check(session)
            require(session._files() == session.state["files"])
            require(_read(path, checksum=True) == last["sha256"])
            session.certify(last)
            return last.copy()

    def _verify(self, snapshot_id, last, selected, session):
        data, manifest = self.read(snapshot_id)
        require(digest(canonical(manifest)) == last["manifest"]
                and canonical(_checkpoint(manifest)) == canonical(last)
                and digest(data) == last["sha256"])
        folder = self._folder(snapshot_id)
        stamp = _directory(folder)
        with store._locked(folder) as path:
            def check_copy():
                require(_directory(folder) == stamp)
                require(_read(path, checksum=True) == last["sha256"])
                require(_read(folder.with_suffix(".json"), checksum=True) == last["manifest"])

            check_copy()
            audit = _audit(path, selected, session)
            check_copy()
            expected = dict(audit, id=snapshot_id, sha256=last["sha256"], encrypted=False)
            require(canonical(expected) == canonical(manifest), "Incomplete snapshot")
        return data, audit

    def _latest(self, session):
        require(session.operation == "status")
        self._check(session)
        selected = session.selected
        require(session.w.get("protection") is not None)
        last = session.w["protection"]["last"]
        try:
            require(last and last["instance"] == selected.instance and last["tip"] == selected.tip,
                    "Latest state unprotected. Preserve the collection and block writes")
            data, audit = self._verify(last["id"], last, selected, session)
            self._check(session)
            return data, audit
        except Exception:
            session.begin_backup()
            raise

    def restore(self, session, consent):
        """Prepare a new issuer, retaining the verified parent chain verbatim."""
        require(session.protect is not None)
        data, audit = self._latest(session)
        parent = session.selected
        instance = store.identity()
        require(instance != parent.instance and all(instance != row[0] for row in parent.lineage))
        child = replace(parent, instance=instance,
                        root=session.root.parent / ("recovered-" + instance),
                        lineage=parent.lineage + ((parent.instance, audit["cutoff"], parent.tip),))
        _fresh(child.root)
        with store._locked(child.root) as path:
            _write(path, data)
            del data
            require(_audit(path, parent, session) == audit)
            expected = dict(audit, instance=instance, lineage=[list(row) for row in child.lineage])
            with store._writer(path) as db:
                db.execute("BEGIN IMMEDIATE")
                require(db.execute("UPDATE collection SET instance=? WHERE instance=?",
                                   (instance, parent.instance)).rowcount == 1)
                db.execute("PRAGMA query_only=ON")
                require(_inventory(db, child, session) == expected)
                self._check(session)
                store._commit(db)
            gate._sync(child.root)
            require(_audit(path, child, session) == expected)
        self._check(session)
        session._activate(child, consent)
        return child

    def repair(self, session, destination):
        """Recreate projections on an isolated clone. Never select that clone."""
        require(session._files() == session.state["files"])
        data, audit = self._latest(session)
        del data
        selected = session.selected
        folder = self._folder(session.w["protection"]["last"]["id"])
        destination = Path(destination)
        require(destination.parent == session.root.parent)
        clone = replace(selected, root=destination)
        with store._locked(selected.root) as src, store._reader(src) as db, \
                store._locked(folder) as path, store._reader(path) as reference:
            events = store._verify(reference, selected)
            require(store._schema(db) == store._schema(reference))
            for table in ("collection", "originals", "events"):
                sql = f"SELECT * FROM {table} NOT INDEXED ORDER BY rowid"
                require(db.execute(sql).fetchall() == reference.execute(sql).fetchall(),
                        "Primary damage. Use a verified backup")
            self._check(session)
            _fresh(destination)
            with store._locked(destination) as target:
                with store.private_file(target):
                    pass
                with store._writer(target) as writer:
                    writer.executescript(f"BEGIN IMMEDIATE; PRAGMA application_id={store.APPLICATION};"
                                         "PRAGMA user_version=1;" + store.DDL)
                    writer.execute("INSERT INTO collection VALUES(?,?,?,?,?)", clone.header())
                    for event in events:
                        parts = project(event.fields["raw"]) if event.receipt.changed else ((), ())
                        store._insert(writer, event, *parts)
                    writer.execute("PRAGMA query_only=ON")
                    require(_inventory(writer, clone, session) == audit)
                    self._check(session)
                    store._commit(writer)
                gate._sync(destination)
                require(_audit(target, clone, session) == audit)
        self._check(session)
        require(session._files() == session.state["files"])
        return clone


def _rollback(path):
    """Only SQLite decides whether to replay a journal on this isolated copy."""
    with store._writer(path) as db:
        require(db.execute("PRAGMA user_version").fetchone() == (1,))
    store._layout(path)


def recover_journal(session, destination):
    """Diagnose an interrupted append. Never publish or clear the pending intent."""
    _owner(session)
    pending = session.state["pending"]
    require(session.operation in ("status", "receipt") and pending and pending["sequence"] > 0)
    require(session._files() == session.state["files"])
    selected = session.selected
    destination = Path(destination)
    require(destination.parent == session.root.parent)
    with store._locked(selected.root) as source:
        files = {store.DATABASE, store.DATABASE + "-journal"}
        require({p.name for p in selected.root.iterdir()} == files)
        _fresh(destination)
        expected = {}
        with store._locked(destination) as path:
            for name in sorted(files):
                data = _read(source.parent / name)
                if name.endswith("-journal"):
                    # Single-file DELETE journals only. A truncated header or a
                    # possible super-journal reference needs independent review.
                    magic = bytes.fromhex("d9d505f920a163d7")
                    require(len(data) > 512 and data.startswith(magic) and not data.endswith(magic),
                            "Unrecognized rollback journal. Preserve all files")
                expected[name] = digest(data)
                _write(destination / name, data)
                del data
            for name, sha in expected.items():
                require(_read(destination / name, checksum=True) == sha)
                require(_read(source.parent / name, checksum=True) == sha)
            _owner(session)
            _rollback(path)
            clone = replace(selected, root=destination)
            with store._reader(path) as db:
                rows = store._lookup(db, pending["key"])
                if rows:
                    require(len(rows) == 1 and selected.tip in (pending["base"], rows[0][-1]))
                    clone = replace(clone, tip=rows[0][-1])
                    events = store._verify(db, clone)
                    event = events[-1]
                    require(event.row() == rows[0] and event.receipt.key == pending["key"])
                    require(gate._successor(events[:-1], event.base, event.receipt.key,
                                            event.fields, event.receipt.request) == pending)
                else:
                    require(clone.tip == pending["base"])
                    events = store._verify(db, clone)
                    require(len(events) + 1 == pending["sequence"])
            for name, sha in expected.items():
                require(_read(source.parent / name, checksum=True) == sha)
            require({p.name for p in selected.root.iterdir()} == files)
            _owner(session)
            require(session._files() == session.state["files"])
            return clone
