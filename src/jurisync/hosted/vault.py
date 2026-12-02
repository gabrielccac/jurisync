"""Per-tenant portal credentials, encrypted at rest with the server's master key.

One file per tenant under the vault directory. AES-256-GCM with a fresh nonce on every write; the tenant id is
authenticated as associated data, so a file copied onto another tenant's name does not open. ``JURISYNC_VAULT_KEY``
supplies a 32-byte key in base64, or an active key and read-only keys during rotation. Values are text (PINs, TOTP
exports, logins); files are bytes (the A1 certificate) and stay in memory when read.
"""

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import tempfile
import threading
from collections.abc import Iterable, Iterator, Mapping
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Self

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from jurisync.core import file_lock

FORMAT = "jurisync-vault"
VERSION = 2
TENANT_ID = re.compile(r"^[a-z0-9][a-z0-9-]{1,62}$")
# Longest wait for another process's read-modify-write of the same entry; each one lasts milliseconds.
LOCK_WAIT = 30


def generate_key() -> str:
    return base64.b64encode(secrets.token_bytes(32)).decode("ascii")


def _credential():
    from jurisync.core.credentials import service_credential

    return os.environ.get("JURISYNC_VAULT_KEY") or service_credential("JURISYNC_VAULT_KEY")


def load_key(value: str | bytes | None = None) -> bytes:
    """Decode a single key from base64."""
    raw = value if value is not None else _credential()
    try:
        key = base64.b64decode(raw.strip(), validate=True)
    except (AttributeError, ValueError):
        key = b""
    if len(key) != 32:
        raise RuntimeError("JURISYNC_VAULT_KEY must be 32 random bytes in base64 (jurisync-hosted init prints one)")
    return key


def require_tenant_id(tenant: str) -> str:
    if not TENANT_ID.fullmatch(tenant or ""):
        raise ValueError("Tenant id: 2 to 63 lowercase letters, digits or hyphens, starting with a letter or digit")
    return tenant


def _aad(tenant, version, key_id=None):
    suffix = f":{key_id}" if key_id is not None else ""
    return f"{FORMAT}-v{version}:{tenant}{suffix}".encode()


def _seal(key, text):
    return hmac.new(key, b"jurisync-seal:" + text.encode("utf-8"), hashlib.sha256).hexdigest()[:32]


def _key_id(key):
    return _seal(key, "filing-process-key")


class Vault:
    def __init__(
        self, root: str | Path, key: bytes, *, old_keys: Iterable[bytes] = (), store_path: str | Path | None = None
    ) -> None:
        self.root = Path(root)
        self.store_path = Path(store_path) if store_path is not None else self.root.parent / "store.sqlite"
        self.key_id = _key_id(key)
        self._keys = {_key_id(old): old for old in old_keys}
        self._keys[self.key_id] = key
        self._locks = {}
        self._locks_guard = threading.Lock()

    @classmethod
    def from_config(cls, root: str | Path) -> Self:
        raw = _credential()
        if not (raw or "").lstrip().startswith("{"):
            return cls(root, load_key(raw))
        try:
            config = json.loads(raw)
            active = load_key(config["active"])
            old = tuple(load_key(value) for value in config["read_only"])
            if len(old) + 1 != len({*old, active}):
                raise ValueError("duplicate key")
        except (TypeError, KeyError, ValueError, RuntimeError):
            raise RuntimeError("JURISYNC_VAULT_KEY has an invalid keyring") from None
        return cls(root, active, old_keys=old)

    @property
    def has_old_keys(self) -> bool:
        return len(self._keys) > 1

    def rotation_config(self, *, retire: bool = False) -> str:
        """Credential to install for the next phase. Never writes the key into the vault or SQLite."""
        if retire:
            return base64.b64encode(self._keys[self.key_id]).decode("ascii")
        if self.has_old_keys:
            raise ValueError("A rotação anterior ainda tem chaves de leitura")
        return json.dumps(
            {
                "active": generate_key(),
                "read_only": [base64.b64encode(self._keys[self.key_id]).decode("ascii")],
            }
        )

    def _lock(self, tenant):
        with self._locks_guard:
            return self._locks.setdefault(tenant, threading.Lock())

    def _path(self, tenant):
        return self.root / f"{require_tenant_id(tenant)}.vault"

    def put(
        self, tenant: str, values: Mapping[str, str] | None = None, files: Mapping[str, bytes] | None = None
    ) -> None:
        """Replace the tenant's credentials."""
        content = {
            "values": {str(name): str(value) for name, value in (values or {}).items()},
            "files": {str(name): base64.b64encode(raw).decode("ascii") for name, raw in (files or {}).items()},
        }
        self._write(tenant, self._encrypt_entry(tenant, json.dumps(content).encode("utf-8")))

    def _encrypt_entry(self, tenant, plain):
        nonce = secrets.token_bytes(12)
        box = AESGCM(self._keys[self.key_id]).encrypt(nonce, plain, _aad(tenant, VERSION, self.key_id))
        return {
            "format": FORMAT,
            "version": VERSION,
            "tenant": tenant,
            "key_id": self.key_id,
            "nonce": base64.b64encode(nonce).decode("ascii"),
            "ciphertext": base64.b64encode(box).decode("ascii"),
        }

    def _write(self, tenant, record, *, durable=False):
        path = self._path(tenant)
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(dir=self.root)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as output:
                json.dump(record, output)
                if durable:
                    output.flush()
                    os.fsync(output.fileno())
            os.chmod(temporary, 0o600)
            os.replace(temporary, path)
            if durable and os.name != "nt":
                directory = os.open(path.parent, os.O_RDONLY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    @contextmanager
    def locked(self, tenant: str) -> Iterator[None]:
        """Hold the tenant's entry for a read-modify-write (``get``, then ``put``): one at a time in this process and,
        through a lock file beside the entry, across processes (the server renewing a value while ``jurisync-admin``
        imports a bundle). Not re-entrant; ``file_lock.LockBusy`` after ``LOCK_WAIT`` seconds."""
        with self._lock(tenant), file_lock.locked(self._path(tenant), wait=LOCK_WAIT):
            yield

    def update(self, tenant: str, name: str, value: str) -> None:
        """Set one value, keeping the rest; updates of one tenant run one at a time, in any process."""
        with self.locked(tenant):
            values, files = self.get(tenant)
            values[name] = value
            self.put(tenant, values, files)

    def get(self, tenant: str) -> tuple[dict[str, str], dict[str, bytes]]:
        """``(values, files)`` for the tenant; empty when it has nothing stored."""
        record, _ = self._read(tenant)
        if record is None:
            return {}, {}
        content = json.loads(self._decrypt_entry(tenant, record))
        files = {name: base64.b64decode(raw) for name, raw in content.get("files", {}).items()}
        return dict(content.get("values", {})), files

    def _read(self, tenant):
        try:
            record = json.loads(self._path(tenant).read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None, False
        if record.get("format") != FORMAT or record.get("tenant") != tenant:
            raise RuntimeError(f"Vault entry for {tenant} has an unexpected header")
        if "rotation" not in record:
            return record, False
        # The SQLite commit is the cutover for both the file and the secrets in the store.
        uri = f"{self.store_path.resolve().as_uri()}?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as db:
            committed = db.execute(
                "select 1 from vault_rotations where tenant = ? and id = ?", (tenant, record["rotation"])
            ).fetchone()
        return record["after" if committed else "before"], True

    def _decrypt_entry(self, tenant, record):
        version = record.get("version")
        if record.get("format") != FORMAT or version not in (1, VERSION) or record.get("tenant") != tenant:
            raise RuntimeError(f"Vault entry for {tenant} has an unexpected header")
        key_id = record.get("key_id") if version == VERSION else None
        if version == VERSION and not key_id:
            raise RuntimeError(f"Vault entry for {tenant} has no key ID")
        try:
            return self._decrypt(
                key_id,
                base64.b64decode(record["nonce"]),
                base64.b64decode(record["ciphertext"]),
                _aad(tenant, version, key_id),
            )
        except InvalidTag as error:
            raise RuntimeError(f"Vault entry for {tenant} does not open with the configured keys") from error

    def _decrypt(self, key_id, nonce, box, aad):
        keys = self._keys.values() if key_id is None else [self._keys.get(key_id)]
        for key in keys:
            if key is not None:
                try:
                    return AESGCM(key).decrypt(nonce, box, aad)
                except InvalidTag:
                    continue
        raise InvalidTag

    def stage_rotation(self, tenant: str, rotation: str) -> dict[str, str | int] | None:
        """Stage a second envelope under the file lock. Return it for compaction after the SQLite commit."""
        previous, staged = self._read(tenant)
        if previous is None:
            return None
        plain = self._decrypt_entry(tenant, previous)
        if previous.get("key_id") == self.key_id:
            if staged:
                self.finish_rotation(tenant, previous)
            return None
        current = self._encrypt_entry(tenant, plain)
        self._write(
            tenant,
            {
                "format": FORMAT,
                "tenant": tenant,
                "rotation": rotation,
                "before": previous,
                "after": current,
            },
            durable=True,
        )
        return current

    def finish_rotation(self, tenant: str, record: Mapping[str, str | int]) -> None:
        self._write(tenant, dict(record), durable=True)

    def entry_needs_rotation(self, tenant: str) -> bool:
        record, staged = self._read(tenant)
        if record is None:
            return False
        self._decrypt_entry(tenant, record)
        return staged or record.get("key_id") != self.key_id

    def entries(self) -> set[str]:
        return {require_tenant_id(path.stem) for path in self.root.glob("*.vault")}

    def seal(self, text: str) -> str:
        """A mark of ``text`` that only this vault's key reproduces: what the store may keep to recognize credentials
        (their signature) without holding anything a copy of the store could be searched for."""
        return _seal(self._keys[self.key_id], text)

    def matches_old_seal(self, text: str, sealed: str) -> bool:
        return any(
            hmac.compare_digest(_seal(key, text), sealed) for key_id, key in self._keys.items() if key_id != self.key_id
        )

    def matches_seal(self, text: str, sealed: str) -> bool:
        return hmac.compare_digest(self.seal(text), sealed) or self.matches_old_seal(text, sealed)

    def encrypt_secret(self, context: str, text: str) -> str:
        """Encrypt a store value, bound to its purpose and owner."""
        nonce = secrets.token_bytes(12)
        box = AESGCM(self._keys[self.key_id]).encrypt(nonce, text.encode(), f"{self.key_id}:{context}".encode())
        return f"{self.key_id}." + base64.b64encode(nonce + box).decode("ascii")

    def decrypt_secret(self, context: str, encrypted: str) -> str:
        key_id, separator, payload = encrypted.partition(".")
        box = base64.b64decode(payload if separator else key_id, validate=True)
        aad = f"{key_id}:{context}" if separator else context
        return self._decrypt(key_id if separator else None, box[:12], box[12:], aad.encode()).decode()

    def filing_process_seal(self, tenant: str, portal: str, process_number: str) -> tuple[str, str]:
        """Return the process HMAC and its key ID. A rotation changes both."""
        return self.seal(f"filing-process:{tenant}:{portal}:{process_number}"), self.key_id

    def filing_process_seals(self, tenant: str, portal: str, process_number: str) -> dict[str, str]:
        text = f"filing-process:{tenant}:{portal}:{process_number}"
        return {key_id: _seal(key, text) for key_id, key in self._keys.items()}

    def stamp(self, tenant: str) -> tuple[int, int, int] | None:
        """What changes whenever the tenant's entry is written (a new file each time): modification time, size and file
        id, without reading or decrypting it. None when the tenant has nothing stored."""
        try:
            stat = self._path(tenant).stat()
        except FileNotFoundError:
            return None
        return stat.st_mtime_ns, stat.st_size, stat.st_ino

    def names(self, tenant: str) -> tuple[list[str], list[str]]:
        """The credential names stored for a tenant, never the values."""
        values, files = self.get(tenant)
        return sorted(values), sorted(files)

    def delete(self, tenant: str) -> None:
        self._path(tenant).unlink(missing_ok=True)
