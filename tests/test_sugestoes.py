"""Sugestões do terminal pela stack do projeto (PLAN-0014)."""

from __future__ import annotations

import json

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
    assert s == {
        "cmds": ["pip install -r requirements.txt && python -m unittest discover -s tests"],
        "nota": None,
    }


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


@pytest.mark.parametrize(
    "linha",
    [
        "requests==2.32.3",
        'pandas>=2; python_version>="3.10"',
        "foo[bar]~=1.2",
        "pkg==1.0  # comentário",
        "a>=1,<2",
        "# só comentário",
        "",
    ],
)
def test_requirements_aceito(linha):
    validar_requirements(f"{linha}\n".encode())


@pytest.mark.parametrize(
    "linha",
    [
        "-e .",
        "--index-url http://x",
        "-r outro.txt",
        "git+https://h/r",
        "pkg @ https://h/p.whl",
        "pkg@https://h/p.whl",
        "./lib",
        "/abs/p",
        "~/p",
        "pacote.whl",
        "x \\",
    ],
)
def test_requirements_recusado(linha):
    with pytest.raises(RequirementsInvalido):
        validar_requirements(f"{linha}\n".encode())


def test_requirements_limites():
    with pytest.raises(RequirementsInvalido):
        validar_requirements(b"a==1\n" * 50_000)
    with pytest.raises(RequirementsInvalido):
        validar_requirements(b"\xff\xfe\x00\xd8")  # UTF-16 com surrogate solto
