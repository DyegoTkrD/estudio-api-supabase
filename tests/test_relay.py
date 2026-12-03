"""Assinatura do repasse: o segredo do Lovable e o do gateway do Supabase (PLAN-0012)."""

from __future__ import annotations

import time

import httpx
import pytest
from fastapi.testclient import TestClient

from estudio_api.app import create_app
from estudio_api.relay import assinar

GATEWAY = "g" * 40


def _cliente(settings, cerebro, gateway: str | None) -> TestClient:
    s = settings.model_copy(update={"relay_secret_gateway": gateway})
    return TestClient(create_app(s, httpx.MockTransport(cerebro.handler)))


def _get(cliente: TestClient, segredo: str, caminho: str = "/api/session"):
    ts = str(int(time.time()))
    return cliente.get(
        caminho,
        headers={"x-estudio-ts": ts, "x-estudio-sig": assinar(segredo, ts, "GET", caminho)},
    )


def test_segredo_do_gateway_vale_junto_com_o_do_lovable(settings, cerebro):
    with _cliente(settings, cerebro, GATEWAY) as c:
        assert _get(c, GATEWAY).status_code == 401
        assert _get(c, settings.relay_secret).status_code == 401
        assert _get(c, "x" * 40).status_code == 404


def test_sem_segredo_do_gateway_so_o_do_lovable(settings, cerebro):
    with _cliente(settings, cerebro, None) as c:
        assert _get(c, GATEWAY).status_code == 404
        assert _get(c, settings.relay_secret).status_code == 401


@pytest.mark.parametrize("curto", ["", "curto"])
def test_segredo_do_gateway_curto_recusado(settings, curto):
    from pydantic import ValidationError

    from estudio_api.config import Settings

    dados = settings.model_dump()
    dados["relay_secret_gateway"] = curto or "a" * 10
    with pytest.raises(ValidationError):
        Settings(**dados)
