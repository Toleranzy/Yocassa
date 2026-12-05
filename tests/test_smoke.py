import os
import subprocess
import sys
from pathlib import Path

from app.config import Settings


def test_runtime_dependencies_import():
    import aiogram
    import aiosqlite
    import mcp

    assert callable(aiogram.Dispatcher)
    assert callable(aiosqlite.connect)
    assert callable(mcp.ClientSession)


def test_settings_prefer_environment_over_dotenv(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("YOCASSA_DATABASE_PATH", raising=False)
    assert Settings().database_path == Path("data/yocassa.sqlite3")

    (tmp_path / ".env").write_text("YOCASSA_DATABASE_PATH=data/local.db\n", encoding="utf-8")
    assert Settings().database_path == Path("data/local.db")

    monkeypatch.setenv("YOCASSA_DATABASE_PATH", "data/from-env.db")
    assert Settings().database_path == Path("data/from-env.db")


def test_entry_point_runs_without_credentials(tmp_path):
    env = {name: value for name, value in os.environ.items() if not name.startswith("YOCASSA_")}
    result = subprocess.run(
        [sys.executable, "-X", "utf8", "-m", "app.main"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        encoding="utf-8",
        timeout=10,
        check=True,
    )
    assert "конфигурация загружена" in result.stdout
    assert result.stderr == ""
    assert list(tmp_path.iterdir()) == []


def test_bad_configuration_does_not_log_values(tmp_path):
    (tmp_path / ".env").write_bytes(b"YOCASSA_DATABASE_PATH=local-config-value\xff\n")
    result = subprocess.run(
        [sys.executable, "-X", "utf8", "-m", "app.main"],
        cwd=tmp_path,
        capture_output=True,
        encoding="utf-8",
        timeout=10,
    )
    assert result.returncode == 2
    assert "Ошибка конфигурации Yocassa" in result.stderr
    assert "local-config-value" not in result.stderr
