from zipfile import ZipFile

import pytest
from defusedxml.common import DTDForbidden

from jurisync.core.word_to_pdf import WORD, freeze_docx, freeze_xml


@pytest.mark.parametrize(
    "xml",
    [
        b"<!DOCTYPE document><document/>",
        b'<!DOCTYPE document [<!ENTITY label "P1">]><document>&label;</document>',
    ],
    ids=["doctype", "internal-entity"],
)
def test_freeze_xml_rejects_dtd_before_resolving_entities(xml):
    with pytest.raises(DTDForbidden):
        freeze_xml(xml)


def test_freeze_docx_preserves_a_normal_document(tmp_path):
    source = tmp_path / "P1.docx"
    destination = tmp_path / "prepared.docx"
    parts = {
        "[Content_Types].xml": (
            b'<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            b'<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            b'<Override PartName="/word/document.xml" '
            b'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
            b"</Types>"
        ),
        "_rels/.rels": (
            b'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            b'<Relationship Id="rId1" Target="word/document.xml" '
            b'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument"/>'
            b"</Relationships>"
        ),
        "word/document.xml": (
            f'<w:document xmlns:w="{WORD}"><w:body><w:p><w:r><w:t>P1 &amp; P2</w:t></w:r></w:p></w:body></w:document>'
        ).encode(),
    }
    with ZipFile(source, "w") as docx:
        for name, data in parts.items():
            docx.writestr(name, data)

    assert freeze_docx(source, destination) == 0
    with ZipFile(destination) as docx:
        assert {name: docx.read(name) for name in docx.namelist()} == parts
