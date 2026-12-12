# Catálogo de protocolo inicial do tjsc-1g

**Escrita não validada para tjsc-1g. O preparo exige gravar e reler um rascunho de teste.**
Os estados dos campos descrevem a implementação da família do portal.

Seletores de autuação consultados no Eproc em 12/12/2026.

Família `eproc`. 5 campos (0 preenche e confere, 0 parcial, 5 ainda não).

## Observações da autuação

- Leitura da primeira etapa. As opções dependem dos filtros do portal. Partes, assuntos, arquivos e gravação ainda precisam de validação.

## Processo

| Campo | O que é | Tipo | Obrigatório | Depende de | Opções | Jurisync |
|---|---|---|---|---|---|---|
| `processo.jurisdicao` | Localidade judicial | choice |  |  |  | ainda não |
| `processo.rito` | Rito do processo | choice |  |  | JUIZADO ESPECIAL; RITO ORDINÁRIO (COMUM) | ainda não |
| `processo.competencia` | Área | choice |  |  | Cível; Criminal; Execução Fiscal; Execução Penal; Família; Fazenda Pública; Infância e Juventude; Plantão Rio Grande do Sul; Previdenciária | ainda não |
| `processo.classe` | Classe processual | choice |  |  | consulte a etapa Informações do processo no Eproc | ainda não: A lista inicial não trouxe classes. Confira as opções após selecionar os filtros na tela. |
| `processo.sigilo` | Nível de sigilo do processo | choice |  |  | Sem Sigilo (Nível 0); Segredo de Justiça (Nível 1) | ainda não |
