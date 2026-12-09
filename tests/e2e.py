"""End-to-end: builds a fixture git repo and drives the real MCP server over stdio."""
import asyncio, json, os, subprocess, sys, tempfile
from pathlib import Path
from mcp import Client, StdioServerParameters

def sh(cwd, *a):
    subprocess.run(a, cwd=cwd, check=True, capture_output=True, env={**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"})

def write(root, rel, text):
    p = Path(root, rel); p.parent.mkdir(parents=True, exist_ok=True); p.write_text(text)

def build_fixture(root):
    sh(root, "git", "init", "-q", "-b", "main")
    write(root, "app/__init__.py", "")
    write(root, "app/billing/__init__.py", "")
    write(root, "app/orders/__init__.py", "")
    write(root, "app/billing/invoice.py", '''def total(items, tax_rate):
    subtotal = sum(i["price"] for i in items)
    return subtotal * (1 + tax_rate)


def apply_discount(amount, pct):
    return amount * (1 - pct / 100)
''')
    write(root, "app/orders/checkout.py", '''from app.billing.invoice import total, apply_discount


def checkout(items):
    t = total(items, 0.1)
    return apply_discount(t, 5)
''')
    write(root, "app/orders/report.py", '''from app.billing import invoice


def report(items):
    return invoice.total(items, 0.2)
''')
    write(root, "tests/test_invoice.py", '''from app.billing.invoice import total


def test_total():
    assert total([{"price": 10}], 0.1) == 11
''')
    write(root, "docs/readme.md", "# Docs\n")
    write(root, "app/migrations/0001.py", "x = 1\n")
    write(root, ".github/CODEOWNERS", "/app/billing/ @billing-team\n/app/orders/ @orders-team\n")
    sh(root, "git", "add", "-A"); sh(root, "git", "commit", "-qm", "base")
    sh(root, "git", "checkout", "-q", "-b", "feature")
    write(root, "app/billing/invoice.py", '''def total(items, tax_rate, currency):
    subtotal = sum(i["price"] for i in items)
    return subtotal * (1 + tax_rate)


def apply_discount(amount, pct):
    return amount * (1 - pct / 100)


def legacy_fee(x):
    return x * 0.02
''')
    write(root, "app/migrations/0001.py", "x = 2\n")
    sh(root, "git", "add", "-A"); sh(root, "git", "commit", "-qm", "feature")
    sh(root, "git", "checkout", "-q", "-b", "docs-only", "main")
    write(root, "docs/readme.md", "# Docs\nmore\n")
    sh(root, "git", "add", "-A"); sh(root, "git", "commit", "-qm", "docs")
    sh(root, "git", "checkout", "-q", "feature")

def data(r):
    assert not r.is_error, r.content
    return r.structured_content or json.loads(r.content[0].text)

async def main():
    repo = tempfile.mkdtemp(prefix="fx_"); home = tempfile.mkdtemp(prefix="home_")
    build_fixture(repo)
    params = StdioServerParameters(command=sys.executable, args=["-m", "review_context_mcp.server"], env={**os.environ, "REVIEW_CONTEXT_HOME": home})
    async with Client(params) as c:
        names = sorted(t.name for t in (await c.list_tools()).tools)
        print("tools:", names)

        st = data(await c.call_tool("review_index_status", {"repo_path": repo}))
        assert not st["indexed"], st
        br = data(await c.call_tool("review_get_blast_radius", {"repo_path": repo, "base": "main", "head": "feature"}))
        print("mode:", br["mode"], "|", br["mode_reason"])
        rid = br["review_id"]
        assert br["mode"] == "full"
        api = {a["symbol"]: a for a in br["api_changes"]}
        assert api["app.billing.invoice.total"]["change"] == "signature_changed", api
        callers = api["app.billing.invoice.total"]["callers"]
        assert {c["file"] for c in callers} == {"app/orders/checkout.py", "app/orders/report.py", "tests/test_invoice.py"}, callers
        assert sum(1 for c in callers if c["kind"] == "call") == 3 and all(not c["touched_in_pr"] for c in callers), callers
        assert "app/orders" in br["impacted_modules"]["dependents"], br["impacted_modules"]
        assert "tests/test_invoice.py" in br["tests_referencing_changes"], br["tests_referencing_changes"]
        assert "app/migrations/0001.py" in br["out_of_scope_files"]
        assert "@billing-team" in br["suggested_reviewers"]
        print("api_changes:", list(api), "| dependents:", br["impacted_modules"]["dependents"], "| reviewers:", br["suggested_reviewers"])

        base_args = {"repo_path": repo, "review_id": rid}
        # 1 hallucinated quote -> rejected
        r = data(await c.call_tool("review_submit_finding", {**base_args, "file": "app/billing/invoice.py", "line_start": 1, "line_end": 1,
              "quote": "def total(items, tax_rate, discount_code)", "category": "correctness", "severity": "advisory", "message": "discount_code is never used here"}))
        assert r["accepted"] is False and "does not appear" in r["reason"], r; print("hallucinated quote ->", r["reason"])
        # 2 line outside change -> rejected
        r = data(await c.call_tool("review_submit_finding", {**base_args, "file": "app/billing/invoice.py", "line_start": 6, "line_end": 7,
              "quote": "return amount * (1 - pct / 100)", "category": "correctness", "severity": "advisory", "message": "pct could exceed 100 here"}))
        assert r["accepted"] is False and "not within the changed lines" in r["reason"], r; print("unchanged lines ->", r["reason"])
        # 3 out-of-scope file -> rejected
        r = data(await c.call_tool("review_submit_finding", {**base_args, "file": "app/migrations/0001.py", "line_start": 1, "line_end": 1,
              "quote": "x = 2 and more", "category": "other", "severity": "advisory", "message": "migration looks odd to me"}))
        assert r["accepted"] is False and "not a changed, in-scope" in r["reason"], r; print("out of scope ->", r["reason"])
        # 4 verified breaking change -> stays blocking
        r = data(await c.call_tool("review_submit_finding", {**base_args, "file": "app/billing/invoice.py", "line_start": 1, "line_end": 1,
              "quote": "def total(items, tax_rate, currency):", "category": "api_contract_break", "severity": "blocking",
              "message": "New required parameter 'currency' breaks existing callers in app/orders; give it a default or update callers.",
              "claim_type": "breaks_callers", "symbol": "app.billing.invoice.total"}))
        assert r["accepted"] and r["severity"] == "blocking" and r["evidence"]["verified"], r; print("verified break -> blocking, callers:", r["evidence"]["untouched_callers"])
        fp_block = r["fingerprint"]
        # 5 breaks_callers on a symbol that did not change -> rejected
        r = data(await c.call_tool("review_submit_finding", {**base_args, "file": "app/billing/invoice.py", "line_start": 1, "line_end": 1,
              "quote": "def total(items, tax_rate, currency):", "category": "api_contract_break", "severity": "blocking",
              "message": "apply_discount signature breaks callers somewhere.", "claim_type": "breaks_callers", "symbol": "app.billing.invoice.apply_discount"}))
        assert r["accepted"] is False, r; print("unchanged symbol ->", r["reason"])
        # 6 opinion asking to block -> downgraded
        r = data(await c.call_tool("review_submit_finding", {**base_args, "file": "app/billing/invoice.py", "line_start": 11, "line_end": 11,
              "quote": "return x * 0.02", "category": "correctness", "severity": "blocking", "message": "Fee rate is a magic number; make it configurable."}))
        assert r["accepted"] and r["severity"] == "advisory" and r["downgraded_reason"], r; print("opinion blocking -> downgraded:", r["downgraded_reason"][:60])
        # 7 verified unused new symbol
        r = data(await c.call_tool("review_submit_finding", {**base_args, "file": "app/billing/invoice.py", "line_start": 10, "line_end": 11,
              "quote": "def legacy_fee(x):", "category": "design", "severity": "nit", "message": "legacy_fee is added but never used anywhere.",
              "claim_type": "unused_symbol", "symbol": "app.billing.invoice.legacy_fee"}))
        assert r["accepted"] and r["evidence"]["verified"], r; print("unused symbol -> verified")
        # 8 unused claim on a symbol that IS used -> rejected
        r = data(await c.call_tool("review_submit_finding", {**base_args, "file": "app/billing/invoice.py", "line_start": 1, "line_end": 1,
              "quote": "def total(items, tax_rate, currency):", "category": "design", "severity": "nit", "message": "total is unused, remove it.",
              "claim_type": "unused_symbol", "symbol": "app.billing.invoice.total"}))
        assert r["accepted"] is False, r; print("false unused claim ->", r["reason"][:70])

        pub = data(await c.call_tool("review_publish", {"repo_path": repo, "review_id": rid}))
        assert pub["decision"] == "request_changes" and pub["counts"]["blocking"] == 1, pub
        print("publish:", pub["decision"], pub["counts"], "| inline:", len(pub["inline_comments"]))
        # re-raise after publish -> suppressed
        r = data(await c.call_tool("review_submit_finding", {**base_args, "file": "app/billing/invoice.py", "line_start": 1, "line_end": 1,
              "quote": "def total(items, tax_rate, currency):", "category": "api_contract_break", "severity": "blocking",
              "message": "Same breaking change, raised again on a new push.", "claim_type": "breaks_callers", "symbol": "app.billing.invoice.total"}))
        assert r["accepted"] is False and r.get("suppressed"), r; print("re-raise ->", r["reason"])

        # docs-only PR -> light, no work
        sh(repo, "git", "checkout", "-q", "docs-only")
        br2 = data(await c.call_tool("review_get_blast_radius", {"repo_path": repo, "base": "main", "head": "docs-only"}))
        assert br2["mode"] == "light", br2; print("docs-only mode:", br2["mode"])
        # dirty tree / wrong checkout errors
        r = await c.call_tool("review_get_blast_radius", {"repo_path": repo, "base": "main", "head": "feature"})
        assert r.is_error and "checkout" in r.content[0].text, r.content; print("wrong checkout ->", r.content[0].text[:80])
        sh(repo, "git", "checkout", "-q", "feature")
        # ref injection
        r = await c.call_tool("review_get_blast_radius", {"repo_path": repo, "base": "--output=/tmp/x", "head": "feature"})
        assert r.is_error, r.content; print("bad ref ->", r.content[0].text[:60])
        mc = data(await c.call_tool("review_get_module_context", {"repo_path": repo, "module": "app/billing"}))
        assert "app/orders" in mc["depended_on_by"] and "@billing-team" in mc["owners"], mc
        print("module ctx: depended_on_by", mc["depended_on_by"], "owners", mc["owners"])
        # incremental index: nothing changed -> nothing re-parsed
        ix = data(await c.call_tool("review_index_repo", {"repo_path": repo}))
        assert ix["parsed"] == 2 and ix["unchanged"] == 6, ix; print("after branch switch, only changed files re-parsed:", ix)
        ix = data(await c.call_tool("review_index_repo", {"repo_path": repo}))
        assert ix["parsed"] == 0 and ix["unchanged"] == ix["files_total"], ix; print("second reindex, nothing to do:", ix)
        st = data(await c.call_tool("review_index_status", {"repo_path": repo}))
        assert st["up_to_date"] and st["stale_count"] == 0, st; print("status: up_to_date, modules:", [m["module"] for m in st["modules"]])
    print("\nALL E2E CHECKS PASSED")

asyncio.run(main())
