"""Configuração lida do ambiente e validada no boot."""

from __future__ import annotations

from pathlib import Path

from pydantic import Field, HttpUrl, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="ESTUDIO_")

    data_dir: Path
    relay_secret: str = Field(min_length=32)
    # Segredo do gateway do Supabase (PLAN-0012). Os dois valem na janela de troca; o do Lovable
    # sai quando o corte estiver firme.
    relay_secret_gateway: str | None = Field(None, min_length=32)
    cerebro_url: HttpUrl
    cerebro_token: str = Field(min_length=16)
    supabase_url: HttpUrl | None = None
    supabase_publishable_key: str | None = None
    supabase_allowed_email: str | None = None
    # Teto da espera síncrona de perguntas e plano: o repasse do Lovable corta em 60 s.
    espera_agente_s: float = 50.0
    intervalo_consulta_s: float = 1.0

    @model_validator(mode="after")
    def supabase_settings_are_complete(self) -> Settings:
        configuracao = (
            self.supabase_url,
            self.supabase_publishable_key,
            self.supabase_allowed_email,
        )
        if any(configuracao) and not all(configuracao):
            raise ValueError(
                "ESTUDIO_SUPABASE_URL, ESTUDIO_SUPABASE_PUBLISHABLE_KEY e "
                "ESTUDIO_SUPABASE_ALLOWED_EMAIL devem ser configurados juntos."
            )
        if self.supabase_allowed_email:
            self.supabase_allowed_email = self.supabase_allowed_email.strip().casefold()
        return self

    @property
    def supabase_auth_enabled(self) -> bool:
        return self.supabase_url is not None
