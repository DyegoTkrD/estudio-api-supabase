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


def sessao(
    request: Request, conn: sqlite3.Connection = Depends(banco)
) -> sqlite3.Row | dict[str, str]:
    autorizacao = request.headers.get("authorization", "")
    if request.app.state.settings.supabase_auth_enabled:
        if not autorizacao.startswith("Bearer "):
            raise ErroApi(401, "NAO_AUTENTICADO", "Entre com sua conta do Supabase.")
        return {
            **request.app.state.supabase_auth.usuario(autorizacao.removeprefix("Bearer ")),
            "auth_source": "supabase",
        }
    if autorizacao.startswith("Bearer "):
        raise ErroApi(
            503, "SUPABASE_NAO_CONFIGURADO", "A autenticação Supabase não está configurada."
        )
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
