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
    # Reserva antes de chamar o Cérebro (cerebro_run_id nulo até ele aceitar), no máximo uma
    # execução ativa por projeto e `finalizando` (interno: quem aplica o resultado).
    """
    CREATE TABLE execucoes_v2 (
        id TEXT PRIMARY KEY,
        projeto_id TEXT NOT NULL REFERENCES projetos(id),
        tipo TEXT NOT NULL CHECK (tipo IN ('agente', 'criacao')),
        cerebro_run_id INTEGER,
        status TEXT NOT NULL CHECK (status IN
            ('fila', 'rodando', 'finalizando', 'ok', 'falha', 'cancelada', 'expirada')),
        inicio TEXT NOT NULL,
        fim TEXT,
        erro TEXT
    );
    INSERT INTO execucoes_v2 SELECT id, projeto_id, tipo, cerebro_run_id, status, inicio, fim, erro
        FROM execucoes;
    UPDATE execucoes_v2 SET status = 'falha', erro = 'Execução duplicada.'
        WHERE status IN ('fila', 'rodando') AND rowid NOT IN (
            SELECT max(rowid) FROM execucoes_v2
            WHERE status IN ('fila', 'rodando') GROUP BY projeto_id);
    DROP TABLE execucoes;
    ALTER TABLE execucoes_v2 RENAME TO execucoes;
    CREATE INDEX execucoes_projeto ON execucoes(projeto_id, status);
    CREATE UNIQUE INDEX execucoes_uma_ativa ON execucoes(projeto_id)
        WHERE status IN ('fila', 'rodando', 'finalizando');
    """,
    # PLAN-0002: execução de comando (texto, código de saída e saída truncada em 1 MB) e o
    # registro de permissões concedidas (instalação usa rede).
    """
    CREATE TABLE execucoes_v3 (
        id TEXT PRIMARY KEY,
        projeto_id TEXT NOT NULL REFERENCES projetos(id),
        tipo TEXT NOT NULL CHECK (tipo IN ('agente', 'criacao', 'comando')),
        cerebro_run_id INTEGER,
        status TEXT NOT NULL CHECK (status IN
            ('fila', 'rodando', 'finalizando', 'ok', 'falha', 'cancelada', 'expirada')),
        inicio TEXT NOT NULL,
        fim TEXT,
        erro TEXT,
        comando TEXT,
        codigo_saida INTEGER,
        saida TEXT
    );
    INSERT INTO execucoes_v3 (id, projeto_id, tipo, cerebro_run_id, status, inicio, fim, erro)
        SELECT id, projeto_id, tipo, cerebro_run_id, status, inicio, fim, erro FROM execucoes;
    DROP TABLE execucoes;
    ALTER TABLE execucoes_v3 RENAME TO execucoes;
    CREATE INDEX execucoes_projeto ON execucoes(projeto_id, status);
    CREATE UNIQUE INDEX execucoes_uma_ativa ON execucoes(projeto_id)
        WHERE status IN ('fila', 'rodando', 'finalizando');
    CREATE INDEX execucoes_comandos ON execucoes(projeto_id, inicio) WHERE tipo = 'comando';
    CREATE TABLE permissoes (
        id INTEGER PRIMARY KEY,
        projeto_id TEXT NOT NULL REFERENCES projetos(id),
        tipo TEXT NOT NULL CHECK (tipo IN ('rede', 'instalacao')),
        detalhe TEXT NOT NULL DEFAULT '',
        concedida_em TEXT NOT NULL
    );
    CREATE INDEX permissoes_projeto ON permissoes(projeto_id, concedida_em);
    """,
    # 4 (PLAN-0004): registro manual de entregas e aprendizados da tela Histórico. O nome do
    # projeto fica copiado: apagar o projeto solta o vínculo, mas o registro continua legível.
    """
    CREATE TABLE registros (
        id INTEGER PRIMARY KEY,
        data TEXT NOT NULL CHECK (data GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'),
        titulo TEXT NOT NULL CHECK (length(titulo) BETWEEN 1 AND 200),
        projeto_id TEXT REFERENCES projetos(id) ON DELETE SET NULL,
        projeto_nome TEXT,
        notas TEXT NOT NULL DEFAULT '' CHECK (length(notas) <= 10000),
        criado_em TEXT NOT NULL
    );
    CREATE INDEX registros_data ON registros(data DESC, id DESC);
    -- Atende o filtro por projeto do histórico e o max(ocorrida_em) do resumo de cada projeto.
    CREATE INDEX atividades_projeto ON atividades(projeto_id, ocorrida_em DESC, id DESC);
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


def encerrar_interrompidas(caminho: Path) -> int:
    """No boot: quem finalizava ou ainda não tinha run no Cérebro morreu com o processo.

    `fila`/`rodando` com `cerebro_run_id` ficam: a consulta retoma pelo Cérebro.
    """
    conn = conectar(caminho)
    try:
        return conn.execute(
            "UPDATE execucoes SET status = 'falha', fim = ?,"
            " erro = 'Interrompida por reinício do Estúdio.'"
            " WHERE status = 'finalizando'"
            " OR (status IN ('fila', 'rodando') AND cerebro_run_id IS NULL)",
            (agora_iso(),),
        ).rowcount
    finally:
        conn.close()
