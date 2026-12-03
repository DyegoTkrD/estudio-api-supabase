"""Tela Histórico: atividades (índice do que aconteceu) e registros manuais do Dyego.

A atividade guarda título e detalhe curtos montados pelo servidor, nunca texto de mensagem nem
conteúdo de arquivo: o histórico é índice, não cópia (regra 4).
"""

from __future__ import annotations

import sqlite3
from datetime import date

from fastapi import APIRouter, Depends, Query, Response
from pydantic import BaseModel, Field, field_validator

from .db import agora_iso
from .deps import banco, sessao
from .erros import ErroApi

router = APIRouter(prefix="/api", dependencies=[Depends(sessao)])

LIMITE_HISTORICO = 500


@router.get("/history")
def historico(
    project_id: str | None = Query(None, alias="projectId"),
    conn: sqlite3.Connection = Depends(banco),
) -> list[dict]:
    sql = (
        "SELECT a.id, a.projeto_id, coalesce(p.nome, '') AS nome, a.tipo, a.titulo, a.detalhe,"
        " a.ocorrida_em FROM atividades a LEFT JOIN projetos p ON p.id = a.projeto_id"
    )
    args: tuple = ()
    if project_id:
        sql += " WHERE a.projeto_id = ?"
        args = (project_id,)
    sql += " ORDER BY a.ocorrida_em DESC, a.id DESC LIMIT ?"
    linhas = conn.execute(sql, (*args, LIMITE_HISTORICO)).fetchall()
    return [
        {
            "id": str(r["id"]),
            "projectId": r["projeto_id"],
            "projectName": r["nome"],
            "type": r["tipo"],
            "title": r["titulo"],
            "detail": r["detalhe"],
            "occurredAt": r["ocorrida_em"],
        }
        for r in linhas
    ]


class NovoRegistro(BaseModel):
    date: str
    title: str = Field(max_length=200)
    notes: str = Field("", max_length=10_000)
    projectId: str | None = None

    @field_validator("date")
    @classmethod
    def data_valida(cls, valor: str) -> str:
        try:
            date.fromisoformat(valor)
        except ValueError:
            raise ValueError("data inválida (AAAA-MM-DD)") from None
        if len(valor) != 10:
            raise ValueError("data inválida (AAAA-MM-DD)")
        return valor

    @field_validator("title")
    @classmethod
    def titulo_preenchido(cls, valor: str) -> str:
        if not valor.strip():
            raise ValueError("informe o título")
        return valor.strip()


def _registro(r: sqlite3.Row) -> dict:
    out = {"id": str(r["id"]), "date": r["data"], "title": r["titulo"], "notes": r["notas"]}
    if r["projeto_id"]:
        out["projectId"] = r["projeto_id"]
    if r["projeto_nome"]:
        out["projectName"] = r["projeto_nome"]
    return out


@router.get("/work-logs")
def listar_registros(conn: sqlite3.Connection = Depends(banco)) -> list[dict]:
    linhas = conn.execute("SELECT * FROM registros ORDER BY data DESC, id DESC").fetchall()
    return [_registro(r) for r in linhas]


@router.post("/work-logs", status_code=201)
def criar_registro(dados: NovoRegistro, conn: sqlite3.Connection = Depends(banco)) -> dict:
    nome = None
    if dados.projectId:
        linha = conn.execute(
            "SELECT nome FROM projetos WHERE id = ?", (dados.projectId,)
        ).fetchone()
        if linha is None:
            raise ErroApi(404, "PROJETO_NAO_ENCONTRADO", "Projeto não encontrado.")
        nome = linha["nome"]
    cur = conn.execute(
        "INSERT INTO registros (data, titulo, projeto_id, projeto_nome, notas, criado_em)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        (dados.date, dados.title, dados.projectId, nome, dados.notes.strip(), agora_iso()),
    )
    return _registro(
        conn.execute("SELECT * FROM registros WHERE id = ?", (cur.lastrowid,)).fetchone()
    )


@router.delete("/work-logs/{registro_id}", status_code=204)
def apagar_registro(registro_id: str, conn: sqlite3.Connection = Depends(banco)) -> Response:
    if not registro_id.isdigit():
        raise ErroApi(404, "REGISTRO_NAO_ENCONTRADO", "Registro não encontrado.")
    if conn.execute("DELETE FROM registros WHERE id = ?", (int(registro_id),)).rowcount == 0:
        raise ErroApi(404, "REGISTRO_NAO_ENCONTRADO", "Registro não encontrado.")
    return Response(status_code=204)
