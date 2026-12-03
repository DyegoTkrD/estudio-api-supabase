"""Conversa com o agente: mensagem vira turno no Cérebro; o resultado volta como diff pendente."""

from __future__ import annotations

import logging
import secrets
import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field

from . import diffs
from .cerebro import SessaoInexistente
from .db import agora_iso, atividade
from .deps import banco, sessao
from .erros import ErroApi
from .projetos import (
    comando_front,
    juntar_saida,
    linha_projeto,
    mensagem_front,
    repo_de,
    resumo,
    workspace,
)

log = logging.getLogger("estudio_api")
router = APIRouter(prefix="/api", dependencies=[Depends(sessao)])

TERMINAIS = {"ok", "falha", "cancelada", "expirada"}
MAX_TEXTO = 32_000  # teto do Cérebro por mensagem
PERDIDA = {"status": "falha", "erro": "Execução perdida no Cérebro."}
RESERVA_VELHA = timedelta(seconds=120)


class NovaMensagem(BaseModel):
    content: str = Field(min_length=1, max_length=MAX_TEXTO)


def sessao_cerebro(
    request: Request, conn: sqlite3.Connection, linha: sqlite3.Row, nova: bool = False
) -> int:
    """Uma sessão do Cérebro por projeto, criada no primeiro turno e reusada."""
    if linha["cerebro_sessao_id"] is not None and not nova:
        return int(linha["cerebro_sessao_id"])
    sid = request.app.state.cerebro.criar_sessao(linha["id"], f"Estúdio: {linha['nome']}")
    conn.execute("UPDATE projetos SET cerebro_sessao_id = ? WHERE id = ?", (sid, linha["id"]))
    return sid


def na_sessao[T](
    request: Request, conn: sqlite3.Connection, linha: sqlite3.Row, pedir: Callable[[int], T]
) -> T:
    """Faz o pedido na sessão do projeto; se o Cérebro não a conhece mais, uma vez com outra."""
    try:
        return pedir(sessao_cerebro(request, conn, linha))
    except SessaoInexistente:
        # Cérebro reinstalado: a sessão gravada não existe mais.
        conn.execute("UPDATE projetos SET cerebro_sessao_id = NULL WHERE id = ?", (linha["id"],))
        return pedir(sessao_cerebro(request, conn, linha, nova=True))


def reservar_execucao(
    conn: sqlite3.Connection,
    projeto_id: str,
    tipo: str,
    comando: str | None = None,
    saida: str | None = None,
) -> str:
    """Grava a execução antes de chamar o Cérebro; o índice único barra a segunda ativa."""
    run_id = secrets.token_hex(8)
    try:
        conn.execute(
            "INSERT INTO execucoes (id, projeto_id, tipo, status, inicio, comando, saida)"
            " VALUES (?, ?, ?, 'fila', ?, ?, ?)",
            (run_id, projeto_id, tipo, agora_iso(), comando, saida),
        )
    except sqlite3.IntegrityError as exc:
        raise ErroApi(
            409, "EXECUCAO_EM_ANDAMENTO", "Espere a execução atual terminar ou cancele."
        ) from exc
    return run_id


def _encerrar_reserva_velha(conn: sqlite3.Connection, ex: sqlite3.Row) -> bool:
    """Reserva que nunca chegou ao Cérebro (processo morreu no meio) vira `falha` após 120 s."""
    if ex["cerebro_run_id"] is not None or ex["status"] not in ("fila", "rodando"):
        return False
    if datetime.now(UTC) - datetime.fromisoformat(ex["inicio"]) < RESERVA_VELHA:
        return False
    return (
        conn.execute(
            "UPDATE execucoes SET status = 'falha', fim = ?, erro = ?"
            " WHERE id = ? AND status IN ('fila', 'rodando') AND cerebro_run_id IS NULL",
            (agora_iso(), "A execução não chegou ao Cérebro.", ex["id"]),
        ).rowcount
        == 1
    )


def iniciar_execucao(conn: sqlite3.Connection, run_id: str, turno: Callable[[], int]) -> None:
    """Chama o Cérebro para a execução reservada; se ele não aceita, a reserva vira `falha`."""
    try:
        cerebro_run_id = turno()
    except BaseException:
        conn.execute(
            "UPDATE execucoes SET status = 'falha', fim = ?, erro = ? WHERE id = ?",
            (agora_iso(), "O Cérebro não aceitou o pedido.", run_id),
        )
        raise
    conn.execute("UPDATE execucoes SET cerebro_run_id = ? WHERE id = ?", (cerebro_run_id, run_id))


@router.post("/projects/{projeto_id}/messages", status_code=202)
def enviar_mensagem(
    projeto_id: str,
    dados: NovaMensagem,
    request: Request,
    conn: sqlite3.Connection = Depends(banco),
) -> dict:
    linha = linha_projeto(conn, projeto_id)
    repo = repo_de(request, projeto_id)
    # Pendentes antes da reserva: se o git falha aqui, não sobra reserva presa. Sob a trava,
    # nenhum resultado é aplicado entre a checagem e a reserva.
    with repo.trava:
        # O agente parte do aprovado (HEAD): com pendente em work/, o diff dele conflitaria.
        if diffs.pendentes(repo):
            raise ErroApi(
                409,
                "DECIDA_PENDENTES",
                "Aceite ou descarte as alterações pendentes antes de pedir outra.",
            )
        run_id = reservar_execucao(conn, projeto_id, "agente")
    cerebro = request.app.state.cerebro

    def turno() -> int:
        cerebro.registrar_projeto(projeto_id, repo.bundle_main())
        return na_sessao(
            request, conn, linha, lambda sid: cerebro.enviar(sid, dados.content, False)
        )

    iniciar_execucao(conn, run_id, turno)
    msg_id = secrets.token_hex(8)
    conn.execute(
        "INSERT INTO mensagens (id, projeto_id, papel, conteudo, criado_em, run_id)"
        " VALUES (?, ?, 'usuario', ?, ?, ?)",
        (msg_id, projeto_id, dados.content, agora_iso(), run_id),
    )
    atividade(conn, projeto_id, "conversa", "Mensagem enviada ao agente")
    m = conn.execute("SELECT * FROM mensagens WHERE id = ?", (msg_id,)).fetchone()
    return {"runId": run_id, "userMessage": mensagem_front(m)}


ROTULOS = {
    "agente": [
        ("Na fila do Cérebro", "Esperando o worker"),
        ("Agente trabalhando", "O agente lê e altera o projeto"),
        ("Alterações prontas", "Diff pendente de revisão"),
    ],
    "comando": [
        ("Na fila do Cérebro", "Esperando o worker"),
        ("Comando rodando", "No worker, sobre o estado aprovado"),
        ("Comando terminado", "Saída e código de saída prontos"),
    ],
}


def _passos(status: str, tipo: str) -> tuple[list[dict], int]:
    ordem = ["fila", "rodando", "fim"]
    # Terminal sem `ok` para antes do último passo, sem passo em andamento.
    feitos = {"fila": 0, "rodando": 1, "ok": 3}.get(status, 2)
    atual = feitos if status in ("fila", "rodando") else -1
    rotulos = ROTULOS.get(tipo, ROTULOS["agente"])
    passos = []
    for i, (rotulo, detalhe) in enumerate(rotulos):
        estado = "concluido" if i < feitos else "em_andamento" if i == atual else "aguardando"
        passos.append({"id": ordem[i], "label": rotulo, "detail": detalhe, "status": estado})
    return passos, 100 if status == "ok" else 10 if status == "fila" else 50


def _finalizar(request: Request, conn: sqlite3.Connection, ex: sqlite3.Row, remoto: dict) -> None:
    """Fecha uma execução em `finalizando`; qualquer erro termina em `falha`, nunca preso."""
    try:
        _gravar_fim(request, conn, ex, remoto)
    except Exception as exc:
        log.warning("fim não gravado run=%s erro=%s", ex["id"], type(exc).__name__)
        try:  # se até isto falhar, a varredura do boot encerra a linha
            conn.execute(
                "UPDATE execucoes SET status = 'falha', fim = ?, erro = ?"
                " WHERE id = ? AND status = 'finalizando'",
                (agora_iso(), "Não deu para gravar o fim da execução.", ex["id"]),
            )
        except sqlite3.Error:
            log.warning("falha não gravada run=%s", ex["id"])


def _gravar_fim(request: Request, conn: sqlite3.Connection, ex: sqlite3.Row, remoto: dict) -> None:
    """Grava o estado final; em `ok`, aplica o resultado em work/ sem commit (regra 5)."""
    if ex["tipo"] == "comando":
        _gravar_fim_comando(request, conn, ex, remoto)
        return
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


LOCKFILE_EM_CONFLITO = (
    "[Estúdio] lockfile não aplicado: há alteração pendente no mesmo arquivo."
    " Decida as pendentes e rode de novo."
)
PASSOU_DO_TEMPO = "[Estúdio] O comando passou de 600 s e foi interrompido."


def _gravar_fim_comando(
    request: Request, conn: sqlite3.Connection, ex: sqlite3.Row, remoto: dict
) -> None:
    """Código e saída do comando; lockfile que ele mudou vira diff pendente, como o do agente.

    Fim por tempo é `ok` com o CommandRun em `falha`: o `waitRun` do front só entrega o
    `result` (e a saída parcial) em `ok`. `cancelada` fica como está: foi o Dyego quem pediu.
    """
    status = remoto["status"]
    erro = remoto.get("erro")
    codigo = remoto.get("codigo")
    codigo = codigo if isinstance(codigo, int) and not isinstance(codigo, bool) else None
    sufixo = None
    expirou = status == "expirada"
    if expirou:
        status, erro, codigo, sufixo = "ok", None, None, PASSOU_DO_TEMPO
    elif status == "ok" and remoto.get("tem_resultado"):
        try:
            bundle, base = request.app.state.cerebro.resultado(ex["cerebro_run_id"])
            repo_de(request, ex["projeto_id"]).aplicar_resultado(bundle, ex["cerebro_run_id"], base)
        except ErroApi as exc:
            log.warning("resultado não aplicado run=%s erro=%s", ex["id"], exc.codigo)
            if exc.codigo == "CONFLITO_AO_APLICAR":
                sufixo = LOCKFILE_EM_CONFLITO  # o comando rodou; só o lockfile ficou de fora
            else:
                status, erro = "falha", exc.detalhe
        except Exception as exc:
            log.warning("resultado não aplicado run=%s erro=%s", ex["id"], type(exc).__name__)
            status, erro = "falha", "Não deu para aplicar o resultado."
    conn.execute(
        "UPDATE execucoes SET status = ?, fim = ?, erro = ?, codigo_saida = ?, saida = ?"
        " WHERE id = ?",
        (
            status,
            agora_iso(),
            erro,
            codigo,
            juntar_saida(ex["saida"], remoto.get("saida"), sufixo),
            ex["id"],
        ),
    )
    if expirou:
        desfecho = "passou do tempo"
    elif status != "ok":
        desfecho = status
    elif codigo == 0:
        desfecho = "sucesso"
    else:
        desfecho = "falha" if codigo is None else f"falha (código {codigo})"
    atividade(conn, ex["projeto_id"], "execucao", f"Comando {ex['comando']}: {desfecho}")


def _execucao(conn: sqlite3.Connection, run_id: str) -> sqlite3.Row:
    ex = conn.execute("SELECT * FROM execucoes WHERE id = ?", (run_id,)).fetchone()
    if ex is None:
        raise ErroApi(404, "EXECUCAO_NAO_ENCONTRADA", "Execução não encontrada.")
    return ex


def _reivindicar(conn: sqlite3.Connection, run_id: str) -> bool:
    """Só uma requisição finaliza: quem passa a linha de ativa para `finalizando`."""
    return (
        conn.execute(
            "UPDATE execucoes SET status = 'finalizando'"
            " WHERE id = ? AND status IN ('fila', 'rodando')",
            (run_id,),
        ).rowcount
        == 1
    )


@router.get("/runs/{run_id}")
def obter_execucao(
    run_id: str, request: Request, conn: sqlite3.Connection = Depends(banco)
) -> dict:
    ex = _execucao(conn, run_id)
    if _encerrar_reserva_velha(conn, ex):
        ex = _execucao(conn, run_id)
    if ex["status"] in ("fila", "rodando") and ex["cerebro_run_id"] is not None:
        try:
            remoto = request.app.state.cerebro.execucao(ex["cerebro_run_id"])
        except ErroApi as exc:
            if exc.status != 404:
                raise
            remoto = PERDIDA  # Cérebro reinstalado ou execução apagada: sem isso, trava o projeto
        if remoto["status"] in TERMINAIS:
            if _reivindicar(conn, run_id):
                _finalizar(request, conn, ex, remoto)
        elif remoto["status"] != ex["status"]:
            conn.execute(
                # `finalizando` já tem dono; não volta a ativa.
                "UPDATE execucoes SET status = ? WHERE id = ? AND status IN ('fila', 'rodando')",
                (remoto["status"], run_id),
            )
        ex = _execucao(conn, run_id)

    status = "rodando" if ex["status"] == "finalizando" else ex["status"]  # interno
    passos, percentual = _passos(status, ex["tipo"])
    estado: dict = {"id": ex["id"], "status": status, "steps": passos, "percent": percentual}
    if ex["erro"]:
        estado["error"] = ex["erro"]
    if ex["status"] == "ok":
        if ex["tipo"] == "criacao":
            estado["result"] = resumo(request, conn, linha_projeto(conn, ex["projeto_id"]))
        elif ex["tipo"] == "comando":
            # Terminou com qualquer código: `ok` aqui, sucesso/falha no CommandRun (contrato).
            estado["result"] = {
                "run": comando_front(ex),
                "workspace": workspace(request, conn, ex["projeto_id"]),
            }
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
    ex = _execucao(conn, run_id)
    if ex["status"] in ("cancelada", "finalizando"):
        return  # finalizando: terminou antes do cancelar, como o JA_TERMINOU
    if ex["status"] in TERMINAIS:
        raise ErroApi(409, "EXECUCAO_TERMINADA", "A execução já terminou.")
    if ex["cerebro_run_id"] is None:
        if _encerrar_reserva_velha(conn, ex):
            return
        raise ErroApi(409, "EXECUCAO_INICIANDO", "A execução está começando; tente de novo.")
    try:
        request.app.state.cerebro.cancelar(ex["cerebro_run_id"])
    except ErroApi as exc:
        if exc.codigo == "JA_TERMINOU":
            return  # terminou antes do cancelar; a próxima consulta grava o fim
        if exc.status != 404:
            raise
        if _reivindicar(conn, run_id):
            _finalizar(request, conn, ex, PERDIDA)
        return
    if conn.execute(
        "UPDATE execucoes SET status = 'cancelada', fim = ?"
        " WHERE id = ? AND status IN ('fila', 'rodando')",
        (agora_iso(), run_id),
    ).rowcount:
        atividade(conn, ex["projeto_id"], "execucao", "Execução cancelada")
