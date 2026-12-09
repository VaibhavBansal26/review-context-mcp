"""Run the repo's own test / lint / security tools and turn their output into verified evidence.

Why this exists: a model's opinion can never justify blocking a merge, but a tool the maintainers chose, run by this
server on the reviewed commit, can. Three rules keep that safe and quiet:

* Commands come only from `.review/policy.toml` on the BASE branch (trusted, already merged) and only run when the
  operator sets REVIEW_CONTEXT_ALLOW_CHECKS=1 on the server. Running tests executes the PR's code, so this is opt-in.
* Tool findings become comments only on lines the PR changed. Pre-existing warnings are counted, never posted.
* Infrastructure trouble (tool missing, timeout, unparseable output) is reported as inconclusive and NEVER blocks.
"""
from __future__ import annotations

import json
import os
import subprocess
import xml.etree.ElementTree as ET
from pathlib import Path

from .repo import Policy, ReviewError, git
from .store import Store

ALLOW_ENV = "REVIEW_CONTEXT_ALLOW_CHECKS"
SAFE_ENV = ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "VIRTUAL_ENV", "USER", "PYTHONPATH", "NODE_PATH")
TAIL = 1500
CAP = 20

# parsed item: (file, line_start, line_end, rule, message, level) with level in error|warning|note
Item = tuple[str, int, int, str, str, str]


def allowed() -> bool:
    return os.environ.get(ALLOW_ENV, "").strip() == "1"


def check_env(extra: list[str]) -> dict[str, str]:
    """A minimal environment: no tokens or cloud credentials leak into code under review unless the policy names them."""
    return {k: os.environ[k] for k in (*SAFE_ENV, *extra) if k in os.environ}


def _rel(repo: Path, p: str) -> str:
    p = p[7:] if p.startswith("file://") else p
    try:
        return str(Path(p).resolve().relative_to(repo.resolve())) if os.path.isabs(p) else os.path.normpath(p)
    except ValueError:
        return p


# ---- parsers -----------------------------------------------------------------------

def parse_ruff(repo: Path, text: str) -> list[Item]:
    out = []
    for r in json.loads(text or "[]"):
        loc, end = r.get("location") or {}, r.get("end_location") or {}
        row = int(loc.get("row") or 1)
        out.append((_rel(repo, r["filename"]), row, max(row, int(end.get("row") or row)), r.get("code") or "ruff", r.get("message", ""), "error"))
    return out


def parse_eslint(repo: Path, text: str) -> list[Item]:
    out = []
    for f in json.loads(text or "[]"):
        for m in f.get("messages", []):
            row = int(m.get("line") or 1)
            out.append((_rel(repo, f["filePath"]), row, max(row, int(m.get("endLine") or row)), m.get("ruleId") or "eslint",
                        m.get("message", ""), "error" if m.get("severity") == 2 else "warning"))
    return out


def parse_sarif(repo: Path, text: str) -> list[Item]:
    out = []
    for run in json.loads(text or "{}").get("runs", []):
        for r in run.get("results", []):
            for loc in (r.get("locations") or [])[:1]:
                ph = loc.get("physicalLocation") or {}
                uri = (ph.get("artifactLocation") or {}).get("uri")
                reg = ph.get("region") or {}
                if not uri:
                    continue
                s = int(reg.get("startLine") or 1)
                lvl = {"error": "error", "warning": "warning"}.get(r.get("level", "warning"), "note")
                out.append((_rel(repo, uri), s, max(s, int(reg.get("endLine") or s)), r.get("ruleId") or "rule",
                            ((r.get("message") or {}).get("text") or "").strip(), lvl))
    return out


def parse_junit(text: str) -> tuple[int, list[str]]:
    """Returns (tests_run, failing test names)."""
    root = ET.fromstring(text)
    cases = list(root.iter("testcase"))
    failed = [f"{c.get('classname', '')}::{c.get('name', '')}".strip(":") for c in cases if c.find("failure") is not None or c.find("error") is not None]
    return len(cases), failed


PARSERS = {"ruff": parse_ruff, "eslint": parse_eslint, "sarif": parse_sarif}


# ---- running -----------------------------------------------------------------------

def _tail(s: str) -> str:
    s = (s or "").strip()
    return s[-TAIL:]


def run_one(repo: Path, name: str, c: dict) -> dict:
    """Run one configured check. Returns {status, items?, failed_tests?, tail, ...}. Never raises for tool trouble."""
    out_file = None
    if c.get("output_file"):
        out_file = (repo / c["output_file"]).resolve()
        if repo.resolve() not in out_file.parents:
            return {"status": "error", "reason": "output_file must stay inside the repository"}
    try:
        p = subprocess.run(c["command"], cwd=repo, env=check_env(c["env"]), stdin=subprocess.DEVNULL,
                           capture_output=True, text=True, timeout=c["timeout"], check=False)
    except FileNotFoundError:
        return {"status": "unavailable", "reason": f"'{c['command'][0]}' is not installed on the machine running the review server"}
    except subprocess.TimeoutExpired:
        return {"status": "timeout", "reason": f"exceeded {c['timeout']}s"}
    except OSError as e:
        return {"status": "unavailable", "reason": str(e)}

    text = p.stdout
    if out_file is not None:
        try:
            text = out_file.read_text()
        except OSError:
            return {"status": "error", "reason": f"expected output_file '{c['output_file']}' was not produced", "tail": _tail(p.stderr or p.stdout)}
        finally:
            out_file.unlink(missing_ok=True)
    ok = p.returncode in c["ok_exit_codes"]
    parser = c["parser"]
    if parser == "exit_code":
        return {"status": "passed" if ok else "failed", "exit_code": p.returncode, "tail": "" if ok else _tail(p.stdout + "\n" + p.stderr)}
    if parser == "junit":
        try:
            n, failed = parse_junit(text)
        except ET.ParseError as e:
            return {"status": "error", "reason": f"unparseable junit output: {e}", "tail": _tail(p.stderr)}
        return {"status": "failed" if failed else "passed", "tests_run": n, "failed_tests": failed[:CAP], "failed_count": len(failed),
                "tail": _tail(p.stdout) if failed and not ok else ""}
    try:
        items = PARSERS[parser](repo, text)
    except (json.JSONDecodeError, KeyError, TypeError, ValueError) as e:
        return {"status": "error", "reason": f"unparseable {parser} output ({type(e).__name__}); exit code {p.returncode}", "tail": _tail(p.stderr or p.stdout)}
    return {"status": "findings" if items else "passed", "items": items, "exit_code": p.returncode}


def run_checks(repo: Path, store: Store, review_id: str, only: list[str] | None = None) -> dict:
    from .review import Graph, insert_finding, line_text, overlaps  # local import: review imports this module's helpers

    row = store.db.execute("SELECT * FROM reviews WHERE review_id=?", (review_id,)).fetchone()
    if not row:
        raise ReviewError(f"Unknown review_id '{review_id}' for this repo_path. Use the same repo_path as review_get_blast_radius.")
    data = json.loads(row["data"])
    pol = Policy(**data["policy"])
    if not pol.checks:
        return {"ran": [], "note": "The base branch's .review/policy.toml defines no [checks.*]. Nothing to run. "
                                   "Checks are read from the base branch only, so a PR cannot add its own."}
    if not allowed():
        return {"ran": [], "enabled": False, "available": sorted(pol.checks),
                "note": f"Checks are configured but disabled. Running them executes code from the reviewed commit, so the operator must "
                        f"opt in by starting the server with {ALLOW_ENV}=1, ideally on a sandboxed machine or in CI."}
    if git(repo, "rev-parse", "HEAD").strip() != data["head"]:
        raise ReviewError(f"The repo is not checked out at the reviewed commit {data['head'][:10]}. Check it out before running checks.")
    unknown = [n for n in (only or []) if n not in pol.checks]
    if unknown:
        raise ReviewError(f"Unknown check(s) {unknown}. Configured: {sorted(pol.checks)}")

    g = Graph(store)
    results: dict[str, dict] = data.get("checks", {})
    report = []
    for name, c in pol.checks.items():
        if only and name not in only:
            continue
        r = run_one(repo, name, c)
        blocking_ok = f"check:{name}" in pol.blocking
        entry = {"name": name, "kind": c["kind"], "status": r["status"], "blocking_eligible": blocking_ok}
        if r["status"] in ("error", "timeout", "unavailable"):
            entry.update(inconclusive=True, reason=r.get("reason"), tail=r.get("tail"),
                         note="Inconclusive: this never blocks the review.")
        elif "items" in r:
            anchored = ignored = 0
            category = {"security": "security", "test": "tests"}.get(c["kind"], "correctness")
            for file, ls, le, rule, msg, level in r["items"]:
                f = data["files"].get(file)
                if not f or not overlaps((ls, le), [tuple(t) for t in f["touch"]]):
                    ignored += 1  # outside the diff: pre-existing or out of scope, so never commented
                    continue
                text = line_text(repo, data["head"], file, ls, le)
                if not text:
                    ignored += 1
                    continue
                sev = "blocking" if (blocking_ok and level == "error") else ("nit" if level == "note" else "advisory")
                ev = {"claim_type": "tool_output", "verified": True, "kind": "check", "check": name, "rule": rule, "tool_level": level}
                res = insert_finding(store, g, review_id, file, ls, le, text, category, sev, f"[{name}:{rule}] {msg}".strip(),
                                     {"type": "tool_output", "symbol": None}, ev, fp_extra=f"{name}:{rule}")
                anchored += 1 if res else 0
            entry.update(reported_by_tool=len(r["items"]), on_changed_lines=anchored, ignored_not_in_diff=ignored)
            entry["status"] = "findings" if anchored else "passed"
        else:
            entry.update({k: v for k, v in r.items() if k in ("exit_code", "tests_run", "failed_tests", "failed_count", "tail")})
        results[name] = {k: v for k, v in entry.items() if k != "name"}
        report.append(entry)
    data["checks"] = results
    store.db.execute("UPDATE reviews SET data=? WHERE review_id=?", (json.dumps(data), review_id))
    store.db.commit()
    return {"ran": report, "next": "Call review_publish. Tool findings on changed lines are already accepted; a failed check listed as "
                                    "blocking_eligible makes the decision request_changes."}


def blocking_failures(data: dict, pol: Policy) -> list[dict]:
    """Review-level check results that justify request_changes: a failed test/exit-code check named in rules.blocking."""
    return [{"name": n, **c} for n, c in (data.get("checks") or {}).items()
            if c.get("status") == "failed" and f"check:{n}" in pol.blocking]
