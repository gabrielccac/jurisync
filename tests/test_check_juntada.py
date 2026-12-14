from unittest.mock import MagicMock

import pytest

from jurisync.core.errors import InputError
from jurisync.core.filing.juntada import JuntadaCatalog, JuntadaDocumentType
from jurisync.core.filing.models import JuntadaDocument, JuntadaRequest
from tools import check_juntada as cli


def request_for(portal, kind, document):
    return JuntadaRequest(
        portal=portal,
        processo="0000001-00.2026.8.24.0001",
        tipo=kind,
        documentos=(JuntadaDocument(arquivo="a" * 32, tipo=document, principal=True),),
    )


def test_jsf_check_closes_session_and_rejects_inconsistent_types(monkeypatch):
    session = MagicMock()
    login = MagicMock(return_value=session)
    monkeypatch.setattr(cli.pje_sessions, "fresh_login", login)
    with pytest.raises(InputError):
        cli.check(request_for("tjba-1g", "1", "2"))
    login.assert_not_called()
    monkeypatch.setattr(cli.pje, "open_editor", lambda *args: "editor")
    monkeypatch.setattr(cli.pje, "principal_types", lambda html: {"1": "Petição"})
    pdf = MagicMock()
    monkeypatch.setattr(cli.pje, "pdf_controls", pdf)
    assert cli.check(request_for("tjba-1g", "1", "1"))["tipos_anexos_conferidos"] is False
    pdf.assert_called_once_with(session, "tjba-1g", "editor", "1", "Petição")
    session.close.assert_called_once()


def test_eproc_rejects_type_outside_event_and_closes_session(monkeypatch):
    session = MagicMock()
    monkeypatch.setattr(cli.eproc_sessions, "fresh_login", lambda *args: (session, "panel", "url"))
    monkeypatch.setattr(cli.eproc, "open_editor", lambda *args: ("target", "form"))
    catalog = JuntadaCatalog({"52": "PETIÇÃO"}, {"1": JuntadaDocumentType("Petição")}, {})
    monkeypatch.setattr(cli.eproc, "petition_catalog", lambda *args: catalog)
    with pytest.raises(InputError):
        cli.check(request_for("tjsc-1g", "52", "2"))
    session.close.assert_called_once()


def test_eproc_checks_owner_without_returning_identity(monkeypatch):
    session = MagicMock()
    monkeypatch.setattr(cli.eproc_sessions, "fresh_login", lambda *args: (session, "panel", "url"))
    monkeypatch.setattr(cli.eproc, "open_editor", lambda *args: ("target", "form"))
    catalog = JuntadaCatalog({"52": "PETIÇÃO"}, {"13": JuntadaDocumentType("PETIÇÃO")}, {})
    monkeypatch.setattr(cli.eproc, "petition_catalog", lambda *args: catalog)
    check = MagicMock(return_value=("destination", "123"))
    monkeypatch.setattr(cli.eproc, "preparation_target", check)
    request = request_for("tjsc-1g", "52", "13")
    result = cli.check(request)
    check.assert_called_once_with(session, "tjsc-1g", "target", "form", request.processo)
    assert result == {"formulario": True, "tipos_disponiveis": 1, "tipos_anexos_conferidos": True}
    session.close.assert_called_once()
