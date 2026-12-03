"""Exportação: o ZIP é o `HEAD`, então só o aprovado sai (regra 5), por construção."""

from __future__ import annotations

import re
import sqlite3
import unicodedata
from datetime import date

from fastapi import APIRouter, Depends, Request
from fastapi.responses import StreamingResponse

from . import diffs
from .db import atividade
from .deps import banco, sessao
from .projetos import linha_projeto, repo_de

router = APIRouter(prefix="/api/projects", dependencies=[Depends(sessao)])


def nome_de_arquivo(nome: str) -> str:
    base = unicodedata.normalize("NFKD", nome).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", "-", base).strip("-")[:60] or "projeto"


@router.get("/{projeto_id}/export.zip")
def exportar(
    projeto_id: str, request: Request, conn: sqlite3.Connection = Depends(banco)
) -> StreamingResponse:
    linha = linha_projeto(conn, projeto_id)
    repo = repo_de(request, projeto_id)
    with repo.trava:
        # O commit fica fixo aqui: um aceite durante o download não muda o arquivo pela metade.
        commit = repo.head()
        pendentes = len(diffs.pendentes(repo))
    pasta = nome_de_arquivo(linha["nome"])
    arquivo = f"{pasta}-{date.today().isoformat()}.zip"
    atividade(conn, projeto_id, "exportacao", "Projeto exportado", arquivo)
    return StreamingResponse(
        repo.arquivo_zip(commit, pasta),
        media_type="application/zip",
        headers={
            "content-disposition": f'attachment; filename="{arquivo}"',
            "x-estudio-pendentes": str(pendentes),
            "cache-control": "no-store",
        },
    )
