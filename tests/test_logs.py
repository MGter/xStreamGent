"""运行日志：[log] 配置解析、上限、文件轮转与关键操作记录。"""

from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

from xsgent.logs import get_logger, load_log_config, setup_logging


def _write_config(home: Path, body: str) -> Path:
    path = home / "config.toml"
    path.write_text(body, encoding="utf8")
    return path


def test_defaults_without_config(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path))
    config = load_log_config(env={})
    assert config.level == logging.INFO
    assert config.max_bytes == 10 * 1024 * 1024 and config.backup_count == 5
    assert config.path == tmp_path / "logs" / "xsgent.log" and not config.problems


def test_reads_log_table_and_env_override(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path))
    _write_config(tmp_path, '[log]\nlevel = "warning"\nmax_size_mb = 2\nbackup_count = 3\n')
    config = load_log_config(env={})
    assert config.level == logging.WARNING
    assert config.max_bytes == 2 * 1024 * 1024 and config.backup_count == 3
    assert load_log_config(env={"XSGENT_LOG_LEVEL": "debug"}).level == logging.DEBUG
    assert load_log_config(env={"XSGENT_LOG_LEVEL": "off"}).level is None


def test_invalid_values_fall_back_with_reasons(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path))
    _write_config(tmp_path, '[log]\nlevel = "loud"\nmax_size_mb = 99999\nbackup_count = "many"\n')
    config = load_log_config(env={})
    assert config.level == logging.INFO
    assert config.max_bytes == 1024 * 1024 * 1024  # 夹到上限 1024 MB
    assert config.backup_count == 5
    assert len(config.problems) == 3


def test_broken_toml_does_not_raise(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path))
    _write_config(tmp_path, "this is = = not toml")
    config = load_log_config(env={})
    assert config.level == logging.INFO and config.problems


def test_setup_writes_rotating_file(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path))
    _write_config(tmp_path, "[log]\nmax_size_mb = 0.1\nbackup_count = 2\n")
    config = setup_logging(load_log_config(env={}))
    handler = logging.getLogger("xsgent").handlers[0]
    assert isinstance(handler, RotatingFileHandler)
    assert handler.maxBytes == config.max_bytes and handler.backupCount == 2
    log = get_logger("xsgent.test")
    for index in range(3000):  # 远超 0.1 MB：应当轮转且最多保留 2 个旧文件
        log.info("line %05d %s", index, "x" * 40)
    handler.flush()
    files = sorted(p.name for p in (tmp_path / "logs").iterdir())
    assert files == ["xsgent.log", "xsgent.log.1", "xsgent.log.2"]
    assert all((tmp_path / "logs" / name).stat().st_size <= config.max_bytes for name in files)


def test_off_writes_nothing(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setenv("XSGENT_HOME", str(tmp_path))
    setup_logging(load_log_config(env={"XSGENT_LOG_LEVEL": "off"}))
    get_logger("xsgent.test").error("should not appear")
    assert not (tmp_path / "logs").exists()
