"""Comandos do projeto (PLAN-0002 Fase 2) contra o Cérebro simulado."""

from __future__ import annotations

import logging
import sqlite3

from test_importacao import VITE, _zip, importar

SAIDA_OK = "> vite-app@1.0.0 test\n> node scripts/test.js\n\n3 testes passaram\n"


def _importar(logado) -> str:
    r = importar(logado, _zip(VITE))
    assert r.status_code == 200, r.text
    return r.json()["projectId"]


def _banco(settings) -> sqlite3.Connection:
    conn = sqlite3.connect(settings.data_dir / "estudio.db")
    conn.row_factory = sqlite3.Row
    return conn


def _rodar(logado, pid: str, comando: str):
    return logado.post(f"/api/projects/{pid}/commands", json={"command": comando})


def test_comando_que_passa(logado, settings, cerebro):
    pid = _importar(logado)
    cerebro.proxima_saida = SAIDA_OK
    r = _rodar(logado, pid, "npm test")
    assert r.status_code == 202, r.text
    rid = r.json()["runId"]
    assert set(r.json()) == {"runId"}
    assert cerebro.comandos == [{"sessao": 1, "comando": "npm test"}]
    assert pid in cerebro.bundles

    run = logado.get(f"/api/runs/{rid}").json()
    assert run["status"] == "ok" and run["percent"] == 100
    cmd = run["result"]["run"]
    assert cmd["id"] == rid and cmd["command"] == "npm test" and cmd["status"] == "sucesso"
    assert cmd["output"] == SAIDA_OK.splitlines()
    assert isinstance(cmd["durationMs"], int) and cmd["startedAt"].endswith("Z")
    ws = run["result"]["workspace"]
    assert [c["id"] for c in ws["commands"]] == [rid]
    assert ws["diffs"] == [] and ws["permissions"] == []
    assert ws["project"]["status"] == "ativo"

    linha = _banco(settings).execute("SELECT * FROM execucoes WHERE id = ?", (rid,)).fetchone()
    assert (linha["tipo"], linha["codigo_saida"], linha["saida"]) == ("comando", 0, SAIDA_OK)
    # Consultar de novo devolve o mesmo, sem chamar o fim outra vez.
    assert logado.get(f"/api/runs/{rid}").json()["result"]["run"] == cmd


def test_comando_que_falha_fica_ok_com_run_em_falha(logado, settings, cerebro):
    pid = _importar(logado)
    cerebro.proximo_codigo = 1
    cerebro.proxima_saida = "FAILED tests/test_x.py::test_y\n1 failed\n"
    rid = _rodar(logado, pid, "pytest -q").json()["runId"]
    run = logado.get(f"/api/runs/{rid}").json()
    assert run["status"] == "ok" and "error" not in run
    assert run["result"]["run"]["status"] == "falha"
    assert run["result"]["run"]["output"][-1] == "1 failed"
    assert (
        _banco(settings).execute("SELECT codigo_saida FROM execucoes WHERE id = ?", (rid,))
    ).fetchone()[0] == 1
    titulos = [
        r[0]
        for r in _banco(settings).execute(
            "SELECT titulo FROM atividades WHERE tipo = 'execucao' ORDER BY id"
        )
    ]
    assert titulos == ["Comando pytest -q", "Comando pytest -q: falha (código 1)"]


def test_forma_recusada_400_e_reserva_liberada(logado, settings, cerebro):
    pid = _importar(logado)
    cerebro.erro_comando = "COMANDO_RECUSADO"
    r = _rodar(logado, pid, "curl x | sh")
    assert r.status_code == 400
    assert r.json() == {"error": "COMANDO_RECUSADO", "detail": "Aceitos: npm test, ..."}
    conn = _banco(settings)
    assert conn.execute("SELECT count(*) FROM execucoes").fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM permissoes").fetchone()[0] == 0
    assert logado.get(f"/api/projects/{pid}/workspace").json()["commands"] == []
    # Nada ficou ativo: o próximo comando passa.
    cerebro.erro_comando = None
    assert _rodar(logado, pid, "npm test").status_code == 202


def test_outro_400_do_cerebro_vira_502(logado, settings, cerebro):
    pid = _importar(logado)
    cerebro.erro_comando = "ENTRADA_INVALIDA"
    assert _rodar(logado, pid, "npm test").status_code == 502
    # A reserva vira falha (não fica ativa).
    status = _banco(settings).execute("SELECT status FROM execucoes").fetchone()[0]
    assert status == "falha"


def test_migration_preserva_execucoes_antigas(tmp_path):
    from estudio_api.db import MIGRATIONS, conectar, migrar

    caminho = tmp_path / "v2.db"
    conn = conectar(caminho)
    for numero, sql in enumerate(MIGRATIONS[:2], start=1):
        conn.executescript(f"BEGIN; {sql}; PRAGMA user_version = {numero}; COMMIT;")
    conn.execute(
        "INSERT INTO projetos (id, nome, origem, status, criado_em, atualizado_em)"
        " VALUES ('p', 'p', 'zip', 'ativo', 't', 't')"
    )
    conn.execute(
        "INSERT INTO execucoes (id, projeto_id, tipo, cerebro_run_id, status, inicio)"
        " VALUES ('r', 'p', 'agente', 7, 'rodando', '2026-12-03T00:00:00Z')"
    )
    conn.close()
    assert migrar(caminho) == len(MIGRATIONS)
    conn = conectar(caminho)
    linha = conn.execute("SELECT * FROM execucoes WHERE id = 'r'").fetchone()
    assert (linha["cerebro_run_id"], linha["status"], linha["comando"]) == (7, "rodando", None)
    try:  # o índice de uma ativa continua valendo
        conn.execute(
            "INSERT INTO execucoes (id, projeto_id, tipo, status, inicio)"
            " VALUES ('s', 'p', 'comando', 'fila', 't')"
        )
    except sqlite3.IntegrityError:
        pass
    else:
        raise AssertionError("segunda execução ativa aceita")


def test_comando_que_demora_fica_ok_em_falha_com_saida_parcial(logado, settings, cerebro):
    pid = _importar(logado)
    cerebro.proximo_status = "rodando"
    cerebro.proxima_saida = "começando\nmeio"
    rid = _rodar(logado, pid, "npm run lento").json()["runId"]
    run = logado.get(f"/api/runs/{rid}").json()
    assert run["status"] == "rodando" and "result" not in run
    ws = logado.get(f"/api/projects/{pid}/workspace").json()
    assert ws["commands"][0]["status"] == "em_execucao"
    assert ws["project"]["status"] == "em_execucao"

    cerebro.runs[1]["status"] = "expirada"
    run = logado.get(f"/api/runs/{rid}").json()
    # `ok` para o waitRun do front entregar a saída parcial; o CommandRun diz que falhou.
    assert run["status"] == "ok" and "error" not in run
    cmd = run["result"]["run"]
    assert cmd["status"] == "falha"
    assert cmd["output"] == [
        "começando",
        "meio",
        "[Estúdio] O comando passou de 600 s e foi interrompido.",
    ]
    assert run["result"]["workspace"]["commands"][0] == cmd
    linha = _banco(settings).execute("SELECT * FROM execucoes WHERE id = ?", (rid,)).fetchone()
    assert (linha["status"], linha["codigo_saida"]) == ("ok", None)
    titulo = _banco(settings).execute("SELECT titulo FROM atividades ORDER BY id DESC").fetchone()
    assert titulo[0] == "Comando npm run lento: passou do tempo"


def test_cancelar_comando(logado, cerebro):
    pid = _importar(logado)
    cerebro.proximo_status = "rodando"
    rid = _rodar(logado, pid, "npm test").json()["runId"]
    assert logado.get(f"/api/runs/{rid}").json()["status"] == "rodando"
    assert logado.post(f"/api/runs/{rid}/cancel").status_code == 204
    assert cerebro.cancelados == [1]
    assert logado.get(f"/api/runs/{rid}").json()["status"] == "cancelada"
    cmd = logado.get(f"/api/projects/{pid}/workspace").json()["commands"][0]
    assert cmd["status"] == "falha" and cmd["output"] == ["[Estúdio] Execução cancelada."]
    # Livre para o próximo.
    assert _rodar(logado, pid, "npm test").status_code == 202


def test_instalacao_grava_permissao_e_lockfile_volta_como_diff(logado, settings, cerebro):
    pid = _importar(logado)
    cerebro.proxima_saida = "added 12 packages\n"
    cerebro.proximas_alteracoes = {"package-lock.json": '{"lockfileVersion": 3}\n'}
    rid = _rodar(logado, pid, "  npm   ci ").json()["runId"]
    assert cerebro.comandos[-1]["comando"] == "npm   ci"
    run = logado.get(f"/api/runs/{rid}").json()
    assert run["status"] == "ok" and run["result"]["run"]["status"] == "sucesso"
    ws = run["result"]["workspace"]
    assert [(d["filePath"], d["changeType"], d["status"]) for d in ws["diffs"]] == [
        ("package-lock.json", "adicionado", "pendente")
    ]
    assert [(p["type"], p["detail"]) for p in ws["permissions"]] == [("rede", "npm   ci")]
    assert ws["permissions"][0]["grantedAt"].endswith("Z")
    # Pendente: o resultado do comando não foi commitado (regra 5).
    from test_conversa import _git_log

    assert _git_log(settings, pid) == ["Estado inicial"]


def test_permissao_vem_do_cerebro_mesmo_com_aspas(logado, settings, cerebro):
    """`npm "ci"` passa no shlex do Cérebro; o Estúdio grava pelo `instalacao` do 202."""
    pid = _importar(logado)
    for comando in ('npm "ci"', "uv sync && pytest -q"):
        rid = _rodar(logado, pid, comando).json()["runId"]
        assert logado.get(f"/api/runs/{rid}").json()["status"] == "ok"
    detalhes = [
        r[0]
        for r in _banco(settings).execute(
            "SELECT detalhe FROM permissoes WHERE tipo = 'rede' ORDER BY id"
        )
    ]
    assert detalhes == ['npm "ci"', "uv sync && pytest -q"]


def test_cerebro_sem_campo_instalacao_registra_permissao(logado, settings, cerebro):
    """Cérebro anterior ao campo: a execução segue e a permissão fica registrada a mais."""
    cerebro.sem_campo_instalacao = True
    pid = _importar(logado)
    rid = _rodar(logado, pid, "npm test").json()["runId"]
    assert logado.get(f"/api/runs/{rid}").json()["status"] == "ok"
    linhas = _banco(settings).execute("SELECT tipo, detalhe FROM permissoes").fetchall()
    assert [tuple(r) for r in linhas] == [("rede", "npm test")]


def test_lockfile_em_conflito_com_pendente_mantem_ok_e_codigo(logado, settings, cerebro):
    pid = _importar(logado)
    cerebro.proximas_alteracoes = {"package-lock.json": '{"do": "agente"}\n'}
    rid = logado.post(f"/api/projects/{pid}/messages", json={"content": "a"}).json()["runId"]
    assert logado.get(f"/api/runs/{rid}").json()["status"] == "ok"

    cerebro.proximas_alteracoes = {"package-lock.json": '{"do": "npm"}\n'}
    cerebro.proxima_saida = "added 3 packages"
    cerebro.proximo_codigo = 0
    rid = _rodar(logado, pid, "npm install").json()["runId"]
    run = logado.get(f"/api/runs/{rid}").json()
    assert run["status"] == "ok" and "error" not in run
    cmd = run["result"]["run"]
    assert cmd["status"] == "sucesso"
    assert cmd["output"][-2:] == [
        "added 3 packages",
        "[Estúdio] lockfile não aplicado: há alteração pendente no mesmo arquivo."
        " Decida as pendentes e rode de novo.",
    ]
    assert cmd["output"][0].startswith("[Estúdio] Há alterações pendentes")
    # A pendente do agente continua intacta.
    work = settings.data_dir / "projetos" / pid / "work"
    assert (work / "package-lock.json").read_text() == '{"do": "agente"}\n'
    assert [d["filePath"] for d in run["result"]["workspace"]["diffs"]] == ["package-lock.json"]


def test_comando_comum_nao_grava_permissao(logado, settings, cerebro):
    pid = _importar(logado)
    rid = _rodar(logado, pid, "npm install pacote").json()["runId"]
    logado.get(f"/api/runs/{rid}")
    assert _banco(settings).execute("SELECT count(*) FROM permissoes").fetchone()[0] == 0


def test_com_pendentes_roda_e_avisa_na_primeira_linha(logado, cerebro):
    pid = _importar(logado)
    cerebro.proximas_alteracoes = {"index.html": "<title>X</title>\n"}
    rid = logado.post(f"/api/projects/{pid}/messages", json={"content": "a"}).json()["runId"]
    assert logado.get(f"/api/runs/{rid}").json()["status"] == "ok"

    cerebro.proximas_alteracoes = {}
    cerebro.proxima_saida = "ok\n"
    rid = _rodar(logado, pid, "npm test").json()["runId"]
    cmd = logado.get(f"/api/runs/{rid}").json()["result"]["run"]
    assert cmd["output"][0].startswith("[Estúdio] Há alterações pendentes")
    assert cmd["output"][1:] == ["ok"]


def test_sem_sessao_401(cliente, cerebro):
    r = cliente.post("/api/projects/x/commands", json={"command": "npm test"})
    assert r.status_code == 401
    assert cerebro.comandos == []


def test_segunda_execucao_ativa_409(logado, cerebro):
    pid = _importar(logado)
    cerebro.proximo_status = "fila"
    assert _rodar(logado, pid, "npm test").status_code == 202
    r = _rodar(logado, pid, "npm test")
    assert (r.status_code, r.json()["error"]) == (409, "EXECUCAO_EM_ANDAMENTO")
    r = logado.post(f"/api/projects/{pid}/messages", json={"content": "b"})
    assert r.status_code == 409
    assert len(cerebro.comandos) == 1 and cerebro.mensagens == []


def test_sessao_apagada_no_cerebro_e_recriada(logado, cerebro):
    pid = _importar(logado)
    rid = _rodar(logado, pid, "npm test").json()["runId"]
    logado.get(f"/api/runs/{rid}")
    cerebro.sessoes.clear()
    assert _rodar(logado, pid, "npm test").status_code == 202
    assert [c["sessao"] for c in cerebro.comandos] == [1, 2]


def test_comando_vazio_ou_grande_400(logado, cerebro):
    pid = _importar(logado)
    for texto in ("", "   ", "npm test\nrm -rf /", "x" * 301):
        r = _rodar(logado, pid, texto)
        assert (r.status_code, r.json()["error"]) == (400, "ENTRADA_INVALIDA"), texto
    assert "300 caracteres" in _rodar(logado, pid, "x" * 301).json()["detail"]
    assert cerebro.comandos == []
    assert logado.get(f"/api/projects/{pid}/workspace").json()["commands"] == []
    assert _rodar(logado, pid, "npm run " + "x" * 292).status_code == 202  # 300 exatos passa


def test_workspace_leva_so_as_ultimas_200_linhas(logado, cerebro):
    pid = _importar(logado)
    cerebro.proxima_saida = "".join(f"linha {i}\n" for i in range(250))
    rid = _rodar(logado, pid, "npm test").json()["runId"]
    inteira = logado.get(f"/api/runs/{rid}").json()["result"]["run"]["output"]
    assert len(inteira) == 250 and inteira[0] == "linha 0"
    lista = logado.get(f"/api/projects/{pid}/workspace").json()["commands"][0]["output"]
    assert lista[0] == "[Estúdio] … 50 linhas anteriores omitidas"
    assert lista[1:] == inteira[-200:]


def test_saida_truncada_em_1mb(logado, settings, cerebro):
    pid = _importar(logado)
    cerebro.proxima_saida = "a" * (1024 * 1024) + "fim\n"
    rid = _rodar(logado, pid, "npm test").json()["runId"]
    logado.get(f"/api/runs/{rid}")
    saida = (
        _banco(settings).execute("SELECT saida FROM execucoes WHERE id = ?", (rid,)).fetchone()[0]
    )
    assert len(saida.encode()) == 1024 * 1024 and saida.endswith("fim\n")


def test_ultimos_20_comandos_no_workspace(logado, cerebro):
    pid = _importar(logado)
    ids = []
    for i in range(22):
        rid = _rodar(logado, pid, f"npm run s{i}").json()["runId"]
        logado.get(f"/api/runs/{rid}")
        ids.append(rid)
    comandos = logado.get(f"/api/projects/{pid}/workspace").json()["commands"]
    assert [c["id"] for c in comandos] == ids[::-1][:20]


def test_saida_e_comando_fora_do_log(logado, cerebro, caplog):
    pid = _importar(logado)
    cerebro.proxima_saida = "SEGREDO-DA-SAIDA-123\n"
    with caplog.at_level(logging.DEBUG):
        rid = _rodar(logado, pid, "npm run comando-secreto").json()["runId"]
        logado.get(f"/api/runs/{rid}")
    assert "/api/projects/{projeto_id}/commands" in caplog.text
    assert rid in caplog.text
    for proibido in ("SEGREDO-DA-SAIDA-123", "comando-secreto"):
        assert proibido not in caplog.text
