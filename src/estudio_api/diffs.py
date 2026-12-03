"""Diff pendente = `git diff` do HEAD com work/; aceitar = commit do arquivo; descartar = HEAD."""

from __future__ import annotations

import hashlib
import re

from .erros import ErroApi
from .repo import Repo

MAX_LINHAS_POR_ARQUIVO = 5000
_HUNK = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@")
_TIPO = {"M": "modificado", "A": "adicionado", "D": "removido"}


def diff_id(caminho: str) -> str:
    return hashlib.sha256(caminho.encode()).hexdigest()[:16]


def pendentes(repo: Repo) -> list[dict]:
    """Lista `FileDiff` do front, um por arquivo diferente do HEAD."""
    with repo.trava:  # escreve no índice; sem a trava, GETs paralelos batem no index.lock
        repo.git("add", "-A")  # o índice espelha work/; só assim arquivo novo aparece no diff
        nomes = repo.git("diff", "--cached", "--name-status", "--no-renames", "-z", "HEAD")
    nomes = nomes.split(b"\0")
    saida = []
    for status, caminho_b in zip(nomes[::2], nomes[1::2], strict=False):
        caminho = caminho_b.decode("utf-8", "surrogateescape")
        tipo = _TIPO.get(status.decode()[:1], "modificado")
        patch = repo.git(
            "diff",
            "--cached",
            "--no-ext-diff",
            "--no-textconv",
            "--no-renames",
            "HEAD",
            "--",
            caminho,
        ).decode("utf-8", "replace")
        linhas = _linhas(patch)
        adicoes = sum(1 for linha in linhas if linha["type"] == "add")
        remocoes = sum(1 for linha in linhas if linha["type"] == "del")
        binario = "Binary files" in patch and not linhas
        saida.append(
            {
                "id": diff_id(caminho),
                "filePath": caminho,
                "changeType": tipo,
                "summary": "Arquivo binário" if binario else f"+{adicoes} −{remocoes}",
                "additions": adicoes,
                "deletions": remocoes,
                "status": "pendente",
                "lines": linhas[:MAX_LINHAS_POR_ARQUIVO],
            }
        )
    return saida


def _linhas(patch: str) -> list[dict]:
    linhas: list[dict] = []
    velho = novo = 0
    dentro = False
    for bruta in patch.splitlines():
        m = _HUNK.match(bruta)
        if m:
            velho, novo, dentro = int(m[1]), int(m[2]), True
            continue
        if not dentro or bruta.startswith("\\"):
            continue
        marca, texto = bruta[:1], bruta[1:]
        if marca == "+":
            linhas.append({"type": "add", "newLine": novo, "text": texto})
            novo += 1
        elif marca == "-":
            linhas.append({"type": "del", "oldLine": velho, "text": texto})
            velho += 1
        else:
            linhas.append({"type": "context", "oldLine": velho, "newLine": novo, "text": texto})
            velho += 1
            novo += 1
    return linhas


def decidir(repo: Repo, caminho: str, tipo: str, status: str) -> None:
    with repo.trava:
        _decidir(repo, caminho, tipo, status)


def _decidir(repo: Repo, caminho: str, tipo: str, status: str) -> None:
    if status == "aceito":
        repo.git("commit", "-q", "--only", "-m", f"Aceita {caminho}", "--", caminho)
    elif tipo == "adicionado":
        repo.git("rm", "-q", "-f", "--", caminho)
    else:
        repo.git("checkout", "-q", "HEAD", "--", caminho)


def achar(repo: Repo, id_: str) -> dict:
    for d in pendentes(repo):
        if d["id"] == id_:
            return d
    raise ErroApi(404, "DIFF_NAO_ENCONTRADO", "Essa alteração não está mais pendente.")
