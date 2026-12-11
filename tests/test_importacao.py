from __future__ import annotations

import io
import json
import stat
import zipfile
from pathlib import Path

import pytest


def _zip(membros: dict[str, bytes], modos: dict[str, int] | None = None) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for nome, conteudo in membros.items():
            info = zipfile.ZipInfo(nome)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = (modos or {}).get(nome, stat.S_IFREG | 0o644) << 16
            zf.writestr(info, conteudo)
    return buf.getvalue()


VITE = {
    "meu-app/package.json": json.dumps({"devDependencies": {"vite": "^6"}}).encode(),
    "meu-app/index.html": b"<title>Velho</title>\n",
    "meu-app/src/main.js": b"console.log('oi')\n",
    "meu-app/scripts/postinstall.sh": b"#!/bin/sh\ntouch /tmp/executou\n",
}


def importar(cliente, conteudo: bytes, nome: str = "meu-app.zip"):
    return cliente.post(
        "/api/projects/import", files={"arquivo": (nome, conteudo, "application/zip")}
    )


def _projetos(settings) -> list[Path]:
    raiz = settings.data_dir / "projetos"
    return list(raiz.iterdir()) if raiz.exists() else []


def test_zip_comum(logado, settings, cerebro):
    r = importar(logado, _zip(VITE))
    assert r.status_code == 200, r.text
    corpo = r.json()
    assert corpo["detectedStack"] == ["node", "vite"]
    assert corpo["filesDetected"] == 4
    assert corpo["analyzedWithoutExecution"] is True
    assert corpo["warnings"] == []
    assert set(corpo) == {
        "projectId", "projectName", "fileName", "sizeBytes", "filesDetected",
        "detectedStack", "analyzedWithoutExecution", "warnings",
    }  # fmt: skip
    pid = corpo["projectId"]
    raiz = settings.data_dir / "projetos" / pid
    assert (raiz / "work" / "index.html").read_text() == "<title>Velho</title>\n"
    assert not (raiz / "work" / ".git").exists()
    assert (raiz / "git" / "HEAD").is_file()
    assert cerebro.bundles[pid].startswith(b"# v2 git bundle")

    lista = logado.get("/api/projects").json()
    assert [p["id"] for p in lista] == [pid]
    assert lista[0]["origin"] == "zip" and lista[0]["pendingDiffs"] == 0
    ws = logado.get(f"/api/projects/{pid}/workspace").json()
    assert set(ws) == {
        "project",
        "files",
        "diffs",
        "messages",
        "commands",
        "permissions",
        "suggestedCommands",
        "suggestedCommandsNote",
    }
    assert {f["name"] for f in ws["files"]} == {"index.html", "package.json", "scripts", "src"}


@pytest.mark.parametrize(
    "nome",
    ["../../etc/x", "/etc/passwd", "a/../../x", "C:/Windows/x", "a\\..\\..\\x", "a\0b"],
)
def test_caminho_invalido(logado, settings, nome):
    # zipfile corta o nome no byte nulo ao gravar: o nulo entra trocando bytes do arquivo pronto.
    conteudo = _zip({"ok.txt": b"1", nome.replace("\0", "#"): b"x"}).replace(b"a#b", b"a\0b")
    r = importar(logado, conteudo)
    assert r.status_code == 400
    assert r.json()["error"] == "ZIP_CAMINHO_INVALIDO"
    assert _projetos(settings) == []


def test_symlink_recusado(logado, settings):
    r = importar(logado, _zip({"link": b"/etc/passwd"}, {"link": 0o120777}))
    assert r.status_code == 400
    assert _projetos(settings) == []


def test_dispositivo_recusado(logado, settings):
    r = importar(logado, _zip({"dev": b""}, {"dev": stat.S_IFCHR | 0o644}))
    assert r.status_code == 400


def test_bomba_recusada_antes_de_extrair(logado, settings):
    r = importar(logado, _zip({"zeros.bin": b"\0" * (20 * 1024 * 1024)}))
    assert r.status_code == 400
    assert r.json()["error"] == "ZIP_LIMITE_EXCEDIDO"
    assert _projetos(settings) == []


def test_limite_descompactado(logado, settings, monkeypatch):
    from estudio_api import importacao

    monkeypatch.setattr(importacao, "MAX_DESCOMPACTADO", 10)
    r = importar(logado, _zip({"a.txt": b"0123456789ab"}))
    assert r.status_code == 400 and r.json()["error"] == "ZIP_LIMITE_EXCEDIDO"


def test_nome_duplicado(logado):
    r = importar(logado, _zip({"a.txt": b"1", "./a.txt": b"2"}))
    assert r.status_code == 400 and r.json()["error"] == "ZIP_NOME_DUPLICADO"


def test_git_do_zip_ignorado(logado, settings):
    membros = {**VITE, "meu-app/.git/hooks/post-checkout": b"#!/bin/sh\ntouch /tmp/hook\n"}
    r = importar(logado, _zip(membros))
    assert r.status_code == 200
    assert r.json()["warnings"] == ["Pasta .git do ZIP ignorada."]
    work = settings.data_dir / "projetos" / r.json()["projectId"] / "work"
    assert not (work / ".git").exists()


def test_projeto_grande_demais_no_cerebro(logado, settings, cerebro):
    cerebro.erro_registro = 413
    r = importar(logado, _zip(VITE))
    assert r.status_code == 413
    assert r.json()["error"] == "PROJETO_GRANDE_DEMAIS"
    assert _projetos(settings) == []
    assert logado.get("/api/projects").json() == []


def test_arquivo_sob_demanda_e_isolamento(logado, settings):
    a = importar(logado, _zip(VITE), "a.zip").json()["projectId"]
    b = importar(logado, _zip({"segredo.txt": b"do projeto b"}), "b.zip").json()["projectId"]
    r = logado.get(f"/api/projects/{a}/files", params={"path": "index.html"})
    assert r.json() == {"path": "index.html", "content": "<title>Velho</title>\n"}
    for caminho in (f"../../{b}/work/segredo.txt", "/etc/passwd", "../git/config", "."):
        r = logado.get(f"/api/projects/{a}/files", params={"path": caminho})
        assert r.status_code == 400, caminho
    r = logado.get(f"/api/projects/{a}/files", params={"path": "segredo.txt"})
    assert r.status_code == 404
    assert logado.get("/api/projects/nao-existe/workspace").status_code == 404
