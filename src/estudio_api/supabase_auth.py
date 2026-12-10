"""Validação remota de tokens do Supabase Auth para o piloto de login."""

from __future__ import annotations

from typing import Any

import httpx

from .erros import ErroApi


class SupabaseAuth:
    def __init__(
        self,
        base_url: str,
        publishable_key: str,
        allowed_email: str,
        transport: httpx.BaseTransport | None = None,
    ):
        self._allowed_email = allowed_email.casefold()
        self._http = httpx.Client(
            base_url=base_url.rstrip("/"),
            headers={"apikey": publishable_key},
            timeout=10.0,
            transport=transport,
        )

    def close(self) -> None:
        self._http.close()

    def usuario(self, access_token: str) -> dict[str, str]:
        try:
            resposta = self._http.get(
                "/auth/v1/user", headers={"authorization": f"Bearer {access_token}"}
            )
        except httpx.HTTPError as exc:
            raise ErroApi(503, "SUPABASE_INDISPONIVEL", "O Supabase não respondeu.") from exc

        # 400 é token malformado (bad_jwt): para o front é o mesmo que expirado, volta ao login.
        if resposta.status_code in (400, 401, 403):
            raise ErroApi(401, "NAO_AUTENTICADO", "Entre com sua conta do Supabase.")
        if resposta.status_code != 200:
            raise ErroApi(503, "SUPABASE_INDISPONIVEL", "Não foi possível validar a sessão.")

        try:
            dados: Any = resposta.json()
            email = dados["email"]
            user_id = dados["id"]
        except (ValueError, KeyError, TypeError):
            raise ErroApi(
                503, "SUPABASE_RESPOSTA_INVALIDA", "Resposta de autenticação inválida."
            ) from None

        if not isinstance(email, str) or not isinstance(user_id, str):
            raise ErroApi(503, "SUPABASE_RESPOSTA_INVALIDA", "Resposta de autenticação inválida.")
        if email.casefold() != self._allowed_email:
            raise ErroApi(403, "USUARIO_NAO_AUTORIZADO", "Esta conta não tem acesso ao Estúdio.")
        return {"id": user_id, "email": email}
