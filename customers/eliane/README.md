# Eliane Abreu

Gonzaga de Abreu Advocacia. Portais do Relatório.pdf (12/10): Eproc TRF2 (RJ, ES, 2º grau) e TRF4 (SC, RS, PR, 2º grau); PJe TRF1, TRF3 (1º e 2º grau) e TRF5 (JEF). Login e senha no .env; **falta o QR do autenticador** de todos.

TRTs da lista (2, 3, 4, 5, 6, 7, 9, 11, 14, 15, 21, 24, 1º e 2º grau) estão registrados e declarados no `portals.toml` como `password_totp`; o login depende do `TRT*_2FA_DATA` (QR do autenticador PDPJ), ainda vazio no `.env`.

```bash
JURISYNC_CUSTOMER=eliane uv run python -m jurisync.customers eliane
```
