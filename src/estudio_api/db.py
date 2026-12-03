"""SQLite do Estúdio e migrations idempotentes."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from pathlib import Path

# Cada item é uma versão; nunca edite uma já aplicada, acrescente outra.
MIGRATIONS: list[str] = [
    """
    CREATE TABLE sessoes (
        id TEXT PRIMARY KEY,          -- sha256 do valor do cookie
        usuario TEXT NOT NULL,
        criada_em TEXT NOT NULL,
        expira_em TEXT NOT NULL,
        revogada INTEGER NOT NULL DEFAULT 0
    );
    CREATE TABLE tentativas_login (
        id INTEGER PRIMARY KEY,
        ocorrida_em REAL NOT NULL     -- epoch; só falhas
    );
    CREATE TABLE projetos (
        id TEXT PRIMARY KEY,
        nome TEXT NOT NULL,
        descricao TEXT NOT NULL DEFAULT '',
        stack TEXT NOT NULL DEFAULT '[]',
        origem TEXT NOT NULL CHECK (origem IN ('zip', 'ia')),
        status TEXT NOT NULL CHECK (status IN ('ativo', 'rascunho')),
        cerebro_sessao_id INTEGER,
        criado_em TEXT NOT NULL,
        atualizado_em TEXT NOT NULL
    );
    CREATE TABLE mensagens (
        id TEXT PRIMARY KEY,
        projeto_id TEXT NOT NULL REFERENCES projetos(id),
        papel TEXT NOT NULL CHECK (papel IN ('usuario', 'agente')),
        conteudo TEXT NOT NULL,
        criado_em TEXT NOT NULL,
        run_id TEXT
    );
    CREATE TABLE execucoes (
        id TEXT PRIMARY KEY,
        projeto_id TEXT NOT NULL REFERENCES projetos(id),
        tipo TEXT NOT NULL CHECK (tipo IN ('agente', 'criacao')),
        cerebro_run_id INTEGER NOT NULL,
        status TEXT NOT NULL
            CHECK (status IN ('fila', 'rodando', 'ok', 'falha', 'cancelada', 'expirada')),
        inicio TEXT NOT NULL,
        fim TEXT,
        erro TEXT
    );
    CREATE TABLE atividades (
        id INTEGER PRIMARY KEY,
        projeto_id TEXT NOT NULL,
        tipo TEXT NOT NULL CHECK (tipo IN ('conversa', 'alteracao', 'execucao', 'exportacao')),
        titulo TEXT NOT NULL,
        detalhe TEXT NOT NULL DEFAULT '',
        ocorrida_em TEXT NOT NULL
    );
    CREATE INDEX mensagens_projeto ON mensagens(projeto_id, criado_em);
    CREATE INDEX execucoes_projeto ON execucoes(projeto_id, status);
    """,
]


def agora_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def conectar(caminho: Path) -> sqlite3.Connection:
    # Uma conexão por requisição, mas o FastAPI abre, usa e fecha em threads diferentes do pool.
    conn = sqlite3.connect(caminho, timeout=10, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


def migrar(caminho: Path) -> int:
    """Aplica as migrations pendentes; rodar de novo não muda nada. Devolve a versão final."""
    conn = conectar(caminho)
    try:
        versao = conn.execute("PRAGMA user_version").fetchone()[0]
        for numero, sql in enumerate(MIGRATIONS[versao:], start=versao + 1):
            conn.executescript(f"BEGIN; {sql}; PRAGMA user_version = {numero}; COMMIT;")
        return conn.execute("PRAGMA user_version").fetchone()[0]
    finally:
        conn.close()


def atividade(
    conn: sqlite3.Connection, projeto_id: str, tipo: str, titulo: str, detalhe: str = ""
) -> None:
    """Título montado pelo servidor; nunca o texto de uma mensagem."""
    conn.execute(
        "INSERT INTO atividades (projeto_id, tipo, titulo, detalhe, ocorrida_em)"
        " VALUES (?, ?, ?, ?, ?)",
        (projeto_id, tipo, titulo, detalhe, agora_iso()),
    )
