from review_context_mcp.parser import dotted_name, parse_source


def refs(p, kind=None):
    return {r.target for r in p.refs if kind in (None, r.kind)}


def test_dotted_names():
    assert dotted_name("app/billing/invoice.py") == "app.billing.invoice"
    assert dotted_name("app/__init__.py") == "app"
    assert dotted_name("src/app/x.py") == "app.x"
    assert dotted_name("setup.py") == "setup"


def test_relative_imports_in_module_and_package():
    p = parse_source("from . import sibling\nfrom .util import helper\nfrom ..core import base\nhelper()\nsibling.run()\n", "pkg/sub/mod.py")
    assert {"pkg.sub.sibling", "pkg.sub.util.helper", "pkg.core.base"} <= refs(p, "import")
    assert "pkg.sub.util.helper" in refs(p, "call") and "pkg.sub.sibling.run" in refs(p, "call")
    q = parse_source("from .a import f\n", "pkg/__init__.py")
    assert "pkg.a.f" in refs(q, "import")


def test_dotted_import_chain_and_alias():
    p = parse_source("import a.b.c\nimport x.y as z\na.b.c.f()\nz.g()\n", "m.py")
    assert {"a.b.c.f", "x.y.g"} <= refs(p, "call")


def test_self_and_local_calls_and_class_signature():
    src = """
class Svc:
    x: int
    y: str = ""
    def __init__(self, a, b=1):
        self.a = a
    def run(self):
        return self.helper() + local()
    def helper(self):
        return 1

def local():
    return Svc(1)
"""
    p = parse_source(src, "svc.py")
    calls = refs(p, "call")
    assert {"svc.Svc.helper", "svc.local", "svc.Svc"} <= calls
    sig = next(s for s in p.symbols if s.qualname == "svc.Svc")
    assert "__init__(self, a, b=1)" in sig.signature and "fields=['x', 'y']" in sig.signature
    assert {s.qualname for s in p.symbols} >= {"svc.Svc", "svc.Svc.run", "svc.Svc.helper", "svc.local"}


def test_all_limits_public_and_private_names():
    p = parse_source("__all__ = ['a']\ndef a(): pass\ndef b(): pass\ndef _c(): pass\n", "m.py")
    pub = {s.qualname: s.public for s in p.symbols}
    assert pub == {"m.a": True, "m.b": False, "m._c": False}
    assert p.exports == ["a"]


def test_nested_functions_ignored_async_and_decorators():
    src = "import functools\n@functools.lru_cache\nasync def f():\n    def inner(): pass\n    return inner\n"
    p = parse_source(src, "m.py")
    assert [s.qualname for s in p.symbols] == ["m.f"]
    assert p.symbols[0].decorators == ["functools.lru_cache"]


def test_syntax_error_is_recorded_not_raised():
    p = parse_source("def broken(:\n", "bad.py")
    assert p.error and "SyntaxError" in p.error and p.symbols == []


def test_null_bytes_do_not_crash():
    assert parse_source("x = 1\0", "m.py").error


def test_decorator_and_default_references_are_captured():
    p = parse_source("from lib import deco, DEFAULT\n@deco\ndef f(a=DEFAULT): pass\n", "m.py")
    assert {"lib.deco", "lib.DEFAULT"} <= refs(p, "ref")
