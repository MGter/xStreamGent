"""H1.6 符号导航：outline / read_symbol / find_symbol（Python、C/C++、HTML/CSS）。"""

from __future__ import annotations

import json
import textwrap
from pathlib import Path
from typing import Any

import pytest

from xsgent.agent.symbols import languages
from xsgent.agent.symbols.languages import Language, SymbolError, describe_support, parse_file
from xsgent.agent.tools import ToolError, build_default_registry


def _write(root: Path, name: str, text: str) -> Path:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(text).lstrip("\n"), encoding="utf-8")
    return path


async def _call(root: Path, tool: str, **args: Any) -> str:
    return await build_default_registry(root).execute(tool, json.dumps(args))


def _outline_rows(text: str) -> list[str]:
    return [line.strip() for line in text.splitlines()[1:]]


needs_cpp = pytest.mark.skipif(
    not Language("cpp", "C++", (), "cpp", ("tree_sitter", "tree_sitter_cpp")).available(),
    reason="没有安装 xsgent[cpp]",
)
needs_web = pytest.mark.skipif(
    not Language("html", "HTML", (), "web", ("tree_sitter", "tree_sitter_html")).available(),
    reason="没有安装 xsgent[web]",
)

PY_SOURCE = """
import functools


class Outer:
    class Inner:
        def method(self, x: int) -> int:
            return x

    @functools.cache
    def cached(self) -> None:
        pass

    async def fetch(self):
        def helper():
            return 1
        return helper()


def top(a, *, b=1):
    return a + b
"""


# ---------------- Python ----------------


async def test_python_outline_and_ranges(tmp_path: Path) -> None:
    _write(tmp_path, "m.py", PY_SOURCE)
    rows = _outline_rows(await _call(tmp_path, "outline", path="m.py"))
    assert rows == [
        "class Outer  [4-16]",
        "class Inner  [5-7]",
        "method method(self, x: int) -> int  [6-7]",
        "method cached(self) -> None  [9-11]",  # 装饰器算进范围
        "async method fetch(self)  [13-16]",
        "function helper()  [14-15]",
        "function top(a, *, b=1)  [19-20]",
    ]


async def test_python_read_symbol_qualified_and_records_read(tmp_path: Path) -> None:
    _write(tmp_path, "m.py", PY_SOURCE)
    registry = build_default_registry(tmp_path)
    result = await registry.execute(
        "read_symbol", json.dumps({"path": "m.py", "name": "Outer.Inner.method"})
    )
    assert result.splitlines() == [
        "m.py:6-7 method Outer.Inner.method(self, x: int) -> int",
        "     6\t        def method(self, x: int) -> int:",
        "     7\t            return x",
    ]
    # 读过符号就算读过文件，可以直接 edit_file
    await registry.execute(
        "edit_file",
        json.dumps({"path": "m.py", "old_string": "return x", "new_string": "return x * 2"}),
    )
    assert "return x * 2" in (tmp_path / "m.py").read_text("utf-8")


async def test_python_syntax_error_and_unknown_symbol(tmp_path: Path) -> None:
    _write(tmp_path, "bad.py", "def broken(:\n    pass\n")
    with pytest.raises(ToolError, match="第 1 行语法错误"):
        await _call(tmp_path, "outline", path="bad.py")
    _write(tmp_path, "m.py", PY_SOURCE)
    with pytest.raises(ToolError, match="先用 outline"):
        await _call(tmp_path, "read_symbol", path="m.py", name="nope")
    _write(tmp_path, "data.json", "{}")
    with pytest.raises(ToolError, match="不支持的文件类型"):
        await _call(tmp_path, "outline", path="data.json")


# ---------------- C / C++ ----------------

CPP_HEADER = """
#pragma once
namespace geo {
class Shape {
 public:
  virtual ~Shape();
  double area() const;
  static Shape* make(int kind);
};
}  // namespace geo
"""

CPP_SOURCE = """
#include "shape.h"
extern "C" {
int c_entry(void);
}
namespace geo {
namespace {
int helper() { return 1; }
}

Shape::~Shape() {}

double Shape::area() const {
  return 0.0;
}

template <typename T>
T twice(T v) {
  return v + v;
}

int scale(int x) { return x * 2; }
double scale(double x) { return x * 2.0; }
}  // namespace geo

#ifdef FAST
void tune() {}
#else
void tune() {}
#endif
"""


@needs_cpp
async def test_cpp_outline(tmp_path: Path) -> None:
    _write(tmp_path, "shape.cpp", CPP_SOURCE)
    rows = _outline_rows(await _call(tmp_path, "outline", path="shape.cpp"))
    assert rows == [
        "function c_entry(void)  [3 decl]",
        "namespace geo  [5-23]",
        "namespace (anonymous)  [6-8]",
        "function helper()  [7]",
        "function Shape::~Shape()  [10]",
        "function Shape::area() const  [12-14]",
        "function twice(T v)  [16-19]",  # template<...> 那一行算进范围
        "function scale(int x)  [21]",
        "function scale(double x)  [22]",
        "function tune()  [26]",  # #ifdef 两个分支都列出
        "function tune()  [28]",
    ]


@needs_cpp
async def test_cpp_read_symbol_qualified_overload_and_line(tmp_path: Path) -> None:
    _write(tmp_path, "shape.cpp", CPP_SOURCE)
    body = await _call(tmp_path, "read_symbol", path="shape.cpp", name="geo::Shape::area")
    assert body.splitlines()[0] == "shape.cpp:12-14 function geo::Shape::area() const"
    assert body.splitlines()[-1] == "    14\t}"

    candidates = await _call(tmp_path, "read_symbol", path="shape.cpp", name="scale")
    assert "2 个符号匹配" in candidates
    assert "scale(int x)" in candidates and "scale(double x)" in candidates

    picked = await _call(tmp_path, "read_symbol", path="shape.cpp", name="scale", line=22)
    assert picked.splitlines()[1] == "    22\tdouble scale(double x) { return x * 2.0; }"

    with pytest.raises(ToolError, match="包含第 3 行"):
        await _call(tmp_path, "read_symbol", path="shape.cpp", name="scale", line=3)


@needs_cpp
async def test_cpp_header_class_and_declarations(tmp_path: Path) -> None:
    _write(tmp_path, "shape.h", CPP_HEADER)
    rows = _outline_rows(await _call(tmp_path, "outline", path="shape.h"))
    assert rows == [
        "namespace geo  [2-9]",
        "class Shape  [3-8]",
        "method ~Shape()  [5 decl]",
        "method area() const  [6 decl]",
        "method make(int kind)  [7 decl]",
    ]
    # 只有声明时也能读到（返回声明那一行）
    decl = await _call(tmp_path, "read_symbol", path="shape.h", name="make")
    assert decl.splitlines()[1] == "     7\t  static Shape* make(int kind);"


@needs_cpp
async def test_c_file_typedef_struct_and_enum(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "point.c",
        """
        typedef struct {
          int x;
          int y;
        } Point;

        enum color { RED, GREEN };

        static int add(int a, int b) {
          return a + b;
        }
        """,
    )
    rows = _outline_rows(await _call(tmp_path, "outline", path="point.c"))
    assert rows == ["struct Point  [1-4]", "enum color  [6]", "function add(int a, int b)  [8-10]"]


@needs_cpp
async def test_find_symbol_prefers_definitions(tmp_path: Path) -> None:
    _write(tmp_path, "include/shape.h", CPP_HEADER)
    _write(tmp_path, "src/shape.cpp", CPP_SOURCE)
    _write(tmp_path, "src/notes.txt", "area area area")  # 不可解析的文件不参与
    found = (await _call(tmp_path, "find_symbol", name="Shape::area")).splitlines()
    assert found == [
        "src/shape.cpp:12-14  function geo::Shape::area() const",
        "include/shape.h:6 decl  method geo::Shape::area() const",
    ]
    missing = await _call(tmp_path, "find_symbol", name="does_not_exist")
    assert "没有找到符号" in missing


# ---------------- HTML / CSS ----------------

HTML_SOURCE = """
<!DOCTYPE html>
<html>
<head>
<style>
.btn { color: red; }
@media (max-width: 600px) {
  .btn { color: blue; }
}
</style>
</head>
<body>
<main id="app" class="page wide">
  <h1>Hello <b>World</b></h1>
  <div><section class="cards"><p>hi</p></section></div>
  <my-widget></my-widget>
</main>
<script src="app.js"></script>
</body>
</html>
"""


@needs_web
async def test_html_outline_with_embedded_css(tmp_path: Path) -> None:
    _write(tmp_path, "index.html", HTML_SOURCE)
    rows = _outline_rows(await _call(tmp_path, "outline", path="index.html"))
    assert rows == [
        "element head  [3-10]",
        "style style[1]  [4-9]",
        "rule .btn  [5]",
        "at-rule @media (max-width: 600px)  [6-8]",
        "rule .btn  [7]",
        "element body  [11-18]",
        "element main#app  [12-16]",
        "element h1 “Hello World”  [13]",
        "element section.cards  [14]",  # 普通 div 不单列，子元素上提
        "element my-widget  [15]",
        "script script[1] src=app.js  [17]",
    ]


@needs_web
async def test_html_read_symbol_by_id_and_heading(tmp_path: Path) -> None:
    _write(tmp_path, "index.html", HTML_SOURCE)
    app = await _call(tmp_path, "read_symbol", path="index.html", name="#app")
    assert app.splitlines()[0] == "index.html:12-16 element main#app"
    heading = await _call(tmp_path, "read_symbol", path="index.html", name="Hello World")
    assert heading.splitlines()[1] == "    13\t  <h1>Hello <b>World</b></h1>"
    script = await _call(tmp_path, "read_symbol", path="index.html", name="app.js")
    assert '<script src="app.js">' in script


@needs_web
async def test_css_outline_selectors_and_keyframes(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "site.css",
        """
        .btn, a:hover {
          color: red;
        }
        @media (max-width: 600px) {
          .btn { color: blue; }
        }
        @keyframes spin {
          from { transform: rotate(0); }
          to { transform: rotate(360deg); }
        }
        """,
    )
    rows = _outline_rows(await _call(tmp_path, "outline", path="site.css"))
    assert rows == [
        "rule .btn, a:hover  [1-3]",
        "at-rule @media (max-width: 600px)  [4-6]",
        "rule .btn  [5]",
        "at-rule @keyframes spin  [7-10]",
    ]
    # 选择器列表里的单个选择器也能匹配
    hover = await _call(tmp_path, "read_symbol", path="site.css", name="a:hover")
    assert hover.splitlines()[0] == "site.css:1-3 rule .btn, a:hover"
    spin = await _call(tmp_path, "read_symbol", path="site.css", name="spin")
    assert spin.splitlines()[0] == "site.css:7-10 at-rule @keyframes spin"
    # 精确等于选择器的规则优先于选择器列表里包含它的规则
    exact = await _call(tmp_path, "read_symbol", path="site.css", name=".btn")
    assert exact.splitlines()[0] == "site.css:5 rule .btn"


# ---------------- 按需加载 ----------------


async def test_missing_optional_dependency_gives_install_hint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = Language.available

    def fake_available(self: Language) -> bool:
        return False if self.extra == "cpp" else real(self)

    monkeypatch.setattr(Language, "available", fake_available)
    _write(tmp_path, "a.cpp", "int main() { return 0; }\n")
    with pytest.raises(ToolError) as exc_info:
        await _call(tmp_path, "outline", path="a.cpp")
    message = str(exc_info.value)
    assert "xsgent[cpp]" in message and "uv sync --extra cpp" in message
    assert "grep + read_file" in message
    assert "未安装：C/C++（可选依赖 xsgent[cpp]）" in describe_support()
    # 工具描述里也写明了哪些语言需要安装
    registry = build_default_registry(tmp_path)
    outline = registry.get("outline")
    assert outline is not None and "xsgent[cpp]" in outline.description


def test_parse_cache_invalidates_on_change(tmp_path: Path) -> None:
    path = _write(tmp_path, "m.py", "def a():\n    pass\n")
    first = parse_file(path)
    assert parse_file(path) is first  # 没变：直接用缓存
    path.write_text("def a():\n    pass\n\n\ndef b():\n    pass\n", encoding="utf-8")
    second = parse_file(path)
    assert second is not first
    assert [s.name for s in second.symbols] == ["a", "b"]
    with pytest.raises(SymbolError, match="不存在"):
        parse_file(tmp_path / "missing.py")
    assert languages.language_for(Path("x.HPP")) is not None  # 后缀不区分大小写
