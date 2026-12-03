# estudio-api

## O que é

Backend do Estúdio (front em `DyegoTkrD/estudio`). FastAPI + SQLite. Confere o repasse assinado
do Lovable, autentica pelo `/api/eu` do Cérebro ou pelo piloto Supabase Auth, importa projeto por
ZIP validado, conversa com o agente pelo runtime do Cérebro (`/api/estudio/*`) e deixa cada
alteração pendente até ser aceita ou descartada. Documentação no vault: `10 - Projetos/Estúdio/`.

## Como rodar

```bash
cp .env.example .env   # preencha os valores
set -a; . ./.env; set +a
uv run uvicorn estudio_api.app:create_app --factory --host 127.0.0.1 --port 8090
```

Variável faltando derruba o processo no boot. Precisa do `git` no `PATH`.

O piloto Supabase Auth fica desligado sem configuração. Para ativá-lo, defina juntas
`ESTUDIO_SUPABASE_URL`, `ESTUDIO_SUPABASE_PUBLISHABLE_KEY` e
`ESTUDIO_SUPABASE_ALLOWED_EMAIL` no ambiente do serviço. A API valida cada access token com
`/auth/v1/user` e só autoriza o e-mail configurado. Remova as três variáveis para voltar ao login
do Cérebro. O publishable key não é uma `service_role` key.

## Como testar

```bash
uv run ruff check && uv run ruff format --check && uv run pytest
```

Os testes simulam o Cérebro com `httpx.MockTransport`; nada sai da máquina.
