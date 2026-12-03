"""Cliente das rotas `/api/estudio/*` do Cérebro (contrato no Log do PLAN-0001) e do `/api/eu`."""

from __future__ import annotations

import logging
from typing import Any

import httpx

from .erros import ErroApi

log = logging.getLogger("estudio_api")
TIMEOUT = httpx.Timeout(10.0, read=60.0)


class SessaoInexistente(ErroApi):
    """404 do Cérebro ao enviar: a sessão sumiu (Cérebro reinstalado). Ao front, 502."""


class Cerebro:
    def __init__(self, base_url: str, token: str, transport: httpx.BaseTransport | None = None):
        self._http = httpx.Client(
            base_url=base_url.rstrip("/"), timeout=TIMEOUT, transport=transport
        )
        self._auth = {"authorization": f"Bearer {token}"}

    def close(self) -> None:
        self._http.close()

    def _req(
        self, metodo: str, caminho: str, repassar: tuple[int, ...] = (), **kw: Any
    ) -> httpx.Response:
        """`repassar`: status do Cérebro que o chamador trata; o resto chega ao front como 502."""
        try:
            headers = {**self._auth, **kw.pop("headers", {})}
            resp = self._http.request(metodo, caminho, headers=headers, **kw)
        except httpx.HTTPError as exc:
            raise ErroApi(502, "CEREBRO_INDISPONIVEL", "O Cérebro não respondeu.") from exc
        if resp.status_code >= 400:
            raise _erro_do_cerebro(resp, repassar)
        return resp

    def login_valido(self, usuario: str, senha: str) -> bool:
        """Confere usuário e senha no `/api/eu` do Cérebro. Não usa o token de serviço."""
        try:
            resp = self._http.get("/api/eu", auth=(usuario, senha))
        except httpx.HTTPError as exc:
            raise ErroApi(502, "CEREBRO_INDISPONIVEL", "O Cérebro não respondeu.") from exc
        if resp.status_code == 200:
            return True
        if resp.status_code in (401, 403):
            return False
        raise ErroApi(502, "CEREBRO_ERRO", f"O Cérebro respondeu {resp.status_code} no login.")

    def registrar_projeto(self, projeto_id: str, bundle: bytes) -> str:
        resp = self._req(
            "PUT",
            f"/api/estudio/projetos/{projeto_id}",
            content=bundle,
            headers={"content-type": "application/octet-stream"},
        )
        return resp.json()["head"]

    def criar_sessao(self, projeto_id: str, titulo: str) -> int:
        resp = self._req(
            "POST", "/api/estudio/sessoes", json={"projeto_id": projeto_id, "titulo": titulo}
        )
        return int(resp.json()["sessao_id"])

    def enviar(self, sessao_id: int, texto: str, somente_leitura: bool) -> int:
        try:
            resp = self._req(
                "POST",
                f"/api/estudio/sessoes/{sessao_id}/mensagens",
                repassar=(404,),
                json={"texto": texto, "somente_leitura": somente_leitura},
            )
        except ErroApi as exc:
            if exc.status == 404:
                raise SessaoInexistente(502, exc.codigo, exc.detalhe) from exc
            raise
        return int(resp.json()["run_id"])

    def comando(self, sessao_id: int, comando: str) -> tuple[int, bool]:
        """Comando do projeto no worker: `(run_id, instalacao)`.

        `instalacao` é a palavra do Cérebro sobre o comando usar rede (fonte única: ele é quem
        interpreta o texto). Forma fora da lista volta 400 `COMANDO_RECUSADO`.
        """
        try:
            resp = self._req(
                "POST",
                f"/api/estudio/sessoes/{sessao_id}/comandos",
                repassar=(400, 404),
                json={"comando": comando},
            )
        except ErroApi as exc:
            if exc.status == 404:
                raise SessaoInexistente(502, exc.codigo, exc.detalhe) from exc
            if exc.status == 400 and exc.codigo != "COMANDO_RECUSADO":
                raise ErroApi(502, exc.codigo, exc.detalhe) from exc  # erro nosso, não do Dyego
            raise
        corpo = resp.json()
        instalacao = corpo.get("instalacao")
        if not isinstance(instalacao, bool):
            # Cérebro anterior ao campo (implantação fora de ordem): o run já foi enfileirado, então
            # recusar deixaria execução órfã. Registrar a permissão a mais é o erro barato.
            log.warning("202 de comando sem instalacao run=%s", corpo.get("run_id"))
            instalacao = True
        return int(corpo["run_id"]), instalacao

    def execucao(self, run_id: int) -> dict[str, Any]:
        return self._req("GET", f"/api/estudio/execucoes/{run_id}", repassar=(404, 409)).json()

    def cancelar(self, run_id: int) -> None:
        self._req("POST", f"/api/estudio/execucoes/{run_id}/cancelar", repassar=(404, 409))

    def resultado(self, run_id: int) -> tuple[bytes, str]:
        """Bundle com `refs/heads/run/<rid>` e o commit base em que o agente trabalhou."""
        resp = self._req("GET", f"/api/estudio/execucoes/{run_id}/resultado")
        return resp.content, resp.headers["x-base-commit"]


def _erro_do_cerebro(resp: httpx.Response, repassar: tuple[int, ...] = ()) -> ErroApi:
    try:
        corpo = resp.json()
        codigo, detalhe = str(corpo["error"]), str(corpo.get("detail", ""))
    except (ValueError, KeyError, TypeError):
        codigo, detalhe = "CEREBRO_ERRO", ""
    if resp.status_code == 413:
        return ErroApi(
            413,
            "PROJETO_GRANDE_DEMAIS",
            detalhe
            or "O projeto passa de 25 MB em bundle git, o teto do runtime do Cérebro."
            " Remova binários grandes do ZIP e importe de novo.",
        )
    status = resp.status_code if resp.status_code in repassar else 502
    return ErroApi(status, codigo, detalhe or f"O Cérebro respondeu {resp.status_code}.")
