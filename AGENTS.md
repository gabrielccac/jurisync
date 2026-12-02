# Jurisync

## Gates

Rode da raiz do repositório antes de entregar a mudança:

```sh
uv run ruff check .
uv run ruff format --check .
uv run basedpyright --baselinemode=lock
uv run pytest -q -n auto
```

Os diagnósticos legados do basedpyright estão em `.basedpyright/baseline.json`.
Código novo não pode introduzir diagnósticos novos. Ao corrigir um diagnóstico
legado, regenere a baseline com `uv run basedpyright` e revise as remoções.

Quando mudar `tools/list`, rotas HTTP do hosted ou `core/contracts.py`, rode:

```sh
uv run python -m contracts.export
```

Ao alterar uma rota ou seu contrato HTTP, atualize a especificação OpenAPI antes
da exportação. Revise e inclua o diff de `contracts/` no mesmo PR.

## Fronteiras de camada

- `core` não importa `connectors`, `portals`, `registry` nem `customers`, mesmo
  dentro de funções. O shim legado `core.mcp.MOVED` é a exceção existente.
- Um conector não importa outro conector. Use `core` para lógica comum e
  `registry.py` para registrar conectores.
- `src/` nunca importa código de `customers/`. Políticas e perfis por escritório
  ficam em `customers/<nome>/`. Mantenha estado e credenciais por tenant.

## Cinco invariantes

### 1. Ciência informa e nunca trava

Qualquer tool que possa registrar ciência declara `MAY_GIVE_CIENCIA` e avisa
na descrição. A leitura devolve o bloco `ciencia` com `aviso`. Se o estado não
puder ser apurado, use `desconhecida` com `motivo`. Ciência pendente não bloqueia
a leitura. As guardas de rotas e de escrita continuam valendo.

### 2. Dados de teste são fictícios

Zero dado real de cliente em logs, fixtures, testes ou snapshots em `contracts/`.
Use perfis fictícios, nomes inventados, CPF sintético e CNJ com DV `00`.
Nos logs, use o identificador da chamada e diagnósticos sanitizados.

### 3. Respostas MCP têm teto e erros padronizados

Use `core.responses` para manter a resposta em até 60.000 caracteres. Quando
houver corte, indique como continuar conforme o contrato da tool. Use
`core.errors` para o código estável, o próximo passo e a referência da chamada.

### 4. Leitura e protocolo têm contratos explícitos

Nas respostas de leitura, use os `TypedDict` de `core/contracts.py`, validados
via `TypeAdapter` nos testes. Para protocolo judicial, use os modelos Pydantic
estritos de `core/filing.py` e implemente `FilingAdapter` para o portal.
O envio exige aprovação verificável do rascunho fora do loop autônomo.
Use `core/artifacts.py` para armazenar e resolver anexos por tenant.
Escritas em sistemas de gestão (ADVBOX, Juridiq) seguem seus próprios fluxos
sob `write_grant` (`registry.py`).

### 5. Credenciais e logs passam pelos helpers

Sem `os.environ` direto em conectores (`TID251`). Use `core.credentials` ou
`Portal.env`. Código de biblioteca usa `logging.getLogger(__name__)`, sem
`print` (`T201`).

## Novo conector

Copie o molde em [templates/connector/](templates/connector/README.md). Consulte
[STJ](src/jurisync/connectors/stj/) como exemplo real enxuto. Mantenha HTTP e
login no `client.py`, parsing puro no `parsers.py` e a superfície MCP no
`server.py`. Registre o conector e seus portais e cubra o parser e as tools com
testes offline.

## PR e revisão

- Implementação confirma as fronteiras e as cinco invariantes, testa os caminhos
  afetados e registra no PR o resultado dos gates.
- Se houver mudança de contrato, a implementação inclui os snapshots e a revisão
  confere se cada diferença é intencional e contém apenas dados fictícios.
- Revisão confere o efeito das tools, as guardas, a aprovação de protocolo e a
  compatibilidade com chamadas existentes quando aplicável.

## Referências

- [Padrões de código, tools e respostas](docs/padroes.md)
- [Arquitetura e fronteiras](docs/architecture.md)
- [Contratos e exportação](contracts/README.md)
