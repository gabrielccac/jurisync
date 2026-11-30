# Eliane Abreu

Gonzaga de Abreu Advocacia. Portais do Relatório.pdf (12/10): Eproc TRF2 (RJ, ES, 2º grau) e TRF4 (SC, RS, PR, 2º grau); PJe TRF1, TRF3 (1º e 2º grau) e TRF5 (JEF). Login e senha no .env; **falta o QR do autenticador** de todos.

TRTs da lista (2, 3, 4, 5, 6, 7, 9, 11, 14, 15, 21, 24, 1º e 2º grau) estão declarados no `portals.toml` como `password_totp`, mas nenhum login foi testado com ela: o `TRT*_2FA_DATA` (QR do autenticador PDPJ) ainda está vazio no `.env`. Os 8 portais novos (`trt4-2g`, `trt9-2g`, `trt11/14/21-1g/2g`) só foram tentados, em 30/11/2026, com outra conta sem cadastro neles (`not_registered`); nenhuma leitura foi validada neles.

```bash
JURISYNC_CUSTOMER=eliane uv run python -m jurisync.customers eliane
```
