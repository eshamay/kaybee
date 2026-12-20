"""One local synthetic owner workspace. All copies share a failure domain."""

from contextlib import contextmanager
import os
from pathlib import Path
import re
import socket
import stat
import time

from . import access, command, gate, policy, recovery, store, witness
from .format import name, require


_PIN = ".witness-pin"
_UPDATING = ".witness-updating"


def _binding(folder):
    return dict(path=str(folder), root=recovery._directory(folder),
                witness=recovery._directory(folder / ".witness"),
                backups=recovery._directory(folder / "backups"))


class _LocalWitness(witness.Witness):
    """A local restart record cannot detect rollback of the complete folder."""

    def __init__(self, directory, pin):
        super().__init__(directory, pin)
        self.folder = self.directory.parent
        self.binding = _binding(self.folder)
        self.tag = None

    @classmethod
    def reopen(cls, folder):
        record, tag = gate._load(folder / _PIN)
        require(record["binding"] == _binding(folder))
        pin = witness.Pin(tuple(record["binding"]["witness"]), record["serial"], record["sha256"])
        current = cls(folder / ".witness", pin)
        current.tag = tag
        return current

    def _record(self):
        return dict(binding=self.binding, serial=self.pin.serial, sha256=self.pin.sha256)

    def read(self, root, expected=None):
        require(root == self.folder / ".kaybee-owner" and self.tag is not None)
        require(_binding(self.folder) == self.binding and not os.path.lexists(self.folder / _UPDATING))
        record, _ = gate._load(self.folder / _PIN, self.tag)
        require(policy.canonical(record) == policy.canonical(self._record()))
        return super().read(root, expected)

    def _write(self, state):
        # The initial exclusive creation precedes any usable pin. Later writes
        # run under the stable controller lock, including clock-floor advances.
        marker = self.folder / _UPDATING
        require(_binding(self.folder) == self.binding)
        if self.tag is None:
            require(self.pin.serial == 0 and not os.path.lexists(self.folder / _PIN))
            state["workspace"] = store.identity()
        try:
            recovery._write(marker, b"pending\n")
            identity = gate._private(marker.lstat())
            tag = super()._write(state)
            self.tag = gate._save(self.folder, _PIN, self._record())
            record, _ = gate._load(self.folder / _PIN, self.tag)
            require(record == self._record() and _binding(self.folder) == self.binding)
            require(gate._private(marker.lstat()) == identity)
            marker.unlink()
            gate._sync(self.folder)
            return tag
        except BaseException:
            self.pin = self.tag = None
            # If the final directory sync failed after unlink, leave a
            # visible fence for the next process whenever storage permits.
            if not os.path.lexists(marker) and _binding(self.folder) == self.binding:
                recovery._write(marker, b"uncertain\n")
            raise


class Instance:
    """Owner-only entry. Pass the adapter a socket address, never this object."""

    @classmethod
    def create(cls, folder, purpose, *, expires, peer_uid, deployment, clock=time.time_ns):
        """Reserve a fresh workspace. Creating its collection needs a separate ticket."""
        folder = Path(folder)
        gate._physical(folder.parent)
        require(folder.is_absolute() and folder.name not in ("", "..")
                and type(peer_uid) is int and peer_uid >= 0 and deployment() is True)
        now = clock()
        require(type(now) is int and type(expires) is int and 0 < expires - now <= 86_400_000_000_000)
        policy.screen(name(purpose))
        for parent in folder.parents:
            require(not os.path.lexists(parent / ".kaybee-owner")
                    and not os.path.lexists(parent / _PIN))
        recovery._fresh(folder)
        recovery._fresh(folder / "backups")
        current = _LocalWitness.new(folder / ".witness")
        gate.provision(folder / ".kaybee-owner", purpose, expires=expires,
                       operations=policy.OPERATIONS, synthetic=True, peer_uid=peer_uid,
                       witness=current, clock=clock)
        return cls(folder, peer_uid=peer_uid, deployment=deployment, clock=clock)

    def __init__(self, folder, *, peer_uid, deployment, clock=time.time_ns, maintenance=False):
        """Open an existing instance. Never rebuild authority from a store."""
        self.folder = Path(folder)
        require(type(maintenance) is bool and type(peer_uid) is int and peer_uid >= 0
                and deployment() is True)
        recovery._directory(self.folder)
        current = _LocalWitness.reopen(self.folder)
        vault = recovery.Vault(self.folder / "backups")
        profile = self.folder / ".kaybee-owner"
        state, _ = current.read(profile)
        require(state["policy"]["channel_peer"] == peer_uid)
        self.gateway = access.Gateway(profile, current, vault,
                                      peer_uid, deployment, clock=clock)
        with self.gateway.owner("status", maintenance=maintenance) as session:
            require(session.w["policy"]["channel_peer"] == peer_uid)
            self.identity = session.w["workspace"]
            require(re.fullmatch("[a-f0-9]{32}", self.identity))
            if session.state["pending"] is None and session.state["selection"] and not maintenance:
                gate._checked_events(session.selected)
                if not session.w["protection"]["dirty"]:
                    # A missing or damaged latest copy must fence further writes.
                    # The vault marks it dirty before reporting the failure.
                    vault._latest(session)
            session.recheck()
        if maintenance:
            self.gateway.disconnect()

    def describe(self):
        """Identify the workspace even before creation or during reconciliation."""
        with self.gateway.owner("status") as session:
            state = session.state
            if state["pending"] is not None:
                result = dict(state="pending")
            elif state["selection"] is None:
                result = dict(state="empty")
            else:
                result = dict(state="selected", **command._read(session, {"op": "status"}, None))
            session.recheck()
            return dict(workspace=self.identity, **result)

    def backup(self):
        with self.gateway.owner("status") as session:
            return self.gateway.vault.backup(session)

    def restore(self, consent):
        """Stop the channel. Reopen the instance after owner-approved recovery."""
        self.gateway.disconnect()
        with self.gateway.owner("status", maintenance=True) as session:
            return self.gateway.vault.restore(session, consent)

    def reconcile(self):
        with self.gateway.owner("receipt") as session:
            return session.reconcile()

    @contextmanager
    def listener(self):
        """Bind a foreground socket inside the private root for the current session."""
        self.gateway._connected()
        with self.gateway.owner("status") as session:
            require(session.state["pending"] is None)
        path = self.folder / "gateway.sock"
        require(not os.path.lexists(path))
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
            server.bind(str(path))
            original = path.lstat()
            try:
                require(stat.S_ISSOCK(original.st_mode) and original.st_uid == os.getuid())
                server.listen(1)
                yield server
            finally:
                self.gateway.disconnect()
                if os.path.lexists(path) and os.path.samestat(original, path.lstat()):
                    path.unlink()
