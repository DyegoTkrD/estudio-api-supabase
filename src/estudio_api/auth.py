"""Login pelo `/api/eu` do Cérebro, com limite de tentativas antes de chamá-lo."""

from __future__ import annotations

import secrets
import sqlite3
import time
from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, Field

from .db import agora_iso
from .deps import COOKIE, banco, hash_sessao, sessao
from .erros import ErroApi

router = APIRouter(prefix="/api/session")

DURACAO_SESSAO = timedelta(hours=12)
JANELA_CURTA_S, MAX_FALHAS_CURTA = 15 * 60, 5
JANELA_DIA_S, MAX_FALHAS_DIA, BLOQUEIO_S = 24 * 3600, 20, 3600


class Login(BaseModel):
    usuario: str = Field(min_length=1, max_length=200)
    senha: str = Field(min_length=1, max_length=1000)


def _sessao_front(usuario: str, *, supabase: bool = False) -> dict:
    """Formato de sessão consumido pelo frontend."""
    return {
        "userName": usuario,
        "userEmail": usuario if supabase else "",
        "authSource": "supabase" if supabase else "second-brain",
        "agentEnvironment": "Cérebro",
        "connected": True,
    }


def _bloqueado(conn: sqlite3.Connection, agora: float) -> bool:
    curtas = conn.execute(
        "SELECT count(*) FROM tentativas_login WHERE ocorrida_em > ?", (agora - JANELA_CURTA_S,)
    ).fetchone()[0]
    if curtas >= MAX_FALHAS_CURTA:
        return True
    dia, ultima = conn.execute(
        "SELECT count(*), max(ocorrida_em) FROM tentativas_login WHERE ocorrida_em > ?",
        (agora - JANELA_DIA_S,),
    ).fetchone()
    return dia >= MAX_FALHAS_DIA and agora - ultima < BLOQUEIO_S


@router.post("/login")
def login(
    dados: Login, request: Request, response: Response, conn: sqlite3.Connection = Depends(banco)
) -> dict:
    if request.app.state.settings.supabase_auth_enabled:
        raise ErroApi(410, "LOGIN_SUPABASE", "O login do Estúdio é feito pelo Supabase.")
    agora = time.time()
    # O limite vem antes da chamada: o /api/eu do Cérebro não tem limite próprio.
    if _bloqueado(conn, agora):
        raise ErroApi(
            429, "MUITAS_TENTATIVAS", "Muitas tentativas de login. Espere e tente de novo."
        )
    if not request.app.state.cerebro.login_valido(dados.usuario, dados.senha):
        conn.execute("INSERT INTO tentativas_login (ocorrida_em) VALUES (?)", (agora,))
        raise ErroApi(401, "LOGIN_INVALIDO", "Usuário ou senha do Cérebro incorretos.")

    valor = secrets.token_urlsafe(32)
    expira = datetime.now(UTC) + DURACAO_SESSAO
    conn.execute(
        "INSERT INTO sessoes (id, usuario, criada_em, expira_em) VALUES (?, ?, ?, ?)",
        (
            hash_sessao(valor),
            dados.usuario,
            agora_iso(),
            expira.isoformat(timespec="seconds").replace("+00:00", "Z"),
        ),
    )
    response.set_cookie(
        COOKIE,
        valor,
        max_age=int(DURACAO_SESSAO.total_seconds()),
        path="/api",
        httponly=True,
        secure=True,
        samesite="strict",
    )
    return _sessao_front(dados.usuario)


@router.get("")
def obter(linha: sqlite3.Row = Depends(sessao)) -> dict:
    if isinstance(linha, dict):
        return _sessao_front(linha["email"], supabase=True)
    return _sessao_front(linha["usuario"])


@router.post("/logout", status_code=204)
def logout(
    response: Response,
    linha: sqlite3.Row = Depends(sessao),
    conn: sqlite3.Connection = Depends(banco),
) -> None:
    if isinstance(linha, sqlite3.Row):
        conn.execute("UPDATE sessoes SET revogada = 1 WHERE id = ?", (linha["id"],))
    response.delete_cookie(COOKIE, path="/api", httponly=True, secure=True, samesite="strict")
