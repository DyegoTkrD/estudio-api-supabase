"""Comandos sugeridos ao terminal pela stack do projeto (PLAN-0014).

Lê só o `HEAD` (o que o comando roda), nunca o `work/` com pendentes. Cada sugestão é uma
forma que o Cérebro aceita (`team.comando_do_estudio`); quem decide de fato é ele, e a recusa
dele volta ao front com as formas. A regra do `requirements.txt` é cópia da do Cérebro.
"""

from __future__ import annotations

import codecs
import json
import logging
import re

from .repo import Repo

log = logging.getLogger("estudio_api")

MAX_SUGESTOES = 6
MAX_PACKAGE_JSON = 1_000_000
SCRIPTS_EXTRAS = ("lint", "typecheck", "build")
_SCRIPT = re.compile(r"[\w:.-]{1,64}\Z")


class RequirementsInvalido(ValueError):
    """Linha ou formato que o worker recusaria; a mensagem diz qual e por quê."""


# ── Cópia literal da regra do Cérebro (SecondBrain_Dyego/tools/sbrain/team.py,
# `requirements_valido`, commits 288d1ac e 1377054 do PLAN-0014), com `TeamError` trocado por
# `RequirementsInvalido`. Mudou lá, muda aqui: tests/test_sugestoes.py roda os mesmos casos.

REQUIREMENTS_MAX_BYTES = 200 * 1024


REQUIREMENTS_MAX_LINHAS = 2_000


REQUIREMENTS_MAX_CARACTERES_POR_LINHA = 1_000


_BOMS = ((b"\xef\xbb\xbf", "utf-8"), (b"\xff\xfe", "utf-16-le"), (b"\xfe\xff", "utf-16-be"))


_DECLARACAO_DE_CODIFICACAO = re.compile(rb"coding[:=]\s*([-\w.]+)")


_NOME_PEP508 = r"[A-Za-z0-9][A-Za-z0-9._-]*+(?<![._-])"


_VERSAO_PEP508 = r"(?:===|==|~=|!=|<=|>=|<|>)\s*+[A-Za-z0-9.*+!_-]++"


_MARCADOR_PEP508 = r"""[\w\s.'"<>=!~(),*-]"""


_ESPECIFICACAO = re.compile(
    rf"{_NOME_PEP508}"
    rf"(?:\s*+\[\s*+{_NOME_PEP508}(?:\s*+,\s*+{_NOME_PEP508})*+\s*+\])?+"
    rf"(?:\s*+{_VERSAO_PEP508}(?:\s*+,\s*+{_VERSAO_PEP508})*+)?+"
    rf"(?:\s*+;\s*+{_MARCADOR_PEP508}{{1,200}}+)?+"
)


_VCS = ("git+", "hg+", "svn+", "bzr+")


_ARQUIVO_DE_PACOTE = (
    ".whl",
    ".zip",
    ".tar.gz",
    ".tgz",
    ".tar.bz2",
    ".tbz",
    ".tar.xz",
    ".txz",
    ".tlz",
    ".tar.lz",
    ".tar.lzma",
    ".tar",
)


def _texto_do_requirements(dados: bytes) -> str:
    for bom, codificacao in _BOMS:
        if dados.startswith(bom):
            corpo, nome = dados[len(bom) :], codificacao
            break
    else:
        # Sem BOM o `pip` obedece a uma declaração `# coding:` nas duas primeiras
        # linhas: com outra codificação (utf-7, por exemplo) o `pip` leria um texto
        # diferente do validado aqui.
        for linha in dados.split(b"\n")[:2]:
            achou = _DECLARACAO_DE_CODIFICACAO.search(linha) if linha[:1] == b"#" else None
            if achou:
                try:
                    declarada = codecs.lookup(achou.group(1).decode("ascii")).name
                except (LookupError, UnicodeDecodeError):
                    declarada = ""
                if declarada != "utf-8":
                    raise RequirementsInvalido(
                        "requirements.txt declara uma codificação diferente de "
                        "UTF-8 (`# coding:`); salve em UTF-8 sem a declaração"
                    )
        corpo, nome = dados, "utf-8"
    try:
        return corpo.decode(nome)
    except UnicodeDecodeError as exc:
        raise RequirementsInvalido(
            f"requirements.txt não é texto {nome.upper()} válido (byte {exc.start}); salve em UTF-8"
        ) from exc


def _sem_comentario(linha: str) -> str:
    """
    A linha sem o comentário, como o `pip` o tira (`req_file.COMMENT_RE`,
    `(^|\\s+)#.*$`): do primeiro `#` no começo ou depois de espaço até o fim.
    `pkg==1#x` não tem comentário. Sem regex: o do pip retrocede em linha de espaços.
    """
    for i, c in enumerate(linha):
        if c == "#" and (i == 0 or linha[i - 1].isspace()):
            return linha[:i].strip()
    return linha.strip()


def _motivo_da_linha(linha: str) -> str | None:
    """Por que a linha (sem o comentário) é recusada; None se é especificação por nome."""
    if linha.endswith("\\"):
        return "continuação com `\\` no fim da linha"
    # O `pip` separa a linha em requisito e opções no primeiro pedaço (por espaço)
    # que começa com `-` (`req_file.break_args_options`): `a ;b -e x` e
    # `pkg --config-settings=k=v` levam opção, mesmo depois do marcador.
    if any(t.startswith("-") for t in linha.split(" ")):
        return "opção do pip (pedaço da linha que começa com `-`)"
    if linha.lower().startswith(_VCS):
        return "pacote de controle de versão (git+, hg+, svn+, bzr+)"
    if "@" in linha:
        return "referência direta (`nome @ ...`)"
    if "://" in linha:
        return "URL"
    if linha.startswith((".", "/", "~", "\\")) or "\\" in linha or "/" in linha.split(";")[0]:
        return "caminho local"
    nome = re.split(r"[\s\[;<>=!~]", linha, maxsplit=1)[0].lower()
    # O pip olha o texto inteiro antes do `;` (`pkg==1.0.zip` vira arquivo da worktree).
    if nome.endswith(_ARQUIVO_DE_PACOTE) or linha.split(";")[0].strip().lower().endswith(
        _ARQUIVO_DE_PACOTE
    ):
        return "arquivo de pacote local"
    if _ESPECIFICACAO.fullmatch(linha) is None:
        return "não é uma especificação de pacote por nome (`nome[extras] op versão ; marcador`)"
    return None


def requirements_valido(dados: bytes) -> None:
    """
    Recusa (`RequirementsInvalido` com a linha e o motivo) o requirements.txt que faria o
    `pip` buscar fora do índice padrão ou ler outro arquivo: só aceita linha
    vazia, comentário e especificação PEP 508 por nome. Decodifica como o `pip`.
    """
    if len(dados) > REQUIREMENTS_MAX_BYTES:
        raise RequirementsInvalido(f"requirements.txt acima de {REQUIREMENTS_MAX_BYTES // 1024} KB")
    linhas = _texto_do_requirements(dados).splitlines()  # as quebras que o `pip` usa
    if len(linhas) > REQUIREMENTS_MAX_LINHAS:
        raise RequirementsInvalido(f"requirements.txt acima de {REQUIREMENTS_MAX_LINHAS} linhas")
    for n, bruta in enumerate(linhas, start=1):
        if len(bruta) > REQUIREMENTS_MAX_CARACTERES_POR_LINHA:
            raise RequirementsInvalido(
                f"requirements.txt, linha {n}: acima de "
                f"{REQUIREMENTS_MAX_CARACTERES_POR_LINHA} caracteres"
            )
        # Antes do comentário: `pkg \` com comentário depois não existe no pip, mas
        # a barra no fim da linha crua junta a próxima linha na leitura dele.
        if bruta.rstrip().endswith("\\"):
            motivo: str | None = "continuação com `\\` no fim da linha"
        else:
            linha = _sem_comentario(bruta)
            motivo = _motivo_da_linha(linha) if linha else None
        if motivo:
            trecho = bruta.strip()[:80].encode("unicode_escape").decode("ascii")
            raise RequirementsInvalido(
                f"requirements.txt, linha {n} (`{trecho}`): {motivo}. "
                "Só nome de pacote do índice padrão, com versão e marcador"
            )


# ── fim da cópia


validar_requirements = requirements_valido
decodificar = _texto_do_requirements


def _arquivos_da_raiz(repo: Repo) -> dict[str, str]:
    """nome → `arquivo`, `pasta` ou `outro` (link, submódulo) na raiz do HEAD.

    Link não conta como arquivo: o Hub do Cérebro só grava arquivo comum (100644/100755).
    """
    saida = repo.git("ls-tree", "-z", "HEAD").decode("utf-8", "surrogateescape")
    out: dict[str, str] = {}
    for entrada in saida.split("\0"):
        if entrada:
            meta, _, nome = entrada.partition("\t")
            modo = meta.split(" ")[0]
            if modo in ("100644", "100755"):
                out[nome] = "arquivo"
            else:
                out[nome] = "pasta" if modo == "040000" else "outro"
    return out


def _ler(repo: Repo, nome: str, teto: int) -> bytes | None:
    tamanho = repo.git("cat-file", "-s", f"HEAD:{nome}").decode().strip()
    if not tamanho.isdigit() or int(tamanho) > teto:
        return None
    return repo.git("show", f"HEAD:{nome}")


def _do_node(repo: Repo, raiz: dict[str, str]) -> list[str]:
    dados = _ler(repo, "package.json", MAX_PACKAGE_JSON)
    try:
        # utf-8-sig: projeto do Windows salva com BOM, e o Hub do Cérebro lê assim.
        scripts = json.loads((dados or b"").decode("utf-8-sig")).get("scripts") or {}
    except (ValueError, AttributeError, RecursionError):
        return []
    if not isinstance(scripts, dict):
        return []
    instalar = "npm ci" if raiz.get("package-lock.json") == "arquivo" else "npm install"
    out = [f"{instalar} && npm test"] if "test" in scripts else []
    out += [
        f"{instalar} && npm run {s}" for s in SCRIPTS_EXTRAS if s in scripts and _SCRIPT.match(s)
    ]
    return out


def _do_python(repo: Repo, raiz: dict[str, str]) -> tuple[list[str], str | None]:
    if raiz.get("uv.lock") == "arquivo":
        return ["uv sync && pytest -q"], None
    if raiz.get("requirements.txt") != "arquivo":
        return [], None
    if ".venv" in raiz:
        return [], "Instalação indisponível: o projeto versiona a pasta .venv; remova-a do ZIP."
    dados = _ler(repo, "requirements.txt", REQUIREMENTS_MAX_BYTES)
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
    if raiz.get("tests") != "pasta":
        return [instalar], None  # sem pasta de testes: só instalar
    testes = set(_nomes_da_pasta(repo, "tests"))
    # Com tests/__init__.py, -t . importa como pacote (from . import x funciona).
    topo = " -t ." if "__init__.py" in testes else ""
    nota = (
        "Os testes parecem usar pytest (há tests/conftest.py), mas o pytest não está no"
        " requirements.txt: acrescente-o para rodar com pytest."
        if "conftest.py" in testes
        else None
    )
    return [f"{instalar} && python -m unittest discover -s tests{topo}"], nota


def _nomes_da_pasta(repo: Repo, pasta: str) -> list[str]:
    saida = repo.git("ls-tree", "-z", "--name-only", f"HEAD:{pasta}").decode(
        "utf-8", "surrogateescape"
    )
    return [n for n in saida.split("\0") if n]


def sugerir(repo: Repo) -> tuple[list[str], str | None]:
    """(comandos, nota). Nota explica por que uma sugestão esperada não veio."""
    try:
        raiz = _arquivos_da_raiz(repo)
        node = _do_node(repo, raiz) if raiz.get("package.json") == "arquivo" else []
        python, nota = _do_python(repo, raiz)
    except Exception as exc:  # noqa: BLE001
        # Arquivo do projeto é entrada não confiável (regra 3): nada nele derruba o workspace.
        # Sem log do conteúdo; o tipo basta.
        log.warning("sugestoes falharam erro=%s", type(exc).__name__, exc_info=True)
        return [], None
    return (node + python)[:MAX_SUGESTOES], nota
