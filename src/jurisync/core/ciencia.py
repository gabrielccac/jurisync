"""The ``ciencia`` block every tool that opens an act or a document returns, in every system.

Reading may register the lawyer's ciência (the notice that starts a deadline). That is accepted when it is the moment
to read, but the user must always know what the read did:

- ``nenhuma``: nothing opened was a pending citação/intimação;
- ``dada``: this read opened a pending one, so the portal registered (or may have registered) the ciência now;
- ``pendente``: a pending one was found and not opened; reading it will register the ciência;
- ``desconhecida``: whether something pending was opened could not be checked.

``intimacoes`` lists the pending items involved when known, and ``aviso`` is the Portuguese text to relay.
"""

NONE, GIVEN, PENDING, UNKNOWN = "nenhuma", "dada", "pendente", "desconhecida"
STATES = (NONE, GIVEN, PENDING, UNKNOWN)

# No portal refuses a read because of a pending ciência (Gabriel, 30/11/2026, JURI-31): the client's agent decides
# whether to read, usually under the user's own instruction, and the ciencia block tells it what the read did.
NOTICE = (
    "Ciência: opening an act or document tied to a communication whose ciência is pending may register the party's "
    "ciência and start the deadline. The server neither refuses nor waits for an authorization: whether to open it "
    "is the decision of the client's agent, under the user's instruction (e.g. 'pode dar ciência nas leituras')"
)
# acknowledgeCiencia is accepted and ignored for one cycle (docs/padroes.md), then removed from the tools.
ACKNOWLEDGE_IGNORED = "Ignored (kept for one cycle): no read waits for an authorization any more; leave it out."
IGNORED_NOTE = (
    "acknowledgeCiencia is no longer needed and was ignored: no read waits for an authorization. The ciencia block "
    "says what this read did. The parameter will be removed after one cycle."
)


def ignored(result, acknowledge):
    """``result`` noting the retired acknowledgeCiencia when the caller still sent it (accepted for one cycle)."""
    if acknowledge is not None and isinstance(result, dict):
        result["acknowledgeCiencia"] = IGNORED_NOTE
    return result


# Projudi still gates on acknowledgeCiencia until JURI-28 retires it there; then these two go too.
AUTHORIZATION = (
    "Ask the user first, unless they already authorized it in advance (a standing instruction such as a scheduled "
    "task's prompt or 'pode dar ciência nas leituras'); then repeat the call with acknowledgeCiencia=true without "
    "asking again, and still relay the ciencia block's aviso to the user and note it in the task"
)
ACKNOWLEDGE = (
    "Leave empty. true opens what may register a pending ciência and start the deadline; only with the user's "
    "authorization, given now or in advance (see the tool description)."
)


def report(state, aviso="", intimacoes=()):
    if state not in STATES:
        raise ValueError(f"ciência state must be one of {', '.join(STATES)}")
    block: dict[str, object] = {"estado": state}
    if intimacoes:
        block["intimacoes"] = list(intimacoes)
    if aviso:
        block["aviso"] = aviso
    return block
