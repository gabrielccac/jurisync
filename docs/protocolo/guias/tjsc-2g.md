# Catálogo de protocolo inicial do tjsc-2g

**Escrita não validada para tjsc-2g. O preparo exige gravar e reler um rascunho de teste.**
Os estados dos campos descrevem a implementação da família do portal.

Seletores de autuação consultados no Eproc em 12/12/2026.

Família `eproc`. 4 campos (0 preenche e confere, 0 parcial, 4 ainda não).

## Observações da autuação

- Leitura da primeira etapa. As opções dependem dos filtros do portal. Partes, assuntos, arquivos e gravação ainda precisam de validação.

## Processo

| Campo | O que é | Tipo | Obrigatório | Depende de | Opções | Jurisync |
|---|---|---|---|---|---|---|
| `processo.jurisdicao` | Localidade judicial | choice |  |  | Tribunal de Justiça de Santa Catarina | ainda não |
| `processo.competencia` | Área | choice |  |  | Direito Civil; Direito Comercial; Direito Criminal; Direito Público; Infância e Juventude; Órgão Especial; Tribunal Pleno; Turma de Uniformização | ainda não |
| `processo.classe` | Classe processual | choice |  |  | consulte a etapa Informações do processo no Eproc | ainda não |
| `processo.sigilo` | Nível de sigilo do processo | choice |  |  | Sem Sigilo (Nível 0); Segredo de Justiça (Nível 1) | ainda não |
