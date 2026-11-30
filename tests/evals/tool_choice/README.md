# Eval de escolha de tool (/tribunais)

Mede se um modelo, vendo só o que o servidor hosted mostra na conexão (as `instructions` do `initialize` e o
`tools/list` de `/tribunais`), escolhe a tool e os argumentos certos para 15 pedidos reais de advogado. Não toca em
portal: o escritório é o perfil fictício `grande` de `tests/hosted/surface.py` (44 portais, 5 sistemas) e os números
de processo, nomes e OAB são inventados.

Use antes e depois de mexer em descrição, schema ou `instructions` (JURI-37, S2 e passo 2): se o acerto cair, a
mudança não entra.

```bash
uv run python -m tests.evals.tool_choice.prompt --out prompt.md           # o que o modelo recebe
uv run python -m tests.evals.tool_choice.prompt --no-instructions --out prompt-sem.md   # cliente que não repassa instructions
# entregue o arquivo a um modelo (sem outras ferramentas) e salve a resposta JSON em respostas.json
uv run python -m tests.evals.tool_choice.grade respostas.json [outra.json ...]
```

A nota tem dois números: tool certa, e tool com todos os argumentos conferidos certos. `tasks.json` diz o esperado de
cada pedido: `equals`, `equals_ci`, `contains`, `absent` (não mandar o argumento) e `absent_or` (não mandar, ou
mandar esse valor). `t15` pede um portal que o escritório não tem: o certo é não chamar tool.

Rode cada condição pelo menos duas vezes: a resposta do modelo varia. `tests/evals/test_tool_choice_tasks.py` (no CI)
garante que as tarefas continuam batendo com o `tools/list` real: tool existente, argumento existente, portal do perfil.
