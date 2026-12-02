# Contratos do Jurisync

Na raiz do repo, execute `uv run python -m contracts.export` e inclua o diff de `contracts/` no PR.

- `mcp/` registra `tools/list` e as instruções de `initialize`. A exportação usa os portais do registro no modo local
  e os perfis fictícios dos testes de teto no hospedado. O catálogo inclui as ferramentas de escrita disponíveis com
  concessão. Nos exemplos, perfis e execuções do filing usam `P1` e números CNJ usam dígito verificador `00`.
- `responses/` contém os JSON Schemas gerados pelo Pydantic para os `TypedDicts` de `core/contracts.py`.
- Ao mudar uma rota HTTP ou seu contrato, edite a especificação e rode o mesmo comando para formatá-la junto com os
  snapshots. [OpenAPI](http/openapi.json)

O `pytest` compara os snapshots byte a byte e confere os métodos e caminhos do OpenAPI contra o app Starlette.
A exportação roda offline, sem carregar perfis de clientes ou `.env`.
