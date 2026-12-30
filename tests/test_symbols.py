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


def _lang_ready(key: str) -> bool:
    lang = next(lang for lang in languages.LANGUAGES if lang.key == key)
    return lang.dedicated_available()  # language pack 首次使用要联网，测试只认独立语法


def needs_lang(key: str) -> pytest.MarkDecorator:
    return pytest.mark.skipif(not _lang_ready(key), reason=f"没有安装 {key} 语法（xsgent[langs]）")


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


# ---------------- TypeScript / JavaScript / Rust / Go / Java（xsgent[langs]） ----------------

TS_SOURCE = """
export interface Shape {
  area(): number;
}

type Id = string | number;

export enum Color { Red, Green }

namespace Geo {
  export function dist(a: number, b: number): number {
    return Math.abs(a - b);
  }
}

@sealed
export class Circle implements Shape {
  constructor(private r: number) {}

  area(): number {
    return Math.PI * this.r ** 2;
  }

  scale = (k: number) => new Circle(this.r * k);
}

export const makeCircle = async (r: number): Promise<Circle> => {
  return new Circle(r);
};

function helper(x: string): string {
  return x;
}
"""


@needs_lang("typescript")
async def test_typescript_outline_and_read(tmp_path: Path) -> None:
    _write(tmp_path, "src/shapes.ts", TS_SOURCE)
    rows = _outline_rows(await _call(tmp_path, "outline", path="src/shapes.ts"))
    assert rows == [
        "interface Shape  [1-3]",
        "method area(): number  [2 decl]",
        "type Id = string | number  [5]",
        "enum Color  [7]",
        "namespace Geo  [9-13]",
        "function dist(a: number, b: number): number  [10-12]",
        "class Circle implements Shape  [15-24]",
        "method constructor(private r: number)  [17]",
        "method area(): number  [19-21]",
        "method scale = (k: number)  [23]",
        "function makeCircle = async (r: number): Promise<Circle>  [26-28]",
        "function helper(x: string): string  [30-32]",
    ]
    # 装饰器与 export 都算进范围；限定名用 .
    area = await _call(tmp_path, "read_symbol", path="src/shapes.ts", name="Circle.area")
    assert area.splitlines()[0] == "src/shapes.ts:19-21 method Circle.area(): number"
    circle = await _call(tmp_path, "read_symbol", path="src/shapes.ts", name="Circle")
    assert "@sealed" in circle and "scale = " in circle
    dist = await _call(tmp_path, "read_symbol", path="src/shapes.ts", name="Geo.dist")
    assert "Math.abs" in dist
    found = await _call(tmp_path, "find_symbol", name="makeCircle")
    assert found.startswith("src/shapes.ts:26-28  function makeCircle")


@needs_lang("tsx")
async def test_tsx_components(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "App.tsx",
        """
        export function App() {
          return <div className="app" />;
        }

        const Badge = ({ n }: { n: number }) => <span>{n}</span>;
        """,
    )
    rows = _outline_rows(await _call(tmp_path, "outline", path="App.tsx"))
    assert rows == ["function App()  [1-3]", "function Badge = ({ n }: { n: number })  [5]"]


@needs_lang("javascript")
async def test_javascript_classes_and_function_values(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "lib.js",
        """
        class Store extends Base {
          constructor() {
            super();
          }
          get(key) {
            return this.data[key];
          }
          #secret() {}
        }

        function* ids() {}

        export const handler = function (req) {
          return req;
        };

        let notAFunction = 42;
        """,
    )
    rows = _outline_rows(await _call(tmp_path, "outline", path="lib.js"))
    assert rows == [
        "class Store extends Base  [1-9]",
        "method constructor()  [2-4]",
        "method get(key)  [5-7]",
        "method #secret()  [8]",
        "function ids()  [11]",
        "function handler = function (req)  [13-15]",
    ]
    get = await _call(tmp_path, "read_symbol", path="lib.js", name="Store.get")
    assert "this.data[key]" in get


RUST_SOURCE = """
pub mod geom {
    #[derive(Debug, Clone)]
    pub struct Point<T> {
        x: T,
        y: T,
    }

    impl<T: Copy> Point<T> {
        pub fn new(x: T, y: T) -> Self {
            Point { x, y }
        }
    }

    pub trait Area {
        fn area(&self) -> f64;
        fn describe(&self) -> String {
            String::from("shape")
        }
    }

    impl Area for Point<f64> {
        fn area(&self) -> f64 {
            0.0
        }
    }
}

pub enum Shape { Circle(f64), Square(f64) }

type Pair = (i32, i32);

fn main() {}
"""


@needs_lang("rust")
async def test_rust_impls_traits_and_qualnames(tmp_path: Path) -> None:
    _write(tmp_path, "src/lib.rs", RUST_SOURCE)
    rows = _outline_rows(await _call(tmp_path, "outline", path="src/lib.rs"))
    assert rows == [
        "mod geom  [1-26]",
        "struct Point<T>  [2-6]",
        "impl Point (impl<T: Copy> Point<T>)  [8-12]",
        "method new(x: T, y: T) -> Self  [9-11]",
        "trait Area  [14-19]",
        "method area(&self) -> f64  [15 decl]",
        "method describe(&self) -> String  [16-18]",
        "impl Area for Point (impl Area for Point<f64>)  [21-25]",
        "method area(&self) -> f64  [22-24]",
        "enum Shape  [28]",
        "type Pair = (i32, i32)  [30]",
        "function main()  [32]",
    ]
    # 方法挂在目标类型下：geom::Point::new；#[derive] 算进 struct 范围
    new = await _call(tmp_path, "read_symbol", path="src/lib.rs", name="Point::new")
    assert new.splitlines()[0] == "src/lib.rs:9-11 method geom::Point::new(x: T, y: T) -> Self"
    point = await _call(tmp_path, "read_symbol", path="src/lib.rs", name="Point")
    assert point.splitlines()[0].startswith("src/lib.rs:2-6 struct geom::Point")
    assert "#[derive(Debug, Clone)]" in point
    # trait 里的声明与 impl 里的定义同名：定义优先
    area = await _call(tmp_path, "read_symbol", path="src/lib.rs", name="Point::area")
    assert "0.0" in area
    found = await _call(tmp_path, "find_symbol", name="area")
    assert found.splitlines()[0].startswith("src/lib.rs:22-24  method geom::Point::area")


@needs_lang("go")
async def test_go_methods_types_and_interfaces(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "stack.go",
        """
        package stack

        type Stack[T any] struct {
            items []T
        }

        type Pusher interface {
            Push(v int)
        }

        type (
            ID   int
            Name = string
        )

        func (s *Stack[T]) Push(v T) {
            s.items = append(s.items, v)
        }

        func New[T any]() *Stack[T] {
            return &Stack[T]{}
        }
        """,
    )
    rows = _outline_rows(await _call(tmp_path, "outline", path="stack.go"))
    assert rows == [
        "struct Stack[T any]  [3-5]",
        "interface Pusher  [7-9]",
        "method Push(v int)  [8 decl]",
        "type ID int  [12]",
        "type Name = string  [13]",
        "method Stack.Push(v T)  [16-18]",
        "function New[T any]() *Stack[T]  [20-22]",
    ]
    push = await _call(tmp_path, "read_symbol", path="stack.go", name="Stack.Push")
    assert push.splitlines()[0] == "stack.go:16-18 method Stack.Push(v T)"
    # 只给短名也能找到（限定名后缀匹配），定义排在接口声明前面
    found = await _call(tmp_path, "find_symbol", name="Push")
    assert found.splitlines()[0].startswith("stack.go:16-18  method Stack.Push")


@needs_lang("java")
async def test_java_nested_classes_and_overloads(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "src/App.java",
        """
        package demo;

        @Service
        public class App {
            public App() {}

            public int add(int a, int b) {
                return a + b;
            }

            public double add(double a, double b) {
                return a + b;
            }

            static class Helper {
                void run() {}
            }

            enum Mode {
                FAST, SLOW;
                boolean quick() { return this == FAST; }
            }
        }

        interface Greeter {
            String greet(String name);
        }

        record Pair(int a, int b) {}
        """,
    )
    rows = _outline_rows(await _call(tmp_path, "outline", path="src/App.java"))
    assert rows == [
        "class App  [3-23]",
        "constructor App()  [5]",
        "method add(int a, int b)  [7-9]",
        "method add(double a, double b)  [11-13]",
        "class Helper  [15-17]",
        "method run()  [16]",
        "enum Mode  [19-22]",
        "method quick()  [21]",
        "interface Greeter  [25-27]",
        "method greet(String name)  [26 decl]",
        "record Pair(int a, int b)  [29]",
    ]
    overloads = await _call(tmp_path, "read_symbol", path="src/App.java", name="App.add")
    assert "2 个符号匹配" in overloads
    second = await _call(tmp_path, "read_symbol", path="src/App.java", name="add", line=12)
    assert "double a" in second
    run = await _call(tmp_path, "read_symbol", path="src/App.java", name="App.Helper.run")
    assert run.splitlines()[0] == "src/App.java:16 method App.Helper.run()"


async def test_language_pack_fallback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """独立语法没装、装了 tree-sitter-language-pack 时用它；加载失败给出可操作的错误。"""
    import sys
    import types

    rust = next(lang for lang in languages.LANGUAGES if lang.key == "rust")
    monkeypatch.setattr(Language, "dedicated_available", lambda self: False)
    monkeypatch.setattr(Language, "pack_available", lambda self: self.pack_name is not None)
    monkeypatch.setattr(languages, "_PARSERS", {})
    assert rust.available()
    assert "tree-sitter-language-pack" in rust.install_hint()

    def failing(name: str) -> Any:
        raise RuntimeError(f"Download error: {name}")

    fake = types.ModuleType("tree_sitter_language_pack")
    fake.get_language = failing  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "tree_sitter_language_pack", fake)
    with pytest.raises(SymbolError, match=r"联网下载.*xsgent\[langs\]"):
        languages.parse_source(rust, b"fn main() {}\n")

    if _lang_ready("rust"):
        import tree_sitter_rust
        from tree_sitter import Language as TsLanguage

        fake.get_language = lambda name: TsLanguage(tree_sitter_rust.language())  # type: ignore[attr-defined]
        result = languages.parse_source(rust, b"fn main() {}\n")
        assert [s.qualname for s, _ in result.walk()] == ["main"]


def test_langs_registered_with_extensions() -> None:
    for ext, key in {
        ".ts": "typescript",
        ".tsx": "tsx",
        ".mjs": "javascript",
        ".jsx": "javascript",
        ".rs": "rust",
        ".go": "go",
        ".java": "java",
    }.items():
        lang = languages.language_for(Path(f"x{ext}"))
        assert lang is not None and lang.key == key and lang.extra == "langs"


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


async def test_find_symbol_candidate_budget_is_partial_and_resume_finds_definition(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from xsgent.agent.symbols import tools

    _write(tmp_path, "a.py", "# interesting_symbol only appears in a comment")
    _write(tmp_path, "b/defn.py", "def interesting_symbol():\n    return 42")
    monkeypatch.setattr(tools, "MAX_FIND_FILES", 1)
    first = await _call(tmp_path, "find_symbol", name="interesting_symbol")
    assert "部分结果" in first
    assert "不能据此断言" in first
    cursor_line = next(line for line in first.splitlines() if line.startswith("next_cursor="))
    cursor = json.loads(cursor_line.split("=", 1)[1].split("；", 1)[0])
    assert cursor == "a.py"
    second = await _call(tmp_path, "find_symbol", name="interesting_symbol", cursor=cursor)
    assert "b/defn.py:1-2" in second


async def test_find_symbol_visit_and_byte_budget_continuation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from xsgent.agent.symbols import tools

    _write(tmp_path, "a.py", "# " + "x" * 35)
    _write(tmp_path, "b.py", "def wanted():\n    return 2")
    monkeypatch.setattr(tools, "MAX_FIND_READ_BYTES", 45)
    first = await _call(tmp_path, "find_symbol", name="wanted")
    assert "读取字节数" in first
    assert 'next_cursor="a.py"' in first
    second = await _call(tmp_path, "find_symbol", name="wanted", cursor="a.py")
    assert "b.py:1-2" in second

    monkeypatch.setattr(tools, "MAX_FIND_READ_BYTES", 1024)
    monkeypatch.setattr(tools, "MAX_FIND_VISITED", 1)
    first = await _call(tmp_path, "find_symbol", name="wanted")
    assert "访问项数" in first
    assert 'next_cursor="a.py"' in first


async def test_find_symbol_oversized_files_mark_incomplete(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from xsgent.agent.symbols import tools

    _write(tmp_path, "large.py", "# " + "x" * 100)
    monkeypatch.setattr(tools, "MAX_PARSE_BYTES", 25)
    output = await _call(tmp_path, "find_symbol", name="wanted")
    assert "部分结果" in output
    assert "无法完整扫描" in output
    assert "不能据此断言" in output


async def test_find_symbol_cancel_drains_current_parser_without_starting_next(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio
    import threading

    from xsgent.agent.symbols import tools

    _write(tmp_path, "a.py", "def wanted():\n    return 1")
    _write(tmp_path, "b.py", "def wanted():\n    return 2")
    entered, release = threading.Event(), threading.Event()
    original = tools.parse_source
    parsed: list[bytes] = []

    def blocked(language, data):
        parsed.append(data)
        entered.set()
        if not release.wait(5):
            raise AssertionError("parser test barrier not released")
        return original(language, data)

    monkeypatch.setattr(tools, "parse_source", blocked)
    task = asyncio.create_task(_call(tmp_path, "find_symbol", name="wanted"))
    try:
        assert await asyncio.to_thread(entered.wait, 3)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(parsed) == 1
