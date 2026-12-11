"""The merge fields of ADVBOX's document editor, by the record they come from.

The names are the editor's own (its placeholder menus) and the ``data-tag`` of ``POST /document/placeholders``: a
template holds a field as ``[[Name]]`` and the editor fills it from that record. Asking ADVBOX for the names needs a
real customer, lawsuit and user and answers with their data, so the list is kept here; a field ADVBOX adds later is
still merged (it is only reported as unknown when a template is written).
"""

import difflib

CUSTOMER = (
    "Primeiro nome do cliente",
    "Sobrenome do cliente",
    "Nome completo do cliente",
    "Qualificação do cliente",
    "CPF/CNPJ do cliente",
    "RG do cliente",
    "Tipo pessoa (PF/PJ)",
    "Idade do cliente",
    "Data de nascimento do cliente",
    "Data de nasc do cliente por extenso",
    "Estado civil do cliente",
    "Nacionalidade do cliente",
    "Sexo do cliente",
    "Profissão do cliente",
    "Celular do cliente",
    "Telefone do cliente",
    "E-mail do cliente",
    "Endereço do cliente",
    "Cidade do cliente",
    "UF do cliente",
    "País do cliente",
    "PIS do cliente",
    "CTPS do cliente",
    "CID do cliente",
    "Nome da mãe",
    "Anotações do cliente",
    "Nome do representante",
    "CPF/CNPJ do representante",
    "RG do representante",
    "Data de nascimento do representante",
    "Endereço do representante",
    "CEP do representante",
    "Cidade do representante",
    "UF do representante",
    "País do representante",
)
LAWSUIT = (
    "Número CNJ",
    "Número protocolo",
    "Processo originário",
    "Fatos e fundamentos",
    "Grupo de ação",
    "Tipo de ação",
    "Tribunal",
    "Vara",
    "Comarca",
    "Segmento do judiciário",
    "Número da pasta",
    "Data do requerimento",
    "Ano do ajuizamento",
    "Valor dos honorários",
    "Valor honorários por extenso",
    "Honorários",
    "Expectativa/valor da causa",
    "Expectativa/valor causa por extenso",
    "Contingenciamento",
    "Parte contrária",
    "Fase do processo",
    "Etapa do processo",
    "Responsável pelo processo",
    "Data do cadastro do processo",
    "Data do fechamento",
    "Data do trânsito em julgado",
    "Data do arquivamento",
    "Resultado do processo",
)
USER = (
    "Nome do usuário",
    "CPF do usuário",
    "RG do usuário",
    "OAB do usuário",
    "Cargo do usuário",
    "Celular do usuário",
    "Telefone do usuário",
)
BUSINESS = (
    "Razão Social",
    "Nome fantasia",
    "CPF/CNPJ do escritório",
    "Endereço do escritório",
    "Cidade do escritório",
    "UF do escritório",
    "Celular do escritório",
    "Telefone do escritório",
    "E-mail do escritório",
    "Site do escritório",
    "Gestores do escritório",
    "Outorgados",
    "Dia atual",
    "Mês atual",
    "Ano atual",
)
# The ``data`` value of ``POST /document/placeholders`` that answers each group.
GROUPS = {"customer": CUSTOMER, "lawsuit": LAWSUIT, "user": USER, "business": BUSINESS}
KNOWN = frozenset(name for names in GROUPS.values() for name in names)


def source_of(name):
    """The record (``customer``, ``lawsuit``, ``user`` or ``business``) a known field comes from, else None."""
    return next((source for source, names in GROUPS.items() if name in names), None)


def closest(name, limit=2):
    """The known fields nearest to a misspelled one (``Numero protocolo`` -> ``Número protocolo``)."""
    return difflib.get_close_matches(name, sorted(KNOWN), n=limit, cutoff=0.6)
