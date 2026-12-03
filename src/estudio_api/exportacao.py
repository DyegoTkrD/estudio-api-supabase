"""Exportação: o ZIP é o `HEAD`, então só o aprovado sai (regra 5), por construção."""

from __future__ import annotations

import itertools
import sqlite3
from datetime import date

from fastapi import APIRouter, Depends, Request
from fastapi.responses import StreamingResponse

from . import diffs
from .db import atividade, conectar
from .deps import banco, sessao
from .projetos import linha_projeto, repo_de, slug

router = APIRouter(prefix="/api/projects", dependencies=[Depends(sessao)])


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
    pasta = slug(linha["nome"], 60)
    arquivo = f"{pasta}-{date.today().isoformat()}.zip"
    caminho_db = request.app.state.settings.data_dir / "estudio.db"

    def registrar(total: int) -> None:
        # Fim do envio, depois que a conexão da requisição já fechou: conexão própria.
        nova = conectar(caminho_db)
        try:
            atividade(
                nova, projeto_id, "exportacao", "Projeto exportado", f"{arquivo} · {total} bytes"
            )
        finally:
            nova.close()

    pedacos = repo.arquivo_zip(commit, pasta, registrar)
    primeiro = next(pedacos)  # falha do git antes de qualquer byte vira 500, não 200 vazio
    return StreamingResponse(
        itertools.chain([primeiro], pedacos),
        media_type="application/zip",
        headers={
            "content-disposition": f'attachment; filename="{arquivo}"',
            "x-estudio-pendentes": str(pendentes),
            "cache-control": "no-store",
        },
    )
