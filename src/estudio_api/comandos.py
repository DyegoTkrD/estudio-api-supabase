"""Comandos do projeto (testes, scripts, instalação) no worker do Cérebro, sobre o aprovado.

A lista de formas aceitas é do Cérebro (`COMANDO_RECUSADO` com as formas no `detail`), e é ele
quem diz se o comando instala (`instalacao` no 202); aqui só o tamanho do texto. Estado,
cancelamento e fim pelas rotas de execução de `conversa.py`. A saída fica em `execucoes.saida`
e nunca no log (regra 4).
"""

from __future__ import annotations

import sqlite3

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel

from . import diffs
from .conversa import iniciar_execucao, na_sessao, reservar_execucao
from .db import agora_iso, atividade
from .deps import banco, sessao
from .erros import ErroApi
from .projetos import linha_projeto, repo_de

router = APIRouter(prefix="/api", dependencies=[Depends(sessao)])

MAX_COMANDO = 300  # o mesmo teto do Cérebro: acima dele, 400 nosso e não 502
AVISO_PENDENTES = (
    "[Estúdio] Há alterações pendentes de revisão; o comando roda sobre o estado aprovado,"
    " sem elas.\n"
)


class NovoComando(BaseModel):
    command: str


@router.post("/projects/{projeto_id}/commands", status_code=202)
def rodar_comando(
    projeto_id: str,
    dados: NovoComando,
    request: Request,
    conn: sqlite3.Connection = Depends(banco),
) -> dict:
    comando = dados.command.strip()
    if not comando or "\n" in comando or "\r" in comando or "\0" in comando:
        raise ErroApi(400, "ENTRADA_INVALIDA", "Informe um comando de uma linha.")
    if len(comando) > MAX_COMANDO:
        raise ErroApi(400, "ENTRADA_INVALIDA", f"O comando passa de {MAX_COMANDO} caracteres.")
    linha = linha_projeto(conn, projeto_id)
    repo = repo_de(request, projeto_id)
    # Pendentes não bloqueiam: a base é o aprovado (HEAD), e a saída avisa isso.
    with repo.trava:
        aviso = AVISO_PENDENTES if diffs.pendentes(repo) else None
        run_id = reservar_execucao(conn, projeto_id, "comando", comando, aviso)
    cerebro = request.app.state.cerebro
    instalacao = False

    def pedido() -> int:
        nonlocal instalacao
        cerebro.registrar_projeto(projeto_id, repo.bundle_main())
        cerebro_run_id, instalacao = na_sessao(
            request, conn, linha, lambda sid: cerebro.comando(sid, comando)
        )
        return cerebro_run_id

    try:
        iniciar_execucao(conn, run_id, pedido)
    except ErroApi as exc:
        if exc.codigo == "COMANDO_RECUSADO":
            # Nada foi enfileirado: a reserva some, sem execução fantasma na lista.
            conn.execute("DELETE FROM execucoes WHERE id = ?", (run_id,))
        raise
    if instalacao:
        conn.execute(
            "INSERT INTO permissoes (projeto_id, tipo, detalhe, concedida_em)"
            " VALUES (?, 'rede', ?, ?)",
            (projeto_id, comando, agora_iso()),
        )
    atividade(conn, projeto_id, "execucao", f"Comando {comando}")
    return {"runId": run_id}
