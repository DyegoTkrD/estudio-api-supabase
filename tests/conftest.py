"""Cérebro simulado (httpx.MockTransport) e cliente que assina o repasse como o front."""

from __future__ import annotations

import base64
import json
import re
import shlex
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from estudio_api.app import create_app
from estudio_api.config import Settings
from estudio_api.relay import assinar

SEGREDO = "s" * 40
SENHA = "senha-certa-do-cerebro"
BASIC_CERTO = "Basic " + base64.b64encode(f"dyego:{SENHA}".encode()).decode()


def git(cwd: Path, *args: str) -> str:
    env = {
        "PATH": "/usr/bin:/bin:/home/linuxbrew/.linuxbrew/bin",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@t",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@t",
    }
    return subprocess.run(
        ["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True
    ).stdout


@dataclass
class CerebroFalso:
    tmp: Path
    chamadas_eu: int = 0
    bundles: dict[str, bytes] = field(default_factory=dict)
    sessoes: dict[int, str] = field(default_factory=dict)
    mensagens: list[dict] = field(default_factory=list)
    runs: dict[int, dict] = field(default_factory=dict)
    cancelados: list[int] = field(default_factory=list)
    # O que o próximo turno devolve: status, resposta e arquivos alterados (None apaga).
    proximo_status: str = "ok"
    proxima_resposta: str | None = "Feito."
    proximas_alteracoes: dict[str, str | None] = field(default_factory=dict)
    erro_registro: int | None = None
    erro_enviar: int | None = None
    atraso_enviar: float = 0.0  # alarga a janela de corrida nos testes de concorrência
    # Resposta do cancelar: 409 JA_TERMINOU (terminou antes) ou 404 (execução sumiu).
    erro_cancelar: int | None = None
    perder_runs: bool = False  # o turno é aceito e some (Cérebro reinstalado no meio)
    sessoes_criadas: int = 0
    # Comandos (PLAN-0002): o que o worker devolve e a recusa da forma.
    comandos: list[dict] = field(default_factory=list)
    proximo_codigo: int | None = 0
    proxima_saida: str | None = ""
    sem_campo_instalacao: bool = False
    erro_comando: str | None = None  # código do 400 da rota de comandos

    def handler(self, req: httpx.Request) -> httpx.Response:
        caminho = req.url.path
        if caminho == "/api/eu":
            self.chamadas_eu += 1
            ok = req.headers.get("authorization") == BASIC_CERTO
            return httpx.Response(200 if ok else 401, json={"ok": ok})
        assert req.headers["authorization"] == "Bearer token-de-servico-teste"
        if m := re.fullmatch(r"/api/estudio/projetos/([a-z0-9-]{1,40})", caminho):
            if self.erro_registro:
                return httpx.Response(self.erro_registro, json={"error": "PROJETO_GRANDE_DEMAIS"})
            self.bundles[m[1]] = req.content
            return httpx.Response(200, json={"repo_id": f"estudio-{m[1]}", "head": "x"})
        if caminho == "/api/estudio/sessoes":
            self.sessoes_criadas += 1
            sid = self.sessoes_criadas  # não reusa id de sessão apagada
            self.sessoes[sid] = json.loads(req.content)["projeto_id"]
            return httpx.Response(201, json={"sessao_id": sid})
        if m := re.fullmatch(r"/api/estudio/sessoes/(\d+)/mensagens", caminho):
            time.sleep(self.atraso_enviar)
            if int(m[1]) not in self.sessoes:
                return httpx.Response(404, json={"error": "SESSAO_NAO_ENCONTRADA"})
            if self.erro_enviar:
                return httpx.Response(self.erro_enviar, json={"error": "SESSIONERROR"})
            corpo = json.loads(req.content)
            rid = self._novo_rid()
            self.mensagens.append({"sessao": int(m[1]), **corpo})
            self.runs[-rid if self.perder_runs else rid] = {
                "tipo": "agente",
                "projeto": self.sessoes[int(m[1])],
                "status": self.proximo_status,
                "resposta": self.proxima_resposta,
                "alteracoes": dict(self.proximas_alteracoes),
            }
            return httpx.Response(202, json={"run_id": rid})
        if m := re.fullmatch(r"/api/estudio/sessoes/(\d+)/comandos", caminho):
            if int(m[1]) not in self.sessoes:
                return httpx.Response(404, json={"error": "SESSAO_NAO_ENCONTRADA"})
            if self.erro_comando:
                return httpx.Response(
                    400, json={"error": self.erro_comando, "detail": "Aceitos: npm test, ..."}
                )
            corpo = json.loads(req.content)
            rid = self._novo_rid()
            self.comandos.append({"sessao": int(m[1]), **corpo})
            self.runs[rid] = {
                "tipo": "comando",
                "projeto": self.sessoes[int(m[1])],
                "status": self.proximo_status,
                "resposta": None,
                "alteracoes": dict(self.proximas_alteracoes),
                "codigo": self.proximo_codigo,
                "saida": self.proxima_saida,
            }
            corpo_202 = {"run_id": rid, "instalacao": _instala(corpo["comando"])}
            if self.sem_campo_instalacao:  # Cérebro anterior ao campo
                del corpo_202["instalacao"]
            return httpx.Response(202, json=corpo_202)
        if (m := re.search(r"/api/estudio/execucoes/(\d+)", caminho)) and int(
            m[1]
        ) not in self.runs:
            return httpx.Response(404, json={"error": "EXECUCAO_NAO_ENCONTRADA"})
        if m := re.fullmatch(r"/api/estudio/execucoes/(\d+)", caminho):
            run = self.runs[int(m[1])]
            return httpx.Response(
                200,
                json={
                    "run_id": int(m[1]),
                    "status": run["status"],
                    "resposta": run["resposta"],
                    "tem_resultado": bool(run["alteracoes"]),
                    "erro": None,
                    "tipo": run["tipo"],
                    "codigo": run.get("codigo") if run["status"] == "ok" else None,
                    "saida": run.get("saida"),
                },
            )
        if m := re.fullmatch(r"/api/estudio/execucoes/(\d+)/cancelar", caminho):
            if self.erro_cancelar == 409:
                return httpx.Response(409, json={"error": "JA_TERMINOU", "detail": "já terminou"})
            if self.erro_cancelar:
                return httpx.Response(self.erro_cancelar, json={"error": "X"})
            self.cancelados.append(int(m[1]))
            self.runs[int(m[1])]["status"] = "cancelada"
            return httpx.Response(204)
        if m := re.fullmatch(r"/api/estudio/execucoes/(\d+)/resultado", caminho):
            bundle, base = self._resultado(int(m[1]))
            return httpx.Response(200, content=bundle, headers={"x-base-commit": base})
        return httpx.Response(404, json={"error": "NAO_ENCONTRADO"})

    def _novo_rid(self) -> int:
        return len(self.mensagens) + len(self.comandos) + 1  # não reusa id apagado

    def _resultado(self, rid: int) -> tuple[bytes, str]:
        """Faz o papel do worker: clona o bundle registrado, altera e devolve run/<rid>."""
        run = self.runs[rid]
        base_dir = self.tmp / f"cerebro-run-{rid}"
        entrada = self.tmp / f"entrada-{rid}.bundle"
        entrada.write_bytes(self.bundles[run["projeto"]])
        git(self.tmp, "clone", "-q", "-b", "main", str(entrada), str(base_dir))
        base = git(base_dir, "rev-parse", "HEAD").strip()
        git(base_dir, "checkout", "-q", "-b", f"run/{rid}")
        for caminho, conteudo in run["alteracoes"].items():
            alvo = base_dir / caminho
            if conteudo is None:
                alvo.unlink()
            else:
                alvo.parent.mkdir(parents=True, exist_ok=True)
                alvo.write_text(conteudo)
        git(base_dir, "add", "-A")
        git(base_dir, "commit", "-q", "-m", "agente")
        saida = self.tmp / f"saida-{rid}.bundle"
        git(base_dir, "bundle", "create", "-q", str(saida), f"refs/heads/run/{rid}")
        return saida.read_bytes(), base


def _instala(comando: str) -> bool:
    """Como o Cérebro decide: pelo argv (shlex), não pelo texto; `<instalação> && <comando>`."""
    primeiro = shlex.split(comando.split("&&")[0])
    return primeiro in (["npm", "ci"], ["npm", "install"], ["uv", "sync"])


def _assinar(req: httpx.Request) -> None:
    if "x-estudio-sig" in req.headers:  # o teste quis uma assinatura própria
        return
    ts = str(int(time.time()))
    req.headers["x-estudio-ts"] = ts
    req.headers["x-estudio-sig"] = assinar(SEGREDO, ts, req.method, req.url.raw_path.decode())


@pytest.fixture
def cerebro(tmp_path: Path) -> CerebroFalso:
    return CerebroFalso(tmp_path)


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        data_dir=tmp_path / "dados",
        relay_secret=SEGREDO,
        cerebro_url="http://cerebro.teste",
        cerebro_token="token-de-servico-teste",
        espera_agente_s=2,
        intervalo_consulta_s=0,
    )


@pytest.fixture
def cliente(settings: Settings, cerebro: CerebroFalso) -> TestClient:
    app = create_app(settings, httpx.MockTransport(cerebro.handler))
    with TestClient(app, base_url="https://testserver") as c:
        c.event_hooks = {"request": [_assinar], "response": []}
        yield c


@pytest.fixture
def logado(cliente: TestClient) -> TestClient:
    r = cliente.post("/api/session/login", json={"usuario": "dyego", "senha": SENHA})
    assert r.status_code == 200
    return cliente
