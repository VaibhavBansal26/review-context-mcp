"""Deterministic Python source analysis (stdlib `ast` only): symbols, references, imports."""
from __future__ import annotations

import ast
from dataclasses import dataclass, field


TS_EXTS = (".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs")


@dataclass
class Symbol:
    qualname: str
    kind: str  # function | method | class
    line: int
    end_line: int
    public: bool
    signature: str
    decorators: list[str] = field(default_factory=list)


@dataclass
class Ref:
    target: str  # best-effort fully qualified dotted name
    line: int
    kind: str  # call | ref | import


@dataclass
class Parsed:
    dotted: str
    symbols: list[Symbol]
    refs: list[Ref]
    idents: set[str]
    exports: list[str] | None
    error: str | None = None


def dotted_name(rel_path: str) -> str:
    parts = rel_path.split("/")
    if len(parts) > 1 and parts[0] == "src":
        parts = parts[1:]
    last = parts[-1]
    for ext in (".py", ".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs"):
        if last.endswith(ext):
            last = last[:-len(ext)]
            break
    parts[-1] = last
    if parts[-1] in ("__init__", "index"):
        parts = parts[:-1]
    return ".".join(p for p in parts if p)


def parse_source(source: str, rel_path: str) -> Parsed:
    if rel_path.endswith(TS_EXTS):
        from .parser_ts import parse_ts
        return parse_ts(source, rel_path)
    dotted = dotted_name(rel_path)
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError) as e:  # ValueError: null bytes
        msg = f"{type(e).__name__}: {getattr(e, 'msg', e)} (line {getattr(e, 'lineno', '?')})"
        return Parsed(dotted, [], [], set(), None, msg)
    return _Extractor(dotted, rel_path.endswith("__init__.py")).run(tree)


class _Extractor(ast.NodeVisitor):
    def __init__(self, dotted: str, is_pkg: bool):
        self.dotted = dotted
        self.is_pkg = is_pkg
        self.imports: dict[str, str] = {}
        self.local: set[str] = set()
        self.symbols: list[Symbol] = []
        self.refs: set[tuple[str, int, str]] = set()
        self.idents: set[str] = set()
        self.exports: list[str] | None = None
        self.class_stack: list[str] = []
        self.func_depth = 0

    # ---- setup -------------------------------------------------------
    def run(self, tree: ast.Module) -> Parsed:
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                self.local.add(node.name)
            elif isinstance(node, ast.Assign):
                for t in node.targets:
                    if isinstance(t, ast.Name):
                        self.local.add(t.id)
                        if t.id == "__all__":
                            self.exports = _str_list(node.value)
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                self.local.add(node.target.id)
        self._collect_imports(tree)
        self.visit(tree)
        refs = [Ref(t, ln, k) for (t, ln, k) in sorted(self.refs)]
        return Parsed(self.dotted, self.symbols, refs, self.idents, self.exports)

    def _resolve_from(self, level: int, module: str | None) -> str:
        if level == 0:
            return module or ""
        package = self.dotted if self.is_pkg else self.dotted.rpartition(".")[0]
        parts = package.split(".") if package else []
        up = level - 1
        if up:
            parts = parts[:-up] if up <= len(parts) else []
        if module:
            parts = parts + [module]
        return ".".join(parts)

    def _collect_imports(self, tree: ast.AST) -> None:
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for a in node.names:
                    if a.asname:
                        self.imports[a.asname] = a.name
                    else:
                        head = a.name.split(".")[0]
                        self.imports[head] = head
                    self.refs.add((a.name, node.lineno, "import"))
            elif isinstance(node, ast.ImportFrom):
                base = self._resolve_from(node.level, node.module)
                for a in node.names:
                    if a.name == "*":
                        if base:
                            self.refs.add((base, node.lineno, "import"))
                        continue
                    target = f"{base}.{a.name}" if base else a.name
                    self.imports[a.asname or a.name] = target
                    self.refs.add((target, node.lineno, "import"))

    # ---- helpers -----------------------------------------------------
    def _q(self, *names: str) -> str:
        return ".".join(p for p in [self.dotted, *self.class_stack, *names] if p)

    @staticmethod
    def _chain(node: ast.AST) -> list[str] | None:
        parts: list[str] = []
        while isinstance(node, ast.Attribute):
            parts.append(node.attr)
            node = node.value
        if isinstance(node, ast.Name):
            parts.append(node.id)
            return parts[::-1]
        return None

    def _resolve(self, chain: list[str]) -> str | None:
        head, rest = chain[0], chain[1:]
        if head in self.imports:
            return ".".join([self.imports[head], *rest])
        if head in ("self", "cls") and self.class_stack and rest:
            return self._q(rest[0])
        if head in self.local:
            return ".".join(p for p in [self.dotted, head, *rest] if p)
        return None

    def _record(self, node: ast.AST, kind: str) -> bool:
        chain = self._chain(node)
        if chain is None:
            return False
        self.idents.update(chain)
        target = self._resolve(chain)
        if target:
            self.refs.add((target, node.lineno, kind))  # type: ignore[attr-defined]
        return True

    # ---- visitors ----------------------------------------------------
    def visit_Call(self, node: ast.Call) -> None:
        if not self._record(node.func, "call"):
            self.visit(node.func)
        for a in node.args:
            self.visit(a)
        for k in node.keywords:
            self.visit(k.value)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        self.idents.add(node.attr)
        if not self._record(node, "ref"):
            self.generic_visit(node)

    def visit_Name(self, node: ast.Name) -> None:
        if isinstance(node.ctx, ast.Load):
            self._record(node, "ref")

    def _add_function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        sig = f"({ast.unparse(node.args)})"
        if node.returns is not None:
            sig += f" -> {ast.unparse(node.returns)}"
        in_class = bool(self.class_stack)
        public = not node.name.startswith("_")
        if in_class:
            public = public and all(not c.startswith("_") for c in self.class_stack)
        elif self.exports is not None:
            public = public and node.name in self.exports
        self.symbols.append(Symbol(
            self._q(node.name), "method" if in_class else "function",
            node.lineno, node.end_lineno or node.lineno, public, sig,
            [ast.unparse(d) for d in node.decorator_list]))

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        if self.func_depth == 0:
            self._add_function(node)
        self.func_depth += 1
        self.generic_visit(node)
        self.func_depth -= 1

    visit_AsyncFunctionDef = visit_FunctionDef  # type: ignore[assignment]

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        if self.func_depth == 0:
            bases = ", ".join(ast.unparse(b) for b in node.bases)
            init = next((n for n in node.body if isinstance(n, ast.FunctionDef) and n.name == "__init__"), None)
            fields = [n.target.id for n in node.body if isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name)]
            sig = f"class({bases})"
            if init is not None:
                sig += f"; __init__({ast.unparse(init.args)})"
            if fields:
                sig += f"; fields={fields}"
            public = not node.name.startswith("_") and all(not c.startswith("_") for c in self.class_stack)
            if not self.class_stack and self.exports is not None:
                public = public and node.name in self.exports
            self.symbols.append(Symbol(
                self._q(node.name), "class", node.lineno, node.end_lineno or node.lineno,
                public, sig, [ast.unparse(d) for d in node.decorator_list]))
        for d in node.decorator_list:
            self.visit(d)
        for b in node.bases:
            self.visit(b)
        self.class_stack.append(node.name)
        for stmt in node.body:
            self.visit(stmt)
        self.class_stack.pop()


def _str_list(node: ast.AST) -> list[str] | None:
    if isinstance(node, (ast.List, ast.Tuple)):
        vals = [e.value for e in node.elts if isinstance(e, ast.Constant) and isinstance(e.value, str)]
        return vals
    return None
