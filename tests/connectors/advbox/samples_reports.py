"""Invented ADVBOX BI and Flowter fragments, reduced to the structure the reports parsers read (no real names)."""

import json


def panel(pending=3, completed=2, reward=1250):
    def block(number, label):
        return f'<p class="total">{number}</p><p class="label">{label}</p>'

    return json.dumps(
        {
            "type": "post",
            "completed": block(completed, "Finalizada"),
            "pending": block(pending, "Pendentes"),
            "reward": block(reward, "Ponto"),
        }
    )


def productivity_user(number, name, points="1.250", resolved="40", late="3", involvement="75%"):
    metrics = (
        ("Pontuação", points, ""),
        ("Tarefas resolvidas", resolved, ""),
        ("Tarefas atrasadas", late, " red"),
        ("Envolvimento nas tarefas", involvement, ""),
        ("Campo novo do ADVBOX", "9", ""),
    )
    history = "".join(
        f'<li title="{title}"><p><i class="material-icons">x</i></p><p class="value{color}">{value}</p></li>'
        for title, value, color in metrics
    )
    return (
        f'<li class=""><div class="row"><div class="profile"><img src="x" class="avatar"/></div>'
        f'<p class="name">{name}</p><p class="occupation">Advogada</p><ul class="history">{history}'
        f'<li class="chart"><div class="loadChart loadChart-management-productivity4-{number}">'
        f'<a href="#" class="updateChart autoload" data-chart="management-productivity4-{number}">refresh</a></div>'
        f'<div class="loadChart loadChart-management-productivity3-{number}">'
        f'<a href="#" class="updateChart autoload" data-chart="management-productivity3-{number}">refresh</a></div>'
        f"</li></ul></div></li>"
    )


def productivity(count=2):
    return "".join(productivity_user(500 + number, f"Usuaria Ficticia {number}") for number in range(count))


def overdue_page(rows):
    items = "".join(
        f'<li>\n\t  <p class="total">{count}</p>\n\t  <p class="task">{name}</p>\n\t</li>' for name, count in rows
    )
    return items or '<li class="no-row"><p>Nenhuma tarefa atrasada</p></li>'


def _bar(phase, title, label="3 meses"):
    return f'<div class="line {phase}" style="width: 20%" title="{title}">{label}&nbsp;</div>'


def _bars(prefix=""):
    return (
        f'<div class="line-chart{prefix}">'
        + _bar("prospection", "3 meses e 12 dias em prospecção - média de 45 processos")
        + _bar("production", "menos de 1 dia em produção - média de 40 processos", "0 meses")
        + _bar("execution", "1 mês em execução - média de 10 processos", "1 mês")
        + '</div><div class="line-chart fees">'
        + '<p class="total-months" title="Rotação completa em 4 meses e 12 dias">4m</p>'
        + '<p class="total-label" data-title="MÉDIA DE HONORÁRIOS">R$ 1.234,56</p>'
        + '<p class="total-label" data-title="MENSAL">R$ 280,10</p></div>'
    )


def _resume(rows):
    items = "".join(
        '<li><div class="col"><p class="title with-label"><i class="material-icons" style="x">stop</i>'
        + label
        + '</p><p class="result">'
        + value
        + "</p>"
        + (f'<p class="label">{unit}</p>' if unit else "")
        + '<p class="status help" title="x"><i class="material-icons help">help</i></p></div></li>'
        for label, value, unit in rows
    )
    return f'<ul class="list resume">{items}</ul>'


def _summary(rows):
    items = "".join(
        f'<li><div class="col"><p>{label}</p><i class="material-icons summary-help" title="x">help</i></div>'
        f'<div class="chart-area"><p class="total">{value}</p><div class="loadChart">&nbsp;</div></div></li>'
        for label, value in rows
    )
    return f'<ul class="list summary items-3"><div class="row col-md-12">{items}</div></ul>'


LIFETIME = (
    _resume([("Prospecção", "3", "meses"), ("Produção", "1", "mês"), ("Rotação completa", "12", "meses")])
    + '<ul class="chartbar-lifetime"><li><div class="line-chart dashboard">x</div></li></ul>'
    + _summary(
        [("Média de honorários por processo", "R$ 2.500,00"), ("Tempo perdido", "14 meses")],
    )
    + '<div class="lifetime-chart"><ul class="chartbar-lifetime">'
    + '<li><p class="label" title="Previdenciário">Previdenciário</p>'
    + _bars()
    + "</li>"
    + '<li><p class="label" title="Atendimento">Atendimento</p>'
    + _bars()
    + "</li>"
    + '<li class="type_lawsuit"><p class="label select"><select name="type"><option value="9">AÇÃO FICTÍCIA</option>'
    + "</select></p></li></ul></div>"
)

LIFETIME_TYPE = _bars()

EXPENSE = (
    _resume([("Prospecção", "R$ 10,50", ""), ("Custo por ponto", "R$ 2,75", "")])
    + _summary([("Custo por processo", "R$ 300,00")])
    + '<ul class="chartbar-expense"><li><p class="label" title="Trabalhista">Trabalhista</p>'
    + '<div class="line-chart expense">'
    + _bar("prospection", "2 meses em prospecção - média de 5 processos", "2 meses")
    + '</div><div class="line-chart expense fees"><p class="total-months" title="Rotação completa em 2 meses">2m</p>'
    + '<p class="total-label" data-title="CUSTO POR PROCESSO">R$ 100,00</p>'
    + '<p class="total-label" data-title="PESSOAL">R$ 60,00</p></div></li></ul>'
)


def automations_payload(rows, total=None):
    return {"data": rows, "iTotalRecords": len(rows), "iTotalDisplayRecords": total if total is not None else len(rows)}


def automation_row(number, name="Automacao ficticia", trigger="Concluir tarefa", on=False, fires="Diligência fictícia"):
    toggle = "toggle-settings toggle on" if on else "toggle-settings toggle"
    return [
        f'<a href="javascript: void(0);" class="link click-row automation--open" data-id="{number}">{name}</a>',
        trigger,
        f'<a href="automations/status/{number}" class="{toggle}"><div class="switch"><div class="thumb">x</div></div></a>',
        fires,
        "03/12/2026",
        '<div class="buttons-list"><ul><li><a href="x" class="icon automation--open" data-id="1">e</a></li></ul></div>',
    ]


def automation_editor(events="", name="Automacao ficticia"):
    return f"""<div class="container admin relative"><h1 class="automation">Flowter&reg;</h1>
<form method="POST" class="automation-form"><input name="_token" type="hidden" value="x">
<input name="uid" type="hidden" value="1"><input placeholder="Nome" name="description" type="text" value="{name}"></form>
<div class="automation-templates hidden"><div class="template-event template-interval"><input name="event[]" type="hidden" value="">
<div class="automation-item"><p class="automation-item-description"></p></div></div></div>
<div class="automation-container"><ul class="automation-container-items">
<li class="automation-container-items-item trigger"><input name="trigger" type="hidden" value="completed_task">
<div class="automation-item popup"><div class="automation-item-icon purple"><i class="material-icons">bolt</i></div>
<p class="automation-item-description"><strong>Alterar a etapa para</strong> &ldquo;Etapa fictícia&rdquo;</p></div>
<a href="automations/1/edit?ev=trigger" class="automation-item-button popup">e</a></li>
<li class="automation-container-items-item trigger-connector"><div class="connector"></div><a href="#" class="new-event">+</a></li>
{events}
<!--<li class="automation-container-items-item"><a href="#" class="automation-item condition">
<p class="automation-item-description"><strong>Modelo</strong>comentado</p></a></li>-->
</ul></div></div>"""


def task_event(
    event_id, title="Enviar tarefa", text="&ldquo;Diligência fictícia&rdquo;", detail="Para <span>Ana</span>"
):
    return (
        f'<li class="automation-container-items-item" data-id="{event_id}"><input name="event[]" type="hidden" value="{event_id}">'
        f'<div class="automation-item task"><div class="automation-item-icon pink"><i class="material-icons">timeline</i></div>'
        f'<p class="automation-item-description"><strong>{title}</strong> {text}</p>'
        f'<p class="automation-item-description small">{detail}</p></div>'
        f'<a href="automations/{event_id}/edit?ev=task" class="automation-item-button r-30 popup">e</a></li>'
        '<li class="automation-container-items-item"><div class="connector"></div><a href="#" class="new-event">+</a></li>'
    )


def other_event(kind, title, text, event_id=None):
    data = f' data-id="{event_id}"' if event_id else ""
    return (
        f'<li class="automation-container-items-item"{data}><div class="automation-item {kind}">'
        f'<p class="automation-item-description"><strong>{title}</strong> {text}</p></div></li>'
    )


def task_form(delay="2", calendar="calendar_days"):
    options = "".join(
        f'<option value="{value}"' + (' selected="selected"' if value == calendar else "") + ">x</option>"
        for value in ("business_day", "calendar_days")
    )
    return (
        '<form><input name="_method" type="hidden" value="PUT">'
        f'<input name="delay_days" type="text" value="{delay}"><select name="calendar_type">{options}</select>'
        '<input name="http_url" type="text" value="https://exemplo.invalido/hook"></form>'
    )
