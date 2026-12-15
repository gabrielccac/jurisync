import hashlib
import json
from io import BytesIO
from zipfile import ZipFile

import pytest
from pydantic import ValidationError
from pypdf import PdfWriter

from jurisync.core.artifacts import ArtifactStore
from tools.prepare_packet import Pedido, preparar


def pdf(width):
    writer = PdfWriter()
    writer.add_blank_page(width=width, height=150)
    stream = BytesIO()
    writer.write(stream)
    stream.seek(0)
    return stream


@pytest.mark.parametrize(
    ("portal", "processo"), [("tjsp-esaj", "0000001-00.2026.8.26.0001"), ("stj", "2026/0000001-0")]
)
def test_packet_is_private_ordered_and_local(portal, processo, tmp_path):
    files = ArtifactStore(tmp_path / "artifacts")
    primary, other = [files.put("office", "privado.pdf", pdf(w)) for w in (100, 110)]
    data = {
        "portal": portal,
        "modalidade": "intermediaria",
        "tipo": "Petição",
        "competencia_esaj_confirmada": portal == "tjsp-esaj",
        "processo": processo,
        "documentos": [
            {"arquivo": primary.id, "tipo": "Petição", "principal": True},
            {"arquivo": other.id, "tipo": "Outros"},
        ],
    }
    pedido = Pedido.model_validate_json(json.dumps(data))
    with pytest.raises(FileNotFoundError):
        preparar(files, "other", pedido)
    packet = preparar(files, "office", pedido)
    with files.get("office", packet.id)[1] as stream, ZipFile(stream) as archive:
        assert archive.namelist() == ["001.pdf", "002.pdf", "manifesto.json"]
        raw = archive.read("manifesto.json")
        assert b"privado" not in raw and primary.id.encode() not in raw
        manifest = json.loads(raw)
        assert manifest["estado"] == "revisao_local" and manifest["processo"] == processo
        for item, source in zip(manifest["documentos"], (primary, other), strict=True):
            assert item["paginas"] == 1
            assert item["sha256"] == source.sha256 == hashlib.sha256(archive.read(item["arquivo"])).hexdigest()
    for change in [
        {"modalidade": "inicial"},
        {"processo": None},
        {"competencia_esaj_confirmada": portal == "stj"},
        {"enviar": True},
        {"processo": "0000001-00.2026.8.13.0001"},
    ]:
        with pytest.raises(ValidationError):
            Pedido.model_validate_json(json.dumps(data | change))
    data["documentos"][0]["tipo"] = "Petição Inicial"
    data.update(modalidade="inicial", processo=None)
    assert "Inicial" in Pedido.model_validate_json(json.dumps(data)).destino()
    data["documentos"][1]["arquivo"] = primary.id
    with pytest.raises(ValueError, match="duplicado"):
        preparar(files, "office", Pedido.model_validate_json(json.dumps(data)))
