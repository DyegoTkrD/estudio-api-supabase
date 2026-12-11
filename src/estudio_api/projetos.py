"""Projetos: listagem, workspace, arquivo sob demanda, importação de ZIP e decisão de diff."""

from __future__ import annotations

import json
import re
import secrets
import shutil
import sqlite3
import unicodedata
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Depends, Query, Request, UploadFile
from pydantic import BaseModel

from . import diffs, importacao, sugestoes
from .db import agora_iso, atividade
from .deps import banco, sessao
from .erros import ErroApi
from .repo import Repo

router = APIRouter(prefix="/api/projects", dependencies=[Depends(sessao)])

MAX_ARQUIVO_LIDO = 1024 * 1024
MAX_SAIDA = 1024 * 1024  # bytes da saída de comando guardados (os últimos)
COMANDOS_NO_WORKSPACE = 20
LINHAS_NO_WORKSPACE = 200  # por comando; 20 x 1 MB em todo GET /workspace pesaria demais


def repo_de(request: Request, projeto_id: str) -> Repo:
    return Repo(request.app.state.settings.data_dir / "projetos" / projeto_id)


def slug(nome: str, limite: int) -> str:
    """ASCII minúsculo com hífens; corta antes do `strip` para não terminar em hífen."""
    base = unicodedata.normalize("NFKD", nome).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+", "-", base)[:limite].strip("-") or "projeto"


def novo_id(nome: str) -> str:
    return f"{slug(nome, 30)}-{secrets.token_hex(3)}"


def criar_projeto(
    request: Request,
    conn: sqlite3.Connection,
    projeto_id: str,
    nome: str,
    origem: str,
    preencher=None,
    descricao: str = "",
    stack: list[str] | None = None,
    status: str = "ativo",
) -> Repo:
    """Cria pasta, git e registro no Cérebro; se algo falha, não sobra nada."""
    repo = repo_de(request, projeto_id)
    repo.work.mkdir(parents=True)
    try:
        if preencher:
            preencher(repo)
        repo.iniciar()
        request.app.state.cerebro.registrar_projeto(projeto_id, repo.bundle_main())
        agora = agora_iso()
        conn.execute(
            "INSERT INTO projetos (id, nome, descricao, stack, origem, status, criado_em,"
            " atualizado_em) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (projeto_id, nome, descricao, json.dumps(stack or []), origem, status, agora, agora),
        )
    except BaseException:
        shutil.rmtree(repo.raiz, ignore_errors=True)
        raise
    return repo


def linha_projeto(conn: sqlite3.Connection, projeto_id: str) -> sqlite3.Row:
    linha = conn.execute(
        "SELECT * FROM projetos WHERE id = ? AND status = 'ativo'", (projeto_id,)
    ).fetchone()
    if linha is None:
        raise ErroApi(404, "PROJETO_NAO_ENCONTRADO", "Projeto não encontrado.")
    return linha


def resumo(request: Request, conn: sqlite3.Connection, linha: sqlite3.Row) -> dict:
    """`ProjectSummary` do front."""
    pendentes = len(diffs.pendentes(repo_de(request, linha["id"])))
    rodando = conn.execute(
        "SELECT 1 FROM execucoes WHERE projeto_id = ?"
        " AND status IN ('fila', 'rodando', 'finalizando')",
        (linha["id"],),
    ).fetchone()
    ultima = conn.execute(
        "SELECT max(ocorrida_em) FROM atividades WHERE projeto_id = ?", (linha["id"],)
    ).fetchone()[0]
    return {
        "id": linha["id"],
        "name": linha["nome"],
        "description": linha["descricao"],
        "stack": json.loads(linha["stack"]),
        "lastActivityAt": ultima or linha["atualizado_em"],
        "status": "em_execucao" if rodando else "revisao_pendente" if pendentes else "ativo",
        "pendingDiffs": pendentes,
        "origin": linha["origem"],
    }


def _arvore(caminhos: list[str], mudancas: dict[str, str]) -> list[dict]:
    raiz: dict = {}
    for caminho in sorted(caminhos):
        no = raiz
        for parte in caminho.split("/")[:-1]:
            no = no.setdefault(parte, {})
        no[caminho.split("/")[-1]] = caminho

    def montar(no: dict, prefixo: str) -> list[dict]:
        saida = []
        for nome, filho in sorted(no.items(), key=lambda i: (isinstance(i[1], str), i[0])):
            if isinstance(filho, str):
                item = {"path": filho, "name": nome, "kind": "file"}
                if filho in mudancas:
                    item["changeType"] = mudancas[filho]
            else:
                caminho = f"{prefixo}{nome}"
                item = {
                    "path": caminho,
                    "name": nome,
                    "kind": "folder",
                    "children": montar(filho, f"{caminho}/"),
                }
            saida.append(item)
        return saida

    return montar(raiz, "")


def workspace(request: Request, conn: sqlite3.Connection, projeto_id: str) -> dict:
    """`ProjectWorkspace` do front; conteúdo de arquivo só por `/files?path=`."""
    linha = linha_projeto(conn, projeto_id)
    repo = repo_de(request, projeto_id)
    pendentes = diffs.pendentes(repo)
    mudancas = {d["filePath"]: d["changeType"] for d in pendentes}
    arquivos = repo.git("ls-files", "-z", "--cached").decode("utf-8", "surrogateescape")
    caminhos = [c for c in arquivos.split("\0") if c]
    mensagens = conn.execute(
        "SELECT * FROM mensagens WHERE projeto_id = ? ORDER BY criado_em, rowid", (projeto_id,)
    ).fetchall()
    comandos = conn.execute(
        "SELECT * FROM execucoes WHERE projeto_id = ? AND tipo = 'comando'"
        " ORDER BY inicio DESC, rowid DESC LIMIT ?",
        (projeto_id, COMANDOS_NO_WORKSPACE),
    ).fetchall()
    permissoes = conn.execute(
        "SELECT * FROM permissoes WHERE projeto_id = ? ORDER BY concedida_em DESC, id DESC",
        (projeto_id,),
    ).fetchall()
    sugeridos, nota = sugestoes.sugerir(repo)
    return {
        "project": resumo(request, conn, linha),
        "suggestedCommands": sugeridos,
        "suggestedCommandsNote": nota,
        "files": _arvore(caminhos + [c for c, t in mudancas.items() if t == "removido"], mudancas),
        "diffs": pendentes,
        "messages": [mensagem_front(m) for m in mensagens],
        "commands": [comando_front(c, LINHAS_NO_WORKSPACE) for c in comandos],
        "permissions": [
            {
                "id": p["id"],
                "type": p["tipo"],
                "detail": p["detalhe"],
                "grantedAt": p["concedida_em"],
            }
            for p in permissoes
        ],
    }


def juntar_saida(aviso: str | None, saida: object, sufixo: str | None = None) -> str | None:
    """Aviso e sufixo do Estúdio (se houver) em volta dos últimos bytes da saída: até 1 MB."""
    texto = saida if isinstance(saida, str) else ""
    if not aviso and not texto and not sufixo:
        return None
    prefixo = aviso or ""
    final = ""
    if sufixo:
        final = ("" if not texto or texto.endswith("\n") else "\n") + sufixo + "\n"
    resto = MAX_SAIDA - len(prefixo.encode()) - len(final.encode())
    bruto = texto.encode("utf-8", "replace")
    if len(bruto) > resto:
        texto = bruto[-resto:].decode("utf-8", "ignore")
    return prefixo + texto + final


def _ms_entre(inicio: str, fim: str | None) -> int:
    ate = datetime.fromisoformat(fim) if fim else datetime.now(UTC)
    return max(0, int((ate - datetime.fromisoformat(inicio)).total_seconds() * 1000))


def comando_front(ex: sqlite3.Row, max_linhas: int | None = None) -> dict:
    """`CommandRun` do front. `sucesso` só com código 0; sem fim ainda, `em_execucao`.

    `max_linhas`: na lista do workspace, só o fim da saída; a inteira fica em `/runs/:id`.
    """
    if ex["status"] in ("fila", "rodando", "finalizando"):
        status = "em_execucao"
    elif ex["status"] == "ok" and ex["codigo_saida"] == 0:
        status = "sucesso"
    else:
        status = "falha"
    saida = (ex["saida"] or "").splitlines()
    if ex["erro"] and ex["status"] != "ok":
        saida.append(f"[Estúdio] {ex['erro']}")
    elif ex["status"] == "cancelada":
        saida.append("[Estúdio] Execução cancelada.")
    elif ex["status"] == "expirada":  # comando grava `ok`; só por segurança
        saida.append("[Estúdio] O comando passou do tempo limite.")
    if max_linhas is not None and len(saida) > max_linhas:
        omitidas = len(saida) - max_linhas
        saida = [f"[Estúdio] … {omitidas} linhas anteriores omitidas", *saida[-max_linhas:]]
    return {
        "id": ex["id"],
        "command": ex["comando"] or "",
        "status": status,
        "startedAt": ex["inicio"],
        "durationMs": _ms_entre(ex["inicio"], ex["fim"]),
        "output": saida,
    }


def mensagem_front(m: sqlite3.Row) -> dict:
    return {
        "id": m["id"],
        "role": m["papel"],
        "content": m["conteudo"],
        "createdAt": m["criado_em"],
    }


@router.get("")
def listar(request: Request, conn: sqlite3.Connection = Depends(banco)) -> list[dict]:
    linhas = conn.execute(
        "SELECT * FROM projetos WHERE status = 'ativo' ORDER BY atualizado_em DESC"
    ).fetchall()
    return [resumo(request, conn, linha) for linha in linhas]


@router.post("/import")
def importar(
    arquivo: UploadFile, request: Request, conn: sqlite3.Connection = Depends(banco)
) -> dict:
    arquivo.file.seek(0, 2)
    tamanho = arquivo.file.tell()
    arquivo.file.seek(0)
    if tamanho > importacao.MAX_COMPACTADO:
        raise ErroApi(413, "ZIP_GRANDE_DEMAIS", "O ZIP passa de 50 MB.")
    try:
        zf = zipfile.ZipFile(arquivo.file)
    except zipfile.BadZipFile as exc:
        raise ErroApi(400, "ZIP_INVALIDO", "O arquivo não é um ZIP válido.") from exc
    with zf:
        analise = importacao.analisar(zf)
        nome_arquivo = Path(arquivo.filename or "projeto.zip").name
        nome = Path(nome_arquivo).stem or "projeto"
        projeto_id = novo_id(nome)
        stack: list[str] = []

        def preencher(repo: Repo) -> None:
            importacao.extrair(zf, analise, repo.work)
            stack.extend(importacao.detectar_stack(repo.work))

        try:
            criar_projeto(request, conn, projeto_id, nome, "zip", preencher)
        except zipfile.BadZipFile as exc:
            raise ErroApi(400, "ZIP_INVALIDO", "O ZIP está corrompido.") from exc
    conn.execute("UPDATE projetos SET stack = ? WHERE id = ?", (json.dumps(stack), projeto_id))
    atividade(conn, projeto_id, "alteracao", "Projeto importado de ZIP", nome_arquivo)
    return {
        "projectId": projeto_id,
        "projectName": nome,
        "fileName": nome_arquivo,
        "sizeBytes": tamanho,
        "filesDetected": len(analise.membros),
        "detectedStack": stack,
        "analyzedWithoutExecution": True,
        "warnings": analise.avisos,
    }


@router.get("/{projeto_id}/workspace")
def obter_workspace(
    projeto_id: str, request: Request, conn: sqlite3.Connection = Depends(banco)
) -> dict:
    return workspace(request, conn, projeto_id)


@router.get("/{projeto_id}/files")
def ler_arquivo(
    projeto_id: str,
    request: Request,
    path: str = Query(min_length=1, max_length=4096),
    conn: sqlite3.Connection = Depends(banco),
) -> dict:
    linha_projeto(conn, projeto_id)
    work = repo_de(request, projeto_id).work.resolve()
    alvo = (work / path).resolve()
    if "\0" in path or not alvo.is_relative_to(work) or alvo == work:
        raise ErroApi(400, "CAMINHO_INVALIDO", "Caminho fora do projeto.")
    if not alvo.is_file():
        raise ErroApi(404, "ARQUIVO_NAO_ENCONTRADO", "Arquivo não encontrado.")
    if alvo.stat().st_size > MAX_ARQUIVO_LIDO:
        raise ErroApi(413, "ARQUIVO_GRANDE_DEMAIS", "Arquivo acima de 1 MB.")
    return {"path": path, "content": alvo.read_bytes().decode("utf-8", "replace")}


class Decisao(BaseModel):
    status: Literal["aceito", "descartado"]


def _registrar_decisao(conn: sqlite3.Connection, projeto_id: str, d: dict, status: str) -> None:
    titulo = "Alteração aceita" if status == "aceito" else "Alteração descartada"
    atividade(conn, projeto_id, "alteracao", titulo, d["filePath"])


@router.post("/{projeto_id}/diffs/decision-all")
def decidir_todos(
    projeto_id: str, dados: Decisao, request: Request, conn: sqlite3.Connection = Depends(banco)
) -> dict:
    linha_projeto(conn, projeto_id)
    repo = repo_de(request, projeto_id)
    with repo.trava:
        for d in diffs.pendentes(repo):
            diffs.decidir(repo, d["filePath"], d["changeType"], dados.status)
            _registrar_decisao(conn, projeto_id, d, dados.status)
    return workspace(request, conn, projeto_id)


@router.post("/{projeto_id}/diffs/{diff_id}/decision")
def decidir_um(
    projeto_id: str,
    diff_id: str,
    dados: Decisao,
    request: Request,
    conn: sqlite3.Connection = Depends(banco),
) -> dict:
    linha_projeto(conn, projeto_id)
    repo = repo_de(request, projeto_id)
    with repo.trava:
        d = diffs.achar(repo, diff_id)
        diffs.decidir(repo, d["filePath"], d["changeType"], dados.status)
    _registrar_decisao(conn, projeto_id, d, dados.status)
    return workspace(request, conn, projeto_id)
