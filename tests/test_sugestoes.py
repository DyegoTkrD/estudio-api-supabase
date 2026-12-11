"""Sugestões do terminal pela stack do projeto (PLAN-0014)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from test_importacao import _zip, importar

from estudio_api.sugestoes import RequirementsInvalido, validar_requirements


def _sugestoes(logado, membros: dict[str, bytes]) -> dict:
    r = importar(logado, _zip({f"app/{k}": v for k, v in membros.items()}), "app.zip")
    assert r.status_code == 200, r.text
    ws = logado.get(f"/api/projects/{r.json()['projectId']}/workspace").json()
    return {"cmds": ws["suggestedCommands"], "nota": ws["suggestedCommandsNote"]}


def _pkg(scripts: dict) -> bytes:
    return json.dumps({"name": "x", "scripts": scripts}).encode()


def test_node_com_lock_e_scripts(logado):
    s = _sugestoes(
        logado,
        {
            "package.json": _pkg({"test": "vitest", "lint": "eslint .", "dev": "vite"}),
            "package-lock.json": b"{}",
        },
    )
    assert s == {"cmds": ["npm ci && npm test", "npm ci && npm run lint"], "nota": None}


def test_node_sem_lock_e_sem_test(logado):
    s = _sugestoes(logado, {"package.json": _pkg({"build": "vite build", "typecheck": "tsc"})})
    assert s["cmds"] == ["npm install && npm run typecheck", "npm install && npm run build"]


def test_uv(logado):
    s = _sugestoes(logado, {"pyproject.toml": b"[project]\nname='x'\n", "uv.lock": b""})
    assert s["cmds"] == ["uv sync && pytest -q"]


def test_requirements_com_pytest(logado):
    s = _sugestoes(logado, {"requirements.txt": b"requests==2.32.3\npytest>=8\n"})
    assert s["cmds"] == ["pip install -r requirements.txt && pytest -q"]


def test_requirements_utf16_sem_pytest_com_tests_e_conftest(logado):
    """O caso real de 2026-12-10: pip freeze do PowerShell, testes em unittest."""
    req = "﻿pandas==2.2.3\r\npywin32-ctypes==0.2.3\r\ncachetools==5.5.0\r\n".encode("utf-16-le")
    s = _sugestoes(
        logado,
        {
            "requirements.txt": req,
            "tests/__init__.py": b"",
            "tests/conftest.py": b"",
            "tests/test_a.py": b"",
        },
    )
    assert s["cmds"] == [
        "pip install -r requirements.txt && python -m unittest discover -s tests -t ."
    ]
    assert "pytest" in s["nota"]


def test_requirements_sem_tests_so_instala(logado):
    s = _sugestoes(logado, {"requirements.txt": b"requests==2\n"})
    assert s == {"cmds": ["pip install -r requirements.txt"], "nota": None}


def test_tests_sem_init_nem_conftest(logado):
    s = _sugestoes(logado, {"requirements.txt": b"requests==2\n", "tests/test_a.py": b""})
    assert s == {
        "cmds": ["pip install -r requirements.txt && python -m unittest discover -s tests"],
        "nota": None,
    }


def test_venv_versionado_sem_instalacao_e_com_nota(logado):
    s = _sugestoes(
        logado, {"requirements.txt": b"requests==2\n", ".venv/pyvenv.cfg": b"home = x\n"}
    )
    assert s["cmds"] == []
    assert ".venv" in s["nota"]


def test_package_json_com_bom(logado):
    s = _sugestoes(logado, {"package.json": b"\xef\xbb\xbf" + _pkg({"lint": "eslint ."})})
    assert s["cmds"] == ["npm install && npm run lint"]


def test_package_json_hostil_nao_derruba_o_workspace(logado, monkeypatch):
    """Aninhamento que estoura a recursão do json (o ZIP real recusaria pela compressão)."""
    from estudio_api import sugestoes

    monkeypatch.setattr(sugestoes, "_ler", lambda *_a: b"[" * 200_000)
    s = _sugestoes(logado, {"package.json": _pkg({"test": "x"})})
    assert s == {"cmds": [], "nota": None}


def test_falha_inesperada_nao_derruba_o_workspace(logado, monkeypatch):
    import subprocess

    from estudio_api import sugestoes

    def lento(*_a, **_k):
        raise subprocess.TimeoutExpired("git", 120)

    monkeypatch.setattr(sugestoes, "_arquivos_da_raiz", lento)
    s = _sugestoes(logado, {"requirements.txt": b"requests==2\n"})
    assert s == {"cmds": [], "nota": None}


def test_requirements_hostil_sem_instalacao_e_com_nota(logado):
    s = _sugestoes(logado, {"requirements.txt": b"requests==2\n--index-url http://x\n"})
    assert s["cmds"] == []
    assert "linha 2" in s["nota"]


def test_sem_stack(logado):
    assert _sugestoes(logado, {"LEIAME.md": b"oi\n"}) == {"cmds": [], "nota": None}


def test_sugestao_le_o_head_nao_o_pendente(logado, settings):
    r = importar(logado, _zip({"app/LEIAME.md": b"oi\n"}), "app.zip")
    pid = r.json()["projectId"]
    (settings.data_dir / "projetos" / pid / "work" / "requirements.txt").write_text("pytest\n")
    assert logado.get(f"/api/projects/{pid}/workspace").json()["suggestedCommands"] == []


# Os mesmos casos de `TestRequirementsValido` do Cérebro (commit 1377054), exportados para
# casos_requirements_cerebro.json: a sugestão nunca mostra uma instalação que ele recusa.
_CASOS = json.loads((Path(__file__).parent / "casos_requirements_cerebro.json").read_text())


@pytest.mark.parametrize("nome", sorted(_CASOS["aceitos"]))
def test_requirements_aceito_como_no_cerebro(nome):
    validar_requirements(bytes.fromhex(_CASOS["aceitos"][nome]))


@pytest.mark.parametrize("nome", sorted(_CASOS["recusados"]))
def test_requirements_recusado_como_no_cerebro(nome):
    dados, linha = _CASOS["recusados"][nome]
    with pytest.raises(RequirementsInvalido, match=linha):
        validar_requirements(bytes.fromhex(dados))


def test_linha_patologica_nao_custa_tempo():
    import time

    for linha in (" " * 100_000, "a" + " " * 100_000 + "!", "a==1" + " " * 900 + ","):
        inicio = time.perf_counter()
        with pytest.raises(RequirementsInvalido):
            validar_requirements(f"{linha}\n".encode())
        assert time.perf_counter() - inicio < 0.5
