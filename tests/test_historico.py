"""Histórico e registros de trabalho (PLAN-0004)."""

from __future__ import annotations

import sqlite3

from test_importacao import VITE, _zip, importar

from estudio_api.db import migrar


def _importar(logado, nome: str = "meu-app.zip") -> str:
    r = importar(logado, _zip(VITE), nome)
    assert r.status_code == 200, r.text
    return r.json()["projectId"]


def test_historico_geral_mais_novo_primeiro_e_filtro(logado):
    p1 = _importar(logado, "um.zip")
    p2 = _importar(logado, "dois.zip")
    logado.get(f"/api/projects/{p1}/export.zip")
    todos = logado.get("/api/history").json()
    assert {e["projectId"] for e in todos} >= {p1, p2}
    assert todos == sorted(todos, key=lambda e: e["occurredAt"], reverse=True)
    assert todos[0]["type"] == "exportacao" and todos[0]["projectName"]
    so_p2 = logado.get("/api/history", params={"projectId": p2}).json()
    assert so_p2 and all(e["projectId"] == p2 for e in so_p2)
    chaves = {"id", "projectId", "projectName", "type", "title", "detail", "occurredAt"}
    assert all(set(e) == chaves and e["projectId"] and e["projectName"] for e in todos)
    assert logado.get("/api/history", params={"projectId": "nao-existe-000000"}).status_code == 404


def test_historico_nao_guarda_texto_da_mensagem(logado, cerebro):
    pid = _importar(logado)
    segredo = "texto-da-mensagem-que-nao-pode-ir-ao-historico"
    assert (
        logado.post(f"/api/projects/{pid}/messages", json={"content": segredo}).status_code == 202
    )
    assert any(e["type"] == "conversa" for e in logado.get("/api/history").json())
    assert segredo not in logado.get("/api/history").text


def test_criar_listar_apagar_registro(logado):
    pid = _importar(logado)
    r = logado.post(
        "/api/work-logs",
        json={"date": "2026-12-03", "title": "  Entrega  ", "notes": "nota", "projectId": pid},
    )
    assert r.status_code == 201
    criado = r.json()
    assert criado["title"] == "Entrega" and criado["projectId"] == pid and criado["projectName"]
    logado.post("/api/work-logs", json={"date": "2026-12-05", "title": "Depois", "notes": ""})
    lista = logado.get("/api/work-logs").json()
    assert [e["date"] for e in lista] == ["2026-12-05", "2026-12-03"]
    assert "projectId" not in lista[0]
    assert logado.delete(f"/api/work-logs/{criado['id']}").status_code == 204
    assert [e["title"] for e in logado.get("/api/work-logs").json()] == ["Depois"]


def test_entrada_invalida(logado):
    for corpo in (
        {"date": "2026-13-40", "title": "x", "notes": ""},
        {"date": "2026-1-5", "title": "x", "notes": ""},
        {"date": "2026-12-03", "title": "   ", "notes": ""},
        {"date": "2026-12-03", "title": "x" * 201, "notes": ""},
        {"date": "2026-12-03", "title": "x", "notes": "n" * 10_001},
        {"date": "2026-W49-4", "title": "x", "notes": ""},
        {"date": "20261203", "title": "x", "notes": ""},
        {"date": "２０２６-12-03", "title": "x", "notes": ""},
        {"date": "2026-02-30", "title": "x", "notes": ""},
    ):
        r = logado.post("/api/work-logs", json=corpo)
        assert r.status_code == 400, corpo
        assert r.json()["error"] == "ENTRADA_INVALIDA"


def test_projeto_inexistente_e_apagar_inexistente(logado):
    r = logado.post(
        "/api/work-logs",
        json={"date": "2026-12-03", "title": "x", "notes": "", "projectId": "nao-existe-000000"},
    )
    assert r.status_code == 404
    assert logado.delete("/api/work-logs/999").status_code == 404
    for ruim in ("abc", "²", "9" * 20):
        assert logado.delete(f"/api/work-logs/{ruim}").status_code == 404, ruim
    r = logado.post(
        "/api/work-logs", json={"date": "2026-12-03", "title": "x", "notes": "", "projectId": ""}
    )
    assert r.status_code == 201 and "projectId" not in r.json()


def test_projeto_em_rascunho_nao_entra(logado, settings):
    pid = _importar(logado)
    conn = sqlite3.connect(settings.data_dir / "estudio.db")
    conn.execute("UPDATE projetos SET status = 'rascunho' WHERE id = ?", (pid,))
    conn.commit()
    corpo = {"date": "2026-12-03", "title": "x", "notes": "", "projectId": pid}
    assert logado.post("/api/work-logs", json=corpo).status_code == 404
    assert all(e["projectId"] != pid for e in logado.get("/api/history").json())


def test_registro_sobrevive_ao_projeto(logado, settings):
    pid = _importar(logado)
    criado = logado.post(
        "/api/work-logs", json={"date": "2026-12-03", "title": "x", "notes": "", "projectId": pid}
    ).json()
    conn = sqlite3.connect(settings.data_dir / "estudio.db")
    conn.execute("PRAGMA foreign_keys = ON")
    # Toda tabela que aponta para projetos, menos registros (o que está em teste).
    filhas = [
        nome
        for (nome,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        if nome != "registros"
        and any(fk[2] == "projetos" for fk in conn.execute(f"PRAGMA foreign_key_list({nome})"))
    ]
    for tabela in [*filhas, "atividades"]:
        conn.execute(f"DELETE FROM {tabela} WHERE projeto_id = ?", (pid,))  # noqa: S608
    conn.execute("DELETE FROM projetos WHERE id = ?", (pid,))
    conn.commit()
    [registro] = logado.get("/api/work-logs").json()
    assert registro["id"] == criado["id"]
    assert "projectId" not in registro and registro["projectName"] == criado["projectName"]


def test_sem_sessao(cliente):
    for metodo, caminho in (
        ("GET", "/api/history"),
        ("GET", "/api/work-logs"),
        ("POST", "/api/work-logs"),
        ("DELETE", "/api/work-logs/1"),
    ):
        assert cliente.request(metodo, caminho).status_code == 401, caminho


def test_migration_idempotente(tmp_path):
    caminho = tmp_path / "estudio.db"
    versao = migrar(caminho)
    assert migrar(caminho) == versao == 4
