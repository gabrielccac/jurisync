"""The immutable manifest of a draft's documents and how it is matched against what PJe lists.

Each item is one stored artifact (``core.artifacts``), resolved in the filing's tenant and checked against its
``ArtifactRef``: the bytes read here are hashed, measured and kept, and the very same bytes are uploaded. Nothing is read
from a local path between that check and the upload.

PJe's document grid shows the stored file name, the type and the description; it does not expose the bytes, their
hash or the page count. So each item is uploaded under a name that carries a tag of its hash (``names.tagged_name``)
and a listed row is the item's only if that name, its type and its description match, exactly one row per item, in
the manifest's order. What stays unproven remotely (the bytes and pages PJe holds) is stated by the verification.
"""

import hashlib
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Literal

from jurisync.connectors.pje.filing.names import normalized_stem, same_stored_name, tagged_name
from jurisync.connectors.pje.filing.plan import MAX_DOCUMENT_BYTES, DocumentSpec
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


@dataclass(frozen=True)
class Listing:
    rows: tuple[ListedDocument, ...]
    complete: bool  # False: the grid is paged or partial, so an absence proves nothing


@dataclass(frozen=True)
class DocumentMatch:
    states: dict[int, ItemState]
    rows: dict[int, int]  # item index -> listing row index
    extras: tuple[int, ...]  # listing rows no item claims
    ordered: bool
    complete: bool

    def of(self, state: ItemState) -> list[int]:
        return [index for index, found in self.states.items() if found == state]

    @property
    def needs_review(self) -> bool:
        """A conflict only a person settles: another type, a copy too many, a file PJe has that the manifest lacks, or
        the right files in another order."""
        return bool(self.of("wrong_type") or self.of("duplicate") or self.extras or not self.ordered)

    @property
    def verified(self) -> bool:
        return self.complete and not self.needs_review and not self.of("missing")


def _same_text(listed: str, expected: str) -> bool:
    plain = " ".join(listed.split()).casefold()
    wanted = " ".join(expected.split()).casefold()
    return plain == wanted or (len(plain) >= 20 and wanted.startswith(plain))  # PJe may cut a long description


@dataclass(frozen=True)
class DocumentManifest:
    items: tuple[ManifestItem, ...]

    @classmethod
    def build(cls, documents: Sequence[DocumentSpec], resolve: Resolver) -> "DocumentManifest":
        """Resolve and check every artifact once; refuse names that collide once normalized."""
        if not documents or documents[0].role != "main" or sum(item.role == "main" for item in documents) != 1:
            raise InputError("O manifesto precisa de exatamente uma petição principal, a primeira.")
        items, stems = [], set()
        for index, document in enumerate(documents, 1):
            ref = document.artifact
            name, content = resolve(ref)
            if hashlib.sha256(content).hexdigest() != ref.sha256 or len(content) != ref.size_bytes:
                raise InputError("Um anexo não confere com o conteúdo revisado.")
            if not content.startswith(b"%PDF-") or len(content) > MAX_DOCUMENT_BYTES:
                raise InputError("Cada anexo do PJe precisa ser um PDF de até 10 MB.")
            stem = normalized_stem(name)
            if stem in stems:
                raise InputError("Dois anexos têm o mesmo nome depois de normalizado; renomeie um deles.")
            stems.add(stem)
            items.append(
                ManifestItem(
                    index=index,
                    role=document.role,
                    doc_type=document.doc_type,
                    description=document.description,
                    volume=document.volume,
                    sha256=ref.sha256,
                    size=ref.size_bytes,
                    pages=ref.pages,
                    upload_name=tagged_name(name, ref.sha256),
                    content=content,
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
        """Each item claims the one row with its tagged name; its type and description must then match."""
        states: dict[int, ItemState] = {}
        rows: dict[int, int] = {}
        claimed: set[int] = set()
        for item in self.items:
            found = [i for i, row in enumerate(listing.rows) if same_stored_name(row.name, item.upload_name)]
            claimed.update(found)
            if not found:
                states[item.index] = "missing"
            elif len(found) > 1:
                states[item.index] = "duplicate"
            else:
                row = listing.rows[found[0]]
                rows[item.index] = found[0]
                same = row.doc_type.strip() == item.doc_type.strip() and _same_text(row.description, item.description)
                states[item.index] = "verified" if same else "wrong_type"
        positions = [rows[item.index] for item in self.items if item.index in rows]
        extras = tuple(i for i in range(len(listing.rows)) if i not in claimed)
        return DocumentMatch(states, rows, extras, positions == sorted(positions), listing.complete)
