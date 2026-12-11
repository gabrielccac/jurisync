# Preparo de petição inicial no Eproc da Justiça Federal do Paraná

O piloto usa `trf4-1g-pr`. Foi a instalação de primeiro grau em que a sessão hospedada chegou ao
Painel do Advogado e abriu as listas de processos e de petições preparadas. Nas instalações de
Santa Catarina e do Rio Grande do Sul, a entrada SSO retornou à página pública sem apresentar a
opção de certificado. A escolha se baseou no acesso disponível.

## Rascunho e distribuição

1. **Salvar.** A etapa Documentos do Eproc oferece **Salvar para Distribuição Futura**. A
   inicial preparada fica vinculada ao perfil do advogado e aparece na lista de pendências.
   [Manual de distribuição de inicial do Eproc](https://www.tjsp.jus.br/download/EPROC/ManuaisPublicoExterno/1-3-EPROC-ADVOGADO-Da-distribuicao-de-inicial.pdf#page=12).
2. **Listar.** No Painel do Advogado, abra **Processos pendentes do advogado** para chegar a
   **Petições Iniciais pendentes de distribuição**. A lista também está acessível pelo menu
   autenticado. Na Justiça Federal do Paraná, a leitura retornou HTTP 200 em `peticao_inicial_preparada_listar`,
   com o formulário `frmPeticaoInicial`. O Jurisync já lê essa lista pela tool
   `eproc_list_peticoes_preparadas` com `kind=iniciais`.
3. **Excluir.** O Eproc apresenta **Excluir Petição** na coluna Ações. O código da lista do
   Paraná confirma a operação, informa o item em `hdnInfraItemId` e envia o formulário para
   `peticao_inicial_preparada_desativar`. A conferência precisa reler a lista e verificar a
   ausência do mesmo identificador.
   [Manual do Painel do Advogado do Eproc](https://www.tjse.jus.br/portal/arquivos/documentos/eproc/manuais/advogados/painel_advogado.pdf#page=10).
4. **Distribuir.** Na etapa Documentos, **Finalizar** leva ao resumo de **Confirmar ajuizamento**.
   Na lista de iniciais preparadas, **Distribuir** envia para
   `peticao_inicial_preparada_distribuir`. Cada botão pertence ao fluxo de ajuizamento.
   [Manual de distribuição de inicial do Eproc](https://www.tjsp.jus.br/download/EPROC/ManuaisPublicoExterno/1-3-EPROC-ADVOGADO-Da-distribuicao-de-inicial.pdf#page=12).

## Catálogo observado

| Etapa | Evidência no portal |
| --- | --- |
| Informações do processo | 28 localidades, 2 ritos, 7 áreas, 136 classes na lista inicial, 2 níveis de sigilo e campos de valor da causa. A lista de classes muda conforme localidade, rito e área. |
| Assuntos | Árvore, busca e consulta de elegibilidade do assunto. No recorte cível de Curitiba para Procedimento Comum, o portal apresentou DPVAT (022004) como assunto principal elegível e Responsabilidade Civil (0220) como complementar. |
| Autores | Consulta por tipo de pessoa, CPF/CNPJ, nome ou outro documento. A grade tem tipo de parte, indicação de parte principal, representação e justiça gratuita por autor. |
| Réus e documentos | Dependem de avançar com uma parte autora. O menu geral de associações de evento, petição e documento abriu, mas a lista específica da inicial exige a etapa Documentos. |

O manual do Eproc mostra seleção de tipo de documento (incluindo petição inicial), sigilo por
documento e limite de 11 MB por PDF na tela que usa como exemplo. O limite e as opções da
instalação federal do Paraná ainda precisam ser lidos no formulário de Documentos.
[Manual de distribuição de inicial do Eproc](https://www.tjsp.jus.br/download/EPROC/ManuaisPublicoExterno/1-3-EPROC-ADVOGADO-Da-distribuicao-de-inicial.pdf#page=12).

O [guia gerado](../protocolo/guias/trf4-1g-pr.md) apresenta os campos observados e suas
dependências.

## Limites da investigação

A investigação abriu o assistente e preencheu as seleções de autuação na sessão. O
Procedimento Comum exigiu um autor principal para avançar. A opção **Novo** abre um
cadastro de pessoa. A consulta pelo marcador genérico `A APURAR` não encontrou uma parte
no polo ativo. O avanço depende de uma parte fictícia já cadastrada e autorizada para
testes, ou de um ambiente de homologação com dados fictícios.

Em uma execução com sessão autenticada, a navegação até Autores levou 1,46 s. A leitura
final da lista de pendências levou 0,12 s e confirmou que continuava vazia. A gravação,
a conferência de um rascunho em sessão independente e a exclusão ainda precisam do teste
completo. Nenhum cadastro, assinatura ou protocolo ocorreu.

## Contrato para o adapter

- Planejar pelo catálogo, validar os PDFs no armazenamento por tenant e abrir uma sessão de
  preparo sob a cota de login já usada pelo conector.
- Preencher as fases do assistente e registrar o checkpoint de cada fase. Reservar a criação no
  `FilingRunner` antes de salvar. Vincular o retorno ao identificador da inicial preparada.
- Usar outra sessão para localizar o identificador na lista e conferir os dados, os polos e os
  dois PDFs. Uma resposta ambígua depois de salvar exige localizar o rascunho antes de repetir.
- Excluir pelo identificador vinculado e confirmar a ausência na lista. Manter o diagnóstico
  sanitizado e usar os erros e envelopes do núcleo.
- Declarar em perfil as rotas e controles observados, as dependências entre campos e os limites de
  documentos. Repetir o inventário e o teste de ciclo completo para os outros portais do TRF4 e
  para TRF6, TRF2, TJSE e TJRJ.

Para regenerar o guia a partir do catálogo:

```sh
uv run python -m jurisync.connectors.eproc.filing.catalog trf4-1g-pr docs/protocolo/guias/trf4-1g-pr.md
```
