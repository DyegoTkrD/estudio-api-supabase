"""Conferência da assinatura do repasse feito pelo Lovable (`src/lib/relay.ts` do front)."""

from __future__ import annotations

import hashlib
import hmac
import time

JANELA_S = 60


def assinar(segredo: str, ts: str, metodo: str, caminho_com_query: str) -> str:
    mensagem = f"{ts}\n{metodo}\n{caminho_com_query}".encode()
    return hmac.new(segredo.encode(), mensagem, hashlib.sha256).hexdigest()


def assinatura_valida(
    segredo: str,
    ts: str | None,
    sig: str | None,
    metodo: str,
    caminho_com_query: str,
    agora: float | None = None,
) -> bool:
    if not ts or not sig or not ts.isdigit():
        return False
    if abs((agora if agora is not None else time.time()) - int(ts)) > JANELA_S:
        return False
    esperado = assinar(segredo, ts, metodo.upper(), caminho_com_query)
    return hmac.compare_digest(esperado, sig.lower())
