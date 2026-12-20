from __future__ import annotations

import os
from pathlib import Path

import pytest

from ccf.config import load_env_file


def test_load_env_file_exposes_anthropic_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = tmp_path / ".env"
    env.write_text("ANTHROPIC_API_KEY=sk-ant-prueba\nCCF_DATA_MODE=sample\n# comentario\n", encoding="utf-8")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("CCF_DATA_MODE", raising=False)
    loaded = load_env_file(env)
    assert os.environ["ANTHROPIC_API_KEY"] == "sk-ant-prueba"
    assert set(loaded) == {"ANTHROPIC_API_KEY", "CCF_DATA_MODE"}


def test_load_env_file_keeps_existing_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = tmp_path / ".env"
    env.write_text("ANTHROPIC_API_KEY=sk-ant-del-fichero\n", encoding="utf-8")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-del-entorno")
    assert load_env_file(env) == []
    assert os.environ["ANTHROPIC_API_KEY"] == "sk-ant-del-entorno"


def test_load_env_file_from_cwd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / ".env").write_text("ANTHROPIC_API_KEY=sk-ant-cwd\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    assert load_env_file() == ["ANTHROPIC_API_KEY"]
    assert os.environ["ANTHROPIC_API_KEY"] == "sk-ant-cwd"


def test_load_env_file_missing_is_noop(tmp_path: Path) -> None:
    assert load_env_file(tmp_path / "no-existe.env") == []
