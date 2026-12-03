"""Requisições em paralelo: o TestClient sozinho é sequencial e esconde corrida."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

from test_conversa import _importar


def em_paralelo(*chamadas, vezes: int = 1) -> list:
    with ThreadPoolExecutor(max_workers=8) as pool:
        futuros = [pool.submit(c) for _ in range(vezes) for c in chamadas]
        return [f.result() for f in futuros]


def test_banco_em_paralelo_sem_500(logado):
    pid = _importar(logado)
    # Rota que só lê o SQLite (sessão + projeto); as que tocam o git estão mais abaixo.
    respostas = em_paralelo(
        lambda: logado.get(f"/api/projects/{pid}/files", params={"path": "index.html"}), vezes=20
    )
    assert {r.status_code for r in respostas} == {200}


def test_duas_mensagens_simultaneas_uma_202_outra_409(logado, cerebro):
    pid = _importar(logado)
    cerebro.proximo_status = "rodando"
    cerebro.atraso_enviar = 0.3

    def enviar():
        return logado.post(f"/api/projects/{pid}/messages", json={"content": "oi"})

    respostas = em_paralelo(enviar, enviar)
    assert sorted(r.status_code for r in respostas) == [202, 409]
    assert [r.json()["error"] for r in respostas if r.status_code == 409] == [
        "EXECUCAO_EM_ANDAMENTO"
    ]
    assert len(cerebro.mensagens) == 1


def test_cerebro_recusa_turno_reserva_vira_falha(logado, settings, cerebro):
    import sqlite3

    pid = _importar(logado)
    cerebro.erro_enviar = 400
    assert logado.post(f"/api/projects/{pid}/messages", json={"content": "a"}).status_code == 502
    conn = sqlite3.connect(settings.data_dir / "estudio.db")
    linhas = conn.execute("SELECT status, cerebro_run_id FROM execucoes").fetchall()
    conn.close()
    assert linhas == [("falha", None)]
    cerebro.erro_enviar = None
    assert logado.post(f"/api/projects/{pid}/messages", json={"content": "b"}).status_code == 202
