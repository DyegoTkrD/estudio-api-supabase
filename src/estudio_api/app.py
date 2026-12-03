"""Aplicação FastAPI: repasse assinado, log sem conteúdo e as rotas do Estúdio."""

from __future__ import annotations

import logging
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from starlette.exceptions import HTTPException

from . import auth, comandos, conversa, criacao, exportacao, historico, projetos
from .cerebro import Cerebro
from .config import Settings
from .db import encerrar_interrompidas, migrar
from .erros import ErroApi
from .relay import assinatura_valida
from .supabase_auth import SupabaseAuth

log = logging.getLogger("estudio_api")


def _erro(status: int, codigo: str, detalhe: str) -> JSONResponse:
    return JSONResponse({"error": codigo, "detail": detalhe}, status_code=status)


def create_app(
    settings: Settings | None = None, transport: httpx.BaseTransport | None = None
) -> FastAPI:
    settings = settings or Settings()  # variável faltando derruba aqui, no boot
    (settings.data_dir / "projetos").mkdir(parents=True, exist_ok=True)
    migrar(settings.data_dir / "estudio.db")
    if n := encerrar_interrompidas(settings.data_dir / "estudio.db"):
        log.warning("execuções interrompidas encerradas no boot: %s", n)
    cerebro = Cerebro(str(settings.cerebro_url), settings.cerebro_token, transport)
    supabase_auth = (
        SupabaseAuth(
            str(settings.supabase_url),
            settings.supabase_publishable_key or "",
            settings.supabase_allowed_email or "",
        )
        if settings.supabase_auth_enabled
        else None
    )

    @asynccontextmanager
    async def ciclo(_: FastAPI) -> AsyncIterator[None]:
        yield
        cerebro.close()
        if supabase_auth:
            supabase_auth.close()

    app = FastAPI(title="estudio-api", lifespan=ciclo, docs_url=None, redoc_url=None)
    app.state.settings = settings
    app.state.cerebro = cerebro
    app.state.supabase_auth = supabase_auth
    for modulo in (auth, projetos, criacao, conversa, comandos, exportacao, historico):
        app.include_router(modulo.router)

    @app.exception_handler(ErroApi)
    async def _erro_api(_: Request, exc: ErroApi) -> JSONResponse:
        return _erro(exc.status, exc.codigo, exc.detalhe)

    @app.exception_handler(RequestValidationError)
    async def _validacao(_: Request, exc: RequestValidationError) -> JSONResponse:
        campos = ", ".join(".".join(str(p) for p in e["loc"]) for e in exc.errors())
        return _erro(400, "ENTRADA_INVALIDA", f"Campos inválidos: {campos}.")

    @app.exception_handler(HTTPException)
    async def _http(_: Request, exc: HTTPException) -> JSONResponse:
        return _erro(
            exc.status_code, "NAO_ENCONTRADO" if exc.status_code == 404 else "ERRO_HTTP", ""
        )

    @app.middleware("http")
    async def repasse(request: Request, chamar):
        caminho = request.scope.get("raw_path", request.url.path.encode()).decode("latin-1")
        query = request.scope.get("query_string", b"").decode("latin-1")
        if query:
            caminho = f"{caminho}?{query}"
        segredos = [s for s in (settings.relay_secret, settings.relay_secret_gateway) if s]
        ts, sig = request.headers.get("x-estudio-ts"), request.headers.get("x-estudio-sig")
        if not any(assinatura_valida(s, ts, sig, request.method, caminho) for s in segredos):
            # 404, não 401: quem chama direto na VPS não descobre que existe algo aqui.
            return Response(status_code=404)
        return await chamar(request)

    @app.middleware("http")
    async def registrar(request: Request, chamar):
        """Regra 4: só método, rota, status, duração e ids; nunca corpo, query nem conteúdo."""
        inicio = time.perf_counter()
        status = 500
        try:
            resposta = await chamar(request)
            status = resposta.status_code
            return resposta
        finally:
            rota = request.scope.get("route")
            log.info(
                "%s %s %s %.0fms ids=%s",
                request.method,
                getattr(rota, "path", "-"),
                status,
                (time.perf_counter() - inicio) * 1000,
                request.scope.get("path_params", {}),
            )

    return app
