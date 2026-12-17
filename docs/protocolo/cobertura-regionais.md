# Controle de cobertura por instalação

Posição de 12/12/2026 para o conjunto de 26 instalações revisadas. Esta tabela
não contém vínculos de contas, números de processo ou dados das partes.

- **Inicial disponível** significa que há catálogo com escrita validada e
  adaptador de inicial no código. O TJSC 1G passou por gravação para distribuição futura,
  releitura das partes e dos dois PDFs por hash em uma segunda sessão, exclusão
  e confirmação da ausência em uma terceira sessão. Sem assinatura ou distribuição.
- **Ciclo** significa que o preparo, a releitura e a exclusão da minuta de
  juntada passaram no portal. Os [registros de validação](intermediaria.md)
  detalham as conferências. O envio pelo advogado fica fora do teste.
- **Leitura** indica mapeamento de opções sem habilitar a escrita.
  **Pendente** mantém o preparo desativado.
- A disponibilidade efetiva depende da versão publicada, do login configurado
  e da autorização de Protocolo para cada pessoa e portal.

| Instalação | Inicial | Juntada | Evidência ou próximo requisito |
| --- | --- | --- | --- |
| tjba-1g | Disponível | Ciclo | JSF, PR 205 |
| tjba-2g | Disponível | Ciclo | JSF, Petição |
| tjdft-1g | Disponível | Pendente | Sem processo elegível no Acervo consultado |
| tjdft-2g | Disponível | Pendente | Sem processo elegível no Acervo consultado |
| tjmg-pje-1g | Disponível | Pendente | [Procedimento comum cível em Belo Horizonte](guias/tjmg-pje-1g.md), dois PDFs conferidos por hash e exclusão confirmada em outra sessão. Sem processo elegível no Acervo |
| tjrj-eproc-1g | Pendente | Pendente | Autenticação com certificado recusada |
| tjrj-eproc-2g | Pendente | Pendente | Autenticação com certificado recusada |
| tjsc-1g | Disponível | Ciclo | Eproc, PR 205. [Inicial validada na Fazenda Pública de Florianópolis](guias/tjsc-1g.md) |
| tjsc-2g | Leitura | Ciclo | Eproc, evento 52. [Inicial de teste](guias/tjsc-2g.md) excluída. Área em branco na reabertura impede conferir sem nova seleção |
| tjsp-esaj | Pendente | Pendente | Consulta de iniciais e intermediárias em cadastramento vazia. A fila não informa se há processos ativos |
| trf1-1g | Disponível | Ciclo | JSF, PR 205 |
| trf1-2g | Disponível | Ciclo | JSF, Manifestação. Uma interrupção com limpeza confirmada antes do ciclo completo |
| trf5-1g | Disponível | Pendente | [Juntada criada e relida em 14/12](intermediaria.md). Falta confirmar a exclusão em outra sessão para habilitar o serviço hospedado |
| trf5-2g | Pendente | Pendente | Acesso redirecionado para cadastro prévio |
| trf5-tru | Disponível | Pendente | Sem processo elegível no Acervo consultado |
| trf5-legacy | Pendente | Pendente | PJe 1.x fora do fluxo de inicial JSF. Acervo sem processo elegível |
| trt1-1g | Disponível | Pendente | Limite na autenticação. Revalidar após liberação |
| trt1-2g | Disponível | Pendente | Limite na autenticação. Revalidar após liberação |
| trt5-1g | Disponível | Ciclo | KZ, catálogo próprio |
| trt5-2g | Disponível | Ciclo | KZ, catálogo próprio |
| trt10-1g | Disponível | Ciclo | KZ, PR 202 |
| trt10-2g | Disponível | Ciclo | KZ, catálogo próprio |
| trt20-1g | Disponível | Ciclo | KZ, PR 202 |
| trt20-2g | Disponível | Pendente | Somente processos arquivados na consulta |
| tst | Disponível | Ciclo | KZ, catálogo próprio |
| stj | Pendente | Pendente | Acervo ativo encontrado. O cliente de consulta bloqueia peticionamento e falta confirmar se a CPE permite salvar e excluir uma minuta |

Consulte a [cobertura por classe de inicial no PJe](classes-iniciais-pje.md) para verificar a exigência de processo de origem e quais rascunhos foram conferidos no portal.

## Revisão local no STJ e no TJSP

O operador pode gerar um ZIP privado com os PDFs numerados e um manifesto
para conferir destino, tipo, ordem, tamanho, páginas e SHA-256. O comando
lê os IDs de PDFs já validados no armazenamento do escritório. Ele não acessa
os portais, não assina e não inclui documentos nos autos. O ZIP segue a
expiração e a cota do armazenamento de artefatos.

Execute `uv run python -m tools.prepare_packet --tenant escritorio-ficticio`
com o pedido JSON na entrada padrão. A saída identifica o artefato local
para recuperação pelo operador no mesmo escritório. Exemplo fictício:

```json
{
  "portal": "tjsp-esaj",
  "competencia_esaj_confirmada": true,
  "modalidade": "intermediaria",
  "processo": "0000001-00.2026.8.26.0001",
  "tipo": "Petição",
  "documentos": [
    {"arquivo": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "tipo": "Petição", "principal": true},
    {"arquivo": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb", "tipo": "Outros"}
  ]
}
```

No TJSP, confirme se a competência continua no e-SAJ antes de marcar a
confirmação. Consulte a fila **Em cadastramento** antes de iniciar outra
petição. Para `stj`, omita a confirmação e use o registro de doze algarismos
da CPE na intermediária. Para `inicial` em qualquer dos dois, omita
`processo` e use `Petição Inicial` como tipo do documento principal.
O operador ainda precisa conferir os tipos, o sigilo e os campos no portal.
O pacote local não representa aprovação nem comprova disponibilidade de minuta.

## Controle de execução

Antes de ampliar a lista, verificar a carteira e o formulário sem gravar.
Reservar um único teste por vez, registrar o vínculo remoto em armazenamento
privado e conferir a minuta em outra sessão. Diante de divergência, interromper
a execução e reconciliar a referência antes de repetir qualquer escrita.
Excluir apenas o teste identificado e verificar a ausência em outra sessão.
Registrar aqui o resultado por instalação, sem copiar a referência privada.
