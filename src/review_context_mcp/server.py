"""MCP server: whole-repo context + verified findings for AI code review."""
from __future__ import annotations

from contextlib import contextmanager
from typing import Annotated, Literal

from mcp.server.mcpserver import MCPServer
from pydantic import Field

from . import context, github, review
from .repo import ReviewError, index_repo, load_policy, resolve_repo
from .store import Store

mcp = MCPServer(
    "review_context_mcp",
    instructions=(
        "Whole-repo context and finding verification for code review of local Python git repos. "
        "Workflow: review_get_blast_radius(base, head) -> read only the reported changed ranges and impacted code -> "
        "review_submit_finding for each real issue (rejected findings tell you how to fix them) -> review_publish. "
        "Never invent line numbers or quotes; only verified findings are published, and only verified findings can block."))

READ = {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False}
WRITE_LOCAL = {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False}
RepoPath = Annotated[str, Field(description="Absolute path of a local git checkout, e.g. '/Users/me/code/payments'")]


@contextmanager
def session(repo_path: str):
    repo = resolve_repo(repo_path)
    store = Store(repo)
    try:
        yield repo, store, load_policy(repo)
    finally:
        store.close()


@mcp.tool(name="review_index_repo", annotations={"title": "Index Repository", **WRITE_LOCAL})
def review_index_repo(repo_path: RepoPath, force: Annotated[bool, Field(description="Re-parse every file, not just changed ones")] = False) -> dict:
    """Build or refresh the code index (modules, symbols, call/import graph) for a Python repo.

    Incremental: files are content-hashed and only changed files are re-parsed. The index lives outside the
    repo (~/.review-context-mcp) and never modifies the checkout. review_get_blast_radius refreshes it automatically,
    so call this only to pre-warm a large repo or after changing .review/policy.toml.
    """
    with session(repo_path) as (repo, store, pol):
        return index_repo(repo, store, pol, force)


@mcp.tool(name="review_index_status", annotations={"title": "Index Status", **READ})
def review_index_status(repo_path: RepoPath) -> dict:
    """Report whether the index is current: indexed vs current commit, stale or unindexed files, parse errors, and the module list.

    Use before reviewing if unsure the index is fresh. A review never proceeds on a missing or stale index; it re-indexes first."""
    with session(repo_path) as (repo, store, pol):
        return context.index_status(repo, store, pol)


@mcp.tool(name="review_get_module_context", annotations={"title": "Get Module Context", **READ})
def review_get_module_context(repo_path: RepoPath, module: Annotated[str, Field(description="Module id from review_index_status, e.g. 'app/billing'")]) -> dict:
    """Get one module's public API (with external caller counts), what it depends on, what depends on it, tests that exercise it, and CODEOWNERS.

    Use to understand the code around a change without reading the whole repo."""
    with session(repo_path) as (repo, store, pol):
        return context.module_context(repo, store, pol, module)


@mcp.tool(name="review_get_blast_radius", annotations={"title": "Get Change Blast Radius", **WRITE_LOCAL})
def review_get_blast_radius(
    repo_path: RepoPath,
    base: Annotated[str, Field(description="Base branch or commit, e.g. 'origin/main'")],
    head: Annotated[str, Field(description="Head branch or commit under review; the repo must be checked out here")],
) -> dict:
    """Start a review: refresh the index, diff base...head, and report exactly what needs review.

    Returns review_id, a mode (skip | light | full) with the reason, in-scope changed files and line ranges, removed or
    signature-changed public symbols with their callers, modified symbols with external callers, impacted modules,
    tests referencing the change, and suggested reviewers from CODEOWNERS. Files outside the policy scope are listed but must not be commented on.
    mode 'skip' or 'light' means do not produce a long review. Requires `git checkout <head>` with a clean tree."""
    with session(repo_path) as (repo, store, pol):
        return review.blast_radius(repo, base, head, store, pol)


Category = Literal["api_contract_break", "security", "data_loss", "correctness", "performance", "design", "readability", "tests", "other"]


@mcp.tool(name="review_submit_finding", annotations={"title": "Submit Review Finding", **WRITE_LOCAL})
def review_submit_finding(
    repo_path: RepoPath,
    review_id: Annotated[str, Field(description="review_id from review_get_blast_radius")],
    file: Annotated[str, Field(description="Repo-relative path of a changed in-scope file")],
    line_start: Annotated[int, Field(ge=1, description="First line of the finding (new-file line numbers)")],
    line_end: Annotated[int, Field(ge=1, description="Last line of the finding")],
    quote: Annotated[str, Field(min_length=8, max_length=2000, description="Exact code from those lines that shows the problem")],
    category: Category,
    severity: Annotated[Literal["blocking", "advisory", "nit"], Field(description="Requested severity; the server may downgrade 'blocking'")],
    message: Annotated[str, Field(min_length=10, max_length=1500, description="What is wrong and what to do about it, concretely")],
    claim_type: Annotated[Literal["opinion", "breaks_callers", "unused_symbol", "tool_output"], Field(
        description="'breaks_callers': a removed/signature-changed public symbol still has untouched callers (needs `symbol`). "
                    "'unused_symbol': a symbol has no references (needs `symbol`). 'tool_output': from a test/linter run (unverified). 'opinion': judgement.")] = "opinion",
    symbol: Annotated[str | None, Field(description="Fully qualified symbol for graph claims, e.g. 'app.billing.invoice.total'")] = None,
) -> dict:
    """Submit one finding. It is verified against the real diff and code graph before it can be published.

    Checks: file is in scope; lines are within changed lines; the quote appears verbatim at the reviewed commit; graph claims
    are proven against the index; duplicates of already published or dismissed findings are suppressed.
    Only a verified claim in a policy blocking category can stay 'blocking'; everything else is downgraded to advisory.
    A rejection explains how to fix the submission. Do not retry with invented details."""
    with session(repo_path) as (repo, store, pol):
        return review.submit_finding(repo, store, dict(
            review_id=review_id, file=file, line_start=line_start, line_end=line_end, quote=quote, category=category,
            severity=severity, message=message, claim_type=claim_type, symbol=symbol))


@mcp.tool(name="review_dismiss_finding", annotations={"title": "Dismiss Finding", **WRITE_LOCAL})
def review_dismiss_finding(repo_path: RepoPath, fingerprint: str, reason: Annotated[str, Field(min_length=3, description="Why it is dismissed, e.g. 'intentional, see ADR-12'")]) -> dict:
    """Dismiss a finding (human decision). The same finding is never raised again on later pushes."""
    with session(repo_path) as (repo, store, pol):
        return review.dismiss(store, fingerprint, reason)


@mcp.tool(name="review_publish", annotations={"title": "Build Consolidated Review", **WRITE_LOCAL})
def review_publish(repo_path: RepoPath, review_id: str) -> dict:
    """Consolidate accepted findings into ONE review: a decision (approve | comment | request_changes), a summary, and a capped list of inline comments.

    request_changes only if a verified blocking finding exists. Extra suggestions go in the summary and nits are collapsed.
    This server does not post to GitHub/GitLab; send the returned payload with your SCM client."""
    with session(repo_path) as (repo, store, pol):
        return review.publish(store, review_id)


@mcp.tool(name="review_prepare_pr", annotations={"title": "Prepare PR Worktree", "readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True})
def review_prepare_pr(repo_path: RepoPath, pr_number: Annotated[int, Field(ge=1, description="GitHub pull request number")]) -> dict:
    """Fetch a GitHub PR into its own git worktree (outside your checkout) so it can be reviewed without touching your working tree.

    Returns the worktree path plus the base and head to pass to review_get_blast_radius. Each PR gets its own worktree and index,
    so several PRs, repos and reviewers can be handled in parallel. Uses the repo's `origin` remote (github.com only) and your `gh` login."""
    with session(repo_path) as (repo, store, pol):
        return github.prepare_pr(repo, pr_number)


@mcp.tool(name="review_post_to_github", annotations={"title": "Post Review to GitHub", "readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True})
def review_post_to_github(
    repo_path: RepoPath,
    review_id: str,
    pr_number: Annotated[int | None, Field(ge=1, description="PR number; omit to auto-detect when exactly one open PR contains the head commit")] = None,
    dry_run: Annotated[bool, Field(description="Default true: only show what would be posted. Set false ONLY after the user approves the preview.")] = True,
) -> dict:
    """Post the consolidated review to the GitHub PR as ONE review (summary + capped inline comments).

    Posts to the repo named by the local `origin` remote only. Safe by default: dry_run=true shows the exact payload.
    Stays quiet (posts nothing) for skip-mode reviews, clean reviews, and findings that were already posted. Refuses if the PR has
    new commits since the review. REQUEST_CHANGES is used only for verified blocking findings and can be disabled in policy
    ([github] request_changes = false); APPROVE is never sent unless policy allows it. Identical reviews are not posted twice."""
    with session(repo_path) as (repo, store, pol):
        return github.post_review(repo, store, pol, review_id, pr_number, dry_run)


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
