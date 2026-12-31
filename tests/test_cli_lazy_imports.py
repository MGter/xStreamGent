"""CLI 延迟导入回归测试：确认常规启动与 --help 不提前导入重量级可选模块。"""

from __future__ import annotations

import subprocess
import sys

from click.testing import CliRunner

from xsgent.cli import main


def test_cli_import_and_help_avoid_heavy_optional_modules() -> None:
    """独立子进程验证：import xsgent.cli 与 --help 不触发重模块导入。"""
    probe = (
        "import sys; "
        "from click.testing import CliRunner; "
        "from xsgent.cli import main; "
        "res = CliRunner().invoke(main, ['--help']); "
        "assert res.exit_code == 0, res.output; "
        "assert 'update' in res.output, res.output; "
        "heavy = ('xsgent.update_cli', 'websockets', 'rich.markdown'); "
        "blocked = [m for m in heavy if m in sys.modules]; "
        "assert not blocked, f'unexpectedly imported: {blocked}'"
    )
    proc = subprocess.run(
        [sys.executable, "-c", probe],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout


def test_lazy_update_subcommand_loads_on_demand() -> None:
    """调用 xsgent update --help 时按需加载 update_group 并正常输出帮助。"""
    res = CliRunner().invoke(main, ["update", "--help"])
    assert res.exit_code == 0, res.output
    assert "status" in res.output
    assert "check" in res.output
