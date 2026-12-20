"""Single-writer disposable controller. No operating-system separation is assumed.

The owner API below is intentionally absent from the command dispatcher.
Keep the witness and lock outside every copy of the registry and collection.
An interrupted two-file publication can leave a mismatch. Fence it, never
repair a witness by trusting the registry that it is meant to check.
"""

from contextlib import contextmanager
from dataclasses import asdict, replace
import fcntl
import os
from pathlib import Path
import re
import secrets
import stat
import time

from ..validation import digest
from . import policy, query, store
from .format import admit, hashed, name, require, tokens
from .policy import canonical, parse, screen


def _identity(info):
    return [info.st_dev, info.st_ino]


def _private(info, directory=False):
    require(info.st_uid == os.getuid())
    if directory:
        require(stat.S_ISDIR(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o700)
    else:
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1
                and stat.S_IMODE(info.st_mode) == 0o600)
    return _identity(info)


def _physical(root):
    require(isinstance(root, Path) and root.is_absolute() and ".." not in root.parts)
    for path in reversed((root, *root.parents)):
        info = path.lstat()
        require(stat.S_ISDIR(info.st_mode) and info.st_uid in (0, os.getuid()))
        require(not info.st_mode & 0o022 or
                (path == Path("/private/tmp") and info.st_uid == 0 and info.st_mode & stat.S_ISVTX))
        if path != path.parent:
            require(path.name in os.listdir(path.parent))
    require(root.resolve(strict=True) == root)


def _sync(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _save(root, filename, obj):
    raw = canonical(obj)
    require(len(raw) <= 16 * 1024 * 1024)
    temp = root / ("pending-" + secrets.token_hex(16))
    with os.fdopen(os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                           0o600), "wb") as f:
        f.write(raw)
        f.flush()
        os.fsync(f.fileno())
        stamp = _private(os.fstat(f.fileno()))
    os.replace(temp, root / filename)
    _sync(root)
    return [stamp, digest(raw)]


def _load(path, expected=None):
    require(path.name in os.listdir(path.parent))
    before = path.lstat()
    stamp = _private(before)
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as f:
        require(stamp == _private(os.fstat(f.fileno())))
        raw = f.read(16 * 1024 * 1024 + 1)
        after = path.lstat()
        require(stamp == _private(after) and len(raw) == before.st_size == after.st_size
                and before.st_ctime_ns == after.st_ctime_ns and len(raw) <= 16 * 1024 * 1024)
    tag = [stamp, digest(raw)]
    require(expected is None or expected == tag)
    obj = parse(raw)
    require(canonical(obj) == raw)
    return obj, tag


def _audience(root):
    return {".kaybee-synthetic": "synthetic", ".kaybee-trial": "trial",
            ".kaybee-owner": "synthetic"}[root.name]


def provision(root, purpose, *, expires, operations, synthetic, clock=time.time_ns,
              witness=None, peer_uid=None):
    """Local bootstrap for a fresh profile. Deadlines are UTC nanoseconds."""
    require(type(synthetic) is bool and root.is_absolute())
    audience = _audience(root)
    require((audience == "synthetic") == synthetic)
    screen(name(purpose))
    acl = policy.access(purpose, expires, operations, audience=audience)
    now = clock()
    policy.authorize(acl, purpose, "create", now, now)
    require((root.name == ".kaybee-owner") == (witness is not None))
    if witness is not None:
        peer = os.getuid() if peer_uid is None else peer_uid
        require(type(peer) is int and peer >= 0 and expires - now <= 86_400_000_000_000)
        acl["channel_peer"] = peer
    else:
        require(peer_uid is None)
    _physical(root.parent)
    root.mkdir(mode=0o700)
    _sync(root.parent)
    lock = root / "lock"
    fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        os.fsync(fd)
        stamp = _private(os.fstat(fd))
    finally:
        os.close(fd)
    initial = dict(selection=None, files=None, grants={}, receipts={}, pending=None)
    tag = _save(root, "registry", initial)
    current = dict(root=str(root), directory=_private(root.lstat(), True), lock=stamp,
                   registry=tag, policy=acl, floor=now, generation=0, tip=None, hold=None)
    if witness is None:
        _save(root, "witness", current)
    else:
        current["checkpoint"] = _checkpoint(initial)
        witness.initialize(root, current)


def _checkpoint(state):
    # Detach the external record from prospective registry mutations.
    return parse(canonical(dict(selection=state["selection"], pending=state["pending"],
                                receipts=len(state["receipts"]))))


def _pairs(fields):
    values = dict(fields)
    values["raw"] = values["raw"].encode()
    values["derivations"] = tuple(tuple(edge) for edge in values["derivations"])
    for k in ("gaps", "limitations"):
        values[k] = tuple(values[k])
    return tuple(values.items())


def _events(selected):
    with store.reading(selected) as (_, events):
        return events


def _checked_events(selected):
    events = _events(selected)
    for event in events:
        screen(event.fields)
    return events


def _successor(events, base, key, fields, request):
    # The store assigns the UTC receipt time during the transaction. Bind
    # every deterministic component beforehand and validate the time-bearing
    # tip against the independently reopened chain afterwards.
    event, windows, positions = store._successor(
        events, base, key, fields, request, "2000-01-01T00:00:00Z")
    return dict(base=base, key=key, request=request, sequence=event.receipt.sequence,
                revision=event.receipt.revision,
                projection=hashed("records", windows, positions, fields["derivations"]))


def _report(events, event):
    r = event.receipt
    old = event.fields["predecessor"]
    direct, indirect = [], []
    affected = {old} if old and r.changed else set()
    for other in events[:r.sequence - 1]:
        parents = {rev for _, rev in other.fields["derivations"]}
        if parents & affected:
            rev = other.receipt.revision
            if rev not in affected:
                (direct if old in parents else indirect).append(rev)
                affected.add(rev)
    return dict(receipt=asdict(r), source=event.fields["source"],
                searchable=[0, len(event.fields["raw"])], unreviewed=True,
                coverage_through=r.sequence, gaps=event.fields["gaps"],
                limitations=event.fields["limitations"], direct=direct, transitive=indirect,
                contradiction_checked=False)


class Session:
    """Used only inside locked(). All cooperating policy edits take the same lock."""

    def __init__(self, root, directory, lock, clock, operation, protect, maintenance,
                 witness=None, guard=None, access=None):
        self.witness = witness
        self.guard = guard
        self.protect = protect
        self.maintenance = maintenance
        self.root, self.directory, self.lock = root, directory, lock
        self.clock, self.operation = clock, operation
        self.w, self.tag = self._current()
        self.purpose = self.w["policy"]["purpose"]
        self._authorize(operation)
        if access is not None:
            require(access(self) is True)
        self.state, _ = _load(root / "registry", self.w["registry"])
        if maintenance:
            require(operation == "status" and self.w.get("protection") is not None
                    and self.w["policy"]["audience"] == "synthetic")
        if protect is not None:
            require(callable(protect) and self.w["policy"]["audience"] == "synthetic")
        self._validate()

    def _current(self, tag=None):
        if self.witness is not None:
            return self.witness.read(self.root, tag)
        return _load(self.root / "witness", tag)

    def _save_current(self):
        if self.witness is not None:
            self.tag = self.witness.advance(self.root, self.tag, self.w)
        else:
            self.tag = _save(self.root, "witness", self.w)

    @property
    def selected(self):
        s = self.state["selection"]
        require(s is not None)
        if "lineage" not in s:
            return store.Selection(self.root / "collection", **s)
        require(self.w.get("protection") is not None and s["lineage"]
                and re.fullmatch("[0-9a-f]{32}", s["instance"]))
        folder = self.root.parent / ("recovered-" + s["instance"])
        return store.Selection(folder, **dict(s, lineage=tuple(map(tuple, s["lineage"]))))

    @property
    def pin(self):
        return hashed("session", self.selected.tip, self.selected.kb, self.selected.instance,
                      canonical(self.w["policy"]), canonical(self.w["hold"]))

    def _bound(self):
        require(type(self.lock) is int)
        _physical(self.root)
        w = self.w
        require(str(self.root) == w["root"] and
                _private(self.root.lstat(), True) == w["directory"] ==
                _private(os.fstat(self.directory), True))
        require(_private((self.root / "lock").lstat()) == w["lock"] ==
                _private(os.fstat(self.lock)))
        # Inode continuity alone does not establish that we still hold the lock.
        probe = os.open("lock", os.O_RDWR | os.O_NOFOLLOW, dir_fd=self.directory)
        try:
            try:
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            else:
                require(False, "Lost controller lock")
        finally:
            os.close(probe)
        names = {"lock", "registry", "collection"}
        if self.witness is None:
            names.add("witness")
        require(set(os.listdir(self.directory)) <= names)
        current, _ = self._current(self.tag)
        require(current == w)

    def _authorize(self, op):
        self._bound()
        now = self.clock()
        require(type(now) is int and 0 < self.w["floor"] <= now)
        if now > self.w["floor"]:
            self.w["floor"] = now
            self._save_current()
        require(self.w["policy"]["audience"] == _audience(self.root))
        policy.authorize(self.w["policy"], self.purpose, op, now, self.w["floor"])

    def _files(self, folder=None):
        if folder is None:
            folder = (self.selected.root if self.state["selection"] else self.root / "collection")
        _physical(folder)
        return [_private(folder.lstat(), True), _private((folder / store.DATABASE).lstat())]

    def _validate(self):
        if self.witness is not None:
            require(self.w["checkpoint"] == _checkpoint(self.state))
        if self.state["selection"] is None:
            require(self.w["tip"] is None)
            if "collection" in os.listdir(self.directory):
                intent = self.state["pending"]
                require(intent is not None and intent["sequence"] == 0
                        and self._files() == self.state["files"])
        else:
            require(self.selected.purpose == self.purpose and self.selected.tip == self.w["tip"])
            if not self.maintenance:
                require(self._files() == self.state["files"])

    def recheck(self, *operations):
        for op in operations or (self.operation,):
            self._authorize(op)
        state, _ = _load(self.root / "registry", self.w["registry"])
        require(canonical(state) == canonical(self.state))
        self._validate()

    def _publish(self, **changes):
        self._bound()
        _load(self.root / "registry", self.w["registry"])
        tag = _save(self.root, "registry", self.state)
        if self.witness is not None:
            self.w["checkpoint"] = _checkpoint(self.state)
        self.w.update(changes, registry=tag, generation=self.w["generation"] + 1)
        self._save_current()

    def _advance(self, **changes):
        self._bound()
        acl = self.w["policy"]
        self.w.update(changes, policy=dict(acl, epoch=acl["epoch"] + 1),
                      generation=self.w["generation"] + 1)
        self._save_current()

    def freeze(self):
        self._bound()
        self.w["policy"].update(frozen=True, epoch=self.w["policy"]["epoch"] + 1)
        self._save_current()

    def grant(self, source, pairs, consent):
        """Only the local operator calls this. Defer file I/O until after notice."""
        op = self.operation
        require(op in policy.WRITES and self.state["pending"] is None)
        if op == "correct":
            # Notice is independent of admissibility and precedes reading the replacement.
            require(self.state["selection"] is not None)
            holds = set(self.w["hold"] or ())
            # Only an already recorded source label may enter the witness.
            # Preserve earlier notices even if this replacement is refused.
            # The empty string cannot be a K1 label. It fences unidentified
            # notices independently of every named source until owner review.
            known = type(source) is str and any(
                r.get("source") == source for r in self.state["receipts"].values())
            self._advance(hold=sorted(holds | {source if known else ""}))
            require(known)
            screen(name(source))
        else:
            require(self.w["hold"] is None)
        self._writable()
        key = secrets.token_hex(16)
        require(key not in self.state["grants"])
        if op == "create":
            require(self.state["selection"] is None and pairs is None and source is None)
            base = None
            fields = dict(kb=store.identity(), instance=store.identity(), purpose=self.purpose)
            request = hashed("create", key, self.w["root"], canonical(fields))
        else:
            if callable(pairs):
                pairs = pairs()
            screen(pairs)
            base = self.selected.tip
            fields, request = admit(self.selected, base, key, pairs)
            require(fields["operation"] == op and fields["source"] == source)
            _successor(_checked_events(self.selected), base, key, fields, request)
            fields["raw"] = fields["raw"].decode()
        grant = dict(op=op, key=key, request=request, base=base, fields=fields,
                     authority=digest(canonical(self.w["policy"])))
        require(consent(request) is True)
        self.recheck()
        self.state["grants"][key] = grant
        if op == "create" and self.protect is not None:
            self._publish(protection=dict(dirty=True, last=None))
        else:
            self._publish()
        return key

    def _pending(self, intent):
        self.state["pending"] = intent
        self._publish()

    def resolve_unidentified(self, consent):
        """Owner only. Resolve all unidentified notices at the reviewed pin."""
        require(not self.maintenance and self.operation == "status" and self.state["pending"] is None
                and "" in (self.w["hold"] or ()))
        pin = self.pin
        require(consent(pin) is True)
        self.recheck()
        require(self.pin == pin)
        self._advance(hold=sorted(set(self.w["hold"]) - {""}) or None)

    def _resolve(self, key):
        source = self.state["grants"][key]["fields"]["source"]
        remaining = set(self.w["hold"] or ()) - {source}
        self._advance(hold=sorted(remaining) or None)

    def _writable(self):
        protection = self.w.get("protection")
        if self.protect is not None:
            require(protection is not None or self.operation == "create")
        if protection is not None:
            require(self.protect is not None and
                    (self.operation == "create" or not protection["dirty"]),
                    "Check the last verified snapshot before writing")

    @staticmethod
    def _selection(selected):
        data = asdict(selected)
        del data["root"]
        if not data["lineage"]:
            del data["lineage"]
        return data

    def _dirty(self):
        previous = self.w.get("protection")
        if previous is not None:
            return dict(protection=dict(previous, dirty=True))
        return {}

    def begin_backup(self):
        self.recheck()
        require(self.state["pending"] is None and "protection" in self.w)
        if not self.w["protection"]["dirty"]:
            self._publish(**self._dirty())

    def certify(self, last):
        self.recheck("status", "receipt", "passage", "search")
        require(self.state["pending"] is None and self.w["protection"]["dirty"]
                and last["tip"] == self.selected.tip and last["instance"] == self.selected.instance
                and last["cutoff"] == len(self.state["receipts"]) - 1
                and last["encrypted"] is False)
        self._publish(protection=dict(dirty=False, last=last))

    def _snapshot(self):
        if self.w.get("protection") and self.protect is not None:
            try:
                self.protect(self)
            except Exception:
                # The effect is already durable. Its receipt and snapshot status
                # are separate. A damaged witness must still prevent any reply.
                self.recheck()
                require(self.w["protection"]["dirty"])

    def _activate(self, child, consent):
        """Publish only a freshly verified child of the witnessed selection."""
        require(self.operation == "status" and self.protect is not None
                and self.state["pending"] is None)
        self.recheck("status", "receipt", "search", "passage")
        parent = self.selected
        last = self.w["protection"]["last"]
        require(last and last["instance"] == parent.instance and last["tip"] == parent.tip
                and last["cutoff"] == len(self.state["receipts"]) - 1)
        require(re.fullmatch("[0-9a-f]{32}", child.instance))
        folder = self.root.parent / ("recovered-" + child.instance)
        lineage = (*parent.lineage, (parent.instance, last["cutoff"], parent.tip))
        require(child == replace(parent, root=folder, instance=child.instance, lineage=lineage))
        files = self._files(folder)
        require(files[0] != self.state["files"][0] and files[1] != self.state["files"][1])
        approval = hashed("activate", self.pin, last["id"], child.instance, canonical(files))
        require(consent(approval) is True)
        events = _checked_events(child)
        require(len(events) == last["cutoff"])
        for event in events:
            key = event.receipt.key
            require(canonical(_report(events, event)) == canonical(self.state["receipts"][key]))
        _sync(folder)
        _sync(folder.parent)
        self.recheck("status", "receipt", "search", "passage")
        require(files == self._files(folder))
        self.state.update(selection=self._selection(child), files=files)
        acl = self.w["policy"]
        self._publish(policy=dict(acl, epoch=acl["epoch"] + 1), **self._dirty())
        self.maintenance = False
        self._snapshot()
        self.recheck()

    def _finish(self, key, reply, selected, correction=False):
        require(self.state["files"] == self._files())
        self.state["selection"] = self._selection(selected)
        self.state["receipts"][key] = reply
        # Sync the advanced checkpoint with pending still set. If interrupted,
        # only reconcile() can independently validate and finish this prefix.
        self._publish(tip=selected.tip, **self._dirty())
        if correction:
            self._resolve(key)
        self._pending(None)
        self._snapshot()

    def _confirm_search(self, event, events):
        raw = event.fields["raw"]
        _, start, end = next(tokens(raw.decode()))
        word = raw[start:end].decode()
        view = query._view(self.selected, event.receipt.sequence, events)
        page = query.search(view, word)
        while not any(h["revision"] == event.receipt.revision for h in page["hits"]):
            require(page["cursor"] is not None)
            page = query.search(view, word, page["cursor"])

    def _verify_receipt(self, key):
        events = _checked_events(self.selected)
        reply = self.state["receipts"][key]
        grant = self.state["grants"][key]
        if grant["op"] == "create":
            initial = self._bootstrap(grant)
            require(initial.kb == self.selected.kb and initial.instance == self.selected.issuer(0)
                    and grant["key"] == key and reply == self._created(self.selected, key, grant))
        else:
            event = next(e for e in events if e.receipt.key == key)
            require(grant["key"] == key and grant["base"] == event.base
                    and grant["op"] == event.fields["operation"]
                    and dict(_pairs(grant["fields"])) == event.fields
                    and event.receipt.request == grant["request"] and
                    canonical(_report(events, event)) == canonical(reply))
        return reply

    @staticmethod
    def _created(selected, key, grant):
        return dict(key=key, request=grant["request"], kb=selected.kb, instance=selected.issuer(0),
                    initial=selected.genesis())

    def _check_grant(self, key, grant):
        self.recheck()
        require(grant["authority"] == digest(canonical(self.w["policy"]))
                and key == grant["key"] and grant["op"] == self.operation)
        if self.guard is not None:
            require(self.guard(self, key, grant) is True)

    def _bootstrap(self, grant):
        fields = grant["fields"]
        require(fields["purpose"] == self.purpose and grant["request"] ==
                hashed("create", grant["key"], self.w["root"], canonical(fields)))
        selected = store.Selection(self.root / "collection", **fields, tip="")
        return replace(selected, tip=hashed("root", *selected.header()))

    def _create(self, key, grant):
        # Use the K1 schema and verifier with preassigned identities so the
        # pending record also describes a lost first commit unambiguously.
        selected = self._bootstrap(grant)
        self.state["pending"] = dict(key=key, request=grant["request"], base=None,
                                     sequence=0, tip=selected.tip)
        if self.protect is not None:
            self._publish(protection=dict(dirty=True, last=None))
        else:
            self._publish()
        selected.root.mkdir(mode=0o700)
        _sync(self.root)
        with store._locked(selected.root) as path:
            with store.private_file(path):
                pass
            _sync(selected.root)
            self.state["files"] = self._files()
            self._publish()
            with store._writer(path) as db:
                db.executescript(f"BEGIN IMMEDIATE; PRAGMA application_id={store.APPLICATION};"
                                 "PRAGMA user_version=1;" + store.DDL)
                db.execute("INSERT INTO collection VALUES(?,?,?,?,?)", selected.header())
                db.execute("PRAGMA query_only=ON")
                require(not store._verify(db, selected))
                self._check_grant(key, grant)
                store._commit(db)
        return self._account_create(key, grant, selected)

    def _account_create(self, key, grant, selected):
        require(self.state["pending"]["tip"] == selected.tip and not _events(selected))
        _sync(selected.root)
        reply = self._created(selected, key, grant)
        self._finish(key, reply, selected)
        return reply

    def submit(self, key):
        require(self.witness is None or self.guard is not None)
        reply = self._submit(key)
        # The write and its backup can outlive permission to deliver a receipt.
        self.recheck(self.operation, "receipt")
        return reply

    def _submit(self, key):
        require(self.state["pending"] is None)
        op = self.operation
        grant = self.state["grants"][key]
        if op == "receipt" or key in self.state["receipts"]:
            require(op in ("receipt", grant["op"]))
            self.recheck("receipt")
            if op != "receipt" and self.selected.lineage:
                sequence = self.state["receipts"][key].get("receipt", {}).get("sequence", 0)
                require(sequence > self.selected.lineage[-1][1])
            return self._verify_receipt(key)
        self._writable()
        self._check_grant(key, grant)
        if op == "create":
            require(self.state["selection"] is None)
            return self._create(key, grant)
        require(self.selected.tip == grant["base"] and
                ((op == "correct" and grant["fields"]["source"] in (self.w["hold"] or ()))
                 or (op != "correct" and self.w["hold"] is None)))
        fields, request = admit(self.selected, grant["base"], key, _pairs(grant["fields"]))
        screen(fields)
        require(fields["operation"] == op and request == grant["request"])
        events = _checked_events(self.selected)
        intent = _successor(events, grant["base"], key, fields, request)
        self._pending(intent)

        def guard(observed):
            self._check_grant(key, grant)
            return observed == request

        receipt = store.apply(self.selected, grant["base"], key, tuple(fields.items()), guard=guard)
        self._account(intent, receipt)
        return self.state["receipts"][key]

    def _account(self, intent, receipt):
        selected = replace(self.selected, tip=receipt.tip)
        events = _checked_events(selected)
        event = events[-1]
        require(event.receipt == receipt and event.receipt.key == intent["key"])
        require(_successor(events[:-1], event.base, receipt.key, event.fields,
                           receipt.request) == intent)
        self.state["selection"]["tip"] = receipt.tip
        self._confirm_search(event, events)
        self._finish(receipt.key, _report(events, event), selected,
                     event.fields["operation"] == "correct")

    def reconcile(self):
        """Owner only. Never retry a write here. Preserve every uncertain state."""
        require(self.operation == "receipt")
        result = self._reconcile()
        self.recheck()
        return result

    def _reconcile(self):
        pending = self.state["pending"]
        require(pending is not None)
        key = pending["key"]
        if key in self.state["receipts"]:
            self._verify_receipt(key)
            if self.w["hold"] is not None and self.state["grants"][key]["op"] == "correct":
                self._resolve(key)
            self._pending(None)
            self._snapshot()
            return "committed"
        if pending["sequence"] == 0:
            if "collection" in os.listdir(self.directory):
                grant = self.state["grants"][key]
                self._account_create(key, grant, self._bootstrap(grant))
                return "committed"
            require(self.state["files"] is None)
        else:
            # Inspect only a journal-free layout and use the candidate tip
            # solely to verify the complete chain against this exact intent.
            with store._locked(self.selected.root) as path, store._reader(path) as db:
                rows = store._lookup(db, key)
            if rows:
                require(len(rows) == 1)
                candidate = replace(self.selected, tip=rows[0][-1])
                self._account(pending, _checked_events(candidate)[-1].receipt)
                return "committed"
            events = _checked_events(self.selected)
            require(self.selected.tip == pending["base"]
                    and all(e.receipt.key != key for e in events))
        self._pending(None)
        return "absent"


@contextmanager
def locked(root, operation, *, clock=time.time_ns, protect=None, maintenance=False,
           witness=None, guard=None, access=None):
    require((root.name == ".kaybee-owner") == (witness is not None))
    if witness is not None:
        require(protect is not None)
    _physical(root)
    _private(root.lstat(), True)
    directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        lock = os.open("lock", os.O_RDWR | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=directory)
        try:
            _private(os.fstat(lock))
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            session = Session(root, directory, lock, clock, operation, protect, maintenance,
                              witness, guard, access)
            try:
                yield session
            finally:
                session.lock = session.directory = None
        finally:
            os.close(lock)
    finally:
        os.close(directory)
