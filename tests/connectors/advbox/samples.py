"""Fictional ADVBOX pages shaped like the real ones (structure read from the live app; every value is invented)."""

CUSTOMER_ID = "900001"
LAWSUIT_ID = "800001"
TRANSACTION_ID = "700001"
CPF = "123.456.789-09"  # the fictitious CPF the fixture-leak test accepts


def customer_form(customer_id=CUSTOMER_ID, *, name="MARIA FICTICIA", cpf=CPF, notes="Cadastro de teste", extra=""):
    """``GET /customers/<id>/edit`` (or ``/customers/create`` with ``customer_id=None``)."""
    action = (
        f"https://app.example.test/customers/{customer_id}" if customer_id else "https://app.example.test/customers"
    )
    method = '<input name="_method" type="hidden" value="PUT">' if customer_id else ""
    details = '<p class="details">Cadastrado em 09/12/2026 17:12</p>' if customer_id else ""
    return f"""
<div class="popup-content"><form method="POST" action="{action}" accept-charset="UTF-8" class="customer-data">
{method}<input name="_token" type="hidden" value="tok-form">
<input data-name="{customer_id}" class="profile-image customer" accept="image/*" id="file" name="image" type="file">
<input name="send_photo" type="hidden">
<h1 class="customer_name"><span>{name}</span></h1>{details}
<input class="identification" name="identification" type="text" value="{cpf if customer_id else ""}">
<input class="name" maxlength="120" name="name" type="text" value="{name if customer_id else ""}">
<select name="customers_origins_id"><option value="">Selecione</option><option value="11">INDICACAO</option>
<option value="22"{' selected="selected"' if customer_id else ""}>CLIENTE ESCRITORIO</option></select>
<textarea class="autosize" name="notes">{notes if customer_id else ""}</textarea>
<ul class="toggle-radio"><li><input checked="checked" name="type" type="radio" value="1"></li>
<li><input name="type" type="radio" value="2"></li></ul>
<select id="countries" class="countries no-trigger" data-default="BRASIL" name="country"></select>
<input maxlength="40" name="document" type="text">
<input class="date" name="birthdate" type="text" value="{"02/01/1990" if customer_id else ""}">
<select name="maritalstatus_id"><option value="" selected="selected">Selecione</option><option value="1">CASADO(A)</option>
<option value="2"{' selected="selected"' if customer_id else ""}>SOLTEIRO(A)</option></select>
<input maxlength="100" name="occupation" type="text" value="{"ADVOGADA" if customer_id else ""}">
<select name="gender"><option value=""></option><option value="F"{' selected="selected"' if customer_id else ""}>Feminino</option>
<option value="M">Masculino</option></select>
<input name="nationality" type="text"><input class="mobile" name="cellphone" type="text">
<input class="mobile" name="phone" type="text"><input maxlength="80" name="email" type="text">
<input class="postal_code" name="postalcode" type="text">
<select id="customer-state-fake" name="state-fake"></select>
<select id="customer-city-fake" name="city-fake"><option value="" selected="selected"></option></select>
<input name="state" type="text" value="SP"><input name="city" type="text" value="SAO PAULO">
<input name="street" type="text" value="RUA EXEMPLO, 1"><input name="region" type="text">
<input name="number_pis" type="text"><input name="number_ctps" type="text"><input name="number_cid" type="text">
<input name="mother" type="text">
<input type="checkbox" name="representative" value="1">
<input name="rep_name" type="text"><input name="rep_identification" type="text"><input name="rep_document" type="text">
<input name="rep_birthdate" type="text">
<select class="countries" name="rep_country"></select><select name="rep_state-fake"></select>
<input name="rep_state" type="text"><input name="rep_city" type="text"><input name="rep_street" type="text">
<input name="rep_region" type="text"><input name="rep_postalcode" type="text">
{extra}<input type="submit" style="display: none;"></form></div>
"""


def customer_lawsuits(
    rows=((LAWSUIT_ID, "Previdenciário", "MARIA FICTICIA", "0000001-00.2026.8.17.0001", "9 dez 2026"),),
):
    """``GET /search/lawsuits/<customerId>``: the app's own table rows."""
    head = (
        '<tr class="search-lawsuits sub-header"><td>&nbsp;</td><td>Tipo de ação</td><td>Pessoas envolvidas</td>'
        '<td>Número do processo</td><td colspan="2">Data</td></tr>'
    )
    body = "".join(
        f"""<tr class="search-lawsuits"><td>&nbsp;</td>
<td><a href="lawsuits/{lid}/edit" title="Ver" class="link popup">{kind}</a></td>
<td><a href="customers/{CUSTOMER_ID}/edit" class="link popup">{parties}</a></td>
<td><a href="lawsuits/{lid}/edit" class="link popup">{number}</a></td>
<td colspan="2">{when}<div class="buttons-list"><ul><li><a href="lawsuits/{lid}/edit" class="icon popup">x</a></li></ul></div></td></tr>"""
        for lid, kind, parties, number, when in rows
    )
    return head + body + '<tr class="search-lawsuits last"><td colspan="100%" align="center">&nbsp;</td></tr>'


NO_LAWSUITS = (
    '<tr class="search-lawsuits"><td colspan="6" align="center">Não encontramos nenhum processo desta pessoa.</td></tr>'
)


def lawsuit_form(
    lawsuit_id=LAWSUIT_ID,
    *,
    folder="PASTA FICTICIA",
    notes="Processo de teste",
    fees="1.500,00",
    stage="1",
    sub_stage="7090",
    group="98378",
    action_type="215158",
    complete=True,
):
    """``GET /lawsuits/<id>/edit`` (``lawsuit_id=None``: the create form). ``complete=False`` is the view-only form
    the app gives a user who cannot edit the lawsuit (no group, type, responsible or stage fields)."""
    action = f"https://app.example.test/lawsuits/{lawsuit_id}" if lawsuit_id else "https://app.example.test/lawsuits"
    method = '<input name="_method" type="hidden" value="PUT">' if lawsuit_id else ""

    def pick(value, current):
        return ' selected="selected"' if value == current else ""

    classification = (
        f"""<select name="groups_id"><option value="">Selecione</option><option value="98377"{pick("98377", group)}>CIVEL</option>
<option value="98378"{pick("98378", group)}>ESCRITORIO</option></select>
<select name="type_lawsuits_id"><option value=""></option><option value="215158"{pick("215158", action_type)}>INTERNO</option>
<option value="1775113">FINANCEIRO</option></select>"""
        if complete
        else ""
    )
    staging = (
        f"""<select name="users_id"><option value="216759"{pick("216759", "216759")}>CONTROLADORIA</option>
<option value="45284">ADVOGADO FICTICIO</option></select>
<select name="steps_id"><option value=""></option><option value="1"{pick("1", stage)}>Negociação</option>
<option value="3"{pick("3", stage)}>Judicial</option></select>
<select name="stages_id"><option value=""></option><option value="7090"{pick("7090", sub_stage)}>1 - ATENDIMENTO</option>
<option value="7091"{pick("7091", sub_stage)}>2 - ANALISE</option></select>"""
        if complete
        else ""
    )
    customers = f'<option value="{CUSTOMER_ID}" selected="selected">MARIA FICTICIA</option>' if lawsuit_id else ""
    return f"""
<form method="POST" action="{action}" accept-charset="UTF-8" class="lawsuit-data">{method}
<input name="_token" type="hidden" value="tok-form">
<h1 class="no-margin">TESTE</h1>
<select class="autocomplete" name="customer"><option value="" selected="selected">Selecione</option></select>
<select name="customer_type"><option value="1" selected="selected">Cliente</option><option value="3">Contrária</option></select>
<select multiple name="customer_list[]">{customers}</select>
<select multiple name="contrary_list[]"></select>
<textarea name="notes">{notes if lawsuit_id else ""}</textarea>
{classification}
<input class="process_cnj" data-current="" name="process_number" type="text">
<input name="process_number_original" type="hidden" value="">
<input name="year" type="text"><input name="judiciary" type="text"><input name="county" type="text">
<input name="stick" type="text">
<select name="courts_id"><option value="" selected="selected"></option><option value="38">TRF5</option></select>
<select name="systems_id"><option value="" selected="selected"></option><option value="7">APOLO</option></select>
<input maxlength="60" name="protocol_number" type="text" value="PROTO-0001">
<input name="originating_process" type="text">
<input maxlength="30" name="folder" type="text" value="{folder}">
<input class="date" name="date" type="text" value="10/12/2026">
<input class="money" name="fees_expec" type="text" value="{fees}">
<input class="money" name="fees_money" type="text" value="0,00">
<input name="fees_percentage" type="text">
<select name="contingency"><option value="" selected="selected"></option>
<option value="POSSÍVEL/TALVEZ">POSSÍVEL/TALVEZ</option></select>
<select multiple name="account_list[]"><option value="77478">PARCEIRO FICTICIO</option></select>
<input class="date" name="registration" type="text" value="09/12/2026">
<input class="date" name="status_closure" type="text"><input class="date" name="exit_production" type="text">
<input class="date" name="exit_execution" type="text">
<select name="status_result"><option value="" selected="selected"></option><option value="1">Processo ganho</option></select>
{staging}
<input type="submit" style="display: none;"></form>
<form method="POST" action="https://app.example.test/file/search" class="file-manager-search"></form>
"""


MOVEMENTS_HTML = """
<li class="movement hiddens"><div class="movement-title"><p>Juntada de petição fictícia <span class="time"><i class="material-icons">schedule</i> 03.12.2026</span></p></div></li>
<li class="movement hiddens"><div class="movement-title manual"><p>Reunião com o cliente (texto digitado) <span class="time"><i class="material-icons">schedule</i> 30.12.2026</span></p>
<a href="movements/3300001" class="post-buttons-item delete-movement" title="Excluir andamento"><i class="material-icons">delete</i></a></div></li>
"""

HISTORY_HTML = """
<div class="response">
<li class="progress stage hidden  active 1f1e5bb34e84a7e170e75c465b222914 78708">
  <div class="post-title"><p>Mudança de fase</p></div>
  <div class="post-comments"><p>Fase alterada para <strong>Judicial</strong>.</p></div>
  <p class="post-time">05/12/2026 10:30</p>
  <div class="post-users"><div class="icon" title="Controladoria"><img src="https://x.test/profiles/78708.jpg" /></div></div>
</li>
<li id="177000001" class="progress hidden active 92b5b18a38de192dbb388430c8a4af99 132063 completed">
  <div class="post-title"><p
        >
      ABRIR INTIMAÇÃO
    </p><p class="post-time" title="Data do compromisso">
      01/12/2026
    </p><div class="post-buttons"><a href="posts/177000001/edit" class="post-buttons-item show-event">x</a></div></div>
  <div class="post-comments"><p>
        Tarefa fictícia concluída.
  </p></div>
  <p class="post-time" title="Data de criação da tarefa">28/11/2026 09:00</p>
  <div class="post-users"><div class="icon" title="Ana Responsavel: Concluiu em 02/12/2026 09:10"><img src="https://x.test/profiles/132063.jpg" /></div></div>
</li>
<li id="177000002" class="progress hidden active aaaa 132063">
  <div class="post-title"><p>LIGAR PARA CLIENTE</p><p class="post-time" title="Data do compromisso">20/12/2026</p>
  <div class="post-buttons"><a href="posts/177000002/edit" class="post-buttons-item">x</a></div></div>
  <div class="post-comments"><p>Pendente.</p></div>
  <p class="post-time" title="Data de criação da tarefa">28/11/2026 09:05</p>
  <div class="post-users"><div class="icon" title="Ana Responsavel"><img src="https://x.test/profiles/132063.jpg" /></div></div>
</li>
<li id="177000003" class="progress hidden link deleted"><div class="post-title"><p>TAREFA APAGADA</p></div>
  <p class="post-time">01/11/2026 08:00</p></li>
<li class="publication hidden">
  <div class="post-title"><p
       >
      TRF5 - 1ª Turma Recursal
    </p><div class="post-buttons"><a href="posts/177000009/edit" class="post-buttons-item">x</a></div></div>
  <p class="post-publication">Data de envio: 03/12/2026<br />Prazo: 5 dias<br /></p>
  <div class="post-comments publication">Teor da intimação fictícia <BR />
Processo: 0000001-00.2026.8.17.0001 <BR />
<B>Parte</B>: Maria Ficticia (123.456.789-09)<BR />Fim.</div>
  <p class="post-time">03/12/2026 14:20</p>
  <div class="post-users"><div class="icon" title="Ana Responsavel"></div></div>
</li>
<li class="transaction hidden green"><div class="post-title"><p>Honorários</p>
<a href="transactions/700001/edit" class="x">x</a></div><p class="post-time">10/12/2026</p></li>
<li class="progress registered hidden 78708"><div class="post-title"><p>Processo cadastrado</p></div>
  <p class="post-time">01/11/2026 08:00</p><div class="post-users"><div class="icon" title="Controladoria"></div></div></li>
<li class="no_rows movement hidden"><div class="warning-content"><p class="warning">Nenhum andamento</p></div></li>
<li class="progress more hidden"><a href="x">Mostrar todas</a></li>
</div>
"""


def settings_payload(rows, total=None):
    return {"data": rows, "iTotalRecords": len(rows), "iTotalDisplayRecords": total if total is not None else len(rows)}


USER_ROW = [
    '<a href="users/137077/edit" class="link popup click-row">USUARIA FICTICIA <img src="x/profiles/137077.jpg"></a>',
    "Administrador",
    "N/A",
    '<a href="javascript: void(0);" class="block toggle on high" title="x">&nbsp;</a>',
    '<a href="javascript: void(0);" class="block toggle" title="x">&nbsp;</a>',
    '19/08/2024<div class="buttons-list"><ul><li>x</li></ul></div>',
]

TRANSACTION_FORM = """
<form method="POST" action="https://app.example.test/transactions/700001" accept-charset="UTF-8" class="transaction-data">
<input name="_method" type="hidden" value="PUT"><input name="_token" type="hidden" value="tok-form">
<p class="details">Registrado por Controladoria</p>
<select name="type"><option value=""></option><option value="1" selected="selected">DESPESA</option><option value="2">RECEITA</option></select>
<select name="debit_account_transfer"><option value="" selected="selected"></option><option value="1343">DINHEIRO</option></select>
<select name="debit_account"><option value="60866" data-creditcard="false" data-cycle="" data-due="" data-asaas="true">ASAAS</option>
<option value="1343" selected="selected" data-creditcard="false" data-cycle="" data-due="" data-asaas="false">DINHEIRO</option>
<option value="5005" data-creditcard="true" data-cycle="5" data-due="10" data-asaas="false">CARTAO</option></select>
<select name="cost_centers_id"><option value="">Selecione</option><option value="59253" selected="selected">ADMINISTRATIVO</option></select>
<select name="sectors_id"><option value="" selected="selected"></option><option value="128">FILIAL UM</option></select>
<select name="categories_expense"><option value="">Selecione</option><option value="34" selected="selected">HONORARIOS</option></select>
<select name="categories_revenue"><option value="" selected="selected"></option><option value="27866">RECEITA X</option></select>
<select name="customers_id"><option value="" selected="selected"></option></select>
<select name="lawsuits_id"><option value="" selected="selected"></option></select>
<input maxlength="1000" name="description" type="text" value="LANCAMENTO FICTICIO">
<input maxlength="15" name="amount" type="text" value="1.250,50">
<input name="date_due" type="text" value="31/12/2027">
<input name="competence" type="text" value="12/2027">
<select name="date_cycle"></select>
<input name="date_payment" type="text">
<input name="is_internal" type="checkbox" value="1">
<input name="enable_ticket" type="checkbox" value="1">
<select name="billing_type"><option value="" selected="selected"></option><option value="BOLETO">Boleto</option></select>
<input name="file[]" type="file">
<input name="invoice_id" type="hidden"><input name="is_creditcard" type="hidden">
<input name="current_amount" type="hidden" value="1.250,50"><input name="current_date_due" type="hidden" value="31/12/2027">
</form>
"""

CREATE_TRANSACTION_FORM = TRANSACTION_FORM.replace(
    'action="https://app.example.test/transactions/700001"', 'action="https://app.example.test/transactions"'
).replace('<input name="_method" type="hidden" value="PUT">', "")

FINANCIAL_PAGE = CREATE_TRANSACTION_FORM

FULLCALENDAR = [
    {
        "id": 555,
        "start": "2026-12-30T10:00:00",
        "end": "2026-12-30T11:00:00",
        "date_deadline": "2026-12-31",
        "all_day": 0,
        "allDay": False,
        "task": "LIGAR PARA CLIENTE",
        "process_number": "0000001-00.2026.8.17.0001",
        "protocol_number": None,
        "type": "PREVIDENCIÁRIO",
        "title": "texto longo que não volta",
        "names": "Maria Ficticia",
        "className": "delayed",
        "users": [
            {
                "id": 216759,
                "name": "Controladoria",
                "pivot": {
                    "post_id": 555,
                    "user_id": 216759,
                    "important": 1,
                    "urgent": 0,
                    "viewed": 1,
                    "completed": None,
                },
            }
        ],
    }
]
