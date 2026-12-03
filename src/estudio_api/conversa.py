"""Conversa com o agente: mensagem vira turno no Cérebro; o resultado volta como diff pendente."""

from __future__ import annotations

import logging
import secrets
import sqlite3
import threading

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field

from . import diffs
from .db import agora_iso, atividade
from .deps import banco, sessao
from .erros import ErroApi
from .projetos import linha_projeto, mensagem_front, repo_de, resumo, workspace

log = logging.getLogger("estudio_api")
router = APIRouter(prefix="/api", dependencies=[Depends(sessao)])

TERMINAIS = {"ok", "falha", "cancelada", "expirada"}
MAX_TEXTO = 32_000  # teto do Cérebro por mensagem
PERDIDA = {"status": "falha", "erro": "Execução perdida no Cérebro."}
# shortcut: trava de processo único; com mais de um worker do uvicorn, trocar por trava no SQLite
_aplicando = threading.Lock()


class NovaMensagem(BaseModel):
    content: str = Field(min_length=1, max_length=MAX_TEXTO)


def sessao_cerebro(request: Request, conn: sqlite3.Connection, linha: sqlite3.Row) -> int:
    """Uma sessão do Cérebro por projeto, criada no primeiro turno e reusada."""
    if linha["cerebro_sessao_id"] is not None:
        return int(linha["cerebro_sessao_id"])
    sid = request.app.state.cerebro.criar_sessao(linha["id"], f"Estúdio: {linha['nome']}")
    conn.execute("UPDATE projetos SET cerebro_sessao_id = ? WHERE id = ?", (sid, linha["id"]))
    return sid


def nova_execucao(conn: sqlite3.Connection, projeto_id: str, tipo: str, cerebro_run_id: int) -> str:
    run_id = secrets.token_hex(8)
    conn.execute(
        "INSERT INTO execucoes (id, projeto_id, tipo, cerebro_run_id, status, inicio)"
        " VALUES (?, ?, ?, ?, 'fila', ?)",
        (run_id, projeto_id, tipo, cerebro_run_id, agora_iso()),
    )
    return run_id


def _sem_execucao_ativa(conn: sqlite3.Connection, projeto_id: str) -> None:
    if conn.execute(
        "SELECT 1 FROM execucoes WHERE projeto_id = ? AND status IN ('fila', 'rodando')",
        (projeto_id,),
    ).fetchone():
        raise ErroApi(409, "EXECUCAO_EM_ANDAMENTO", "Espere a execução atual terminar ou cancele.")


@router.post("/projects/{projeto_id}/messages", status_code=202)
def enviar_mensagem(
    projeto_id: str,
    dados: NovaMensagem,
    request: Request,
    conn: sqlite3.Connection = Depends(banco),
) -> dict:
    linha = linha_projeto(conn, projeto_id)
    _sem_execucao_ativa(conn, projeto_id)
    repo = repo_de(request, projeto_id)
    # O agente parte do aprovado (HEAD): com pendente em work/, o diff dele conflitaria.
    if diffs.pendentes(repo):
        raise ErroApi(
            409,
            "DECIDA_PENDENTES",
            "Aceite ou descarte as alterações pendentes antes de pedir outra.",
        )
    cerebro = request.app.state.cerebro
    cerebro.registrar_projeto(projeto_id, repo.bundle_main())
    sid = sessao_cerebro(request, conn, linha)
    run_id = nova_execucao(conn, projeto_id, "agente", cerebro.enviar(sid, dados.content, False))
    msg_id = secrets.token_hex(8)
    conn.execute(
        "INSERT INTO mensagens (id, projeto_id, papel, conteudo, criado_em, run_id)"
        " VALUES (?, ?, 'usuario', ?, ?, ?)",
        (msg_id, projeto_id, dados.content, agora_iso(), run_id),
    )
    atividade(conn, projeto_id, "conversa", "Mensagem enviada ao agente")
    m = conn.execute("SELECT * FROM mensagens WHERE id = ?", (msg_id,)).fetchone()
    return {"runId": run_id, "userMessage": mensagem_front(m)}


def _passos(status: str) -> tuple[list[dict], int]:
    ordem = ["fila", "rodando", "fim"]
    # Terminal sem `ok` para antes de "Alterações prontas", sem passo em andamento.
    feitos = {"fila": 0, "rodando": 1, "ok": 3}.get(status, 2)
    atual = feitos if status in ("fila", "rodando") else -1
    rotulos = [
        ("Na fila do Cérebro", "Esperando o worker"),
        ("Agente trabalhando", "O agente lê e altera o projeto"),
        ("Alterações prontas", "Diff pendente de revisão"),
    ]
    passos = []
    for i, (rotulo, detalhe) in enumerate(rotulos):
        estado = "concluido" if i < feitos else "em_andamento" if i == atual else "aguardando"
        passos.append({"id": ordem[i], "label": rotulo, "detail": detalhe, "status": estado})
    return passos, 100 if status == "ok" else 10 if status == "fila" else 50


def _finalizar(request: Request, conn: sqlite3.Connection, ex: sqlite3.Row, remoto: dict) -> None:
    """Grava o estado final; em `ok`, aplica o resultado em work/ sem commit (regra 5)."""
    status = remoto["status"]
    erro = remoto.get("erro")
    if status == "ok":
        cerebro = request.app.state.cerebro
        try:
            if remoto.get("tem_resultado"):
                bundle, base = cerebro.resultado(ex["cerebro_run_id"])
                repo_de(request, ex["projeto_id"]).aplicar_resultado(
                    bundle, ex["cerebro_run_id"], base
                )
        except Exception as exc:  # qualquer falha ao baixar/aplicar encerra; nada é reprocessado
            log.warning("resultado não aplicado run=%s erro=%s", ex["id"], type(exc).__name__)
            status = "falha"
            erro = exc.detalhe if isinstance(exc, ErroApi) else "Não deu para aplicar o resultado."
        else:
            conn.execute(
                "INSERT INTO mensagens (id, projeto_id, papel, conteudo, criado_em, run_id)"
                " VALUES (?, ?, 'agente', ?, ?, ?)",
                (
                    secrets.token_hex(8),
                    ex["projeto_id"],
                    remoto.get("resposta") or "Pronto.",
                    agora_iso(),
                    ex["id"],
                ),
            )
    conn.execute(
        "UPDATE execucoes SET status = ?, fim = ?, erro = ? WHERE id = ?",
        (status, agora_iso(), erro, ex["id"]),
    )
    atividade(conn, ex["projeto_id"], "execucao", f"Execução do agente: {status}")


def _execucao(conn: sqlite3.Connection, run_id: str) -> sqlite3.Row:
    ex = conn.execute("SELECT * FROM execucoes WHERE id = ?", (run_id,)).fetchone()
    if ex is None:
        raise ErroApi(404, "EXECUCAO_NAO_ENCONTRADA", "Execução não encontrada.")
    return ex


@router.get("/runs/{run_id}")
def obter_execucao(
    run_id: str, request: Request, conn: sqlite3.Connection = Depends(banco)
) -> dict:
    ex = _execucao(conn, run_id)
    if ex["status"] not in TERMINAIS:
        try:
            remoto = request.app.state.cerebro.execucao(ex["cerebro_run_id"])
        except ErroApi as exc:
            if exc.status != 404:
                raise
            remoto = PERDIDA  # Cérebro reinstalado ou execução apagada: sem isso, trava o projeto
        with _aplicando:
            ex = _execucao(conn, run_id)  # outra consulta pode ter finalizado enquanto esperava
            if ex["status"] not in TERMINAIS:
                if remoto["status"] in TERMINAIS:
                    _finalizar(request, conn, ex, remoto)
                elif remoto["status"] != ex["status"]:
                    conn.execute(
                        "UPDATE execucoes SET status = ? WHERE id = ?", (remoto["status"], run_id)
                    )
        ex = _execucao(conn, run_id)

    passos, percentual = _passos(ex["status"])
    estado: dict = {"id": ex["id"], "status": ex["status"], "steps": passos, "percent": percentual}
    if ex["erro"]:
        estado["error"] = ex["erro"]
    if ex["status"] == "ok":
        if ex["tipo"] == "criacao":
            estado["result"] = resumo(request, conn, linha_projeto(conn, ex["projeto_id"]))
        else:
            resposta = conn.execute(
                "SELECT * FROM mensagens WHERE run_id = ? AND papel = 'agente'", (run_id,)
            ).fetchone()
            estado["result"] = {
                "agentMessage": mensagem_front(resposta),
                "workspace": workspace(request, conn, ex["projeto_id"]),
            }
    return estado


@router.post("/runs/{run_id}/cancel", status_code=204)
def cancelar(run_id: str, request: Request, conn: sqlite3.Connection = Depends(banco)) -> None:
    with _aplicando:
        ex = _execucao(conn, run_id)
        if ex["status"] == "cancelada":
            return
        if ex["status"] in TERMINAIS:
            raise ErroApi(409, "EXECUCAO_TERMINADA", "A execução já terminou.")
        try:
            request.app.state.cerebro.cancelar(ex["cerebro_run_id"])
        except ErroApi as exc:
            if exc.codigo == "JA_TERMINOU":
                return  # terminou antes do cancelar; a próxima consulta grava o fim
            if exc.status != 404:
                raise
            _finalizar(request, conn, ex, PERDIDA)
            return
        conn.execute(
            "UPDATE execucoes SET status = 'cancelada', fim = ? WHERE id = ?", (agora_iso(), run_id)
        )
        atividade(conn, ex["projeto_id"], "execucao", "Execução cancelada")
