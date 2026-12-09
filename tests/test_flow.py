import json
import pytest
from review_context_mcp import review
from review_context_mcp.repo import ReviewError, load_policy, resolve_repo
from review_context_mcp.review import blast_radius, publish, submit_finding, dismiss
from review_context_mcp.store import Store


def finding(rid, **kw):
    base = dict(review_id=rid, file="app/billing/invoice.py", line_start=1, line_end=1, quote="def total(items, tax_rate, currency):",
                category="api_contract_break", severity="blocking", message="This breaks callers, fix it please.", claim_type="opinion", symbol=None)
    base.update(kw)
    return base


def sig_change(repo):
    repo.branch("feature")
    repo.write("app/billing/invoice.py", "def total(items, tax_rate, currency):\n    return sum(items) * (1 + tax_rate)\n\n\ndef helper(x):\n    return x\n")
    repo.commit("sig")


def test_signature_change_reports_untouched_callers_and_tests(base_repo, ctx):
    sig_change(base_repo)
    path, store, pol, br = ctx()
    assert br["mode"] == "full"
    api = br["api_changes"][0]
    assert api["symbol"] == "app.billing.invoice.total" and api["change"] == "signature_changed"
    assert {c["file"] for c in api["callers"]} == {"app/orders/checkout.py", "tests/test_invoice.py"}
    assert "tests/test_invoice.py" in br["tests_referencing_changes"]
    assert br["impacted_modules"]["dependents"].keys() >= {"app/orders", "tests"}


def test_function_rename_is_a_removal_with_callers(base_repo, ctx):
    base_repo.branch("feature")
    base_repo.write("app/billing/invoice.py", "def total_amount(items, tax_rate):\n    return sum(items) * (1 + tax_rate)\n\n\ndef helper(x):\n    return x\n")
    base_repo.commit()
    _, _, _, br = ctx()
    api = {a["symbol"]: a for a in br["api_changes"]}
    assert api["app.billing.invoice.total"]["change"] == "removed" and api["app.billing.invoice.total"]["untouched_callers"] >= 2


def test_deleting_a_module_reports_removed_symbols(base_repo, ctx):
    base_repo.branch("feature")
    base_repo.git("rm", "-q", "app/billing/invoice.py")
    base_repo.commit()
    _, _, _, br = ctx()
    api = {a["symbol"]: a["change"] for a in br["api_changes"]}
    assert api == {"app.billing.invoice.total": "removed", "app.billing.invoice.helper": "removed"}


def test_file_rename_changes_qualnames(base_repo, ctx):
    base_repo.branch("feature")
    base_repo.git("mv", "app/billing/invoice.py", "app/billing/billing_core.py")
    base_repo.commit()
    _, _, _, br = ctx()
    assert {a["symbol"] for a in br["api_changes"]} == {"app.billing.invoice.total", "app.billing.invoice.helper"}


def test_private_only_small_change_is_light(base_repo, ctx):
    base_repo.write("app/billing/invoice.py", "def total(items, tax_rate):\n    return sum(items) * (1 + tax_rate)\n\n\ndef helper(x):\n    return x\n\n\ndef _priv():\n    return 1\n")
    base_repo.commit("add private on main")
    base_repo.branch("feature")
    base_repo.write("app/billing/invoice.py", "def total(items, tax_rate):\n    return sum(items) * (1 + tax_rate)\n\n\ndef helper(x):\n    return x\n\n\ndef _priv():\n    return 2\n")
    base_repo.commit()
    _, _, _, br = ctx()
    assert br["mode"] == "light" and not br["api_changes"]


def test_large_body_change_is_full_when_callers_exist(base_repo, ctx):
    base_repo.branch("feature")
    base_repo.write("app/billing/invoice.py", "def total(items, tax_rate):\n    return sum(items) * (1 + tax_rate) + 1\n\n\ndef helper(x):\n    return x\n")
    base_repo.commit()
    _, _, _, br = ctx()
    assert br["mode"] == "full" and br["modified_symbols"][0]["symbol"] == "app.billing.invoice.total"


def test_empty_diff_and_out_of_scope_only_are_skip(base_repo, ctx):
    base_repo.branch("feature")
    _, _, _, br = ctx()
    assert br["mode"] == "skip"
    base_repo.write("app/migrations/0001.py", "x = 1\n")
    base_repo.commit()
    _, _, _, br = ctx()
    assert br["mode"] == "skip" and br["out_of_scope_files"] == ["app/migrations/0001.py"]


def test_docs_only_small_is_light(base_repo, ctx):
    base_repo.branch("feature")
    base_repo.write("docs/readme.md", "# docs\nmore\n")
    base_repo.commit()
    assert ctx()[3]["mode"] == "light"


def test_wrong_checkout_dirty_tree_and_bad_ref_errors(base_repo):
    sig_change(base_repo)
    path = resolve_repo(str(base_repo.root))
    store, pol = Store(path), load_policy(path)
    base_repo.git("checkout", "-q", "main")
    with pytest.raises(ReviewError, match="git checkout feature"):
        blast_radius(path, "main", "feature", store, pol)
    base_repo.git("checkout", "-q", "feature")
    (base_repo.root / "app/billing/invoice.py").write_text("changed = 1\n")
    with pytest.raises(ReviewError, match="uncommitted"):
        blast_radius(path, "main", "feature", store, pol)
    base_repo.git("checkout", "--", ".")
    with pytest.raises(ReviewError, match="Cannot resolve|Invalid"):
        blast_radius(path, "nope", "feature", store, pol)
    with pytest.raises(ReviewError, match="Invalid git ref"):
        blast_radius(path, "--output=x", "feature", store, pol)


def test_untracked_file_does_not_block_review(base_repo, ctx):
    sig_change(base_repo)
    (base_repo.root / "scratch.txt").write_text("x")
    assert ctx()[3]["mode"] == "full"


def test_finding_checks(base_repo, ctx):
    sig_change(base_repo)
    path, store, pol, br = ctx()
    rid = br["review_id"]
    ok = submit_finding(path, store, finding(rid, claim_type="breaks_callers", symbol="app.billing.invoice.total"))
    assert ok["accepted"] and ok["severity"] == "blocking" and ok["evidence"]["kind"] == "call_graph"
    # whitespace-insensitive quote
    assert submit_finding(path, store, finding(rid, quote="def  total(items,   tax_rate, currency):", category="design", severity="advisory"))["accepted"]
    # bad cases
    assert not submit_finding(path, store, finding(rid, line_end=0))["accepted"]
    assert not submit_finding(path, store, finding(rid, quote="short"))["accepted"]
    assert not submit_finding(path, store, finding(rid, line_start=1, line_end=99))["accepted"]
    r = submit_finding(path, store, finding(rid, file="nope.py"))
    assert not r["accepted"] and "app/billing/invoice.py" in r["how_to_fix"]
    r = submit_finding(path, store, finding(rid, quote="def total(items, tax_rate, wrong):"))
    assert not r["accepted"] and "def total(items, tax_rate, currency)" in r["how_to_fix"]  # tells the model the real text
    with pytest.raises(ReviewError, match="Unknown review_id"):
        submit_finding(path, store, finding("deadbeef0000"))


def test_blocking_needs_verification_and_policy_category(base_repo, ctx):
    sig_change(base_repo)
    path, store, pol, br = ctx()
    rid = br["review_id"]
    r = submit_finding(path, store, finding(rid, claim_type="opinion"))
    assert r["accepted"] and r["severity"] == "advisory" and "not verified" in r["downgraded_reason"]
    r = submit_finding(path, store, finding(rid, category="design", claim_type="breaks_callers", symbol="app.billing.invoice.total", message="Verified but wrong category here."))
    assert r["severity"] == "advisory" and "not blocking-eligible" in r["downgraded_reason"]


def test_custom_policy_can_make_other_category_blocking(base_repo):
    sig_change(base_repo)
    base_repo.git("checkout", "-q", "main")
    base_repo.write(".review/policy.toml", '[rules]\nblocking = ["api_contract_break", "design"]\nmax_inline_comments = 1\n')
    base_repo.commit("policy")
    base_repo.git("checkout", "-q", "feature")
    from review_context_mcp.repo import load_policy as lp
    path = resolve_repo(str(base_repo.root)); store = Store(path); pol = lp(path)
    br = blast_radius(path, "main", "feature", store, pol)
    r = submit_finding(path, store, finding(br["review_id"], category="design", claim_type="breaks_callers", symbol="app.billing.invoice.total"))
    assert r["severity"] == "blocking"


def test_unused_symbol_claim_edge_cases(base_repo, ctx):
    base_repo.branch("feature")
    base_repo.write("app/billing/invoice.py", "import functools\n\n\ndef total(items, tax_rate):\n    return sum(items) * (1 + tax_rate)\n\n\ndef helper(x):\n    return x\n\n\ndef orphan(x):\n    return x\n\n\n@functools.lru_cache\ndef registered(x):\n    return x\n")
    base_repo.commit()
    path, store, pol, br = ctx()
    rid = br["review_id"]
    f = lambda sym, q, ln: submit_finding(path, store, finding(rid, line_start=ln, line_end=ln, quote=q, category="design", severity="nit", claim_type="unused_symbol", symbol=sym, message="Looks unused, consider deleting."))
    assert f("app.billing.invoice.orphan", "def orphan(x):", 12)["accepted"]
    assert not f("app.billing.invoice.registered", "def registered(x):", 17)["accepted"]  # decorated => may be registered
    assert not f("app.nothing.here", "def orphan(x):", 12)["accepted"]


def test_non_python_file_findings_are_allowed_as_opinions(base_repo, ctx):
    base_repo.branch("feature")
    base_repo.write("config/settings.toml", "debug = true\nsecret_key = 'abc123'\n")
    base_repo.commit()
    path, store, pol, br = ctx()
    r = submit_finding(path, store, finding(br["review_id"], file="config/settings.toml", line_start=2, line_end=2, quote="secret_key = 'abc123'",
                                            category="security", severity="blocking", message="Hardcoded secret in committed config."))
    assert r["accepted"] and r["severity"] == "advisory"  # unverifiable => never blocks


def test_finding_on_deleted_file_is_rejected(base_repo, ctx):
    base_repo.branch("feature")
    base_repo.git("rm", "-q", "app/billing/invoice.py")
    base_repo.commit()
    path, store, pol, br = ctx()
    assert not submit_finding(path, store, finding(br["review_id"], quote="def total(items, tax_rate):"))["accepted"]


def test_dismiss_suppresses_and_unknown_fingerprint_errors(base_repo, ctx):
    sig_change(base_repo)
    path, store, pol, br = ctx()
    r = submit_finding(path, store, finding(br["review_id"], claim_type="breaks_callers", symbol="app.billing.invoice.total"))
    dismiss(store, r["fingerprint"], "intentional, see ADR")
    again = submit_finding(path, store, finding(br["review_id"], claim_type="breaks_callers", symbol="app.billing.invoice.total"))
    assert again["suppressed"]
    with pytest.raises(ReviewError):
        dismiss(store, "nope", "x")


def test_fingerprint_survives_line_shift_across_pushes(base_repo, ctx):
    sig_change(base_repo)
    path, store, pol, br = ctx()
    r1 = submit_finding(path, store, finding(br["review_id"], claim_type="breaks_callers", symbol="app.billing.invoice.total"))
    publish(store, br["review_id"])
    # new push: add a comment line above, shifting the def down by one
    base_repo.write("app/billing/invoice.py", "# note\ndef total(items, tax_rate, currency):\n    return sum(items) * (1 + tax_rate)\n\n\ndef helper(x):\n    return x\n")
    base_repo.commit("push 2")
    path, store, pol, br2 = ctx()
    assert br2["review_id"] != br["review_id"]
    r2 = submit_finding(path, store, finding(br2["review_id"], line_start=2, line_end=2, claim_type="breaks_callers", symbol="app.billing.invoice.total"))
    assert r2.get("suppressed") and r2["fingerprint"] == r1["fingerprint"]


def test_publish_caps_inline_and_is_idempotent(base_repo, ctx):
    base_repo.branch("feature")
    body = "def total(items, tax_rate):\n    return 1\n\n\n" + "".join(f"def extra{i}(x):\n    return x + {i}\n\n\n" for i in range(5))
    base_repo.write("app/billing/invoice.py", body + "def helper(x):\n    return x\n")
    base_repo.commit()
    base_repo.git("checkout", "-q", "main")
    base_repo.write(".review/policy.toml", "[rules]\nmax_inline_comments = 2\n")
    base_repo.commit("pol")
    base_repo.git("checkout", "-q", "feature")
    path, store, pol, br = ctx()
    rid = br["review_id"]
    lines = (path / "app/billing/invoice.py").read_text().splitlines()
    for i in range(5):
        ln = next(n for n, l in enumerate(lines, 1) if l.startswith(f"def extra{i}("))
        assert submit_finding(path, store, finding(rid, line_start=ln + 1, line_end=ln + 1, quote=f"return x + {i}", category="design", severity="advisory", message=f"Suggestion number {i} for this."))["accepted"]
    pub = publish(store, rid)
    assert pub["decision"] == "comment" and len(pub["inline_comments"]) == 2 and pub["summary_markdown"].count("- `app/billing/invoice.py") == 3
    pub2 = publish(store, rid)
    assert pub2["inline_comments"] == [] and pub2["decision"] == "comment" and pub2["counts"]["new_this_publish"] == 0


def test_publish_no_findings_approves(base_repo, ctx):
    base_repo.branch("feature")
    base_repo.write("docs/readme.md", "# docs\nx\n")
    base_repo.commit()
    path, store, pol, br = ctx()
    pub = publish(store, br["review_id"])
    assert pub["decision"] == "approve" and "No issues found" in pub["summary_markdown"]


def test_nits_are_collapsed_not_inline(base_repo, ctx):
    sig_change(base_repo)
    path, store, pol, br = ctx()
    submit_finding(path, store, finding(br["review_id"], severity="nit", category="readability", message="Rename currency to ccy maybe."))
    pub = publish(store, br["review_id"])
    assert pub["inline_comments"] == [] and "<details>" in pub["summary_markdown"]


def test_policy_scope_include_restricts_files(base_repo):
    base_repo.write(".review/policy.toml", '[scope]\ninclude = ["app/orders/**"]\n')
    base_repo.commit("pol")
    sig_change(base_repo)
    path = resolve_repo(str(base_repo.root)); store = Store(path)
    br = blast_radius(path, "main", "feature", store, load_policy(path))
    assert br["mode"] == "skip" and "app/billing/invoice.py" in br["out_of_scope_files"]


def test_invalid_policy_file_gives_clear_error(base_repo):
    base_repo.write(".review/policy.toml", "[rules\nbroken")
    base_repo.commit("bad")
    with pytest.raises(ReviewError, match="policy.toml is invalid"):
        load_policy(resolve_repo(str(base_repo.root)))


def test_syntax_error_in_changed_file_is_reported_not_fatal(base_repo, ctx):
    base_repo.branch("feature")
    base_repo.write("app/billing/invoice.py", "def total(:\n")
    base_repo.commit()
    _, _, _, br = ctx()
    assert br["parse_errors_in_changed_files"] == ["app/billing"] and br["index"]["parse_errors"] == 1


def test_concurrent_reviews_on_same_repo_do_not_lock_or_corrupt(base_repo, ctx):
    import threading
    sig_change(base_repo)
    path, store, pol, br = ctx()
    store.close()
    errors, results = [], []

    def worker(i):
        try:
            s = Store(path)
            try:
                results.append(submit_finding(path, s, finding(br["review_id"], category="design", severity="advisory",
                                                                 message=f"Concurrent suggestion number {i} here.", quote="def total(items, tax_rate, currency):" if i % 2 else "def  total(items, tax_rate, currency):")))
                from review_context_mcp.repo import index_repo
                index_repo(path, s, pol)
            finally:
                s.close()
        except Exception as e:  # noqa: BLE001
            errors.append(repr(e))

    ts = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    [t.start() for t in ts]; [t.join() for t in ts]
    assert not errors, errors
    assert all(r["accepted"] for r in results)
    s = Store(path)
    assert s.db.execute("SELECT COUNT(*) FROM findings").fetchone()[0] == 1  # same fingerprint => deduped, not duplicated
