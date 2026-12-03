"""Dependências compartilhadas pelas rotas: banco por requisição e sessão obrigatória."""

from __future__ import annotations

import hashlib
import sqlite3
from collections.abc import Iterator

from fastapi import Depends, Request

from .db import agora_iso, conectar
from .erros import ErroApi

COOKIE = "estudio_sessao"


def banco(request: Request) -> Iterator[sqlite3.Connection]:
    conn = conectar(request.app.state.settings.data_dir / "estudio.db")
    try:
        yield conn
    finally:
        conn.close()


def hash_sessao(valor: str) -> str:
    return hashlib.sha256(valor.encode()).hexdigest()


def sessao(request: Request, conn: sqlite3.Connection = Depends(banco)) -> sqlite3.Row:
    valor = request.cookies.get(COOKIE)
    linha = (
        conn.execute(
            "SELECT * FROM sessoes WHERE id = ? AND revogada = 0 AND expira_em > ?",
            (hash_sessao(valor), agora_iso()),
        ).fetchone()
        if valor
        else None
    )
    if linha is None:
        raise ErroApi(401, "NAO_AUTENTICADO", "Entre com o usuário e a senha do Cérebro.")
    return linha
