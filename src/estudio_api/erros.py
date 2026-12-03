"""Erro de API no formato do front: {"error": CODIGO, "detail": texto}."""

from __future__ import annotations


class ErroApi(Exception):
    def __init__(self, status: int, codigo: str, detalhe: str) -> None:
        super().__init__(detalhe)
        self.status = status
        self.codigo = codigo
        self.detalhe = detalhe
