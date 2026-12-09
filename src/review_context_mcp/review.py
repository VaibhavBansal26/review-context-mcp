"""Blast radius, finding verification and publishing."""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass

from .checks import blocking_failures
from .tickets import missing_required_ticket, requirement_gaps
from .parser import TS_EXTS, parse_source
from .repo import (Policy, ReviewError, git, index_repo, load_codeowners, load_policy, matches, owners_of, rev)
from .store import Store

_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
CAP = 20
SRC_EXTS = (".py", *TS_EXTS)


# ---- graph over the stored index -------------------------------------------

class Graph:
    def __init__(self, store: Store):
        db = store.db
        self.files = {r["path"]: r for r in db.execute("SELECT * FROM files")}
        self.sym_by_q: dict[str, list] = {}
        self.syms_by_file: dict[str, list] = {}
        for r in db.execute("SELECT * FROM symbols"):
            self.sym_by_q.setdefault(r["qualname"], []).append(r)
            self.syms_by_file.setdefault(r["file"], []).append(r)
        self.file_by_dotted = {r["dotted"]: r["path"] for r in self.files.values() if r["dotted"]}
        self.refs_by_target: dict[str, list] = {}
        self.refs_by_file: dict[str, list] = {}
        for r in db.execute("SELECT * FROM refs"):
            self.refs_by_target.setdefault(r["target"], []).append(r)
            self.refs_by_file.setdefault(r["src_file"], []).append(r)

    def target_file(self, target: str) -> str | None:
        t = target
        while t:
            if t in self.sym_by_q:
                return self.sym_by_q[t][0]["file"]
            if t in self.file_by_dotted:
                return self.file_by_dotted[t]
            t = t.rpartition(".")[0]
        return None

    def module(self, path: str) -> str:
        f = self.files.get(path)
        return f["module"] if f else "?"


# ---- diff parsing -----------------------------------------------------------

@dataclass
class FileDiff:
    path: str
    old_path: str | None
    status: str
    touch: list[tuple[int, int]]
    added: int = 0
    deleted: int = 0


def parse_diff(text: str) -> dict[str, FileDiff]:
    out: dict[str, FileDiff] = {}
    cur: FileDiff | None = None
    for line in text.splitlines():
        if line.startswith("diff --git "):
            m = re.match(r"^diff --git a/(.*) b/(.*)$", line)
            if not m:
                cur = None
                continue
            old, new = m.group(1), m.group(2)
            cur = FileDiff(new, old if old != new else None, "modified", [])
            out[new] = cur
        elif cur is None:
            continue
        elif line.startswith("new file mode"):
            cur.status = "added"
        elif line.startswith("deleted file mode"):
            cur.status = "deleted"
        elif line.startswith("rename from "):
            cur.old_path, cur.status = line[12:], "renamed"
        elif line.startswith("--- "):
            if line.startswith("--- /dev/null"):
                cur.status = "added"
        elif line.startswith("+++ "):
            if line.startswith("+++ /dev/null"):
                cur.status = "deleted"
        else:
            m = _HUNK.match(line)
            if m:
                start = int(m.group(3))
                count = 1 if m.group(4) is None else int(m.group(4))
                oldc = 1 if m.group(2) is None else int(m.group(2))
                cur.added += count
                cur.deleted += oldc
                cur.touch.append((start, start + count - 1) if count > 0 else (max(start, 1), max(start, 1)))
    return out


def overlaps(a: tuple[int, int], ranges: list[tuple[int, int]]) -> bool:
    return any(a[0] <= hi and lo <= a[1] for lo, hi in ranges)


# ---- blast radius -----------------------------------------------------------

def blast_radius(repo, base: str, head: str, store: Store, pol: Policy) -> dict:
    base_sha, head_sha = rev(repo, base), rev(repo, head)
    cur = git(repo, "rev-parse", "HEAD").strip()
    if cur != head_sha:
        raise ReviewError(
            f"The repo is checked out at {cur[:10]}, not at head {head_sha[:10]}. Run `git checkout {head}` first: "
            "the index must describe the code as it will exist after the change, or caller analysis would be wrong.")
    if git(repo, "status", "--porcelain", "--untracked-files=no").strip():
        raise ReviewError("The working tree has uncommitted changes to tracked files. Commit or stash them so the index matches the reviewed commit.")
    mb = git(repo, "merge-base", base_sha, head_sha).strip() or base_sha
    # Rules come from the base branch tip (already merged, so trusted), never from the PR under review: otherwise a
    # PR could widen its own ignore globs, drop blocking categories or inject check commands.
    pol = load_policy(repo, base_sha)

    stats = index_repo(repo, store, pol)
    g = Graph(store)
    diffs = parse_diff(git(repo, "diff", "--unified=0", "--no-color", "--no-ext-diff", "--find-renames", mb, head_sha, "--"))

    in_scope = {p: d for p, d in diffs.items() if pol.in_scope(d.old_path if d.status == "deleted" and d.old_path else p)}
    out_of_scope = sorted(set(diffs) - set(in_scope))
    total_lines = sum(d.added + d.deleted for d in in_scope.values())

    api_changes: dict[str, dict] = {}
    modified: list[dict] = []
    for path, d in in_scope.items():
        if not (path.endswith(SRC_EXTS) or (d.old_path or "").endswith(SRC_EXTS)):
            continue
        base_syms = {}
        old = d.old_path or path
        if d.status != "added":
            src = git(repo, "show", f"{mb}:{old}", check=False)
            if src:
                base_syms = {s.qualname: s for s in parse_source(src, old).symbols}
        for q, bs in base_syms.items():
            if not bs.public:
                continue
            hs = g.sym_by_q.get(q)
            if not hs:
                kind = "removed"
            elif hs[0]["signature"] != bs.signature and hs[0]["kind"] == bs.kind:
                kind = "signature_changed"
            else:
                continue
            callers = [r for r in g.refs_by_target.get(q, [])]
            untouched = [r for r in callers if not (r["src_file"] in diffs and overlaps((r["line"], r["line"]), diffs[r["src_file"]].touch))]
            api_changes[q] = {
                "change": kind, "file": old, "old_signature": bs.signature,
                "new_signature": hs[0]["signature"] if hs else None,
                "callers_total": len(callers), "untouched_callers": len(untouched),
                "callers": [{"file": r["src_file"], "line": r["line"], "kind": r["kind"], "module": g.module(r["src_file"]),
                             "touched_in_pr": r not in untouched} for r in callers[:CAP]],
            }
        for s in g.syms_by_file.get(path, []):
            if overlaps((s["line"], s["end_line"]), d.touch) and s["qualname"] not in api_changes:
                ext = [r for r in g.refs_by_target.get(s["qualname"], []) if r["src_file"] != path]
                if s["public"] or ext:
                    modified.append({"symbol": s["qualname"], "kind": s["kind"], "public": bool(s["public"]),
                                     "external_callers": len(ext), "caller_modules": sorted({g.module(r["src_file"]) for r in ext})[:CAP]})

    changed_modules = sorted({g.module(p) for p in in_scope if p in g.files})
    dependents: dict[str, int] = {}
    for info in api_changes.values():
        for c in info["callers"]:
            if c["module"] not in changed_modules:
                dependents[c["module"]] = dependents.get(c["module"], 0) + 1
    for m in modified:
        for cm in m["caller_modules"]:
            if cm not in changed_modules:
                dependents[cm] = dependents.get(cm, 0) + 1

    changed_py = {p for p in in_scope if p in g.files}
    tests = sorted({f for f, rs in g.refs_by_file.items() if g.files[f]["is_test"]
                    and any((tf := g.target_file(r["target"])) in changed_py for r in rs)})
    stale_modules = sorted({g.files[p]["module"] for p in in_scope if p in g.files and g.files[p]["error"]})

    # review mode: skip / light / full
    if not in_scope:
        mode, reason = "skip", "No changed files are in the review scope (see policy ignore globs)."
    elif all(matches(p, pol.auto_approve_paths) for p in in_scope) and total_lines <= pol.auto_approve_max_lines:
        mode, reason = "light", "Only low-risk paths changed (policy auto_approve); approve unless something is obviously wrong."
    elif not api_changes and not modified and total_lines <= pol.light_max_lines:
        mode, reason = "light", f"Small change (<= {pol.light_max_lines} lines) that touches no public API and has no external callers."
    else:
        mode, reason = "full", "Public API or externally used code changed, or the change is large."

    rules = load_codeowners(repo)
    owner_counts: dict[str, int] = {}
    for p in in_scope:
        for o in owners_of(rules, p):
            owner_counts[o] = owner_counts.get(o, 0) + 1

    review_id = hashlib.sha1(f"{repo}|{mb}|{head_sha}".encode()).hexdigest()[:12]
    data = {
        "base": mb, "head": head_sha, "mode": mode,
        "files": {p: {"status": d.status, "old_path": d.old_path, "touch": d.touch} for p, d in in_scope.items()},
        "api_changes": {q: {k: v for k, v in i.items() if k != "callers"} for q, i in api_changes.items()},
        "policy": pol.as_dict(),
    }
    prev = store.db.execute("SELECT data FROM reviews WHERE review_id=?", (review_id,)).fetchone()
    if prev:  # same base+head re-analysed: keep check results and ticket coverage already collected
        old = json.loads(prev["data"])
        data.update({k: old[k] for k in ("checks", "requirements") if k in old})
    store.db.execute("INSERT INTO reviews(review_id,base,head,data) VALUES(?,?,?,?) ON CONFLICT(review_id) DO UPDATE SET data=excluded.data",
                     (review_id, mb, head_sha, json.dumps(data)))
    store.db.commit()
    return {
        "review_id": review_id, "mode": mode, "mode_reason": reason,
        "base": mb[:10], "head": head_sha[:10], "index": stats,
        "changed_files": [{"path": p, "status": d.status, "lines_changed": d.added + d.deleted, "ranges": d.touch[:CAP]} for p, d in list(in_scope.items())[:100]],
        "out_of_scope_files": out_of_scope[:CAP],
        "api_changes": [{"symbol": q, **i} for q, i in api_changes.items()][:CAP],
        "modified_symbols": modified[:CAP],
        "impacted_modules": {"changed": changed_modules, "dependents": dict(sorted(dependents.items(), key=lambda kv: -kv[1])[:CAP])},
        "tests_referencing_changes": tests[:CAP],
        "suggested_reviewers": [o for o, _ in sorted(owner_counts.items(), key=lambda kv: -kv[1])],
        "parse_errors_in_changed_files": stale_modules,
        "how_to_review": ("Read only the changed ranges and the impacted code above. Submit each issue with review_submit_finding; "
                          "every finding must quote the exact changed lines. Do not comment on out-of-scope files."),
    }


# ---- findings ----------------------------------------------------------------

_ws = re.compile(r"\s+")


def norm(s: str) -> str:
    return _ws.sub(" ", s).strip()


def _enclosing(g: Graph, file: str, line: int) -> str:
    best = None
    for s in g.syms_by_file.get(file, []):
        if s["line"] <= line <= s["end_line"] and (best is None or s["end_line"] - s["line"] < best["end_line"] - best["line"]):
            best = s
    return best["qualname"] if best else ""


def submit_finding(repo, store: Store, a: dict) -> dict:
    row = store.db.execute("SELECT * FROM reviews WHERE review_id=?", (a["review_id"],)).fetchone()
    if not row:
        raise ReviewError(f"Unknown review_id '{a['review_id']}' for this repo_path. Reviews are stored per repo_path: use the exact repo_path you passed to "
                          "review_get_blast_radius (for PR reviews that is the worktree_path from review_prepare_pr), or call review_get_blast_radius first.")
    data = json.loads(row["data"])
    pol = Policy(**data["policy"])
    file, ls, le = a["file"], a["line_start"], a["line_end"]

    def reject(reason: str, fix: str) -> dict:
        return {"accepted": False, "reason": reason, "how_to_fix": fix}

    if le < ls:
        return reject("line_end is before line_start.", "Set line_end >= line_start.")
    if file not in data["files"]:
        return reject(f"'{file}' is not a changed, in-scope file of this review.",
                      f"Comment only on: {sorted(data['files'])[:CAP]}")
    touch = [tuple(t) for t in data["files"][file]["touch"]]
    if not overlaps((ls, le), touch):
        return reject(f"Lines {ls}-{le} are not within the changed lines of {file}.",
                      f"Anchor the finding to a changed range: {touch[:CAP]}")
    text = git(repo, "show", f"{data['head']}:{file}", check=False)
    if not text:
        return reject(f"Cannot read {file} at the reviewed commit (deleted file?).", "Comment on a file that exists at head.")
    lines = text.splitlines()
    if le > len(lines):
        return reject(f"{file} has only {len(lines)} lines.", "Use valid line numbers.")
    actual = "\n".join(lines[ls - 1:le])
    q = norm(a["quote"])
    if len(q) < 8:
        return reject("Quote is too short to be evidence (min 8 characters).", "Quote the exact offending code.")
    if q not in norm(actual):
        return reject("The quoted text does not appear in those lines at the reviewed commit.",
                      f"Quote exactly from lines {ls}-{le}, which read: {actual[:600]!r}")

    g = Graph(store)
    claim, symbol = a["claim_type"], a.get("symbol")
    evidence: dict = {"claim_type": claim, "verified": False}
    severity = a["severity"]
    downgraded = None

    if claim == "breaks_callers":
        info = data["api_changes"].get(symbol or "")
        if not info:
            return reject(f"'{symbol}' is not a removed or signature-changed public symbol in this change.",
                          f"Known API changes: {sorted(data['api_changes'])[:CAP]}. Use claim_type='opinion' if it is a judgement.")
        callers = [r for r in g.refs_by_target.get(symbol, [])
                   if not (r["src_file"] in data["files"] and overlaps((r["line"], r["line"]), [tuple(t) for t in data["files"][r["src_file"]]["touch"]]))]
        if not callers:
            return reject(f"'{symbol}' changed but no untouched callers were found in the index.",
                          "Without a caller that this change leaves unmodified there is no verified breakage. Use claim_type='opinion'.")
        evidence.update(verified=True, kind="call_graph", change=info["change"],
                        untouched_callers=[{"file": r["src_file"], "line": r["line"]} for r in callers[:10]])
    elif claim == "unused_symbol":
        sym = (g.sym_by_q.get(symbol or "") or [None])[0]
        if not sym:
            return reject(f"'{symbol}' is not in the index.", "Pass the fully qualified symbol, e.g. 'pkg.mod.func'.")
        f = g.files[sym["file"]]
        exports = json.loads(f["exports"]) if f["exports"] else []
        bare = symbol.rsplit(".", 1)[-1]
        used_name = store.db.execute("SELECT COUNT(*) c FROM idents WHERE name=?", (bare,)).fetchone()["c"]
        if g.refs_by_target.get(symbol) or used_name or json.loads(sym["decorators"] or "[]") or bare in exports or bare.startswith("__"):
            return reject(f"Cannot verify '{symbol}' is unused: it has references, a decorator (possible registration), is exported, or its name appears elsewhere.",
                          "Use claim_type='opinion' or drop the finding.")
        evidence.update(verified=True, kind="no_references", caveat="Dynamic use (getattr, plugins, entry points) cannot be ruled out statically.")
    elif claim == "tool_output":
        evidence.update(kind="unverified_tool_output")
    else:
        evidence.update(kind="opinion")

    if severity == "blocking":
        if not evidence["verified"]:
            severity, downgraded = "advisory", "Blocking requires evidence the server verified deterministically; this claim is not verified."
        elif a["category"] not in pol.blocking:
            severity, downgraded = "advisory", f"Category '{a['category']}' is not blocking-eligible under policy (blocking: {pol.blocking})."

    res = insert_finding(store, g, a["review_id"], file, ls, le, a["quote"], a["category"], severity,
                         a["message"], {"type": claim, "symbol": symbol}, evidence, downgraded, requested=a["severity"])
    if res.get("suppressed"):
        return res
    return {"accepted": True, "fingerprint": res["fingerprint"], "severity": severity, "downgraded_reason": downgraded, "evidence": evidence}


def line_text(repo, head: str, file: str, ls: int, le: int) -> str:
    """Exact text of lines ls..le of `file` at commit `head` ('' if unreadable), capped for use as a quote."""
    text = git(repo, "show", f"{head}:{file}", check=False)
    lines = text.splitlines()
    if not text or le > len(lines) or ls < 1:
        return ""
    return "\n".join(lines[ls - 1:le])[:2000]


def insert_finding(store: Store, g: "Graph", review_id: str, file: str, ls: int, le: int, quote: str, category: str,
                   severity: str, message: str, claim: dict, evidence: dict, downgraded: str | None = None,
                   requested: str | None = None, fp_extra: str = "") -> dict:
    """Store an already-verified finding. Returns {'suppressed': True, ...} for duplicates of published/dismissed ones.

    The fingerprint depends on file, enclosing symbol, category and quoted text (not line numbers), so it is stable
    across pushes. fp_extra lets tool findings on one line stay distinct per rule."""
    q = norm(quote)
    enc = _enclosing(g, file, ls)
    seed = [file, enc, category, q] + ([fp_extra] if fp_extra else [])
    fp = hashlib.sha1("|".join(seed).encode()).hexdigest()[:16]
    prev = store.db.execute("SELECT * FROM findings WHERE fingerprint=?", (fp,)).fetchone()
    if prev and prev["status"] in ("published", "dismissed"):
        return {"accepted": False, "suppressed": True, "fingerprint": fp, "reason": f"Duplicate of a finding already {prev['status']}.",
                "how_to_fix": "Do not re-raise it."}
    store.db.execute(
        "INSERT INTO findings(fingerprint,review_id,file,line_start,line_end,category,severity,requested_severity,message,quote,claim,evidence,status,downgraded_reason)"
        " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,'accepted',?) ON CONFLICT(fingerprint) DO UPDATE SET review_id=excluded.review_id,"
        " line_start=excluded.line_start,line_end=excluded.line_end,severity=excluded.severity,message=excluded.message,evidence=excluded.evidence,downgraded_reason=excluded.downgraded_reason",
        (fp, review_id, file, ls, le, category, severity, requested or severity, message, q, json.dumps(claim), json.dumps(evidence), downgraded))
    store.db.commit()
    return {"accepted": True, "fingerprint": fp}


def mark_published(store: Store, fingerprints: list[str]) -> None:
    for fp in fingerprints:
        store.db.execute("UPDATE findings SET status='published' WHERE fingerprint=?", (fp,))
    store.db.commit()


def dismiss(store: Store, fingerprint: str, reason: str) -> dict:
    cur = store.db.execute("UPDATE findings SET status='dismissed', dismiss_reason=? WHERE fingerprint=?", (reason, fingerprint))
    store.db.commit()
    if cur.rowcount == 0:
        raise ReviewError(f"No finding with fingerprint '{fingerprint}'.")
    return {"dismissed": fingerprint}


# ---- publish --------------------------------------------------------------------

def _requirements_md(reqs: dict, no_ticket: bool) -> list[str]:
    out: list[str] = []
    if no_ticket:
        out.append("\n**No ticket reference found.** This repository requires a ticket key (for example `PAY-123`) in the commit messages.")
    for key, r in reqs.items():
        total = len(r["covered"]) + len(r["partial"]) + len(r["not_covered"]) + len(r["not_checked"])
        if not total:
            continue
        out.append(f"\n### Requirements: [{key}]({r['url']}) ({len(r['covered'])}/{total} covered)")
        for c in r["covered"]:
            ev = r["coverage"][c["id"]]["evidence"][0]
            out.append(f"- {c['id']} covered (`{ev['file']}:{ev['line_start']}`): {c['text']}")
        for c in r["partial"]:
            out.append(f"- {c['id']} **partly covered**: {c['text']}")
        for c in r["not_covered"]:
            out.append(f"- {c['id']} **no evidence found in this change** (not proven missing; please confirm): {c['text']}")
        for c in r["not_checked"]:
            out.append(f"- {c['id']} not checked: {c['text']}")
    return out


def _check_line(data: dict) -> str:
    parts = []
    for n, c in (data.get("checks") or {}).items():
        st = c.get("status")
        mark = {"passed": "passed", "failed": "FAILED", "findings": f"{c.get('on_changed_lines', 0)} on changed lines"}.get(st, "inconclusive (not blocking)")
        parts.append(f"`{n}` {mark}")
    return ", ".join(parts)


def publish(store: Store, review_id: str, mark: bool = True) -> dict:
    row = store.db.execute("SELECT * FROM reviews WHERE review_id=?", (review_id,)).fetchone()
    if not row:
        raise ReviewError(f"Unknown review_id '{review_id}' for this repo_path. Use the same repo_path you passed to review_get_blast_radius "
                          "(for PR reviews, the worktree_path from review_prepare_pr).")
    data = json.loads(row["data"])
    pol = Policy(**data["policy"])
    fs = [dict(r) for r in store.db.execute(
        "SELECT * FROM findings WHERE review_id=? AND status IN ('accepted','published') ORDER BY file, line_start", (review_id,))]
    new = [f for f in fs if f["status"] == "accepted"]
    blocking = [f for f in fs if f["severity"] == "blocking"]
    adv = [f for f in fs if f["severity"] == "advisory"]
    nits = [f for f in fs if f["severity"] == "nit"]
    failed_checks = blocking_failures(data, pol)
    reqs = requirement_gaps(data)
    open_reqs = sum(len(r["not_covered"]) + len(r["partial"]) for r in reqs.values())
    no_ticket = missing_required_ticket(data, pol)
    # Requirement gaps and a missing ticket are never blocking (absence cannot be proven by quoting), but they stop an auto-approve.
    decision = "request_changes" if (blocking or failed_checks) else ("comment" if (adv or nits or open_reqs or no_ticket) else "approve")

    inline_src = [f for f in new if f["severity"] in ("blocking", "advisory")]
    inline_src.sort(key=lambda f: 0 if f["severity"] == "blocking" else 1)
    inline = inline_src[:pol.max_inline_comments]
    overflow = inline_src[pol.max_inline_comments:]

    def tag(f): return "BLOCKING" if f["severity"] == "blocking" else "Suggestion"
    comments = [{"path": f["file"], "line": f["line_end"], "start_line": f["line_start"] if f["line_start"] != f["line_end"] else None,
                 "body": f"**{tag(f)} ({f['category']})**: {f['message']}", "fingerprint": f["fingerprint"]} for f in inline]
    body = [f"## Review: {decision.replace('_', ' ')}", f"Mode: **{data['mode']}** | Scope: {len(data['files'])} file(s)"]
    if blocking:
        body.append(f"\n**{len(blocking)} blocking issue(s)**, each verified against the code graph.")
    for c in failed_checks:
        detail = f"{c.get('failed_count')} failing test(s): " + ", ".join(f"`{t}`" for t in (c.get("failed_tests") or [])[:5]) if c.get("failed_count") \
            else f"exit code {c.get('exit_code')}"
        body.append(f"\n**Check `{c['name']}` failed** ({detail}). It is configured as blocking in the base branch policy.")
    summary = _check_line(data)
    if summary:
        body.append("\nChecks: " + summary)
    body += _requirements_md(reqs, no_ticket)
    if not fs and not failed_checks and not open_reqs and not no_ticket:
        body.append("\nNo issues found within scope.")
    if overflow:
        body.append("\n### More suggestions")
        body += [f"- `{f['file']}:{f['line_start']}` ({f['category']}): {f['message']}" for f in overflow]
    new_nits = [f for f in nits if f["status"] == "accepted"]
    if new_nits:
        body.append("\n<details><summary>Nits</summary>\n")
        body += [f"- `{f['file']}:{f['line_start']}`: {f['message']}" for f in new_nits]
        body.append("\n</details>")
    if mark:
        mark_published(store, [f["fingerprint"] for f in new])
    return {"review_id": review_id, "decision": decision, "posted_to_scm": False, "mode": data["mode"], "head": data["head"],
            "new_fingerprints": [f["fingerprint"] for f in new],
            "blocking_checks": [c["name"] for c in failed_checks],
            "requirement_gaps": open_reqs + (1 if no_ticket else 0),
            "summary_markdown": "\n".join(body), "inline_comments": comments,
            "counts": {"blocking": len(blocking), "advisory": len(adv), "nits": len(nits), "new_this_publish": len(new)},
            "note": "Nothing was posted. Send summary_markdown and inline_comments with your SCM client (e.g. GitHub 'create a review')."}
