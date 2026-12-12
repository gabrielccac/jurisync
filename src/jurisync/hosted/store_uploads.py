"""Document and filing upload links."""

import json
import sqlite3
import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from jurisync.hosted.store_db import StoreDatabase, digest

FILING_UPLOAD_HISTORY = 24 * 3600
FILING_UPLOAD_MAX_FILES = 10
_ACTIVE_FILING_UPLOAD = (
    "l.token_digest = ? and l.expires > ? "
    "and exists (select 1 from filing_permissions p join tenants t on t.id = p.tenant "
    "where p.tenant = l.tenant and p.email = l.email and t.mode = 'hosted')"
)


@dataclass(frozen=True)
class DocumentUploadLink:
    tenant: str
    extensions: tuple[str, ...]
    max_files: int


@dataclass(frozen=True)
class FilingUpload:
    tenant: str
    expires: float
    artifact_ids: tuple[str, ...] | None
    max_files: int = FILING_UPLOAD_MAX_FILES


class UploadStore(StoreDatabase):
    def save_document_upload_link(
        self, token: str, tenant: str, connector: str, extensions: Iterable[str], max_files: int, expires: float
    ) -> None:
        self._run(
            "insert into document_upload_links (digest, tenant, connector, extensions, max_files, expires) "
            "values (?, ?, ?, ?, ?, ?)",
            digest(token),
            tenant,
            connector,
            json.dumps(sorted(extensions)),
            max_files,
            expires,
        )

    def document_upload_link(self, token: str) -> DocumentUploadLink | None:
        rows = self._read(
            "select l.tenant, l.extensions, l.max_files from document_upload_links l join tenants t on t.id = l.tenant "
            "where l.digest = ? and l.expires > ? and t.mode = 'hosted' "
            "and instr(',' || t.connectors || ',', ',' || l.connector || ',') > 0",
            digest(token),
            time.time(),
        )
        if not rows:
            return None
        row = rows[0]
        return DocumentUploadLink(row["tenant"], tuple(json.loads(row["extensions"])), row["max_files"])

    def consume_document_upload_link(self, token: str) -> bool:
        with self.transaction():
            if self.document_upload_link(token) is None:
                return False
            self._run("delete from document_upload_links where digest = ?", digest(token))
            return True

    def save_filing_upload_link(self, link_id: str, token: str, tenant: str, email: str, expires: float) -> None:
        self._run(
            "insert into filing_upload_links (id, token_digest, tenant, email, expires) values (?, ?, ?, ?, ?)",
            link_id,
            digest(token),
            tenant,
            email,
            expires,
        )

    @staticmethod
    def _filing_upload(rows: Sequence[sqlite3.Row]) -> FilingUpload | None:
        if not rows:
            return None
        row = rows[0]
        ids = row["artifact_ids"]
        return FilingUpload(row["tenant"], row["expires"], tuple(json.loads(ids)) if ids else None)

    def filing_upload_status(self, link_id: str, tenant: str, email: str) -> FilingUpload | None:
        return self._filing_upload(
            self._read(
                "select tenant, expires, artifact_ids from filing_upload_links where id = ? and tenant = ? and email = ?",
                link_id,
                tenant,
                email,
            )
        )

    def filing_upload_for_token(self, token: str) -> FilingUpload | None:
        return self._filing_upload(
            self._read(
                "select l.tenant, l.expires, l.artifact_ids from filing_upload_links l where " + _ACTIVE_FILING_UPLOAD,
                digest(token),
                time.time(),
            )
        )

    def finish_filing_upload(self, token: str, ids: list[str], expires: float) -> bool:
        return bool(
            self._run(
                "update filing_upload_links as l set token_digest = null, artifact_ids = ?, expires = ? where "
                + _ACTIVE_FILING_UPLOAD
                + " returning 1",
                json.dumps(ids),
                expires,
                digest(token),
                time.time(),
            )
        )
