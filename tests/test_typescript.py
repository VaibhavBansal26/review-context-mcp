import pytest

pytest.importorskip("tree_sitter_typescript")

from review_context_mcp.parser import dotted_name, parse_source
from review_context_mcp.repo import index_repo, is_test_path, load_policy, resolve_repo
from review_context_mcp.review import blast_radius, submit_finding
from review_context_mcp.store import Store

SRC = '''import { total as t, helper } from "./invoice";
import * as inv from "../billing/invoice";
import Def from "./def";
import { external } from "lodash";

export interface Item { price: number }
export type Id = string | number;

export function checkout(items: number[], rate?: number): number {
  return t(items, 0.1) + helper(1) + inv.total([], 0) + Def();
}

export const make = async (a: string): Promise<void> => { await helper(a); };

function internal() { return external(); }

export class Cart extends Base {
  private secret(x: number) { return x; }
  add(item: Item): void { this.secret(1); internal(); }
  static of(): Cart { return new Cart(); }
}

export default function () {}
'''


def by_name(p):
    return {s.qualname: s for s in p.symbols}


def test_dotted_names_collapse_index_and_strip_src():
    assert dotted_name("src/billing/invoice.ts") == "billing.invoice"
    assert dotted_name("src/billing/index.tsx") == "billing"
    assert dotted_name("pkg/a.mjs") == "pkg.a"


def test_symbols_visibility_and_signatures():
    p = parse_source(SRC, "src/orders/checkout.ts")
    s = by_name(p)
    assert s["orders.checkout.checkout"].public and s["orders.checkout.checkout"].signature == "checkout(items: number[], rate?: number): number"
    assert s["orders.checkout.make"].signature.startswith("async make(")
    assert s["orders.checkout.Item"].kind == "type" and s["orders.checkout.Id"].public
    assert not s["orders.checkout.internal"].public
    assert s["orders.checkout.Cart"].signature == "class Cart extends Base"
    assert s["orders.checkout.Cart.add"].public and not s["orders.checkout.Cart.secret"].public
    assert s["orders.checkout.Cart.of"].signature.startswith("static of(")
    assert "orders.checkout.default" in s and p.error is None


def test_references_resolve_relative_imports_only():
    p = parse_source(SRC, "src/orders/checkout.ts")
    refs = {(r.target, r.kind) for r in p.refs}
    assert ("orders.invoice.total", "call") in refs and ("orders.invoice.helper", "call") in refs
    assert ("billing.invoice.total", "call") in refs           # namespace import: inv.total(...)
    assert ("orders.def.default", "call") in refs                 # default import call
    assert ("orders.checkout.Cart.secret", "call") in refs        # this.method()
    assert ("orders.checkout.internal", "call") in refs
    assert ("orders.checkout.Cart", "call") in refs               # new Cart()
    assert not any("lodash" in r.target or r.target.startswith("external") for r in p.refs)  # packages: no guessed edges
    assert ("orders.invoice.total", "import") in refs


def test_syntax_errors_are_reported_but_symbols_still_found():
    p = parse_source("export function ok(a: number) { return a }\nexport function broken( {", "src/x.ts")
    assert p.error and "syntax error" in p.error and "x.ok" in by_name(p)


def test_test_file_detection():
    assert is_test_path("src/a.test.ts") and is_test_path("web/__tests__/a.tsx") and is_test_path("a/b.spec.js")
    assert not is_test_path("src/contest.ts")


def test_end_to_end_signature_change_finds_untouched_ts_callers(base_repo):
    r = base_repo
    r.write("web/billing/invoice.ts", "export function total(items: number[], rate: number): number {\n  return items.length * rate;\n}\n")
    r.write("web/orders/checkout.ts", 'import { total } from "../billing/invoice";\nexport function checkout(i: number[]) {\n  return total(i, 0.1);\n}\n')
    r.write("web/orders/checkout.test.ts", 'import { checkout } from "./checkout";\ntest("c", () => { checkout([1]); });\n')
    r.commit("ts base")
    r.branch("feature")
    r.write("web/billing/invoice.ts", "export function total(items: number[]): number {\n  return items.length;\n}\n")
    r.commit("drop rate param")
    path = resolve_repo(str(r.root)); store = Store(path)
    br = blast_radius(path, "main", "feature", store, load_policy(path))
    api = {a["symbol"]: a for a in br["api_changes"]}
    sym = next(q for q in api if q.endswith("billing.invoice.total"))
    assert api[sym]["change"] == "signature_changed" and api[sym]["untouched_callers"] == 2  # the import line and the call, as for Python
    assert br["mode"] == "full"
    ok = submit_finding(path, store, dict(review_id=br["review_id"], file="web/billing/invoice.ts", line_start=1, line_end=1,
                                          quote="export function total(items: number[]): number", category="api_contract_break",
                                          severity="blocking", message="Removing `rate` breaks the untouched checkout caller.",
                                          claim_type="breaks_callers", symbol=sym))
    assert ok["accepted"] and ok["severity"] == "blocking" and ok["evidence"]["untouched_callers"][0]["file"] == "web/orders/checkout.ts"


def test_missing_parser_skips_ts_with_a_hint(base_repo, monkeypatch):
    from review_context_mcp import parser_ts
    base_repo.write("web/a.ts", "export const x = 1;\n")
    base_repo.commit("ts")
    monkeypatch.setattr(parser_ts, "available", lambda: False)
    path = resolve_repo(str(base_repo.root))
    stats = index_repo(path, Store(path), load_policy(path))
    assert stats["typescript_files_skipped"] == 1 and "review-context-mcp[typescript]" in stats["hint"]
