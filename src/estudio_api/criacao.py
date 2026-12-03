"""Projeto novo a partir de texto: perguntas e plano só leem; arquivos só depois do "confirmo".

Perguntas e plano rodam num projeto-rascunho vazio, oculto da listagem, em turno
`somente_leitura`. O agente responde JSON entre marcadores; o servidor valida o formato.
"""

from __future__ import annotations

import contextlib
import json
import re
import shutil
import sqlite3
import time
from typing import Annotated

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field, ValidationError

from .conversa import MAX_TEXTO, iniciar_execucao, reservar_execucao
from .db import atividade
from .deps import banco, sessao
from .erros import ErroApi
from .projetos import criar_projeto, novo_id

router = APIRouter(prefix="/api/projects", dependencies=[Depends(sessao)])

RASCUNHO = "rascunho-criacao"
_JSON = re.compile(r"<<<JSON\s*(.*?)\s*JSON>>>", re.DOTALL)


class ClarificationQuestion(BaseModel):
    id: str = Field(min_length=1, max_length=100)
    question: str = Field(min_length=1, max_length=1000)
    placeholder: str = Field(default="", max_length=500)
    suggestedDefault: str = Field(default="", max_length=1000)  # noqa: N815 (contrato do front)


Passo = Annotated[str, Field(max_length=1000)]
Caminho = Annotated[str, Field(max_length=300)]


class ProposedPlan(BaseModel):
    projectName: str = Field(min_length=1, max_length=100)  # noqa: N815
    description: str = Field(max_length=4000)
    stack: list[str] = Field(max_length=30)
    steps: list[Passo] = Field(min_length=1, max_length=50)
    initialFiles: list[Caminho] = Field(max_length=200)  # noqa: N815


class PedidoPerguntas(BaseModel):
    prompt: str = Field(min_length=1, max_length=8000)


class PedidoPlano(PedidoPerguntas):
    answers: dict[str, str] = Field(default_factory=dict)


class PedidoCriacao(BaseModel):
    plan: ProposedPlan


INSTRUCAO_PERGUNTAS = """Você ajuda a planejar um projeto de software novo. Não crie nem altere \
arquivos. Leia o pedido abaixo e devolva de 2 a 5 perguntas de esclarecimento.
Responda SOMENTE com um JSON entre as linhas <<<JSON e JSON>>>, no formato:
<<<JSON
[{"id": "p1", "question": "...", "placeholder": "...", "suggestedDefault": "..."}]
JSON>>>

Pedido:
"""

INSTRUCAO_PLANO = """Você ajuda a planejar um projeto de software novo. Não crie nem altere \
arquivos. Com o pedido e as respostas abaixo, proponha o plano.
Responda SOMENTE com um JSON entre as linhas <<<JSON e JSON>>>, no formato:
<<<JSON
{"projectName": "...", "description": "...", "stack": ["..."], "steps": ["..."], \
"initialFiles": ["caminho/arquivo"]}
JSON>>>

"""

INSTRUCAO_CRIAR = """Crie o projeto abaixo neste repositório vazio, seguindo o plano aprovado \
pelo usuário. Crie os arquivos iniciais listados; não rode instalação nem comandos de rede.

Plano aprovado (JSON):
"""


def _extrair_json(resposta: str | None):
    m = _JSON.search(resposta or "")
    if not m:
        raise _resposta_invalida()
    try:
        return json.loads(m.group(1))
    except ValueError as exc:
        raise _resposta_invalida() from exc


def _limitado(texto: str) -> str:
    if len(texto) > MAX_TEXTO:
        raise ErroApi(400, "TEXTO_GRANDE_DEMAIS", "Pedido longo demais para o agente; resuma.")
    return texto


def _resposta_invalida() -> ErroApi:
    return ErroApi(
        502,
        "RESPOSTA_DO_AGENTE_INVALIDA",
        "O agente não respondeu no formato esperado. Tente de novo.",
    )


def _rascunho(request: Request, conn: sqlite3.Connection) -> sqlite3.Row:
    linha = conn.execute("SELECT * FROM projetos WHERE id = ?", (RASCUNHO,)).fetchone()
    if linha is None:
        criar_projeto(request, conn, RASCUNHO, "Rascunho de criação", "ia", status="rascunho")
        linha = conn.execute("SELECT * FROM projetos WHERE id = ?", (RASCUNHO,)).fetchone()
    return linha


def _turno_leitura(request: Request, conn: sqlite3.Connection, texto: str, nova_sessao: bool):
    """Turno só de leitura no rascunho, esperado aqui: o front recebe a resposta na chamada."""
    s = request.app.state.settings
    cerebro = request.app.state.cerebro
    linha = _rascunho(request, conn)
    sid = linha["cerebro_sessao_id"]
    if nova_sessao or sid is None:
        sid = cerebro.criar_sessao(RASCUNHO, "Estúdio: criação de projeto")
        conn.execute("UPDATE projetos SET cerebro_sessao_id = ? WHERE id = ?", (sid, RASCUNHO))
    run = cerebro.enviar(sid, _limitado(texto), True)
    limite = time.monotonic() + s.espera_agente_s
    while True:
        try:
            estado = cerebro.execucao(run)
        except ErroApi as exc:
            if exc.status != 404:
                raise
            # 404 ao front diria "projeto não existe"; o que sumiu foi o turno no Cérebro.
            raise ErroApi(502, "AGENTE_FALHOU", "O agente não concluiu.") from exc
        if estado["status"] == "ok":
            # Turno de leitura: um eventual resultado do agente nunca é aplicado.
            return _extrair_json(estado.get("resposta"))
        if estado["status"] in ("falha", "cancelada", "expirada"):
            raise ErroApi(502, "AGENTE_FALHOU", estado.get("erro") or "O agente não concluiu.")
        if time.monotonic() >= limite:
            with contextlib.suppress(ErroApi):  # o 504 é o que importa ao front
                cerebro.cancelar(run)
            raise ErroApi(504, "AGENTE_DEMOROU", "O agente demorou demais. Tente de novo.")
        time.sleep(s.intervalo_consulta_s)


@router.post("/plan/questions")
def perguntas(
    dados: PedidoPerguntas, request: Request, conn: sqlite3.Connection = Depends(banco)
) -> list[dict]:
    bruto = _turno_leitura(request, conn, INSTRUCAO_PERGUNTAS + dados.prompt, nova_sessao=True)
    try:
        if not isinstance(bruto, list) or not bruto:
            raise _resposta_invalida()
        return [ClarificationQuestion.model_validate(q).model_dump() for q in bruto[:10]]
    except ValidationError as exc:
        raise _resposta_invalida() from exc


@router.post("/plan")
def plano(dados: PedidoPlano, request: Request, conn: sqlite3.Connection = Depends(banco)) -> dict:
    texto = (
        INSTRUCAO_PLANO
        + "Pedido:\n"
        + dados.prompt
        + "\n\nRespostas (JSON):\n"
        + json.dumps(dados.answers, ensure_ascii=False)
    )
    bruto = _turno_leitura(request, conn, texto, nova_sessao=False)
    try:
        return ProposedPlan.model_validate(bruto).model_dump()
    except ValidationError as exc:
        raise _resposta_invalida() from exc


@router.post("/create", status_code=202)
def criar(
    dados: PedidoCriacao, request: Request, conn: sqlite3.Connection = Depends(banco)
) -> dict:
    """Só aqui o agente escreve, num projeto novo e vazio; o resultado fica pendente de revisão."""
    plano_ = dados.plan
    texto = _limitado(INSTRUCAO_CRIAR + json.dumps(plano_.model_dump(), ensure_ascii=False))
    projeto_id = novo_id(plano_.projectName)
    # `rascunho` fica fora da listagem até o Cérebro aceitar o turno.
    repo = criar_projeto(
        request,
        conn,
        projeto_id,
        plano_.projectName,
        "ia",
        descricao=plano_.description,
        stack=plano_.stack,
        status="rascunho",
    )
    cerebro = request.app.state.cerebro
    try:
        sid = cerebro.criar_sessao(projeto_id, f"Estúdio: {plano_.projectName}")
        conn.execute("UPDATE projetos SET cerebro_sessao_id = ? WHERE id = ?", (sid, projeto_id))
        run_id = reservar_execucao(conn, projeto_id, "criacao")
        iniciar_execucao(conn, run_id, lambda: cerebro.enviar(sid, texto, False))
        conn.execute("UPDATE projetos SET status = 'ativo' WHERE id = ?", (projeto_id,))
    except BaseException:
        conn.execute("DELETE FROM execucoes WHERE projeto_id = ?", (projeto_id,))
        conn.execute("DELETE FROM projetos WHERE id = ?", (projeto_id,))
        shutil.rmtree(repo.raiz, ignore_errors=True)
        raise
    atividade(conn, projeto_id, "conversa", "Projeto criado a partir de plano aprovado")
    return {"runId": run_id}
