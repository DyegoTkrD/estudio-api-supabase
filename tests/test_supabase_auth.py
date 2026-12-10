"""Validação do token do Supabase Auth: o que volta ao login e o que é indisponibilidade."""

from __future__ import annotations

import httpx
import pytest

from estudio_api.erros import ErroApi
from estudio_api.supabase_auth import SupabaseAuth


def _auth(status: int, corpo: dict | None = None) -> SupabaseAuth:
    transport = httpx.MockTransport(lambda _r: httpx.Response(status, json=corpo or {}))
    return SupabaseAuth("https://ref.supabase.co", "pk", "dono@example.com", transport)


@pytest.mark.parametrize("status", [400, 401, 403])
def test_token_recusado_vira_401(status):
    with pytest.raises(ErroApi) as exc:
        _auth(status).usuario("x.y.z")
    assert (exc.value.status, exc.value.codigo) == (401, "NAO_AUTENTICADO")


@pytest.mark.parametrize("status", [429, 500, 502])
def test_falha_do_supabase_vira_503(status):
    with pytest.raises(ErroApi) as exc:
        _auth(status).usuario("x.y.z")
    assert exc.value.status == 503


def test_email_autorizado_e_outro():
    assert _auth(200, {"id": "u1", "email": "Dono@Example.com"}).usuario("t")["id"] == "u1"
    with pytest.raises(ErroApi) as exc:
        _auth(200, {"id": "u2", "email": "outro@example.com"}).usuario("t")
    assert exc.value.status == 403
