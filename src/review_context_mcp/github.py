"""GitHub integration: PR worktrees and posting ONE consolidated review.

Safety: the target repository is taken from the local `origin` remote, never from model input.
Authentication is delegated to the `gh` CLI (preferred) or a GITHUB_TOKEN env var; tokens are never logged or returned.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import urllib.error
import urllib.request
from pathlib import Path

from .repo import Policy, ReviewError, git
from .review import mark_published, publish
from .store import Store, store_path

MAX_BODY = 60_000


class GitHubError(ReviewError):
    def __init__(self, status: int, message: str):
        super().__init__(f"GitHub API error {status}: {message}")
        self.status = status


def parse_remote(url: str) -> tuple[str, str]:
    m = re.match(r"^(?:https?://(?:[^@/]+@)?github\.com/|git@github\.com:|ssh://git@github\.com/)([^/]+)/([^/]+?)(?:\.git)?/?$", url.strip())
    if not m:
        raise ReviewError(f"origin remote '{url}' is not a github.com repository. GitHub posting only supports github.com.")
    return m.group(1), m.group(2)


def origin(repo: Path) -> tuple[str, str]:
    # raw config value: `git remote get-url` would apply insteadOf rewrites and hide the real GitHub URL
    return parse_remote(git(repo, "config", "--get", "remote.origin.url", check=False).strip() or "")


def api(method: str, path: str, body: dict | None = None) -> dict | list:
    """Call the GitHub REST API. Tests monkeypatch this function."""
    if shutil.which("gh"):
        args = ["gh", "api", "--method", method, path, "-H", "Accept: application/vnd.github+json"]
        if body is not None:
            args += ["--input", "-"]
        p = subprocess.run(args, input=json.dumps(body) if body is not None else None, capture_output=True, text=True, timeout=60)
        out = p.stdout.strip()
        if p.returncode != 0:
            status, msg = _gh_error(out, p.stderr)
            raise GitHubError(status, msg)
        return json.loads(out) if out else {}
    token = os.environ.get("GITHUB_TOKEN")
    if not token:
        raise ReviewError("No GitHub credentials: install and log in with the `gh` CLI (gh auth login) or set GITHUB_TOKEN.")
    req = urllib.request.Request(f"https://api.github.com/{path.lstrip('/')}", method=method,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                                          "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "review-context-mcp"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            raw = r.read()
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        status, msg = _gh_error(e.read().decode("utf-8", "replace"), "")
        raise GitHubError(e.code, msg)


def _gh_error(stdout: str, stderr: str) -> tuple[int, str]:
    try:
        d = json.loads(stdout)
        msg = d.get("message", "")
        errs = d.get("errors")
        if errs:
            msg += f" {json.dumps(errs)[:300]}"
        m = re.search(r"HTTP (\d{3})", stderr)
        status = int(d.get("status") or (m.group(1) if m else 0) or 0)
        return status, msg or stderr.strip()
    except (ValueError, TypeError):
        m = re.search(r"HTTP (\d{3})", stderr)
        return int(m.group(1)) if m else 0, (stderr.strip() or stdout.strip())[:300]


# ---- PR worktrees (isolated checkout per PR => parallel reviews) ----------

def prepare_pr(repo: Path, pr_number: int) -> dict:
    owner, name = origin(repo)
    pr = api("GET", f"repos/{owner}/{name}/pulls/{pr_number}")
    assert isinstance(pr, dict)
    if pr.get("state") != "open":
        raise ReviewError(f"PR #{pr_number} is {pr.get('state')}, not open.")
    base_ref, head_sha = pr["base"]["ref"], pr["head"]["sha"]
    git(repo, "fetch", "--quiet", "origin", f"+refs/pull/{pr_number}/head:refs/review-context/pr-{pr_number}",
        f"+refs/heads/{base_ref}:refs/remotes/origin/{base_ref}")
    wt_root = store_path(repo).with_suffix("") / "worktrees"
    wt = wt_root / f"pr-{pr_number}"
    wt_root.mkdir(parents=True, exist_ok=True)
    if (wt / ".git").exists():
        git(wt, "checkout", "--quiet", "--detach", "--force", head_sha)
        git(wt, "clean", "-fdq")
    else:
        git(repo, "worktree", "add", "--quiet", "--detach", str(wt), head_sha)
    return {"worktree_path": str(wt), "pr_number": pr_number, "title": pr.get("title"), "author": (pr.get("user") or {}).get("login"),
            "base": f"origin/{base_ref}", "head": head_sha, "draft": bool(pr.get("draft")),
            "next": f"Call review_get_blast_radius with repo_path='{wt}', base='origin/{base_ref}', head='{head_sha}'. "
                    "Use this same worktree path as repo_path for every following review_* call (submit, publish, post): reviews are stored per path. "
                    "Each PR has its own worktree and index, so reviews of different PRs can run in parallel."}


# ---- posting ------------------------------------------------------------------

def _event(decision: str, pol: Policy) -> str:
    if decision == "request_changes":
        return "REQUEST_CHANGES" if pol.gh_request_changes else "COMMENT"
    if decision == "approve":
        return "APPROVE" if pol.gh_approve else "COMMENT"
    return "COMMENT"


def _inline(c: dict) -> dict:
    out = {"path": c["path"], "line": c["line"], "side": "RIGHT",
           "body": f"{c['body']}\n\n<!-- rcm-fp:{c['fingerprint']} -->"}
    if c.get("start_line"):
        out.update(start_line=c["start_line"], start_side="RIGHT")
    return out


def post_review(repo: Path, store: Store, pol: Policy, review_id: str, pr_number: int | None, dry_run: bool) -> dict:
    owner, name = origin(repo)
    built = publish(store, review_id, mark=False)
    head = built["head"]

    if built["mode"] == "skip":
        return {"posted": False, "dry_run": dry_run, "reason": "Review mode is 'skip': nothing in scope changed. Nothing to post."}
    if not built["new_fingerprints"] and not built["blocking_checks"] and not built["requirement_gaps"] and not (built["decision"] == "approve" and pol.gh_post_clean):
        why = "No new findings to post." if built["counts"]["blocking"] + built["counts"]["advisory"] + built["counts"]["nits"] else \
            "No findings and policy github.post_clean_reviews is false, so staying quiet."
        return {"posted": False, "dry_run": dry_run, "reason": why, "decision": built["decision"]}

    if pr_number is None:
        prs = api("GET", f"repos/{owner}/{name}/commits/{head}/pulls")
        open_prs = [p["number"] for p in prs if p.get("state") == "open"] if isinstance(prs, list) else []
        if len(open_prs) != 1:
            raise ReviewError(f"Found {len(open_prs)} open PRs for commit {head[:10]}; pass pr_number explicitly.")
        pr_number = open_prs[0]
    pr = api("GET", f"repos/{owner}/{name}/pulls/{pr_number}")
    assert isinstance(pr, dict)
    if pr.get("head", {}).get("sha") != head:
        raise ReviewError(f"PR #{pr_number} head is now {str(pr.get('head', {}).get('sha'))[:10]} but this review is for {head[:10]}. "
                          "The PR has new commits: run review_get_blast_radius again on the new head before posting.")

    event = _event(built["decision"], pol)
    fp_hash = hashlib.sha1(",".join(sorted(built["new_fingerprints"]) + sorted("check:" + n for n in built["blocking_checks"]) + [f"gaps:{built['requirement_gaps']}"] * bool(built["requirement_gaps"])).encode()).hexdigest()[:8]
    marker = f"<!-- review-context-mcp:{review_id}:{fp_hash} -->"
    body = built["summary_markdown"]
    if len(body) > MAX_BODY:
        body = body[:MAX_BODY] + "\n\n_(summary truncated)_"
    body = f"{body}\n\n{marker}"
    payload = {"commit_id": head, "body": body, "event": event, "comments": [_inline(c) for c in built["inline_comments"]]}
    preview = {"repo": f"{owner}/{name}", "pr_number": pr_number, "event": event, "decision": built["decision"],
               "inline_comments": len(payload["comments"]), "summary_markdown": built["summary_markdown"]}
    if dry_run:
        return {"posted": False, "dry_run": True, "would_post": preview,
                "note": "Nothing was sent. Show this to the user; call again with dry_run=false only after they approve."}

    existing = api("GET", f"repos/{owner}/{name}/pulls/{pr_number}/reviews?per_page=100")
    if isinstance(existing, list) and any(marker in (r.get("body") or "") for r in existing):
        mark_published(store, built["new_fingerprints"])
        return {"posted": False, "dry_run": False, "reason": "This exact review was already posted to the PR (idempotent no-op)."}

    # Degrade one step at a time, never silently: (1) the requested event, (2) COMMENT with inline comments kept
    # (GitHub refuses REQUEST_CHANGES/APPROVE on your own PR), (3) COMMENT with inline comments folded into the summary.
    note = ("\n\n> Posted as a comment: GitHub does not allow `" + event + "` on this pull request (for example, your own PR). "
            "The findings are unchanged.")
    folded = "\n".join(f"- `{c['path']}:{c['line']}`: {c['body'].split(chr(10))[0]}" for c in built["inline_comments"])
    attempts = [(event, payload["body"], payload["comments"])]
    if event != "COMMENT":
        attempts.append(("COMMENT", body + note, payload["comments"]))
    if payload["comments"]:
        extra = (note if event != "COMMENT" else "") + "\n\n### Inline comments (could not be attached to lines)\n" + folded
        attempts.append(("COMMENT", body + extra, []))
    res, used, last = None, None, None
    for ev, text, comments in attempts:
        try:
            res = api("POST", f"repos/{owner}/{name}/pulls/{pr_number}/reviews", {"commit_id": head, "body": text, "event": ev, "comments": comments})
            used = (ev, comments)
            break
        except GitHubError as e:
            if e.status != 422:
                raise
            last = e
    if used is None:
        raise last  # type: ignore[misc]
    event, sent = used
    mark_published(store, built["new_fingerprints"])
    return {"posted": True, "dry_run": False, "review_url": (res or {}).get("html_url") if isinstance(res, dict) else None,
            "event": event, "inline_comments": len(sent),
            "downgraded_event": event != _event(built["decision"], pol),
            "fallback_to_summary_comment": bool(payload["comments"]) and not sent, "pr_number": pr_number}
