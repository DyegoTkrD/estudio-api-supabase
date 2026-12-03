from __future__ import annotations

import time

from conftest import SEGREDO, SENHA

from estudio_api.db import MIGRATIONS, migrar
from estudio_api.relay import assinar, assinatura_valida


def test_vetor_do_front_confere():
    # Gerado pelo signRelay de src/lib/relay.ts do front (node + WebCrypto), com os valores do
    # relay.test.ts: segredo "s3gredo", GET /api/history?projectId=p1.
    vetor = "ee04c16e323d92742472ad152bd03820bd6102fbfd3af19fb3a337923ef57f19"
    assert assinar("s3gredo", "1700000000", "GET", "/api/history?projectId=p1") == vetor
    assert assinatura_valida(
        "s3gredo", "1700000000", vetor, "GET", "/api/history?projectId=p1", agora=1700000059
    )
    assert not assinatura_valida(
        "s3gredo", "1700000000", vetor, "GET", "/api/history?projectId=p1", agora=1700000061
    )
    assert not assinatura_valida(
        "s3gredo", "1700000000", vetor, "POST", "/api/history?projectId=p1", agora=1700000000
    )


def test_sem_repasse_404(cliente):
    cliente.event_hooks = {"request": [], "response": []}
    assert cliente.get("/api/projects").status_code == 404


def test_assinatura_velha_404(cliente):
    ts = str(int(time.time()) - 120)
    r = cliente.get(
        "/api/projects",
        headers={"x-estudio-ts": ts, "x-estudio-sig": assinar(SEGREDO, ts, "GET", "/api/projects")},
    )
    assert r.status_code == 404


def test_assinatura_de_outro_caminho_404(cliente):
    ts = str(int(time.time()))
    r = cliente.get(
        "/api/projects?x=1",
        headers={"x-estudio-ts": ts, "x-estudio-sig": assinar(SEGREDO, ts, "GET", "/api/projects")},
    )
    assert r.status_code == 404


def test_login_certo_emite_cookie(cliente, cerebro):
    r = cliente.post("/api/session/login", json={"usuario": "dyego", "senha": SENHA})
    assert r.status_code == 200
    assert r.json() == {
        "userName": "dyego",
        "userEmail": "",
        "authSource": "second-brain",
        "agentEnvironment": "Cérebro",
        "connected": True,
    }
    cookie = r.headers["set-cookie"].lower()
    for parte in ("estudio_sessao=", "httponly", "secure", "samesite=strict", "path=/api"):
        assert parte in cookie
    assert "max-age=43200" in cookie
    assert cliente.get("/api/session").json()["userName"] == "dyego"
    assert cerebro.chamadas_eu == 1


def test_login_errado_401(cliente):
    r = cliente.post("/api/session/login", json={"usuario": "dyego", "senha": "errada"})
    assert r.status_code == 401
    assert r.json()["error"] == "LOGIN_INVALIDO"
    assert cliente.get("/api/session").status_code == 401


def test_sexta_tentativa_429_sem_chamar_cerebro(cliente, cerebro):
    for _ in range(5):
        r = cliente.post("/api/session/login", json={"usuario": "dyego", "senha": "errada"})
        assert r.status_code == 401
    r = cliente.post("/api/session/login", json={"usuario": "dyego", "senha": SENHA})
    assert r.status_code == 429
    assert cerebro.chamadas_eu == 5


def test_bloqueio_de_uma_hora_apos_20_falhas_no_dia(cliente, cerebro, settings):
    import sqlite3

    conn = sqlite3.connect(settings.data_dir / "estudio.db")
    agora = time.time()
    # 20 falhas espalhadas no dia, a última há 30 min (fora da janela de 15 min)
    conn.executemany(
        "INSERT INTO tentativas_login (ocorrida_em) VALUES (?)",
        [(agora - 1800 - i * 1800,) for i in range(20)],
    )
    conn.commit()
    conn.close()
    r = cliente.post("/api/session/login", json={"usuario": "dyego", "senha": SENHA})
    assert r.status_code == 429
    assert cerebro.chamadas_eu == 0


def test_cookie_revogado_401(logado):
    cookie = logado.cookies.get("estudio_sessao")
    assert logado.get("/api/session").status_code == 200
    assert logado.post("/api/session/logout").status_code == 204
    reenviado = {"cookie": f"estudio_sessao={cookie}"}
    assert logado.get("/api/session", headers=reenviado).status_code == 401
    assert logado.get("/api/projects", headers=reenviado).status_code == 401


def test_sem_cookie_401(cliente):
    r = cliente.get("/api/projects")
    assert r.status_code == 401
    assert r.json()["error"] == "NAO_AUTENTICADO"


def test_migrations_idempotentes(tmp_path):
    banco = tmp_path / "x.db"
    assert migrar(banco) == len(MIGRATIONS)
    assert migrar(banco) == len(MIGRATIONS)


def test_migration_2_preserva_execucoes_e_deixa_uma_ativa(tmp_path):
    import sqlite3

    banco = tmp_path / "x.db"
    conn = sqlite3.connect(banco)
    conn.executescript(f"{MIGRATIONS[0]}; PRAGMA user_version = 1;")
    conn.execute("INSERT INTO projetos VALUES ('p', 'P', '', '[]', 'zip', 'ativo', NULL, 't', 't')")
    for rid, status in (("a", "ok"), ("b", "fila"), ("c", "rodando")):
        conn.execute(
            "INSERT INTO execucoes VALUES (?, 'p', 'agente', 1, ?, 't', NULL, NULL)", (rid, status)
        )
    conn.commit()
    conn.close()
    assert migrar(banco) == len(MIGRATIONS)
    conn = sqlite3.connect(banco)
    linhas = conn.execute("SELECT id, status FROM execucoes ORDER BY id").fetchall()
    conn.close()
    assert linhas == [("a", "ok"), ("b", "falha"), ("c", "rodando")]


def test_config_faltando_derruba_no_boot(monkeypatch):
    import pytest
    from pydantic import ValidationError

    from estudio_api.app import create_app

    for nome in (
        "DATA_DIR",
        "RELAY_SECRET",
        "CEREBRO_URL",
        "CEREBRO_TOKEN",
        "SUPABASE_URL",
        "SUPABASE_PUBLISHABLE_KEY",
        "SUPABASE_ALLOWED_EMAIL",
    ):
        monkeypatch.delenv(f"ESTUDIO_{nome}", raising=False)
    with pytest.raises(ValidationError):
        create_app()
