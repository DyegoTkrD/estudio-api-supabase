"""Exportação do projeto (PLAN-0003): o ZIP é o HEAD, nunca o pendente."""

from __future__ import annotations

import io
import sqlite3
import subprocess
import zipfile
from datetime import date

from test_importacao import VITE, _zip, importar


def _importar(logado, conteudo: bytes = _zip(VITE), nome: str = "meu-app.zip") -> str:
    r = importar(logado, conteudo, nome)
    assert r.status_code == 200, r.text
    return r.json()["projectId"]


def _arquivos_do_head(settings, pid: str) -> list[str]:
    raiz = settings.data_dir / "projetos" / pid
    saida = subprocess.run(
        ["git", f"--git-dir={raiz / 'git'}", "ls-tree", "-r", "--name-only", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return sorted(saida.split())


def test_zip_tem_exatamente_os_arquivos_do_head(logado, settings):
    pid = _importar(logado)
    r = logado.get(f"/api/projects/{pid}/export.zip")
    assert r.status_code == 200
    assert r.headers["content-type"] == "application/zip"
    assert r.headers["x-estudio-pendentes"] == "0"
    nome = r.headers["content-disposition"]
    assert nome.startswith('attachment; filename="') and nome.endswith(f'-{date.today()}.zip"')
    with zipfile.ZipFile(io.BytesIO(r.content)) as zf:
        membros = [m for m in zf.namelist() if not m.endswith("/")]
        prefixos = {m.split("/", 1)[0] for m in membros}
        assert len(prefixos) == 1
        dentro = sorted(m.split("/", 1)[1] for m in membros)
    assert dentro == _arquivos_do_head(settings, pid)


def test_pendente_nao_sai_no_zip(logado, settings):
    pid = _importar(logado)
    work = settings.data_dir / "projetos" / pid / "work"
    original = (work / "index.html").read_bytes()
    (work / "index.html").write_text("<title>Pendente</title>\n")
    (work / "novo.txt").write_text("não aprovado\n")
    r = logado.get(f"/api/projects/{pid}/export.zip")
    assert r.status_code == 200
    assert r.headers["x-estudio-pendentes"] == "2"
    with zipfile.ZipFile(io.BytesIO(r.content)) as zf:
        nomes = zf.namelist()
        index = next(n for n in nomes if n.endswith("/index.html"))
        assert zf.read(index) == original
        assert not any(n.endswith("/novo.txt") for n in nomes)


def test_nome_com_acento(logado, settings):
    pid = _importar(logado)
    conn = sqlite3.connect(settings.data_dir / "estudio.db")
    conn.execute("UPDATE projetos SET nome = 'Ação Rápida' WHERE id = ?", (pid,))
    conn.commit()
    r = logado.get(f"/api/projects/{pid}/export.zip")
    assert f'filename="acao-rapida-{date.today()}.zip"' in r.headers["content-disposition"]
    with zipfile.ZipFile(io.BytesIO(r.content)) as zf:
        assert all(n.startswith("acao-rapida/") for n in zf.namelist())


def test_registra_atividade(logado, settings):
    pid = _importar(logado)
    logado.get(f"/api/projects/{pid}/export.zip")
    conn = sqlite3.connect(settings.data_dir / "estudio.db")
    linhas = conn.execute(
        "SELECT titulo, detalhe FROM atividades WHERE projeto_id = ? AND tipo = 'exportacao'",
        (pid,),
    ).fetchall()
    assert len(linhas) == 1 and linhas[0][1].endswith(".zip")


def test_projeto_inexistente(logado):
    assert logado.get("/api/projects/nao-existe-000000/export.zip").status_code == 404


def test_sem_sessao(cliente, logado):
    pid = _importar(logado)
    logado.post("/api/session/logout")
    assert cliente.get(f"/api/projects/{pid}/export.zip").status_code == 401
