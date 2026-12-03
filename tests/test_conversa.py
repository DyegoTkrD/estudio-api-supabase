from __future__ import annotations

import json
import logging
import subprocess

from test_importacao import VITE, _zip, importar


def _importar(logado) -> str:
    r = importar(logado, _zip(VITE))
    assert r.status_code == 200, r.text
    return r.json()["projectId"]


def _git_log(settings, pid: str) -> list[str]:
    raiz = settings.data_dir / "projetos" / pid
    saida = subprocess.run(
        ["git", f"--git-dir={raiz / 'git'}", "log", "--format=%s"],
        capture_output=True, text=True, check=True,
    ).stdout  # fmt: skip
    return saida.splitlines()


def test_mensagem_run_ok_diff_pendente_aceitar_um_descartar_outro(logado, settings, cerebro):
    pid = _importar(logado)
    cerebro.proxima_resposta = "Troquei o título."
    cerebro.proximas_alteracoes = {
        "index.html": "<title>Novo</title>\n",
        "src/novo.js": "export const x = 1\n",
    }
    r = logado.post(f"/api/projects/{pid}/messages", json={"content": "troque o título da página"})
    assert r.status_code == 202
    corpo = r.json()
    assert corpo["userMessage"]["role"] == "usuario"
    assert corpo["userMessage"]["content"] == "troque o título da página"
    assert cerebro.mensagens[-1]["somente_leitura"] is False

    run = logado.get(f"/api/runs/{corpo['runId']}").json()
    assert run["status"] == "ok" and run["percent"] == 100
    assert run["result"]["agentMessage"]["content"] == "Troquei o título."
    diffs = {d["filePath"]: d for d in run["result"]["workspace"]["diffs"]}
    assert set(diffs) == {"index.html", "src/novo.js"}
    titulo = diffs["index.html"]
    assert titulo["changeType"] == "modificado" and titulo["status"] == "pendente"
    assert {"type": "del", "oldLine": 1, "text": "<title>Velho</title>"} in titulo["lines"]
    assert {"type": "add", "newLine": 1, "text": "<title>Novo</title>"} in titulo["lines"]
    assert diffs["src/novo.js"]["changeType"] == "adicionado"
    # Pendente: nada foi commitado pelo resultado do agente.
    assert _git_log(settings, pid) == ["Estado inicial"]
    # Consultar de novo não reaplica.
    assert logado.get(f"/api/runs/{corpo['runId']}").json()["status"] == "ok"

    ws = logado.post(
        f"/api/projects/{pid}/diffs/{titulo['id']}/decision", json={"status": "aceito"}
    ).json()
    assert [d["filePath"] for d in ws["diffs"]] == ["src/novo.js"]
    assert ws["project"]["pendingDiffs"] == 1
    assert _git_log(settings, pid) == ["Aceita index.html", "Estado inicial"]

    novo = ws["diffs"][0]
    ws = logado.post(
        f"/api/projects/{pid}/diffs/{novo['id']}/decision", json={"status": "descartado"}
    ).json()
    assert ws["diffs"] == []
    work = settings.data_dir / "projetos" / pid / "work"
    assert not (work / "src" / "novo.js").exists()
    assert (work / "index.html").read_text() == "<title>Novo</title>\n"
    assert [m["role"] for m in ws["messages"]] == ["usuario", "agente"]


def test_descartar_restaura_original_e_decision_all(logado, settings, cerebro):
    pid = _importar(logado)
    cerebro.proximas_alteracoes = {"index.html": "<title>X</title>\n", "src/main.js": None}
    rid = logado.post(f"/api/projects/{pid}/messages", json={"content": "mude"}).json()["runId"]
    assert logado.get(f"/api/runs/{rid}").json()["status"] == "ok"
    ws = logado.post(f"/api/projects/{pid}/diffs/decision-all", json={"status": "descartado"})
    assert ws.json()["diffs"] == []
    work = settings.data_dir / "projetos" / pid / "work"
    assert (work / "index.html").read_text() == "<title>Velho</title>\n"
    assert (work / "src" / "main.js").read_text() == "console.log('oi')\n"


def test_cancelar(logado, settings, cerebro):
    pid = _importar(logado)
    cerebro.proximo_status = "rodando"
    cerebro.proximas_alteracoes = {"index.html": "<title>Nunca</title>\n"}
    rid = logado.post(f"/api/projects/{pid}/messages", json={"content": "x"}).json()["runId"]
    assert logado.get(f"/api/runs/{rid}").json()["status"] == "rodando"
    assert logado.post(f"/api/runs/{rid}/cancel").status_code == 204
    run = logado.get(f"/api/runs/{rid}").json()
    assert run["status"] == "cancelada" and "result" not in run
    assert cerebro.cancelados == [1]
    assert logado.get(f"/api/projects/{pid}/workspace").json()["diffs"] == []


def test_cancelar_logo_depois_do_fim_e_silencioso(logado, cerebro):
    pid = _importar(logado)
    cerebro.proximo_status = "rodando"
    rid = logado.post(f"/api/projects/{pid}/messages", json={"content": "x"}).json()["runId"]
    assert logado.get(f"/api/runs/{rid}").json()["status"] == "rodando"
    cerebro.runs[1]["status"] = "ok"
    cerebro.erro_cancelar = 409
    assert logado.post(f"/api/runs/{rid}/cancel").status_code == 204
    assert logado.get(f"/api/runs/{rid}").json()["status"] == "ok"


def test_execucao_perdida_no_cerebro_vira_falha(logado, cerebro):
    pid = _importar(logado)
    cerebro.proximo_status = "rodando"
    rid = logado.post(f"/api/projects/{pid}/messages", json={"content": "x"}).json()["runId"]
    del cerebro.runs[1]  # Cérebro reinstalado
    run = logado.get(f"/api/runs/{rid}").json()
    assert run["status"] == "falha" and run["error"] == "Execução perdida no Cérebro."
    assert run["percent"] < 100 and run["steps"][-1]["status"] == "aguardando"
    # O projeto não fica preso: a próxima mensagem passa.
    rid2 = logado.post(f"/api/projects/{pid}/messages", json={"content": "y"}).json()["runId"]
    del cerebro.runs[2]
    assert logado.post(f"/api/runs/{rid2}/cancel").status_code == 204
    assert logado.get(f"/api/runs/{rid2}").json()["status"] == "falha"


def test_erro_qualquer_ao_aplicar_grava_falha_uma_vez(logado, cerebro, monkeypatch):
    from estudio_api.repo import Repo

    chamadas = []

    def quebra(*_a):
        chamadas.append(1)
        raise RuntimeError("disco cheio")

    monkeypatch.setattr(Repo, "aplicar_resultado", quebra)
    pid = _importar(logado)
    cerebro.proximas_alteracoes = {"index.html": "x\n"}
    rid = logado.post(f"/api/projects/{pid}/messages", json={"content": "x"}).json()["runId"]
    assert logado.get(f"/api/runs/{rid}").json()["status"] == "falha"
    assert logado.get(f"/api/runs/{rid}").json()["status"] == "falha"
    assert chamadas == [1]


def test_timeout_do_turno_de_leitura_mantem_504(logado, settings, cerebro):
    settings.espera_agente_s = 0
    cerebro.proximo_status = "rodando"
    cerebro.erro_cancelar = 409
    r = logado.post("/api/projects/plan/questions", json={"prompt": "x"})
    assert (r.status_code, r.json()["error"]) == (504, "AGENTE_DEMOROU")


def test_mensagem_com_diff_pendente_409(logado, cerebro):
    pid = _importar(logado)
    cerebro.proximas_alteracoes = {"index.html": "<title>X</title>\n"}
    rid = logado.post(f"/api/projects/{pid}/messages", json={"content": "a"}).json()["runId"]
    assert logado.get(f"/api/runs/{rid}").json()["status"] == "ok"
    r = logado.post(f"/api/projects/{pid}/messages", json={"content": "b"})
    assert (r.status_code, r.json()["error"]) == (409, "DECIDA_PENDENTES")
    assert len(cerebro.mensagens) == 1


def test_mensagem_com_execucao_ativa_409(logado, cerebro):
    pid = _importar(logado)
    cerebro.proximo_status = "fila"
    assert logado.post(f"/api/projects/{pid}/messages", json={"content": "a"}).status_code == 202
    r = logado.post(f"/api/projects/{pid}/messages", json={"content": "b"})
    assert r.status_code == 409
    assert len(cerebro.sessoes) == 1


def test_sessao_do_cerebro_reusada(logado, cerebro):
    pid = _importar(logado)
    for texto in ("a", "b"):
        rid = logado.post(f"/api/projects/{pid}/messages", json={"content": texto}).json()["runId"]
        logado.get(f"/api/runs/{rid}")
    assert len(cerebro.sessoes) == 1
    assert {m["sessao"] for m in cerebro.mensagens} == {1}


def _responder_json(cerebro, dado) -> None:
    cerebro.proxima_resposta = f"Segue.\n<<<JSON\n{json.dumps(dado)}\nJSON>>>\n"


PLANO = {
    "projectName": "Loja de Bolos",
    "description": "Catálogo simples",
    "stack": ["node", "vite"],
    "steps": ["Criar a página"],
    "initialFiles": ["index.html"],
}


def test_plano_sem_confirmacao_deixa_projeto_vazio(logado, settings, cerebro):
    _responder_json(
        cerebro, [{"id": "p1", "question": "Cores?", "placeholder": "", "suggestedDefault": "azul"}]
    )
    r = logado.post("/api/projects/plan/questions", json={"prompt": "uma loja de bolos"})
    assert r.status_code == 200, r.text
    assert r.json() == [
        {"id": "p1", "question": "Cores?", "placeholder": "", "suggestedDefault": "azul"}
    ]
    _responder_json(cerebro, PLANO)
    cerebro.proximas_alteracoes = {"index.html": "nao deveria aparecer"}
    r = logado.post(
        "/api/projects/plan", json={"prompt": "uma loja de bolos", "answers": {"p1": "rosa"}}
    )
    assert r.json() == PLANO
    assert all(m["somente_leitura"] for m in cerebro.mensagens)
    assert logado.get("/api/projects").json() == []
    for raiz in (settings.data_dir / "projetos").iterdir():
        assert list((raiz / "work").iterdir()) == []


def test_resposta_fora_do_formato_erro_claro(logado, cerebro):
    cerebro.proxima_resposta = "Não sei responder em JSON."
    r = logado.post("/api/projects/plan/questions", json={"prompt": "x"})
    assert r.status_code == 502
    assert r.json()["error"] == "RESPOSTA_DO_AGENTE_INVALIDA"
    _responder_json(cerebro, {"projectName": "sem passos"})
    r = logado.post("/api/projects/plan", json={"prompt": "x", "answers": {}})
    assert r.json()["error"] == "RESPOSTA_DO_AGENTE_INVALIDA"


def test_criar_depois_de_confirmar(logado, settings, cerebro):
    cerebro.proximas_alteracoes = {"index.html": "<h1>Bolos</h1>\n"}
    r = logado.post("/api/projects/create", json={"plan": PLANO})
    assert r.status_code == 202
    assert cerebro.mensagens[-1]["somente_leitura"] is False
    run = logado.get(f"/api/runs/{r.json()['runId']}").json()
    assert run["status"] == "ok"
    projeto = run["result"]
    assert projeto["name"] == "Loja de Bolos" and projeto["origin"] == "ia"
    assert projeto["pendingDiffs"] == 1 and projeto["status"] == "revisao_pendente"
    assert _git_log(settings, projeto["id"]) == ["Estado inicial"]


def test_criar_com_cerebro_falhando_nao_deixa_projeto(logado, settings, cerebro):
    cerebro.erro_enviar = 500
    r = logado.post("/api/projects/create", json={"plan": PLANO})
    assert r.status_code == 502
    assert logado.get("/api/projects").json() == []
    assert list((settings.data_dir / "projetos").iterdir()) == []


def test_criar_com_plano_grande_demais_nao_cria_nada(logado, settings, cerebro):
    grande = {**PLANO, "steps": ["x" * 900] * 40}
    r = logado.post("/api/projects/create", json={"plan": grande})
    assert (r.status_code, r.json()["error"]) == (400, "TEXTO_GRANDE_DEMAIS")
    item = {**PLANO, "initialFiles": ["a" * 301]}
    r = logado.post("/api/projects/create", json={"plan": item})
    assert (r.status_code, r.json()["error"]) == (400, "ENTRADA_INVALIDA")
    assert logado.get("/api/projects").json() == []
    assert list((settings.data_dir / "projetos").iterdir()) == []
    assert cerebro.bundles == {}


def test_log_sem_conteudo_da_mensagem(logado, cerebro, caplog):
    pid = _importar(logado)
    segredo = "TEXTO-QUE-NAO-PODE-IR-PARA-O-LOG-4242"
    cerebro.proxima_resposta = "RESPOSTA-QUE-NAO-PODE-IR-PARA-O-LOG"
    cerebro.proximas_alteracoes = {"index.html": "CONTEUDO-QUE-NAO-PODE-IR-PARA-O-LOG\n"}
    with caplog.at_level(logging.DEBUG):
        rid = logado.post(f"/api/projects/{pid}/messages", json={"content": segredo}).json()[
            "runId"
        ]
        logado.get(f"/api/runs/{rid}")
    assert "/api/projects/{projeto_id}/messages" in caplog.text
    assert pid in caplog.text
    for proibido in (segredo, "RESPOSTA-QUE-NAO", "CONTEUDO-QUE-NAO"):
        assert proibido not in caplog.text


def test_atividades_sem_texto_da_mensagem(logado, settings):
    import sqlite3

    pid = _importar(logado)
    logado.post(f"/api/projects/{pid}/messages", json={"content": "segredo do usuario"})
    conn = sqlite3.connect(settings.data_dir / "estudio.db")
    linhas = conn.execute("SELECT tipo, titulo, detalhe FROM atividades").fetchall()
    conn.close()
    assert ("alteracao", "Projeto importado de ZIP", "meu-app.zip") in linhas
    assert ("conversa", "Mensagem enviada ao agente", "") in linhas
    assert not any("segredo" in t or "segredo" in d for _, t, d in linhas)


def _sql(settings, consulta: str, *args) -> list:
    import sqlite3

    conn = sqlite3.connect(settings.data_dir / "estudio.db")
    try:
        linhas = conn.execute(consulta, args).fetchall()
        conn.commit()
        return linhas
    finally:
        conn.close()


def test_pendentes_falhando_nao_deixa_reserva(logado, settings, cerebro, monkeypatch):
    from estudio_api import diffs
    from estudio_api.erros import ErroApi

    original = diffs.pendentes

    def quebra(_repo):
        raise ErroApi(500, "GIT_FALHOU", "Operação git falhou: add.")

    pid = _importar(logado)
    monkeypatch.setattr(diffs, "pendentes", quebra)
    r = logado.post(f"/api/projects/{pid}/messages", json={"content": "a"})
    assert r.status_code == 500
    assert _sql(settings, "SELECT * FROM execucoes") == []
    monkeypatch.setattr(diffs, "pendentes", original)
    assert logado.post(f"/api/projects/{pid}/messages", json={"content": "b"}).status_code == 202


def _reserva_orfa(logado, settings, cerebro, idade_s: int) -> tuple[str, str]:
    """Reserva que o processo largou antes de o Cérebro aceitar (morreu no upload)."""
    from datetime import UTC, datetime, timedelta

    pid = _importar(logado)
    inicio = (datetime.now(UTC) - timedelta(seconds=idade_s)).isoformat(timespec="seconds")
    _sql(
        settings,
        "INSERT INTO execucoes (id, projeto_id, tipo, status, inicio) VALUES (?, ?, 'agente',"
        " 'fila', ?)",
        "orfa",
        pid,
        inicio.replace("+00:00", "Z"),
    )
    return pid, "orfa"


def test_cancelar_reserva_velha_sem_run_id_encerra(logado, settings, cerebro):
    pid, rid = _reserva_orfa(logado, settings, cerebro, 121)
    assert logado.post(f"/api/runs/{rid}/cancel").status_code == 204
    assert logado.get(f"/api/runs/{rid}").json()["status"] == "falha"
    assert logado.post(f"/api/projects/{pid}/messages", json={"content": "a"}).status_code == 202


def test_cancelar_reserva_nova_sem_run_id_continua_409(logado, settings, cerebro):
    _, rid = _reserva_orfa(logado, settings, cerebro, 10)
    r = logado.post(f"/api/runs/{rid}/cancel")
    assert (r.status_code, r.json()["error"]) == (409, "EXECUCAO_INICIANDO")
    assert logado.get(f"/api/runs/{rid}").json()["status"] == "fila"


def test_consulta_de_reserva_velha_sem_run_id_vira_falha(logado, settings, cerebro):
    pid, rid = _reserva_orfa(logado, settings, cerebro, 121)
    run = logado.get(f"/api/runs/{rid}").json()
    assert run["status"] == "falha" and run["error"] == "A execução não chegou ao Cérebro."
    assert logado.post(f"/api/projects/{pid}/messages", json={"content": "a"}).status_code == 202


def test_insert_da_resposta_falhando_termina_em_falha(logado, settings, cerebro):
    pid = _importar(logado)
    _sql(
        settings,
        "CREATE TRIGGER quebra BEFORE INSERT ON mensagens WHEN NEW.papel = 'agente'"
        " BEGIN SELECT RAISE(ABORT, 'database is locked'); END",
    )
    rid = logado.post(f"/api/projects/{pid}/messages", json={"content": "a"}).json()["runId"]
    assert logado.get(f"/api/runs/{rid}").json()["status"] == "falha"
    _sql(settings, "DROP TRIGGER quebra")
    assert logado.post(f"/api/projects/{pid}/messages", json={"content": "b"}).status_code == 202


def test_update_final_falhando_termina_em_falha(logado, settings, cerebro):
    pid = _importar(logado)
    _sql(
        settings,
        "CREATE TRIGGER quebra BEFORE UPDATE ON execucoes WHEN NEW.status = 'ok'"
        " BEGIN SELECT RAISE(ABORT, 'database is locked'); END",
    )
    rid = logado.post(f"/api/projects/{pid}/messages", json={"content": "a"}).json()["runId"]
    run = logado.get(f"/api/runs/{rid}").json()
    assert run["status"] == "falha" and run["error"] == "Não deu para gravar o fim da execução."


def test_boot_encerra_finalizando_e_reservas_sem_run(logado, settings, cerebro):
    import httpx

    from estudio_api.app import create_app

    linhas = {
        "finalizando": ("finalizando", 7),
        "fila": ("fila", None),
        "rodando": ("rodando", None),
        "retoma": ("rodando", 8),  # o Cérebro tem o run: a consulta retoma
    }
    for rid, (status, crid) in linhas.items():
        _sql(
            settings,
            "INSERT INTO execucoes (id, projeto_id, tipo, cerebro_run_id, status, inicio)"
            " VALUES (?, ?, 'agente', ?, ?, '2026-01-01T00:00:00Z')",
            rid,
            _importar(logado),
            crid,
            status,
        )
    create_app(settings, httpx.MockTransport(cerebro.handler))
    linhas = dict(_sql(settings, "SELECT id, status FROM execucoes"))
    assert linhas == {
        "finalizando": "falha",
        "fila": "falha",
        "rodando": "falha",
        "retoma": "rodando",
    }
    erros = {e for (e,) in _sql(settings, "SELECT erro FROM execucoes WHERE status = 'falha'")}
    assert erros == {"Interrompida por reinício do Estúdio."}


def test_sessao_apagada_no_cerebro_e_recriada(logado, settings, cerebro):
    pid = _importar(logado)
    rid = logado.post(f"/api/projects/{pid}/messages", json={"content": "a"}).json()["runId"]
    logado.get(f"/api/runs/{rid}")
    cerebro.sessoes.clear()  # Cérebro reinstalado
    r = logado.post(f"/api/projects/{pid}/messages", json={"content": "b"})
    assert r.status_code == 202, r.text
    assert [m["sessao"] for m in cerebro.mensagens] == [1, 2]
    assert _sql(settings, "SELECT cerebro_sessao_id FROM projetos WHERE id = ?", pid) == [(2,)]


def test_404_do_cerebro_fora_de_execucao_e_cancelar_vira_502(logado, cerebro):
    pid = _importar(logado)
    cerebro.erro_registro = 404
    r = logado.post(f"/api/projects/{pid}/messages", json={"content": "a"})
    assert (r.status_code, r.json()["error"]) == (502, "PROJETO_GRANDE_DEMAIS")


def test_404_no_poll_do_turno_de_leitura_vira_502(logado, cerebro):
    cerebro.perder_runs = True
    r = logado.post("/api/projects/plan/questions", json={"prompt": "x"})
    assert (r.status_code, r.json()["error"]) == (502, "AGENTE_FALHOU")
