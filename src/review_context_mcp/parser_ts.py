"""TypeScript / JavaScript source analysis (tree-sitter): symbols, references, imports.

Produces the same `Parsed` shape as the Python parser, with the same dotted naming (`src/billing/invoice.ts` becomes
`billing.invoice`, `index.ts` collapses to its folder), so the call graph and blast radius work unchanged.

Best effort, never guessed: relative imports are resolved; bare package imports, tsconfig path aliases and dynamic
`require(variable)` are not. A name that cannot be resolved produces no edge rather than a wrong one.
Optional dependency: `pip install "review-context-mcp[typescript]"`.
"""
from __future__ import annotations

import posixpath
import re
from functools import lru_cache

from .parser import TS_EXTS, Parsed, Ref, Symbol, dotted_name  # noqa: F401

INSTALL_HINT = 'TypeScript support is not installed: pip install "review-context-mcp[typescript]"'
_ws = re.compile(r"\s+")
FUNC_VALUES = {"arrow_function", "function_expression", "function", "generator_function"}
SIG_CAP = 2000


@lru_cache(maxsize=1)
def available() -> bool:
    try:
        import tree_sitter  # noqa: F401
        import tree_sitter_typescript  # noqa: F401
        return True
    except ImportError:
        return False


@lru_cache(maxsize=2)
def _parser(tsx: bool):
    import tree_sitter_typescript as tst
    from tree_sitter import Language, Parser
    # the tsx grammar is a superset of JavaScript + JSX, so it also parses .js/.jsx
    return Parser(Language(tst.language_tsx() if tsx else tst.language_typescript()))


def _text(n) -> str:
    return n.text.decode("utf-8", errors="replace") if n is not None else ""


def _norm(s: str) -> str:
    return _ws.sub(" ", s).strip()


def parse_ts(source: str, rel_path: str) -> Parsed:
    dotted = dotted_name(rel_path)
    if not available():
        return Parsed(dotted, [], [], set(), None, INSTALL_HINT)
    tsx = not rel_path.endswith((".ts", ".mts", ".cts"))
    tree = _parser(tsx).parse(source.encode("utf-8"))
    ex = _Extractor(dotted, rel_path)
    out = ex.run(tree.root_node)
    if tree.root_node.has_error:
        out.error = f"syntax error (best-effort parse, line {ex.first_error_line(tree.root_node)})"
    return out


class _Extractor:
    def __init__(self, dotted: str, rel_path: str):
        self.dotted = dotted
        self.dir = posixpath.dirname(rel_path)
        self.imports: dict[str, str] = {}
        self.local: set[str] = set()
        self.symbols: list[Symbol] = []
        self.refs: set[tuple[str, int, str]] = set()
        self.idents: set[str] = set()
        self.exported_names: set[str] = set()

    # ---- helpers ---------------------------------------------------------
    @staticmethod
    def first_error_line(root) -> int:
        stack = [root]
        while stack:
            n = stack.pop()
            if n.type == "ERROR" or n.is_missing:
                return n.start_point[0] + 1
            stack.extend(reversed(n.children))
        return 1

    def _module_dotted(self, spec: str) -> str | None:
        """Dotted name of a RELATIVE import specifier; None for packages and aliases."""
        if not spec.startswith("."):
            return None
        target = posixpath.normpath(posixpath.join(self.dir, spec))
        if target.startswith(".."):
            return None
        target = re.sub(r"\.(m|c)?(j|t)sx?$", "", target)  # './x.js' written in TS source means x.ts
        return dotted_name(target + ".ts")

    def _q(self, *names: str) -> str:
        return ".".join(p for p in [self.dotted, *names] if p)

    @staticmethod
    def _sig(node, name: str, prefix: str = "") -> str:
        parts = [prefix, name]
        for f in ("type_parameters", "parameters", "parameter", "return_type"):
            c = node.child_by_field_name(f)
            if c is not None:
                t = _text(c)
                parts.append(f"({t})" if f == "parameter" else t)
        return _norm("".join(parts))[:SIG_CAP]

    # ---- run -------------------------------------------------------------
    def run(self, root) -> Parsed:
        top = list(root.children)
        for n in top:
            self._collect_top(n)
        for n in top:
            self._declarations(n, exported=False)
        for s in self.symbols:  # `export { a, b }` and `export default a` export names declared elsewhere
            if s.kind != "method" and s.qualname.rsplit(".", 1)[-1] in self.exported_names:
                s.public = True
        self._walk_refs(root)
        refs = [Ref(t, ln, k) for (t, ln, k) in sorted(self.refs)]
        return Parsed(self.dotted, sorted(self.symbols, key=lambda s: (s.line, s.qualname)), refs, self.idents, None)

    # ---- imports and local names -------------------------------------------
    def _collect_top(self, n) -> None:
        if n.type == "import_statement":
            self._import(n)
        elif n.type == "export_statement":
            src = n.child_by_field_name("source")
            decl = n.child_by_field_name("declaration")
            if src is not None:
                mod = self._module_dotted(_text(src).strip("'\"`"))
                if mod is not None:
                    self.refs.add((mod, n.start_point[0] + 1, "import"))
                    for c in n.children:
                        if c.type == "export_clause":
                            for sp in c.named_children:
                                nm = sp.child_by_field_name("name")
                                if nm is not None:
                                    self.refs.add((f"{mod}.{_text(nm)}", n.start_point[0] + 1, "import"))
            else:
                for c in n.children:
                    if c.type == "export_clause":
                        for sp in c.named_children:
                            nm = sp.child_by_field_name("name")
                            if nm is not None:
                                self.exported_names.add(_text(nm))
                value = n.child_by_field_name("value")
                if value is not None and value.type == "identifier":
                    self.exported_names.add(_text(value))
            if decl is not None:
                self._local_names(decl)
        else:
            self._local_names(n)

    def _local_names(self, n) -> None:
        if n.type in ("function_declaration", "generator_function_declaration", "class_declaration", "abstract_class_declaration",
                      "interface_declaration", "type_alias_declaration", "enum_declaration"):
            nm = n.child_by_field_name("name")
            if nm is not None:
                self.local.add(_text(nm))
        elif n.type in ("lexical_declaration", "variable_declaration"):
            for d in n.named_children:
                nm = d.child_by_field_name("name") if d.type == "variable_declarator" else None
                if nm is not None and nm.type == "identifier":
                    self.local.add(_text(nm))

    def _import(self, n) -> None:
        src = n.child_by_field_name("source")
        if src is None:
            return
        mod = self._module_dotted(_text(src).strip("'\"`"))
        if mod is None:
            return
        line = n.start_point[0] + 1
        self.refs.add((mod, line, "import"))
        for c in n.children:
            if c.type != "import_clause":
                continue
            for part in c.children:
                if part.type == "identifier":  # default import
                    self.imports[_text(part)] = f"{mod}.default"
                    self.refs.add((f"{mod}.default", line, "import"))
                elif part.type == "namespace_import":
                    for i in part.children:
                        if i.type == "identifier":
                            self.imports[_text(i)] = mod
                elif part.type == "named_imports":
                    for sp in part.named_children:
                        nm, al = sp.child_by_field_name("name"), sp.child_by_field_name("alias")
                        if nm is not None:
                            target = f"{mod}.{_text(nm)}"
                            self.imports[_text(al) if al is not None else _text(nm)] = target
                            self.refs.add((target, line, "import"))

    # ---- symbols -----------------------------------------------------------
    def _declarations(self, n, exported: bool) -> None:
        t = n.type
        if t == "export_statement":
            decl = n.child_by_field_name("declaration")
            is_default = any(c.type == "default" for c in n.children)
            if decl is not None:
                self._declarations(decl, True)
            elif is_default:
                v = n.child_by_field_name("value")
                if v is not None and v.type in FUNC_VALUES:
                    self._add(n, "default", "function", True, self._sig(v, "default", "async " if self._is_async(v) else ""))
            return
        if t in ("function_declaration", "generator_function_declaration"):
            nm = n.child_by_field_name("name")
            if nm is not None:
                self._add(n, _text(nm), "function", exported, self._sig(n, _text(nm), "async " if self._is_async(n) else ""))
        elif t in ("class_declaration", "abstract_class_declaration"):
            self._class(n, exported)
        elif t in ("interface_declaration", "type_alias_declaration", "enum_declaration"):
            nm = n.child_by_field_name("name")
            if nm is not None:
                self._add(n, _text(nm), "type", exported, _norm(_text(n))[:SIG_CAP])
        elif t in ("lexical_declaration", "variable_declaration"):
            for d in n.named_children:
                nm, val = d.child_by_field_name("name"), d.child_by_field_name("value")
                if d.type == "variable_declarator" and nm is not None and nm.type == "identifier" and val is not None and val.type in FUNC_VALUES:
                    self._add(n, _text(nm), "function", exported, self._sig(val, _text(nm), "async " if self._is_async(val) else ""))

    @staticmethod
    def _is_async(n) -> bool:
        return any(c.type == "async" for c in n.children)

    def _add(self, node, name: str, kind: str, public: bool, signature: str, decorators: list[str] | None = None,
             owner: str | None = None) -> None:
        q = self._q(owner, name) if owner else self._q(name)
        self.symbols.append(Symbol(q, kind, node.start_point[0] + 1, node.end_point[0] + 1, public, signature, decorators or []))

    def _class(self, n, exported: bool) -> None:
        nm = n.child_by_field_name("name")
        if nm is None:
            return
        cname = _text(nm)
        heritage = next((c for c in n.children if c.type == "class_heritage"), None)
        decos = [_norm(_text(c)) for c in n.children if c.type == "decorator"]
        self._add(n, cname, "class", exported, _norm(f"class {cname}{(' ' + _text(heritage)) if heritage is not None else ''}")[:SIG_CAP], decos)
        body = n.child_by_field_name("body")
        for m in (body.named_children if body is not None else []):
            if m.type == "method_definition":
                mn = m.child_by_field_name("name")
                value_is_fn = True
            elif m.type in ("public_field_definition", "field_definition"):
                mn = m.child_by_field_name("name")
                v = m.child_by_field_name("value")
                value_is_fn = v is not None and v.type in FUNC_VALUES
                m_for_sig = v if value_is_fn else None
            else:
                continue
            if mn is None or not value_is_fn:
                continue
            name = _text(mn)
            mods = [_text(c) for c in m.children if c.type in ("accessibility_modifier", "static", "async", "abstract", "get", "set")]
            private = "private" in mods or "protected" in mods or mn.type == "private_property_identifier" or name.startswith("#")
            src = m if m.type == "method_definition" else (m_for_sig or m)
            prefix = " ".join(x for x in mods if x not in ("private", "protected", "public")) + (" " if mods else "")
            self._add(m, name, "method", exported and not private, self._sig(src, name, prefix.lstrip() if prefix.strip() else ""),
                      [_norm(_text(c)) for c in m.children if c.type == "decorator"], owner=cname)

    # ---- references ----------------------------------------------------------
    def _chain(self, n) -> list[str] | None:
        parts: list[str] = []
        while n.type == "member_expression":
            p = n.child_by_field_name("property")
            if p is None:
                return None
            parts.append(_text(p))
            n = n.child_by_field_name("object")
            if n is None:
                return None
        if n.type == "identifier":
            parts.append(_text(n))
        elif n.type == "this":
            parts.append("this")
        else:
            return None
        return list(reversed(parts))

    def _resolve(self, chain: list[str], cls: str | None) -> str | None:
        head, rest = chain[0], chain[1:]
        if head == "this":
            return self._q(cls, rest[0]) if cls and len(rest) == 1 else None
        if head in self.imports:
            return ".".join([self.imports[head], *rest])
        if head in self.local:
            return ".".join([self._q(head), *rest])
        return None

    def _walk_refs(self, root) -> None:
        stack = [(root, None, False)]  # node, enclosing class name, inside an import/re-export statement
        counted_callee: set[int] = set()
        while stack:
            n, cls, in_import = stack.pop()
            t = n.type
            if t in ("identifier", "type_identifier", "property_identifier", "shorthand_property_identifier", "private_property_identifier"):
                self.idents.add(_text(n))
            if t == "import_statement" or (t == "export_statement" and n.child_by_field_name("source") is not None):
                continue
            if t in ("class_declaration", "abstract_class_declaration"):
                nm = n.child_by_field_name("name")
                cls = _text(nm) if nm is not None else cls
            if t in ("call_expression", "new_expression"):
                fn = n.child_by_field_name("function") or n.child_by_field_name("constructor")
                chain = self._chain(fn) if fn is not None else None
                if chain:
                    target = self._resolve(chain, cls)
                    if target:
                        self.refs.add((target, n.start_point[0] + 1, "call"))
                        head = fn
                        while head.type == "member_expression":
                            head = head.child_by_field_name("object")
                        counted_callee.add(head.id)
            elif t in ("identifier", "type_identifier") and n.id not in counted_callee:
                name = _text(n)
                if name in self.imports and not self._is_declaration_name(n):
                    self.refs.add((self.imports[name], n.start_point[0] + 1, "ref"))
            for c in reversed(n.children):
                stack.append((c, cls, in_import))

    @staticmethod
    def _is_declaration_name(n) -> bool:
        p = n.parent
        return p is not None and p.child_by_field_name("name") is not None and p.child_by_field_name("name").id == n.id and \
            p.type in ("function_declaration", "class_declaration", "variable_declarator", "method_definition", "interface_declaration",
                       "type_alias_declaration", "enum_declaration", "import_specifier", "required_parameter", "optional_parameter")
