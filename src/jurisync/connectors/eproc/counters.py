"""The lawyer panel's counters (eproc_list_counters): the ajax fieldsets and each instance's citações/intimações."""

import json
from typing import cast
from urllib.parse import urljoin

from jurisync import portals
from jurisync.connectors.eproc.client import fetch, session_context
from jurisync.connectors.eproc.parsers import parse_panel, parse_panel_counters

# The panel's counter fieldsets (``listar_painel_advogado``): a label for the fieldset and for each counter. A name
# missing here is shown as the portal sends it.
PANEL_COUNTERS = {
    "fldCitacaoIntimacaoAdvogado": (
        "Citações/Intimações",
        {
            "citacaoIntimacaoUrgente": "Pendentes urgentes",
            "citacaoIntimacao": "Pendentes",
            "citacaoIntimacaoAcordo": "Pendentes com proposta de acordo",
            "processoPrazoAberto": "Prazo aberto",
            "processoPrazoAbertoUrgente": "Prazo aberto urgente",
            "dias": "Dias considerados no decurso de prazo",
            "decurso": "Decurso de prazo",
            "intimacaoPauta": "Intimações de pauta",
        },
    ),
    "fldAudiencia": (
        "Audiências",
        {
            "audienciaFutura": "Futuras",
            "audienciaRealizada": "Realizadas",
            "audienciaNaoRealizada": "Não realizadas",
            "audienciaFuturaConciliacao": "Conciliação: futuras",
            "audienciaRealizadaConciliacao": "Conciliação: realizadas",
            "audienciaNaoRealizadaConciliacao": "Conciliação: não realizadas",
        },
    ),
    "fldPericia": ("Perícias", {"periciaFutura": "Futuras"}),
    "fldConciliacoes": (
        "Conciliações",
        {
            "fcCriados": "Criadas",
            "fcAbertos": "Abertas",
            "fcAcordos": "Acordos",
            "fcRecusas": "Recusas",
            "fcDecursos": "Decursos",
            "fcMensagem": "Mensagens não respondidas",
            "fcPropostas": "Propostas",
        },
    ),
    "fldDepositosJudiciais": ("Depósitos judiciais", {"depositosJudiciaisComSaldo": "Com saldo"}),
    "fldPeticoesIniciaisPreparadas": (
        "Petições iniciais preparadas",
        {
            "peticoesIniciaisPreparadas": "Preparadas",
            "peticoesIniciaisJaPreparadas": "Já preparadas",
            "peticoesIniciaisPreparadasEscritorio": "Preparadas pelo escritório",
            "peticoesIniciaisJaPreparadasEscritorio": "Já preparadas pelo escritório",
        },
    ),
    "fldMovimentacoesPendentesCriadas": (
        "Movimentações pendentes",
        {
            "movimentacoesPendentesCriadas": "Criadas",
            "movimentacoesPreparadasCriadasEscritorio": "Preparadas pelo escritório",
        },
    ),
    "fldRecursosTribunal": ("Recursos ao tribunal", {"agravo": "Agravos"}),
    "fldSubstabelecimento": (
        "Substabelecimentos",
        {"substabelecimentosRecebidos": "Recebidos", "substabelecimentosEfetuados": "Efetuados"},
    ),
    "fldPeticoesSiapro": (
        "Petições Siapro",
        {
            "peticoesSiaproPendentes": "Pendentes",
            "peticoesSiaproJuntadas": "Juntadas",
            "peticoesSiaproCanceladas": "Canceladas",
        },
    ),
}
# The citações/intimações counters of one instance (``retornar_citacao_intimacao_estado``), named as the queues of
# eproc_list_intimacoes.
INSTANCE_COUNTERS = {
    "numCitacaoIntimacaoPendente": "pending",
    "numCitacaoIntimacaoPendenteUrgente": "pending_urgent",
    "numCitacaoIntimacaoPendenteAcordo": "pending_agreement",
    "numCitacaoArt334Pendente": "art334",
    "numCitacaoIntimacaoAberto": "open_deadlines",
    "numCitacaoIntimacaoAbertoUrgente": "urgent",
    "numDecursoPrazo": "expired_deadline",
    "numCitacaoIntimacaoPauta": "hearing_notice",
    "dias": "expiredDeadlineDays",
}


def read_counters(*, session=None, panel_html=None, panel_url=None, portal):
    """The panel's counters: every fieldset the panel fills by ajax, and the citações/intimações counters of each
    instance tab. A fieldset or instance the portal fails to answer is reported in its own entry; the others stand."""
    portal = portals.eproc(portal).key
    with session_context(session, panel_html, panel_url, portal=portal) as (session, panel_html, panel_url):
        base_url = portals.eproc(portal).base_url
        panel = parse_panel(panel_html, base_url)
        diagnostics = []
        fieldsets = []
        endpoint = panel.get("countersEndpoint")
        if endpoint is None:
            diagnostics.append("panel_counters_unavailable")
        else:
            url = urljoin(panel_url or base_url, endpoint)
            fieldsets = [_fieldset(session, url, name, portal=portal) for name in panel["counterFieldsets"]]
        instances = [_instance(session, entry, panel_url or base_url, portal=portal) for entry in panel["instances"]]
        instances.sort(key=lambda entry: not entry["current"])
        return {
            "success": bool(fieldsets or instances),
            "source": "eproc",
            "portal": portal,
            "panel": fieldsets,
            "instances": instances,
            "dueToday": panel.get("dueTodayCount"),
            "diagnostics": diagnostics,
        }


def _ajax(session, url, *, portal, data=None):
    """One panel ajax read; the body, or None when the portal answered an error. A login page expires the session."""
    body, error = fetch(session, "POST" if data is not None else "GET", url, data=data, ajax=True, portal=portal)
    return None if error else body


def _fieldset(session, url, name, *, portal):
    label, names = PANEL_COUNTERS.get(name, (name, {}))
    body = _ajax(session, url, portal=portal, data={"idFieldset": name, "exibePauta": "1"})
    values = parse_panel_counters(body) if body is not None else None
    if values is None:
        return {"fieldset": name, "label": label, "counters": [], "error": "the portal did not answer this fieldset"}
    return {
        "fieldset": name,
        "label": label,
        "counters": [{"key": key, "label": names.get(key, key), "count": value} for key, value in values.items()],
    }


def _instance(session, entry, base, *, portal):
    found = {"instance": entry["instance"], "label": entry["label"] or entry["instance"], "current": entry["current"]}
    body = _ajax(session, urljoin(base, entry["url"]), portal=portal)
    try:
        results = (json.loads(cast(str, body)).get("usuarios") or [{}])[0].get("resultados") or {}
    except (TypeError, ValueError, AttributeError, IndexError):
        return {**found, "counters": {}, "error": "the portal did not answer this instance"}
    counters = {}
    for key, name in INSTANCE_COUNTERS.items():
        value = str(results.get(key, ""))
        if value.isdigit():
            counters[name] = int(value)
    return {**found, "counters": counters}
