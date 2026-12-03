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
