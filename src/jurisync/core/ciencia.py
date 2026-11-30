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
# acknowledgeCiencia left the tools (JURI-37 S1): a caller that still sends it is not refused, because the MCP SDK
# drops an argument a tool does not declare (tests/core/test_retired_arguments.py).


def report(state, aviso="", intimacoes=()):
    if state not in STATES:
        raise ValueError(f"ciência state must be one of {', '.join(STATES)}")
    block: dict[str, object] = {"estado": state}
    if intimacoes:
        block["intimacoes"] = list(intimacoes)
    if aviso:
        block["aviso"] = aviso
    return block
