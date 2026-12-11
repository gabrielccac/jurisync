# Preparo de petição inicial no Eproc da Justiça Federal do Paraná

O perfil de `trf4-1g-pr` prepara iniciais com **Salvar para Distribuição Futura**. A
confirmação desse caminho exibe **Finalizar preparação**. O advogado revisa a inicial
em **Petições Iniciais pendentes de distribuição** e decide pelo ajuizamento no portal.
[Manual de distribuição de inicial do Eproc](https://www.tjsp.jus.br/download/EPROC/ManuaisPublicoExterno/1-3-EPROC-ADVOGADO-Da-distribuicao-de-inicial.pdf#page=12).

## Adapter

O perfil registra as rotas de navegação, os formulários, os seletores de classificação,
a confirmação de distribuição futura, a lista e a exclusão. Também declara os tipos de
PDF cobertos e o limite de 10.000.000 bytes por arquivo adotado pelo Jurisync. O catálogo
descreve o pedido e a cobertura de cada campo. O
[guia de iniciais](../protocolo/guias/trf4-1g-pr.md) é gerado a partir dele.

O adapter abre a sessão de preparo pela cota de login do conector e resolve os PDFs
pelo tenant. Classificação, assunto, polos e documentos ficam na sessão do assistente
até a gravação. Os eventos registram o avanço, e os checkpoints de conclusão são
persistidos após o vínculo do rascunho. O `FilingRunner` reserva a criação imediatamente
antes do POST de distribuição futura. Como o POST não devolve o identificador, a
diferença da lista de pendências e os IDs dos PDFs vinculados identificam a nova
inicial. Uma gravação ambígua requer conciliação antes de outra tentativa.

Somente a conferência em uma sessão independente completa `verify` e permite
`ready`. Ela reabre a inicial, compara classificação, valor, assunto, autor, réu,
tipo e sigilo dos PDFs e observação. Os downloads são comparados pelo SHA-256. A
retomada de um job vinculado repete a conferência sem gravar outra inicial.

A exclusão exige a lista completa, a linha do identificador vinculado e o controle
**Excluir Petição** dessa mesma linha. O adapter relê a lista para confirmar a
ausência. A lista é considerada inconclusiva quando há paginação.
[Manual do Painel do Advogado do Eproc](https://www.tjse.jus.br/portal/arquivos/documentos/eproc/manuais/advogados/painel_advogado.pdf#page=10).

## Validação hospedada

Em 11/12/2026, a inicial temporária usou Procedimento Comum em Curitiba, rito ordinário
e área cível. A parte autora foi o titular da sessão, localizado pelo `<CPF>` do
certificado. A entidade ré foi União – Advocacia-Geral da União. Os dois PDFs
continham apenas texto de teste. O ciclo final usou duas sessões autenticadas
separadamente, abertas antes de gravar.

| Operação | Tempo |
| --- | --- |
| Login de preparo | 25,20 s |
| Preencher e conferir os anexos na sessão de preparo | 4,31 s |
| Gravar e vincular pela lista de pendências | 3,19 s |
| Login independente | 21,20 s |
| Conferir a inicial e os dois PDFs na sessão independente | 3,14 s |
| Excluir e confirmar ausência na lista | 0,61 s |

A lista ficou vazia após cada tentativa que chegou a gravar. As rodadas anteriores
identificaram a codificação do formulário, a restauração da grade de partes pelo
JavaScript e um timeout do SSO durante o login de conferência. A validação final
conferiu os dois hashes e confirmou a exclusão. Nenhum cadastro foi alterado e não
houve assinatura ou ajuizamento.

## Santa Catarina, Rio Grande do Sul e demais instalações

Em `trf4-1g-sc` e `trf4-1g-rs`, uma passagem de leitura pela entrada SSO de cada
portal retornou HTTP 302 para o intermediário nacional, depois HTTP 303 ao SSO do
TRF4 e HTTP 303 de volta à página pública da seção. A página final respondeu HTTP
200 com o formulário clássico. O fluxo parou antes da opção de certificado, sem
envio de credenciais. A cadeia de redirecionamentos respeitou as guardas do
conector. A origem da decisão dentro do SSO não ficou visível.

Para liberar os outros TRF4, TRF6, TRF2, TJSE e TJRJ, é preciso confirmar a entrada
autenticada, observar os seletores, as dependências, os tipos e limites de PDF e as
ações da lista. Cada instalação precisa de um ciclo completo de gravação,
conferência independente e exclusão antes de validar a escrita no catálogo.

Para regenerar o guia a partir do catálogo, execute na raiz.

```sh
uv run python -m jurisync.connectors.eproc.filing.catalog trf4-1g-pr docs/protocolo/guias/trf4-1g-pr.md
```
