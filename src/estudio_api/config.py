"""Configuração lida do ambiente e validada no boot."""

from __future__ import annotations

from pathlib import Path

from pydantic import Field, HttpUrl
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="ESTUDIO_")

    data_dir: Path
    relay_secret: str = Field(min_length=32)
    cerebro_url: HttpUrl
    cerebro_token: str = Field(min_length=16)
    # Teto da espera síncrona de perguntas e plano: o repasse do Lovable corta em 60 s.
    espera_agente_s: float = 50.0
    intervalo_consulta_s: float = 1.0
