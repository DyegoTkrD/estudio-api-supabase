# estudio-api

## O que é

Backend do Estúdio (front em `DyegoTkrD/estudio`). FastAPI + SQLite. Confere o repasse assinado
do Lovable, faz login pelo `/api/eu` do Cérebro, importa projeto por ZIP validado, conversa com o
agente pelo runtime do Cérebro (`/api/estudio/*`) e deixa cada alteração pendente até ser aceita
ou descartada. Documentação no vault: `10 - Projetos/Estúdio/`.

## Como rodar

```bash
cp .env.example .env   # preencha os valores
set -a; . ./.env; set +a
uv run uvicorn estudio_api.app:create_app --factory --host 127.0.0.1 --port 8090
```

Variável faltando derruba o processo no boot. Precisa do `git` no `PATH`.

## Como testar

```bash
uv run ruff check && uv run ruff format --check && uv run pytest
```

Os testes simulam o Cérebro com `httpx.MockTransport`; nada sai da máquina.
