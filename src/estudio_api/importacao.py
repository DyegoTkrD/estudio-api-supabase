"""Validação e extração de ZIP importado (entrada não confiável, regra 3).

Tudo é conferido pelo diretório central antes de gravar o primeiro byte; a extração é membro a
membro, sem `extractall`, e nada do projeto é executado.
"""

from __future__ import annotations

import json
import re
import stat
import unicodedata
import zipfile
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from .erros import ErroApi

MAX_COMPACTADO = 50 * 1024**2
MAX_DESCOMPACTADO = 500 * 1024**2
MAX_ARQUIVOS = 20_000
MAX_RAZAO = 100
# Membro pequeno não é bomba mesmo com razão alta (texto repetido comprime muito).
RAZAO_A_PARTIR_DE = 64 * 1024
BLOCO = 1024 * 1024


@dataclass
class Membro:
    info: zipfile.ZipInfo
    destino: PurePosixPath


@dataclass
class Analise:
    membros: list[Membro] = field(default_factory=list)
    avisos: list[str] = field(default_factory=list)


def _invalido(detalhe: str) -> ErroApi:
    return ErroApi(400, "ZIP_CAMINHO_INVALIDO", detalhe)


def _partes(nome: str) -> list[str]:
    if "\0" in nome:
        raise _invalido("Nome de arquivo com byte nulo.")
    nome = nome.replace("\\", "/")
    if nome.startswith("/") or re.match(r"^[A-Za-z]:", nome):
        raise _invalido("Caminho absoluto no ZIP.")
    partes = [p for p in nome.split("/") if p not in ("", ".")]
    if ".." in partes:
        raise _invalido("Caminho com '..' no ZIP.")
    return partes


def analisar(zf: zipfile.ZipFile) -> Analise:
    analise = Analise()
    candidatos: list[tuple[zipfile.ZipInfo, list[str]]] = []
    total = 0
    for info in zf.infolist():
        if "\0" in info.orig_filename:  # zipfile corta o nome no byte nulo; o original não
            raise _invalido("Nome de arquivo com byte nulo.")
        partes = _partes(info.filename)
        modo = info.external_attr >> 16
        tipo = stat.S_IFMT(modo)
        if tipo == stat.S_IFLNK:
            raise ErroApi(400, "ZIP_MEMBRO_PROIBIDO", "O ZIP tem link simbólico.")
        if tipo not in (0, stat.S_IFREG, stat.S_IFDIR):
            raise ErroApi(400, "ZIP_MEMBRO_PROIBIDO", "O ZIP tem arquivo especial (dispositivo).")
        if info.is_dir() or tipo == stat.S_IFDIR or not partes:
            continue
        if ".git" in partes:
            if "Pasta .git do ZIP ignorada." not in analise.avisos:
                analise.avisos.append("Pasta .git do ZIP ignorada.")
            continue
        total += info.file_size
        if info.file_size >= RAZAO_A_PARTIR_DE and info.file_size > MAX_RAZAO * max(
            info.compress_size, 1
        ):
            raise ErroApi(400, "ZIP_LIMITE_EXCEDIDO", "Razão de compressão acima de 100.")
        candidatos.append((info, partes))

    if len(candidatos) > MAX_ARQUIVOS:
        raise ErroApi(400, "ZIP_LIMITE_EXCEDIDO", "O ZIP tem mais de 20 mil arquivos.")
    if total > MAX_DESCOMPACTADO:
        raise ErroApi(400, "ZIP_LIMITE_EXCEDIDO", "O ZIP passa de 500 MB descompactado.")

    # Um ZIP baixado do GitHub embrulha tudo em "repo-main/": a raiz do projeto é essa pasta.
    tiram_raiz = (
        candidatos
        and len({p[0] for _, p in candidatos}) == 1
        and all(len(p) > 1 for _, p in candidatos)
    )
    vistos: set[str] = set()
    for info, partes in candidatos:
        destino = PurePosixPath(*(partes[1:] if tiram_raiz else partes))
        chave = unicodedata.normalize("NFC", str(destino))
        if chave in vistos:
            raise ErroApi(400, "ZIP_NOME_DUPLICADO", "O ZIP tem dois arquivos com o mesmo nome.")
        vistos.add(chave)
        analise.membros.append(Membro(info, destino))
    for membro in analise.membros:
        # Arquivo e pasta com o mesmo nome ("a" e "a/b") não cabem no disco.
        for pai in membro.destino.parents:
            if unicodedata.normalize("NFC", str(pai)) in vistos:
                raise ErroApi(400, "ZIP_NOME_DUPLICADO", "Arquivo e pasta com o mesmo nome.")
    return analise


def extrair(zf: zipfile.ZipFile, analise: Analise, work: Path) -> None:
    raiz = work.resolve()
    for membro in analise.membros:
        alvo = work.joinpath(*membro.destino.parts)
        if not alvo.resolve().is_relative_to(raiz):
            raise _invalido("Caminho fora do projeto.")
        alvo.parent.mkdir(parents=True, exist_ok=True)
        lidos = 0
        with zf.open(membro.info) as origem, open(alvo, "xb") as saida:
            while bloco := origem.read(BLOCO):
                lidos += len(bloco)
                if lidos > membro.info.file_size:
                    raise ErroApi(400, "ZIP_LIMITE_EXCEDIDO", "Membro maior que o declarado.")
                saida.write(bloco)


def detectar_stack(work: Path) -> list[str]:
    stack: list[str] = []
    pacote = work / "package.json"
    if pacote.is_file():
        stack.append("node")
        try:
            dados = json.loads(pacote.read_text(encoding="utf-8"))
            deps = {**(dados.get("dependencies") or {}), **(dados.get("devDependencies") or {})}
        except (ValueError, AttributeError, TypeError):
            deps = {}
        if "vite" in deps or any(work.glob("vite.config.*")):
            stack.append("vite")
        if "react" in deps:
            stack.append("react")
        if "typescript" in deps or (work / "tsconfig.json").is_file():
            stack.append("typescript")
    if (work / "pyproject.toml").is_file() or (work / "requirements.txt").is_file():
        stack.append("python")
    return stack
