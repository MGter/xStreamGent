"""项目指纹（H10.4 / H10.8）：从工作区文件识别构建系统、测试与格式化命令。

纯文件探测，不执行任何命令；结果写进系统提示词的环境段，模型不用自己摸索怎么构建、
怎么跑测试、用什么格式化。
"""

from __future__ import annotations

import json
import tomllib
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class ProjectFingerprint:
    kinds: list[str] = field(default_factory=list)  # 识别到的项目类型
    build: list[str] = field(default_factory=list)  # 构建命令
    test: list[str] = field(default_factory=list)  # 测试命令
    lint: list[str] = field(default_factory=list)  # 静态检查命令
    format: list[str] = field(default_factory=list)  # 格式化命令（H10.8）
    notes: list[str] = field(default_factory=list)  # 其他提示

    def empty(self) -> bool:
        return not (self.kinds or self.build or self.test or self.format or self.notes)

    def lines(self) -> list[str]:
        if self.empty():
            return []
        result = [f"- Project: {', '.join(self.kinds) or 'unknown'}"]
        for label, items in (
            ("Build", self.build),
            ("Test", self.test),
            ("Lint", self.lint),
            ("Format", self.format),
        ):
            if items:
                result.append(f"- {label}: " + " ; ".join(f"`{item}`" for item in items))
        result.extend(f"- {note}" for note in self.notes)
        return result


def _exists(root: Path, *names: str) -> bool:
    return any((root / name).exists() for name in names)


def _pyproject(root: Path, fp: ProjectFingerprint) -> None:
    path = root / "pyproject.toml"
    if not path.is_file():
        if _exists(root, "setup.py", "requirements.txt"):
            fp.kinds.append("Python")
            fp.test.append("pytest -q")
        return
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        data = {}
    fp.kinds.append("Python")
    runner = "uv run " if (root / "uv.lock").is_file() else ""
    tool = data.get("tool", {}) if isinstance(data, dict) else {}
    text = json.dumps(data)
    if "pytest" in text or (root / "tests").is_dir():
        fp.test.append(f"{runner}pytest -q")
    if "ruff" in tool or (root / "ruff.toml").is_file():
        fp.lint.append(f"{runner}ruff check .")
        fp.format.append(f"{runner}ruff format <files>")
    elif "black" in tool:
        fp.format.append(f"{runner}black <files>")
    if "mypy" in tool:
        fp.lint.append(f"{runner}mypy .")
    if "pyright" in tool or (root / "pyrightconfig.json").is_file():
        fp.lint.append(f"{runner}pyright")


def _cmake(root: Path, fp: ProjectFingerprint) -> None:
    if not (root / "CMakeLists.txt").is_file():
        return
    fp.kinds.append("CMake (C/C++)")
    presets = (root / "CMakePresets.json").is_file()
    if presets:
        fp.build.append("cmake --preset <name> && cmake --build --preset <name>")
    else:
        generator = " -G Ninja" if _which("ninja") else ""
        fp.build.append(
            f"cmake -S . -B build{generator} -DCMAKE_EXPORT_COMPILE_COMMANDS=ON "
            "&& cmake --build build -j"
        )
    try:
        cmake_text = (root / "CMakeLists.txt").read_text(encoding="utf-8", errors="replace")
    except OSError:
        cmake_text = ""
    if "enable_testing" in cmake_text or "add_test" in cmake_text or "gtest" in cmake_text.lower():
        fp.test.append("ctest --test-dir build --output-on-failure")
    compile_db = next(
        (
            p
            for p in (root / "compile_commands.json", root / "build/compile_commands.json")
            if p.exists()
        ),
        None,
    )
    if compile_db is not None:
        fp.notes.append(f"compile_commands.json: {compile_db.relative_to(root)}")


def _c_family(root: Path, fp: ProjectFingerprint) -> None:
    if (root / "meson.build").is_file():
        fp.kinds.append("Meson (C/C++)")
        fp.build.append("meson setup build && meson compile -C build")
        fp.test.append("meson test -C build")
    if _exists(root, "Makefile", "makefile", "GNUmakefile"):
        fp.kinds.append("Make")
        fp.build.append("make -j")
    if (root / "configure").is_file() or (root / "configure.ac").is_file():
        fp.kinds.append("Autotools")
        fp.build.append("./configure && make -j")
    if (root / ".clang-format").is_file() or (root / "_clang-format").is_file():
        fp.format.append("clang-format -i <files>")
    if (root / ".clang-tidy").is_file():
        fp.lint.append("clang-tidy -p build <files>")


def _node(root: Path, fp: ProjectFingerprint) -> None:
    path = root / "package.json"
    if not path.is_file():
        return
    fp.kinds.append("Node.js")
    manager = (
        "pnpm"
        if (root / "pnpm-lock.yaml").is_file()
        else "yarn"
        if (root / "yarn.lock").is_file()
        else "npm"
    )
    try:
        scripts = json.loads(path.read_text(encoding="utf-8")).get("scripts", {})
    except (OSError, json.JSONDecodeError, AttributeError):
        scripts = {}
    run = f"{manager} run " if manager == "npm" else f"{manager} "
    for name, bucket in (
        ("build", fp.build),
        ("test", fp.test),
        ("lint", fp.lint),
        ("format", fp.format),
    ):
        if isinstance(scripts, dict) and name in scripts:
            bucket.append(f"{run}{name}" if name != "test" else f"{manager} test")
    if not any("prettier" in item for item in fp.format) and _exists(
        root, ".prettierrc", ".prettierrc.json", "prettier.config.js"
    ):
        fp.format.append("npx prettier --write <files>")


def _others(root: Path, fp: ProjectFingerprint) -> None:
    if (root / "Cargo.toml").is_file():
        fp.kinds.append("Rust")
        fp.build.append("cargo build")
        fp.test.append("cargo test")
        fp.format.append("cargo fmt")
        fp.lint.append("cargo clippy")
    if (root / "go.mod").is_file():
        fp.kinds.append("Go")
        fp.build.append("go build ./...")
        fp.test.append("go test ./...")
        fp.format.append("gofmt -w <files>")


def _which(name: str) -> bool:
    import shutil

    return shutil.which(name) is not None


def detect_project(root: Path) -> ProjectFingerprint:
    fp = ProjectFingerprint()
    for probe in (_pyproject, _cmake, _c_family, _node, _others):
        try:
            probe(root, fp)
        except OSError:
            continue
    return fp
