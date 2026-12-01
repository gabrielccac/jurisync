"""PJe-KZ lawyer panel reads (``kz``): PJe Push ("Minhas assinaturas"), the panel counters, the expediente inbox
and the acervo."""

from jurisync.connectors.pje.kz import API, FILTERS, MEUS_EXPEDIENTES, PAGE_SIZE, Api, _date, _text
from jurisync.connectors.pje.kz_search import read_expedientes
from jurisync.connectors.pje.parsers import parse_process_number
from jurisync.core.session_pool import SessionExpired

# -- push ----------------------------------------------------------------------

PUSH_PAGE_SIZE = 50
MAX_PUSH_PAGES = 100


def read_push(session, portal, *, needed=None, start=None):
    """The processes registered in PJe Push ("Minhas assinaturas"), from ``/push`` with ``PROCESSOS_CADASTRADOS``.

    The legacy ``Push/listView.seam`` page of these portals is an empty shell of the old JSF app; the Angular
    "Push" route reads this endpoint. The "related" processes tab (``PROCESSOS_RELACIONADOS``) is not registrations
    and is not returned. ``needed`` stops the paging once that many rows are read (the caller wants one window of
    the list); ``results_count`` is still the total the portal reports. ``start`` is an earlier result of this
    function: its rows are kept and the paging continues after its last page. At most ``MAX_PUSH_PAGES`` pages are
    read per call.
    """
    api = Api(session, portal)
    items, total, pages, page = [], 0, 1, 1
    if start:
        items, total = list(start["items"]), start["results_count"]
        pages, page = start["total_pages"] or 0, (start["current_page"] or 0) + 1
    first = page
    while page <= pages and page - first < MAX_PUSH_PAGES and (needed is None or len(items) < needed):
        data = api.json(
            "/push",
            {
                "pagina": page,
                "tamanhoPagina": PUSH_PAGE_SIZE,
                "ordenacaoColuna": "dataInclusao",
                "ordenacaoAscendente": "false",
                "tipoConsulta": "PROCESSOS_CADASTRADOS",
                "filtroProcessoPessoaParte": "false",
            },
            label="PJe Push list",
        )
        pages = data.get("qtdPaginas") or 0
        total = data.get("totalRegistros") or 0
        for item in data.get("resultado") or []:
            items.append(
                {
                    "process_number": item.get("numeroProcesso"),
                    "registered_at": _date(item.get("dataInclusao")),
                    "alternate_email": None,
                    "observation": None,
                    "process_id": item.get("idProcesso"),
                }
            )
        page += 1
    complete = len(items) >= total
    pagination = {
        "results_count": total,
        "current_page": min(page - 1, pages) or None,
        "total_pages": pages or None,
        "has_next_page": not complete,
        "complete": complete,
    }
    return {
        "success": True,
        "portal": portal,
        "push_url": f"https://{api.config.host}{API}/push",
        "pagination": pagination,
        **pagination,
        "rows_returned": len(items),
        "items": items,
        "content_note": "This page lists watched processes, not the individual movement email text.",
    }


def read_counters(session, portal, *, tree=False, bucket=None):
    """The panel's buckets with counts; ``tree`` lists the bodies of every non-empty bucket, ``bucket`` of one."""
    api = Api(session, portal)
    buckets = api.buckets()
    result = {
        "success": True,
        "portal": portal,
        "panel_url": f"{api.origin}/pjekz/painel/usuario-externo",
        "buckets": buckets,
        "notifications": [],
    }
    only = _select_bucket(buckets, bucket) if bucket is not None else None
    if tree or only is not None:
        for item in buckets:
            if not item["count"] or (only is not None and item is not only):
                continue
            params = {"idPainelAdvogadoEnum": item["index"], "tipoPainelAdvogado": item["index"]}
            bodies = api.json(f"/paineladvogado/{api.user}/orgaojulgadores", params, label="PJe panel bodies")
            item["regions"] = [
                {
                    "path": [item["label"], _text(body.get("descricaoJurisdicao")), _text(body["descricao"])],
                    "count": None,
                    "kind": "Órgão julgador",
                    "inbox": True,
                }
                for body in bodies
            ]
    return result


def parse_row(item):
    """One panel row as an inbox row. ``dataCienciaParte`` empty means the ciência is still pending."""
    notice = _date(item.get("dataCienciaParte"))
    return {
        "expedienteId": str(item["idProcessoParteExpediente"]) if item.get("idProcessoParteExpediente") else None,
        "tipo": None,
        "parte": None,
        "meio": None,
        "expedidoEm": _date(item.get("dataCriacaoExpediente")),
        "ciencia": {"por": None, "em": notice} if notice else None,
        "cienciaPendente": bool(item.get("idProcessoParteExpediente")) and not notice,
        "prazoDias": None,
        "semPrazo": item.get("dataPrazoLegalParte") is None,
        "tipoPrazo": None,
        "limite": _date(item.get("dataPrazoLegalParte")),
        "limiteTipo": "manifestação" if item.get("dataPrazoLegalParte") else None,
        "processNumber": item.get("numeroProcesso"),
        "classe": item.get("classeJudicial"),
        "processId": str(item["id"]) if item.get("id") is not None else None,
        "documentId": str(item["idDocumento"]) if item.get("idDocumento") else None,
        "orgaoJulgador": _text(item.get("descricaoOrgaoJulgadorColegiado") or item.get("descricaoOrgaoJulgador")),
        "resumo": None,
        "ultimoMovimento": None,
        # pendenteResposta is false also on a row whose ciência is pending and that asks no answer (TRT3, 30/11/2026):
        # only a row whose ciência is given can have been answered.
        "respondido": bool(notice) and item.get("pendenteResposta") is False,
        "prazoVencido": item.get("prazoVencido"),
    }


def _select_bucket(buckets, wanted):
    """The bucket with this id or label text; no bucket given means Meus Expedientes.

    The ids are the panel's own (``idAgrupamentoProcessoTarefa``), not positions: an id the panel does not have,
    "0" included, is an error that lists the valid ones instead of a guess at what was meant.
    """
    wanted = MEUS_EXPEDIENTES if wanted is None else wanted
    for bucket in buckets:
        if str(wanted).isdigit() and bucket["index"] == int(wanted):
            return bucket
        if not str(wanted).isdigit() and str(wanted).casefold() in bucket["label"].casefold():
            return bucket
    valid = ", ".join(f"{bucket['index']} ({bucket['label']})" for bucket in buckets)
    raise ValueError(f"PJe panel has no bucket {wanted!r}; valid buckets on this portal: {valid}")


def _keep(row, filters):
    if filters.get("expedienteId") and row["expedienteId"] != str(filters["expedienteId"]):
        return False
    if filters.get("classe") and filters["classe"].casefold() not in (row["classe"] or "").casefold():
        return False
    day = row["expedidoEm"]
    if filters.get("from") and (not day or day < filters["from"]):
        return False
    return not (filters.get("to") and (not day or day > filters["to"]))


def read_inbox(session, portal, *, bucket=None, regions=None, filters=None, max_pages=25):
    """Rows of a bucket, grouped by órgão julgador (one inbox each), all pages up to ``max_pages``."""
    filters = filters or {}
    unknown = set(filters) - FILTERS
    if unknown:
        raise ValueError(f"unknown inbox filter(s): {sorted(unknown)}")
    api = Api(session, portal)
    buckets = api.buckets()
    selected = _select_bucket(buckets, bucket)
    brief = dict(selected)
    if not selected["count"]:
        return {"success": True, "portal": portal, "bucket": brief, "inboxes": [], "complete": True}
    params = {
        "idPainelAdvogadoEnum": selected["index"],
        "tipoPainelAdvogado": selected["index"],
        "tamanhoPagina": PAGE_SIZE,
    }
    if filters.get("processNumber"):
        parse_process_number(filters["processNumber"])
        params["numeroProcesso"] = filters["processNumber"]
    rows, total, pages = [], 0, 1
    page = 1
    while page <= min(pages, max_pages):
        data = api.json(f"/paineladvogado/{api.user}/processos", {**params, "pagina": page}, label="PJe panel list")
        pages = data.get("qtdPaginas") or 0
        total = data.get("totalRegistros") or 0
        rows.extend(parse_row(item) for item in data.get("resultado") or [])
        page += 1
    complete = len(rows) >= total
    groups, kept = {}, []
    for row in rows:
        path = [selected["label"], row["orgaoJulgador"]]
        if regions and not any(r.casefold() in " / ".join(path).casefold() for r in regions):
            continue
        # Every filter reads what the panel list itself carries, so rows are dropped before the per-process reads.
        if _keep(row, filters):
            groups.setdefault(row["orgaoJulgador"], []).append(row)
            kept.append(row)
    _enrich_rows(api, kept)
    inboxes = [
        {
            "path": [selected["label"], name],
            "total": len(items),
            "pages": pages,
            "returned": len(items),
            "complete": complete,
            "changedWhileReading": False,
            "rows": items,
        }
        for name, items in groups.items()
    ]
    known = not regions and not set(filters) - {"processNumber"}
    return {
        "success": True,
        "portal": portal,
        "bucket": brief,
        "inboxes": inboxes,
        "total": total if known else None,
        "complete": complete,
    }


ACERVO_BUCKETS = ("acervo", "arquivad")


def _parties(item):
    """ "AUTHOR X DEFENDANT" as the panel shows it, with "e outros" when a side has more than one party."""
    sides = []
    for name, count in (("nomeParteAutora", "qtdeParteAutora"), ("nomeParteRe", "qtdeParteRe")):
        if item.get(name):
            sides.append(_text(item[name]) + (" e outros" if (item.get(count) or 1) > 1 else ""))
    return " X ".join(sides) or None


def read_acervo(session, portal, *, regions=None, max_pages=25):
    """The lawyer's processes from the panel's Acervo Geral and Arquivados buckets, all pages up to ``max_pages``.

    The same panel list as the expediente buckets: number, class, parties, órgão julgador and the filing and archiving
    dates; it shows no last movement.
    """
    api = Api(session, portal)
    buckets = api.buckets()
    selected = [b for b in buckets if any(word in b["label"].casefold() for word in ACERVO_BUCKETS)]
    if not selected:
        raise ValueError(f"PJe panel has no Acervo bucket; buckets on this portal: {[b['label'] for b in buckets]}")
    jurisdictions, items = [], {}
    for bucket in selected:
        params = {"idPainelAdvogadoEnum": bucket["index"], "tipoPainelAdvogado": bucket["index"]}
        rows, total, pages, page = 0, bucket["count"] or 0, 1, 1
        while bucket["count"] and page <= min(pages, max_pages):
            data = api.json(
                f"/paineladvogado/{api.user}/processos",
                {**params, "tamanhoPagina": PAGE_SIZE, "pagina": page},
                label="PJe panel list",
            )
            pages, total = data.get("qtdPaginas") or 0, data.get("totalRegistros") or 0
            for item in data.get("resultado") or []:
                row = parse_row(item)
                rows += 1
                if regions and not any(t.casefold() in (row["orgaoJulgador"] or "").casefold() for t in regions):
                    continue
                items.setdefault(
                    row["processId"] or row["processNumber"],
                    {
                        "processNumber": row["processNumber"],
                        "processId": row["processId"],
                        "classe": row["classe"],
                        "partes": _parties(item),
                        "orgaoJulgador": row["orgaoJulgador"],
                        "distribuidoEm": _date(item.get("dataAutuacao")),
                        "arquivadoEm": _date(item.get("dataArquivamento")),
                        "jurisdicao": row["orgaoJulgador"],
                        "caixa": bucket["label"],
                    },
                )
            page += 1
        jurisdictions.append(
            {"label": bucket["label"], "count": bucket["count"], "pages": pages, "complete": rows >= total}
        )
    return {
        "success": True,
        "portal": portal,
        "source": "acervo",
        "jurisdictions": jurisdictions,
        "total": sum(b["count"] or 0 for b in selected),
        "returned": len(items),
        "items": list(items.values()),
        "complete": all(j["complete"] for j in jurisdictions),
    }


ROW_DETAILS = ("tipo", "parte", "meio", "prazoDias", "semPrazo", "tipoPrazo")


def _enrich_rows(api, rows):
    """Fill type, recipient, medium and days of panel rows from their process' expedientes (one GET per process).

    The panel list carries none of these; the process' expedientes list does. A failed read leaves the rows as they
    were and marks them with ``detalhesIndisponiveis``.
    """
    by_process = {}
    for row in rows:
        if row.get("expedienteId") and row.get("processId"):
            by_process.setdefault(row["processId"], []).append(row)
    for process_id, items in by_process.items():
        try:
            expedientes, _ = read_expedientes(api, process_id)
        except SessionExpired:
            raise
        except RuntimeError:
            for row in items:
                row["detalhesIndisponiveis"] = True
            continue
        found = {item["expedienteId"]: item for item in expedientes}
        for row in items:
            detail = found.get(row["expedienteId"])
            if detail is None:
                row["detalhesIndisponiveis"] = True
                continue
            row.update({key: detail[key] for key in ROW_DETAILS})
            if row.get("ciencia") and detail.get("ciencia"):
                row["ciencia"] = {**row["ciencia"], "por": detail["ciencia"]["por"]}  # the panel row names no one
