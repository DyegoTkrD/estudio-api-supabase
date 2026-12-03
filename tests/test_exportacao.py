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
    r = logado.get(f"/api/projects/{pid}/export.zip")
    conn = sqlite3.connect(settings.data_dir / "estudio.db")
    linhas = conn.execute(
        "SELECT titulo, detalhe FROM atividades WHERE projeto_id = ? AND tipo = 'exportacao'",
        (pid,),
    ).fetchall()
    assert len(linhas) == 1
    arquivo, tamanho = linhas[0][1].split(" · ")
    assert arquivo.endswith(".zip") and tamanho == f"{len(r.content)} bytes"


def test_gitattributes_do_projeto_nao_tira_nem_reescreve_arquivo(logado, settings):
    hostil = {
        "app/.gitattributes": b"* export-ignore\nversao.txt export-subst\n",
        "app/src/a.js": b"1\n",
        "app/versao.txt": b"$Format:%H$\n",
    }
    pid = _importar(logado, _zip(hostil), "app.zip")
    r = logado.get(f"/api/projects/{pid}/export.zip")
    with zipfile.ZipFile(io.BytesIO(r.content)) as zf:
        membros = [m for m in zf.namelist() if not m.endswith("/")]
        dentro = sorted(m.split("/", 1)[1] for m in membros)
        versao = zf.read(next(m for m in membros if m.endswith("/versao.txt")))
    assert dentro == _arquivos_do_head(settings, pid)
    assert versao == b"$Format:%H$\n"


def test_archive_que_falha_antes_do_primeiro_byte_vira_500(logado, settings, monkeypatch):
    from estudio_api import repo as modulo_repo

    pid = _importar(logado)
    original = modulo_repo.Repo._comando

    def quebrado(self, *args, com_work_tree=True):
        if args and args[0] == "archive":
            args = ("archive", "--format=zip", "commit-que-nao-existe")
        return original(self, *args, com_work_tree=com_work_tree)

    monkeypatch.setattr(modulo_repo.Repo, "_comando", quebrado)
    r = logado.get(f"/api/projects/{pid}/export.zip")
    assert r.status_code == 500
    conn = sqlite3.connect(settings.data_dir / "estudio.db")
    assert not conn.execute("SELECT 1 FROM atividades WHERE tipo = 'exportacao'").fetchall()


def test_slug_corta_antes_do_hifen():
    from estudio_api.projetos import slug

    assert slug("a" * 59 + " b", 60) == "a" * 59
    assert slug("!!!", 60) == "projeto"


def test_projeto_inexistente(logado):
    assert logado.get("/api/projects/nao-existe-000000/export.zip").status_code == 404


def test_sem_sessao(cliente, logado):
    pid = _importar(logado)
    logado.post("/api/session/logout")
    assert cliente.get(f"/api/projects/{pid}/export.zip").status_code == 401


def test_registro_que_falha_nao_derruba_o_download(logado, settings, monkeypatch):
    from estudio_api import exportacao

    def quebra(*_a, **_k):
        raise sqlite3.OperationalError("database is locked")

    pid = _importar(logado)
    monkeypatch.setattr(exportacao, "atividade", quebra)
    r = logado.get(f"/api/projects/{pid}/export.zip")
    assert r.status_code == 200
    with zipfile.ZipFile(io.BytesIO(r.content)) as zf:
        assert zf.testzip() is None
