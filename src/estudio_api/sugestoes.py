"""Comandos sugeridos ao terminal pela stack do projeto (PLAN-0014).

Lê só o `HEAD` (o que o comando roda), nunca o `work/` com pendentes. Cada sugestão é uma
forma que o Cérebro aceita (`team.comando_do_estudio`); quem decide de fato é ele, e a recusa
dele volta ao front com as formas. A regra do `requirements.txt` é cópia da do Cérebro.
"""

from __future__ import annotations

import json
import re

from .erros import ErroApi
from .repo import Repo

MAX_SUGESTOES = 6
MAX_PACKAGE_JSON = 1_000_000
MAX_REQUIREMENTS = 200_000
MAX_LINHAS_REQUIREMENTS = 2_000
SCRIPTS_EXTRAS = ("lint", "typecheck", "build")
_SCRIPT = re.compile(r"[\w:.-]{1,64}\Z")
# PEP 508 por nome: nome[extras] (op versão[, op versão])* (; marcador)?
_PACOTE = re.compile(
    r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?"
    r"(?:\[[A-Za-z0-9._, -]*\])?"
    r"\s*(?:(?:===|==|~=|!=|>=|<=|>|<)\s*[A-Za-z0-9.*+!_-]+"
    r"(?:\s*,\s*(?:===|==|~=|!=|>=|<=|>|<)\s*[A-Za-z0-9.*+!_-]+)*)?"
    r"\s*(?:;\s*[^#]+)?\Z"
)
_PROIBIDO = re.compile(r"://|\s@\s|^[^;]*@|(?:git|hg|svn|bzr)\+|\.(?:whl|zip|tar\.gz|tgz)\b")


class RequirementsInvalido(ValueError):
    """Linha ou formato que o worker recusaria; a mensagem diz qual e por quê."""


def decodificar(dados: bytes) -> str:
    """Como o pip: BOM decide (utf-8-sig, utf-16); sem BOM, utf-8."""
    if dados.startswith(b"\xef\xbb\xbf"):
        codec = "utf-8-sig"
    elif dados.startswith((b"\xff\xfe", b"\xfe\xff")):
        codec = "utf-16"
    else:
        codec = "utf-8"
    try:
        return dados.decode(codec)
    except UnicodeDecodeError as exc:
        raise RequirementsInvalido("requirements.txt com codificação ilegível") from exc


def validar_requirements(dados: bytes) -> None:
    if len(dados) > MAX_REQUIREMENTS:
        raise RequirementsInvalido("requirements.txt grande demais")
    linhas = decodificar(dados).splitlines()
    if len(linhas) > MAX_LINHAS_REQUIREMENTS:
        raise RequirementsInvalido("requirements.txt com linhas demais")
    for n, bruta in enumerate(linhas, start=1):
        linha = re.sub(r"(^|\s)#.*$", "", bruta).strip()
        if not linha:
            continue
        if linha.startswith("-"):
            raise RequirementsInvalido(f"linha {n}: opção do pip não é aceita")
        if linha.endswith("\\"):
            raise RequirementsInvalido(f"linha {n}: continuação de linha não é aceita")
        if linha.startswith((".", "/", "~", "\\")) or _PROIBIDO.search(linha):
            raise RequirementsInvalido(f"linha {n}: só pacote pelo nome, sem URL nem caminho")
        if not _PACOTE.match(linha):
            raise RequirementsInvalido(f"linha {n}: formato não reconhecido")


def _arquivos_da_raiz(repo: Repo) -> dict[str, str]:
    """nome → tipo (`blob`/`tree`) na raiz do HEAD."""
    saida = repo.git("ls-tree", "-z", "HEAD").decode("utf-8", "surrogateescape")
    out: dict[str, str] = {}
    for entrada in saida.split("\0"):
        if entrada:
            meta, _, nome = entrada.partition("\t")
            out[nome] = meta.split(" ")[1]
    return out


def _ler(repo: Repo, nome: str, teto: int) -> bytes | None:
    tamanho = repo.git("cat-file", "-s", f"HEAD:{nome}").decode().strip()
    if not tamanho.isdigit() or int(tamanho) > teto:
        return None
    return repo.git("show", f"HEAD:{nome}")


def _do_node(repo: Repo, raiz: dict[str, str]) -> list[str]:
    dados = _ler(repo, "package.json", MAX_PACKAGE_JSON)
    try:
        scripts = json.loads(dados or b"").get("scripts") or {}
    except (ValueError, AttributeError):
        return []
    if not isinstance(scripts, dict):
        return []
    instalar = "npm ci" if raiz.get("package-lock.json") == "blob" else "npm install"
    out = [f"{instalar} && npm test"] if "test" in scripts else []
    out += [
        f"{instalar} && npm run {s}" for s in SCRIPTS_EXTRAS if s in scripts and _SCRIPT.match(s)
    ]
    return out


def _do_python(repo: Repo, raiz: dict[str, str]) -> tuple[list[str], str | None]:
    if raiz.get("uv.lock") == "blob":
        return ["uv sync && pytest -q"], None
    if raiz.get("requirements.txt") != "blob":
        return [], None
    dados = _ler(repo, "requirements.txt", MAX_REQUIREMENTS)
    if dados is None:
        return [], "requirements.txt grande demais para instalar pelo Estúdio."
    try:
        validar_requirements(dados)
    except RequirementsInvalido as exc:
        return [], f"Instalação indisponível: {exc}."
    instalar = "pip install -r requirements.txt"
    nomes = {
        re.split(r"[\s\[<>=!~;]", linha.strip(), maxsplit=1)[0].lower()
        for linha in decodificar(dados).splitlines()
    }
    if "pytest" in nomes:
        return [f"{instalar} && pytest -q"], None
    if raiz.get("tests") == "tree":
        return [f"{instalar} && python -m unittest discover -s tests"], None
    return [f"{instalar} && python -m unittest"], None


def sugerir(repo: Repo) -> tuple[list[str], str | None]:
    """(comandos, nota). Nota explica por que uma sugestão esperada não veio."""
    try:
        raiz = _arquivos_da_raiz(repo)
        node = _do_node(repo, raiz) if raiz.get("package.json") == "blob" else []
        python, nota = _do_python(repo, raiz)
    except ErroApi:
        return [], None  # HEAD ilegível: o workspace continua, só sem sugestões
    return (node + python)[:MAX_SUGESTOES], nota
