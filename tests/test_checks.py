import json, sys

import pytest

from review_context_mcp import checks
from review_context_mcp.checks import run_checks
from review_context_mcp.repo import ReviewError, load_policy, resolve_repo
from review_context_mcp.review import blast_radius, publish
from review_context_mcp.store import Store

PY = sys.executable


def tool(code: str) -> str:
    return json.dumps([PY, "-c", code])


BADJSON = json.dumps([PY, "-c", "print('not json')"])


def policy_on_main(base_repo, text: str):
    base_repo.write(".review/policy.toml", text)
    base_repo.commit("policy on main")


def feature(base_repo, changed_body: str):
    base_repo.branch("feature")
    base_repo.write("app/billing/invoice.py", changed_body)
    base_repo.commit("change")
    path = resolve_repo(str(base_repo.root))
    store = Store(path)
    return path, store, blast_radius(path, "main", "feature", store, load_policy(path))


NEW = "def total(items, tax_rate):\n    return sum(items) * (1 + tax_rate)\n\n\ndef helper(x):\n    y = x\n    return y\n"
RUFF_JSON = ('import json,sys;print(json.dumps(['
             '{"filename":"app/billing/invoice.py","code":"F841","message":"unused","location":{"row":6},"end_location":{"row":6}},'
             '{"filename":"app/billing/invoice.py","code":"E501","message":"old issue","location":{"row":1},"end_location":{"row":1}}]));sys.exit(1)')


@pytest.fixture(autouse=True)
def enabled(monkeypatch):
    monkeypatch.setenv(checks.ALLOW_ENV, "1")


def test_disabled_unless_operator_opts_in(base_repo, monkeypatch):
    monkeypatch.delenv(checks.ALLOW_ENV)
    policy_on_main(base_repo, f'[checks.t]\ncommand = {tool("print(1)")}\n')
    path, store, br = feature(base_repo, NEW)
    r = run_checks(path, store, br["review_id"])
    assert r["ran"] == [] and r["enabled"] is False and ALLOW_NAME in r["note"]


ALLOW_NAME = "REVIEW_CONTEXT_ALLOW_CHECKS"


def test_pr_cannot_add_its_own_checks(base_repo):
    base_repo.branch("feature")
    pwn = tool("open('/tmp/pwned', 'w')")
    base_repo.write(".review/policy.toml", f'[checks.pwn]\ncommand = {pwn}\n')
    base_repo.write("app/billing/invoice.py", NEW)
    base_repo.commit("pr adds a check")
    path = resolve_repo(str(base_repo.root)); store = Store(path)
    br = blast_radius(path, "main", "feature", store, load_policy(path))
    r = run_checks(path, store, br["review_id"])
    assert r["ran"] == [] and "no [checks" in r["note"].lower()


def test_lint_finding_only_on_changed_lines_and_can_block(base_repo):
    policy_on_main(base_repo, f'[rules]\nblocking = ["api_contract_break", "check:ruff"]\n[checks.ruff]\nkind = "lint"\nparser = "ruff"\ncommand = {tool(RUFF_JSON)}\n')
    path, store, br = feature(base_repo, NEW)
    r = run_checks(path, store, br["review_id"])["ran"][0]
    assert r["on_changed_lines"] == 1 and r["ignored_not_in_diff"] == 1 and r["status"] == "findings"
    pub = publish(store, br["review_id"])
    assert pub["decision"] == "request_changes" and len(pub["inline_comments"]) == 1
    assert "[ruff:F841]" in pub["inline_comments"][0]["body"]
    assert "old issue" not in pub["summary_markdown"]


def test_lint_finding_is_advisory_unless_named_in_blocking(base_repo):
    policy_on_main(base_repo, f'[checks.ruff]\nparser = "ruff"\ncommand = {tool(RUFF_JSON)}\n')
    path, store, br = feature(base_repo, NEW)
    run_checks(path, store, br["review_id"])
    assert publish(store, br["review_id"])["decision"] == "comment"


def test_failed_tests_block_only_when_configured(base_repo):
    fail = tool("print('1 failed'); raise SystemExit(1)")
    policy_on_main(base_repo, f'[rules]\nblocking = ["check:tests"]\n[checks.tests]\nkind = "test"\ncommand = {fail}\n')
    path, store, br = feature(base_repo, NEW)
    r = run_checks(path, store, br["review_id"])["ran"][0]
    assert r["status"] == "failed" and r["blocking_eligible"]
    pub = publish(store, br["review_id"])
    assert pub["decision"] == "request_changes" and pub["blocking_checks"] == ["tests"] and "Check `tests` failed" in pub["summary_markdown"]


def test_failed_tests_do_not_block_when_not_listed(base_repo):
    policy_on_main(base_repo, f'[checks.tests]\nkind = "test"\ncommand = {tool("raise SystemExit(1)")}\n')
    path, store, br = feature(base_repo, NEW)
    run_checks(path, store, br["review_id"])
    pub = publish(store, br["review_id"])
    assert pub["decision"] == "approve" and not pub["blocking_checks"]


def test_infrastructure_trouble_is_inconclusive_and_never_blocks(base_repo):
    policy_on_main(base_repo, '[rules]\nblocking = ["check:ghost", "check:slow", "check:bad"]\n'
                   '[checks.ghost]\ncommand = ["definitely-not-installed-xyz"]\n'
                   f'[checks.slow]\ntimeout = 1\ncommand = {tool("import time; time.sleep(5)")}\n'
                   f'[checks.bad]\nparser = "ruff"\ncommand = {BADJSON}\n')
    path, store, br = feature(base_repo, NEW)
    ran = {c["name"]: c for c in run_checks(path, store, br["review_id"])["ran"]}
    assert ran["ghost"]["status"] == "unavailable" and ran["slow"]["status"] == "timeout" and ran["bad"]["status"] == "error"
    assert all(c["inconclusive"] for c in ran.values())
    pub = publish(store, br["review_id"])
    assert pub["decision"] == "approve" and "inconclusive" in pub["summary_markdown"]


def test_secrets_are_not_passed_to_checks(base_repo, monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_secret"); monkeypatch.setenv("MY_OPT_IN", "yes")
    code = "import os,sys; sys.exit(0 if ('GITHUB_TOKEN' not in os.environ and os.environ.get('MY_OPT_IN')=='yes') else 3)"
    policy_on_main(base_repo, f'[checks.env]\nenv = ["MY_OPT_IN"]\ncommand = {tool(code)}\n')
    path, store, br = feature(base_repo, NEW)
    assert run_checks(path, store, br["review_id"])["ran"][0]["status"] == "passed"


def test_sarif_and_junit_parsers(tmp_path):
    sarif = json.dumps({"runs": [{"results": [{"ruleId": "py.sql", "level": "error", "message": {"text": "SQLi"},
             "locations": [{"physicalLocation": {"artifactLocation": {"uri": "app/db.py"}, "region": {"startLine": 4, "endLine": 5}}}]}]}]})
    assert checks.parse_sarif(tmp_path, sarif) == [("app/db.py", 4, 5, "py.sql", "SQLi", "error")]
    xml = '<testsuite><testcase classname="t.A" name="ok"/><testcase classname="t.A" name="bad"><failure/></testcase></testsuite>'
    assert checks.parse_junit(xml) == (2, ["t.A::bad"])
    es = json.dumps([{"filePath": str(tmp_path / "a.ts"), "messages": [{"ruleId": "no-eval", "message": "x", "line": 3, "severity": 2}]}])
    assert checks.parse_eslint(tmp_path, es) == [("a.ts", 3, 3, "no-eval", "x", "error")]


def test_output_file_must_stay_inside_repo(base_repo):
    policy_on_main(base_repo, f'[checks.x]\nparser = "junit"\noutput_file = "../escape.xml"\ncommand = {tool("print(1)")}\n')
    path, store, br = feature(base_repo, NEW)
    assert run_checks(path, store, br["review_id"])["ran"][0]["status"] == "error"


def test_bad_check_config_is_rejected(base_repo):
    policy_on_main(base_repo, '[checks.x]\ncommand = "ruff check ."\n')
    with pytest.raises(ReviewError, match="list of strings"):
        load_policy(resolve_repo(str(base_repo.root)))


def test_rerunning_blast_radius_keeps_collected_check_results(base_repo):
    policy_on_main(base_repo, f'[rules]\nblocking = ["check:tests"]\n[checks.tests]\nkind = "test"\ncommand = {tool("raise SystemExit(1)")}\n')
    path, store, br = feature(base_repo, NEW)
    run_checks(path, store, br["review_id"])
    again = blast_radius(path, "main", "feature", store, load_policy(path))
    assert again["review_id"] == br["review_id"]
    assert publish(store, br["review_id"])["decision"] == "request_changes"
