"""Confira a disponibilidade da juntada sem gravar documentos. Leia o pedido JSON pela entrada padrão."""

import argparse
import json
import logging
import os
import sys
from contextlib import closing, redirect_stderr, redirect_stdout

from jurisync.connectors.eproc import client
from jurisync.connectors.eproc.filing import juntada as eproc
from jurisync.connectors.eproc.server import sessions as eproc_sessions
from jurisync.connectors.pje.filing import juntada as pje
from jurisync.connectors.pje.filing.run import new_login
from jurisync.connectors.pje.server import sessions as pje_sessions
from jurisync.core.errors import InputError, describe
from jurisync.core.filing.models import JuntadaRequest
from jurisync.hosted import access
from jurisync.hosted.cli import open_store, open_vault, require_existing


def check(request: JuntadaRequest) -> dict[str, object]:
    portal = request.portal
    if portal in {"tjsc-1g", "tjsc-2g"}:
        if request.tipo != "52":
            raise InputError("Selecione o evento PETIÇÃO.")
        session, panel, url = eproc_sessions.fresh_login(portal, client.authenticate)
        with closing(session):
            target, html = eproc.open_editor(session, panel, url, portal, request.processo)
            catalog = eproc.petition_catalog(session, portal, target, html)
            catalog.validate(request)
            eproc.preparation_target(session, portal, target, html, request.processo)
            return {
                "formulario": True,
                "tipos_disponiveis": len(catalog.principal_types),
                "tipos_anexos_conferidos": True,
            }

    if portal not in pje.SUPPORTED | {"tjdft-1g"}:
        raise InputError("Portal sem conferência de juntada.")
    principal = next(doc for doc in request.documentos if doc.principal)
    if request.tipo != principal.tipo or any(doc.sigilo is not None for doc in request.documentos):
        raise InputError("Use o tipo do PDF principal e omita o sigilo.")
    with closing(pje_sessions.fresh_login(portal, new_login)) as session:
        html = pje.open_editor(session, portal, request.processo)
        catalog_pje = pje.principal_types(html)
        if request.tipo not in catalog_pje:
            raise InputError("Tipo não encontrado na lista de documentos do PJe.")
        pje.pdf_controls(session, portal, html, request.tipo, catalog_pje[request.tipo])
        return {"formulario": True, "tipos_disponiveis": len(catalog_pje), "tipos_anexos_conferidos": False}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tenant")
    tenant = parser.parse_args().tenant
    logging.disable(sys.maxsize)
    with open(os.devnull, "w", encoding="utf-8") as sink, redirect_stdout(sink), redirect_stderr(sink):
        try:
            request = JuntadaRequest.model_validate_json(sys.stdin.buffer.read())
            store, vault = open_store(), open_vault()
            office = require_existing(store, tenant)
            values, files = vault.get(tenant)
            with access.stored_refusals(store, vault), access.tenant_scope(office, values, files):
                result = check(request)
        except Exception as error:  # noqa: BLE001 - não registrar a entrada nem a resposta do portal
            problem = describe(error)
            result = {"formulario": False, "codigo": problem.code if problem else "unexpected"}
    sys.stdout.write(json.dumps(result, ensure_ascii=True) + "\n")
    if not result["formulario"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
