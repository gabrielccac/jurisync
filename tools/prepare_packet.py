"""Monte um pacote de revisão local a partir de PDFs já validados do escritório."""

import argparse
import hashlib
import json
import sys
from io import BytesIO
from typing import Annotated, Literal, Self
from zipfile import ZipFile

from pydantic import BaseModel, ConfigDict, Field, model_validator

from jurisync.connectors.stj.parsers import classify, mask_registro
from jurisync.core import cnj
from jurisync.core.artifacts import Artifact, ArtifactStore
from jurisync.core.filing.models import JuntadaCode, JuntadaDocument


class Pedido(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True, hide_input_in_errors=True)
    portal: Literal["stj", "tjsp-esaj"]
    modalidade: Literal["inicial", "intermediaria"]
    tipo: JuntadaCode
    processo: str | None = None
    competencia_esaj_confirmada: bool = False
    documentos: Annotated[tuple[JuntadaDocument, ...], Field(min_length=1, max_length=100)]

    @model_validator(mode="after")
    def conferir(self) -> Self:
        if (self.portal == "tjsp-esaj") != self.competencia_esaj_confirmada:
            raise ValueError("Confirme a competência do e-SAJ apenas para o TJSP.")
        if not self.documentos[0].principal or any(d.principal for d in self.documentos[1:]):
            raise ValueError("Informe o principal primeiro e uma única vez.")
        if self.modalidade == "inicial":
            if self.processo is not None or self.documentos[0].tipo != "Petição Inicial":
                raise ValueError("A inicial exige Petição Inicial sem processo de destino.")
        elif self.processo is None or not self.processo.isascii():
            raise ValueError("Informe o processo de destino.")
        elif self.portal == "stj":
            kind, number = classify(self.processo)
            if kind != "registro" or self.processo not in (number, mask_registro(number)):
                raise ValueError("Informe o registro no STJ.")
        else:
            masked = cnj.mask(self.processo)
            if not masked or self.processo not in (masked, cnj.digits(masked)) or ".8.26." not in masked:
                raise ValueError("Informe o CNJ do TJSP.")
        return self

    def destino(self) -> str:
        if self.portal == "stj":
            return "CPE / Petição Inicial" if self.modalidade == "inicial" else "CPE / Petição Incidental"
        action = "Inicial" if self.modalidade == "inicial" else "Intermediaria"
        return f"petpg/abrirNovaPeticao{action}.do"


def preparar(files: ArtifactStore, tenant: str, pedido: Pedido) -> Artifact:
    buffer = BytesIO()
    hashes: set[str] = set()
    itens: list[dict[str, object]] = []
    with ZipFile(buffer, "w") as output:
        for i, doc in enumerate(pedido.documentos, 1):
            artifact, handle = files.get(tenant, doc.arquivo)
            with handle:
                if not artifact.pages or buffer.tell() + artifact.size > files.max_bytes:
                    raise ValueError("PDF ausente ou pacote grande demais.")
                content = handle.read(artifact.size + 1)
            digest = hashlib.sha256(content).hexdigest()
            if digest in hashes or digest != artifact.sha256 or len(content) != artifact.size:
                raise ValueError("PDF duplicado ou divergente.")
            hashes.add(digest)
            name = f"{i:03d}.pdf"
            output.writestr(name, content)
            itens.append(
                dict(
                    doc.model_dump(exclude={"arquivo"}),
                    arquivo=name,
                    paginas=artifact.pages,
                    bytes=artifact.size,
                    sha256=digest,
                )
            )
        manifest = pedido.model_dump(exclude={"documentos"})
        manifest.update(destino=pedido.destino(), documentos=itens, estado="revisao_local")
        output.writestr("manifesto.json", json.dumps(manifest, ensure_ascii=False, indent=2))
    buffer.seek(0)
    return files.put(tenant, "revisao.zip", buffer, pdf=False)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tenant", required=True)
    args = parser.parse_args()
    try:
        raw = sys.stdin.buffer.read(256001)
        if len(raw) > 256000:
            raise ValueError("Pedido grande demais.")
        pedido = Pedido.model_validate_json(raw)
        artifact = preparar(ArtifactStore(), args.tenant, pedido)
    except (ValueError, OSError, TimeoutError):
        sys.stderr.write("Confira o pedido, a competência e os PDFs disponíveis no escritório.\n")
        return 1
    sys.stdout.write(json.dumps({"estado": "revisao_local", "artefato": artifact.id, "sha256": artifact.sha256}) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
