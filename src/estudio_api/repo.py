"""Git do projeto com `GIT_DIR` fora da pasta de trabalho.

Sempre `--git-dir` explícito (e `--work-tree`, salvo no `archive`, que só lê objetos), hooks em
/dev/null, sem config global nem de sistema e ambiente mínimo, tudo montado em `Repo._comando`:
nada que venha do projeto (ou do agente) é executado pelo Estúdio.
"""

from __future__ import annotations

import logging
import os
import re
import subprocess
import threading
from collections.abc import Callable, Iterator
from pathlib import Path

from .erros import ErroApi

log = logging.getLogger("estudio_api")

# `info/attributes` vence o `.gitattributes` da árvore (entrada não confiável) no `archive`.
NEUTRO = "* -export-ignore -export-subst\n"
AUTOR = "Estúdio"
EMAIL = "estudio@localhost"
CONFIG = [
    "-c", "core.hooksPath=/dev/null",
    "-c", "core.symlinks=false",  # link do agente vira arquivo comum em work/
    "-c", "core.fsmonitor=false",
    "-c", "core.autocrlf=false",
    "-c", "commit.gpgSign=false",
    "-c", "protocol.allow=never",
    "-c", "protocol.file.allow=always",
]  # fmt: skip


# shortcut: travas do processo; com mais de um worker do uvicorn, trocar por trava em arquivo
_travas: dict[Path, threading.RLock] = {}
_travas_guarda = threading.Lock()


class Repo:
    def __init__(self, raiz: Path) -> None:
        self.raiz = raiz
        self.work = raiz / "work"
        self.git_dir = raiz / "git"
        with _travas_guarda:
            # Uma por projeto, em volta de tudo que escreve no índice. RLock: decidir chama
            # pendentes já com a trava.
            self.trava = _travas.setdefault(raiz, threading.RLock())

    def _env(self) -> dict[str, str]:
        return {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(self.raiz),
            "LC_ALL": "C",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_AUTHOR_NAME": AUTOR,
            "GIT_AUTHOR_EMAIL": EMAIL,
            "GIT_COMMITTER_NAME": AUTOR,
            "GIT_COMMITTER_EMAIL": EMAIL,
        }

    def _comando(self, *args: str, com_work_tree: bool = True) -> list[str]:
        base = ["git", "--literal-pathspecs", *CONFIG, f"--git-dir={self.git_dir}"]
        if com_work_tree:
            base.append(f"--work-tree={self.work}")
        return [*base, *args]

    def git(self, *args: str, entrada: bytes | None = None) -> bytes:
        proc = subprocess.run(
            self._comando(*args),
            input=entrada,
            capture_output=True,
            env=self._env(),
            cwd=self.work,
            timeout=120,
        )
        if proc.returncode != 0:
            # stderr fica fora do log e da resposta: pode citar conteúdo do projeto.
            raise ErroApi(500, "GIT_FALHOU", f"Operação git falhou: {args[0]}.")
        return proc.stdout

    def iniciar(self) -> None:
        """`git init` + commit inicial de tudo o que está em work/ (pode ser vazio)."""
        self.git("init", "-q", "-b", "main")
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", "Estado inicial")

    def bundle_main(self) -> bytes:
        destino = self.raiz / "main.bundle"
        try:
            self.git("bundle", "create", "-q", str(destino), "refs/heads/main")
            return destino.read_bytes()
        finally:
            destino.unlink(missing_ok=True)

    def arquivo_zip(
        self, commit: str, prefixo: str, ao_terminar: Callable[[int], None]
    ) -> Iterator[bytes]:
        """`git archive` do commit em ZIP, em pedaços: o projeto pode ter centenas de MB.

        Falha antes do primeiro pedaço vira `ErroApi` (quem chama lê o primeiro antes de
        responder). `ao_terminar(bytes)` só roda quando o arquivo saiu inteiro.
        """
        # Atributo da árvore (`.gitattributes` do projeto, entrada não confiável) não decide o
        # que sai: `export-ignore` tiraria arquivos e `export-subst` reescreveria conteúdo.
        # `info/attributes` tem precedência sobre os da árvore.
        atributos = self.git_dir / "info" / "attributes"
        if not atributos.exists() or atributos.read_text() != NEUTRO:
            atributos.parent.mkdir(exist_ok=True)
            # Troca atômica: outra exportação em paralelo nunca lê o arquivo vazio.
            temporario = atributos.with_name(f"attributes.{os.getpid()}.{threading.get_ident()}")
            temporario.write_text(NEUTRO)
            os.replace(temporario, atributos)
        cmd = self._comando(
            "archive", "--format=zip", f"--prefix={prefixo}/", commit, com_work_tree=False
        )
        try:
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,  # pode citar conteúdo do projeto
                env=self._env(),
                cwd=self.raiz,
            )
        except OSError as exc:
            raise ErroApi(500, "GIT_FALHOU", "Operação git falhou: archive.") from exc
        saida = proc.stdout
        if saida is None:  # stdout=PIPE garante; só para o tipo
            raise RuntimeError("git archive sem stdout")
        total = 0
        chegou_ao_fim = False
        try:
            while pedaco := saida.read(64 * 1024):
                total += len(pedaco)
                yield pedaco
            chegou_ao_fim = True
        finally:
            saida.close()
            if not chegou_ao_fim:
                proc.kill()  # cliente desistiu (ou erro no envio): não deixar o git preso no pipe
            try:
                codigo = proc.wait(timeout=30)
            except subprocess.TimeoutExpired:
                proc.kill()
                codigo = proc.wait()
        if codigo != 0:
            if total == 0:
                raise ErroApi(500, "GIT_FALHOU", "Operação git falhou: archive.")
            # Cabeçalhos já foram: o cliente recebe um ZIP truncado, que não abre.
            log.warning("git archive falhou raiz=%s", self.raiz.name)
            return
        try:
            ao_terminar(total)
        except Exception:
            # O arquivo já saiu inteiro: o registro não decide o sucesso do envio.
            log.exception("registro da exportação falhou raiz=%s", self.raiz.name)

    def head(self) -> str:
        return self.git("rev-parse", "HEAD").decode().strip()

    def aplicar_resultado(self, bundle: bytes, cerebro_run_id: int, base: str) -> None:
        """Aplica em work/ a diferença base..run como alteração pendente (sem commit)."""
        if not re.fullmatch(r"[0-9a-f]{40,64}", base):
            raise ErroApi(502, "RESULTADO_INVALIDO", "O Cérebro devolveu um commit base inválido.")
        with self.trava:
            self._aplicar(bundle, cerebro_run_id, base)

    def _aplicar(self, bundle: bytes, cerebro_run_id: int, base: str) -> None:
        arquivo = self.raiz / f"run-{cerebro_run_id}.bundle"
        ref = f"refs/estudio/run-{cerebro_run_id}"
        arquivo.write_bytes(bundle)
        try:
            self.git(
                "fetch", "-q", "--no-tags", str(arquivo), f"refs/heads/run/{cerebro_run_id}:{ref}"
            )
            patch = self.git("diff", "--binary", "--no-ext-diff", "--no-textconv", base, ref)
        finally:
            arquivo.unlink(missing_ok=True)
        if patch:
            try:
                self.git("apply", "--whitespace=nowarn", "-", entrada=patch)
            except ErroApi as exc:
                raise ErroApi(
                    409,
                    "CONFLITO_AO_APLICAR",
                    "A alteração do agente conflita com alterações pendentes. Decida as pendentes"
                    " e peça de novo.",
                ) from exc
