"""The immutable manifest of a draft's documents and how it is matched against what PJe lists.

Each item is one stored artifact (``core.artifacts``), resolved in the filing's tenant and checked against its
``ArtifactRef``: the bytes read here are hashed, measured and kept, and the very same bytes are uploaded. Nothing is read
from a local path between that check and the upload.

Each item is uploaded under its reviewed name (folded to ASCII, as PJe mangles UTF-8 names): that is the name the
lawyer sees in the case. The size limit and the description rule are the portal's (``profiles.PjeFilingProfile``):
TRF5 stores a supporting document's description as that name without ``.pdf``, whatever the row sends (live run,
12/2026; the field that would set it is not known), so under ``filename_stem`` a supporting document whose reviewed
description reads otherwise is refused before any request, and the description expected on the draft is the stem;
under ``free_text`` the reviewed description is the one expected. The final names must be unique once normalized,
checked before any request. PJe's document
grid shows the stored name, the type and the description; it does not expose the bytes, their hash, the page count
or a stable document ID. So a listed row is an item's only if its name, type and description match, one row per item
and one item per row, in the manifest's order: the name is limited evidence, and the verification says the bytes
were not proven (``hash_unverifiable``).
"""

import hashlib
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Literal

from jurisync.connectors.pje.filing.names import (
    normalized_stem,
    same_description,
    same_stored_name,
    upload_name_of,
    upload_stem,
)
from jurisync.connectors.pje.filing.plan import DocumentSpec
from jurisync.connectors.pje.filing.profiles import TRF5_1G, PjeFilingProfile
from jurisync.core.errors import InputError
from jurisync.core.filing import ArtifactRef

# (stored name, bytes) of an artifact of the tenant.
Resolver = Callable[[ArtifactRef], tuple[str, bytes]]
ItemState = Literal["verified", "missing", "wrong_type", "duplicate"]


@dataclass(frozen=True)
class ManifestItem:
    index: int  # 1-based position: the main petition first
    role: Literal["main", "supporting"]
    doc_type: str
    description: str
    volume: str
    sha256: str
    size: int
    pages: int
    upload_name: str
    content: bytes = field(repr=False)
    editor: bool = False
    confidential: bool | None = None

    @property
    def ref(self) -> str:
        """The opaque reference events and the status use: never the file name."""
        return f"doc-{self.index:02d}"


@dataclass(frozen=True)
class ListedDocument:
    """One row of the draft's document grid, as PJe lists it."""

    name: str
    doc_type: str
    description: str
    remote_id: str = ""  # the document's Id column
    digest: str = ""  # the numeroDocumento of its download link (meaning not confirmed: compared, never required)
    confidential: bool | None = None
    editor: bool = False


@dataclass(frozen=True)
class Listing:
    rows: tuple[ListedDocument, ...]
    complete: bool  # False: the grid is paged or partial, so an absence proves nothing
    filing_blocked: bool = False


@dataclass(frozen=True)
class DocumentMatch:
    states: dict[int, ItemState]
    rows: dict[int, int]  # item index -> listing row index
    extras: tuple[int, ...]  # listing rows no item claims
    ordered: bool
    complete: bool
    proven: tuple[int, ...] = ()  # items whose row's numeroDocumento is the SHA-1 of their bytes
    listed: int = 0  # rows the grid showed, whatever they matched
    filing_blocked: bool = False

    def of(self, state: ItemState) -> list[int]:
        return [index for index, found in self.states.items() if found == state]

    @property
    def prefix(self) -> bool:
        """The documents on the draft are the first k of the manifest, in order: the next one can only go after."""
        present = sorted(self.rows)
        return present == list(range(1, len(present) + 1))

    @property
    def needs_review(self) -> bool:
        """A conflict only a person settles: another type, a copy too many, a file PJe has that the manifest lacks, or
        the right files in another order."""
        return bool(self.of("wrong_type") or self.of("duplicate") or self.extras or not self.ordered)

    @property
    def verified(self) -> bool:
        return self.complete and not self.needs_review and not self.of("missing")


TRUNCATED = re.compile(r"\s*(?:\.\.\.|…)$")


def _same_text(listed: str, expected: str) -> bool:
    """The same description; a shorter one only when the row itself shows it was cut (ends with "..." or "…")."""
    plain = " ".join(listed.split()).casefold()
    wanted = " ".join(expected.split()).casefold()
    if plain == wanted:
        return True
    cut = TRUNCATED.sub("", plain)
    return cut != plain and len(cut) >= 20 and wanted.startswith(cut)


def _description(document: DocumentSpec, name: str, profile: PjeFilingProfile) -> str:
    """The description the draft must show for ``document`` stored as ``name``, under the portal's rule."""
    if document.role == "main":
        return document.description
    if profile.supporting_description_mode == "filename_stem":
        if not same_description(document.description, name):
            raise InputError(
                "Neste portal (como no TRF5) a descrição de um anexo é o nome do arquivo sem .pdf; use esse nome como "
                "descrição."
            )
        return upload_stem(name)
    if not document.description.strip():
        raise InputError("Cada anexo precisa de uma descrição.")
    return document.description


@dataclass(frozen=True)
class DocumentManifest:
    items: tuple[ManifestItem, ...]

    @classmethod
    def build(
        cls, documents: Sequence[DocumentSpec], resolve: Resolver, *, profile: PjeFilingProfile | None = None
    ) -> "DocumentManifest":
        """Resolve and check every artifact once against the portal's limit and description rule (``profile``; TRF5 1G
        for a caller that names none); refuse names that collide once normalized."""
        profile = profile or TRF5_1G
        if not documents or documents[0].role != "main" or sum(item.role == "main" for item in documents) != 1:
            raise InputError("O manifesto precisa de exatamente uma petição principal, a primeira.")
        items, stems = [], set()
        for index, document in enumerate(documents, 1):
            ref = document.artifact
            if ref is None:
                content = document.editor.encode()
                if document.role != "main" or not content.strip() or len(content) > profile.max_document_bytes:
                    raise InputError("O editor exige conteúdo na petição principal.")
                items.append(
                    ManifestItem(
                        index,
                        document.role,
                        document.doc_type,
                        document.description,
                        document.volume,
                        *document.identity,
                        "",
                        content,
                        True,
                        document.confidential,
                    )
                )
                continue
            name, content = resolve(ref)
            # The size first: a reader stops one byte past the portal's limit, so a larger file is said to be larger.
            if not content.startswith(b"%PDF-") or len(content) > profile.max_document_bytes:
                raise InputError(f"Cada anexo do PJe precisa ser um PDF de até {profile.size_text}.")
            if hashlib.sha256(content).hexdigest() != ref.sha256 or len(content) != ref.size_bytes:
                raise InputError("Um anexo não confere com o conteúdo revisado.")
            sent = upload_name_of(name)
            stem = normalized_stem(sent)
            if not stem or stem in stems:
                raise InputError("Dois anexos têm o mesmo nome depois de normalizado; renomeie um deles.")
            stems.add(stem)
            description = _description(document, name, profile)
            items.append(
                ManifestItem(
                    index=index,
                    role=document.role,
                    doc_type=document.doc_type,
                    description=description,
                    volume=document.volume,
                    sha256=ref.sha256,
                    size=ref.size_bytes,
                    pages=ref.pages,
                    upload_name=sent,
                    content=content,
                    confidential=document.confidential,
                )
            )
        return cls(tuple(items))

    @property
    def main(self) -> ManifestItem:
        return self.items[0]

    @property
    def supporting(self) -> tuple[ManifestItem, ...]:
        return self.items[1:]

    def match(self, listing: Listing) -> DocumentMatch:
        """Each item claims the one row with its name, and a row is claimed by one item at most; its type and
        description must then match. A row two items claim is a conflict for both."""
        found_by_item = {
            item.index: [
                i
                for i, row in enumerate(listing.rows)
                if (row.editor if item.editor else not row.editor and same_stored_name(row.name, item.upload_name))
            ]
            for item in self.items
        }
        claims: dict[int, int] = {}
        for found in found_by_item.values():
            for row in found:
                claims[row] = claims.get(row, 0) + 1
        states: dict[int, ItemState] = {}
        rows: dict[int, int] = {}
        for item in self.items:
            found = found_by_item[item.index]
            if not found:
                states[item.index] = "missing"
            elif len(found) > 1 or claims[found[0]] > 1:
                states[item.index] = "duplicate"
            else:
                row = listing.rows[found[0]]
                rows[item.index] = found[0]
                same = (
                    row.doc_type.strip() == item.doc_type.strip()
                    and _same_text(row.description, item.description)
                    and (item.confidential is None or row.confidential == item.confidential)
                )
                states[item.index] = "verified" if same else "wrong_type"
        positions = [rows[item.index] for item in self.items if item.index in rows]
        extras = tuple(i for i in range(len(listing.rows)) if i not in claims)
        proven = tuple(
            item.index
            for item in self.items
            if states[item.index] == "verified"
            and listing.rows[rows[item.index]].digest == hashlib.sha1(item.content, usedforsecurity=False).hexdigest()
        )
        ordered = positions == sorted(positions)
        return DocumentMatch(
            states, rows, extras, ordered, listing.complete, proven, len(listing.rows), listing.filing_blocked
        )
