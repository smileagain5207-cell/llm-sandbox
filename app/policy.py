"""第一道防线：静态策略（AST 白名单）。

为什么用 AST 而不是正则/关键字：
  - 正则既会误杀（字符串里出现 "os" 就拦），又会漏（`__import__("o"+"s")`）；
  - AST 能区分「导入」「调用」「属性访问」，还能拿到行号，报错可直接回给模型让它改。

注意：静态检查**永远**可以被绕过（反射、字符串拼接、编码）。它是省钱的筛子，
不是安全边界。真正的边界在 app/executor.py 的容器。
"""
from __future__ import annotations

import ast
from dataclasses import dataclass

# 允许导入的模块：纯计算 / 数据处理，全部不涉及系统调用与网络
ALLOWED_MODULES: frozenset[str] = frozenset({
    "math", "cmath", "statistics", "decimal", "fractions", "random",
    "json", "re", "itertools", "functools", "collections", "heapq",
    "datetime", "calendar", "string", "textwrap", "unicodedata",
    "numpy", "pandas", "scipy", "sympy",
})

# 禁止调用的内置函数（能拿到命名空间 / 执行任意代码 / 打开文件）
FORBIDDEN_BUILTINS: frozenset[str] = frozenset({
    "eval", "exec", "compile", "__import__", "open", "input",
    "globals", "locals", "vars", "getattr", "setattr", "delattr",
    "breakpoint", "help", "memoryview",
})

# 禁止出现的名字（双下划线魔术属性通常用于绕过沙箱）
FORBIDDEN_NAMES: frozenset[str] = frozenset({
    "__builtins__", "__loader__", "__spec__", "__class__", "__bases__",
    "__subclasses__", "__globals__", "__code__", "__closure__", "__mro__",
})


@dataclass(frozen=True)
class Violation:
    line: int
    rule: str
    detail: str

    def as_dict(self) -> dict:
        return {"line": self.line, "rule": self.rule, "detail": self.detail}


def _root_module(name: str) -> str:
    return name.split(".", 1)[0]


def check_code(code: str) -> list[Violation]:
    """返回违规列表；空列表表示通过。语法错误也算违规（交回模型去修）。"""
    try:
        tree = ast.parse(code)
    except SyntaxError as e:
        return [Violation(e.lineno or 0, "syntax", f"{e.msg}")]

    out: list[Violation] = []

    for node in ast.walk(tree):
        # 1) import os / import os.path / from socket import ...
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = _root_module(alias.name)
                if root not in ALLOWED_MODULES:
                    out.append(Violation(node.lineno, "import",
                                         f"模块 {root!r} 不在白名单内"))
        elif isinstance(node, ast.ImportFrom):
            root = _root_module(node.module or "")
            if root not in ALLOWED_MODULES:
                out.append(Violation(node.lineno, "import",
                                     f"模块 {root!r} 不在白名单内"))

        # 2) eval(...) / open(...) / getattr(...)
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            if node.func.id in FORBIDDEN_BUILTINS:
                out.append(Violation(node.lineno, "builtin",
                                     f"禁止调用 {node.func.id}()"))

        # 3) obj.__globals__ 之类的魔术属性
        elif isinstance(node, ast.Attribute) and node.attr in FORBIDDEN_NAMES:
            out.append(Violation(node.lineno, "attribute",
                                 f"禁止访问 {node.attr}"))

        elif isinstance(node, ast.Name) and node.id in FORBIDDEN_NAMES:
            out.append(Violation(node.lineno, "name", f"禁止使用 {node.id}"))

    return out
