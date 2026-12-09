# review-context-mcp

<!-- mcp-name: io.github.VaibhavBansal26/review-context-mcp -->

mcp-name: io.github.VaibhavBansal26/review-context-mcp

An MCP server that gives an AI code reviewer **whole-repo context** and refuses to publish findings it cannot verify.

The server runs no LLM. Your client's model reasons; the server supplies scoped context, enforces policy, and verifies every finding against the real diff and a static call graph. Python repos only (v0.1).

## How a review works

1. `review_get_blast_radius(base, head)` indexes the repo (incrementally), diffs `base...head`, and returns: review mode (`skip` / `light` / `full`), in-scope changed lines, removed or signature-changed public symbols **with their callers**, impacted modules, tests that reference the change, and CODEOWNERS reviewers.
2. The model reviews only that, and submits each issue with `review_submit_finding`.
3. `review_publish` returns ONE consolidated review (decision, summary, capped inline comments).

## What gets verified (and rejected)

| Check | Rejected when |
|---|---|
| Scope | file is not a changed, in-scope file |
| Anchor | lines are not within the changed lines |
| Quote | the quoted code is not verbatim at the reviewed commit |
| `breaks_callers` | the symbol was not removed/changed, or no untouched caller exists in the graph |
| `unused_symbol` | the symbol has any reference, decorator, export, or name match elsewhere |
| Duplicates | same finding already published or dismissed |

Rejections say how to fix the submission. **Only a verified claim in a policy blocking category can block**; anything else is downgraded to advisory. Light and skip modes keep small or low-risk changes from getting long reviews.

## Tools

`review_index_repo` · `review_index_status` · `review_get_module_context` · `review_get_blast_radius` · `review_submit_finding` · `review_dismiss_finding` · `review_publish` · `review_prepare_pr` · `review_post_to_github`

## GitHub (parallel PRs, one consolidated review)

- `review_prepare_pr(repo_path, pr_number)` fetches the PR into its **own worktree and index** (outside your checkout), so several PRs and repos can be reviewed at once. Use the returned `worktree_path` as `repo_path` for every later call.
- `review_post_to_github(..., dry_run=true)` previews the exact review. Posting needs `dry_run=false`, which the model should only set after you approve.
- It posts to the repo named by the local `origin` remote only (never model input), using your `gh` login or `GITHUB_TOKEN`.
- It stays quiet for skip-mode, clean, and already-posted reviews, refuses if the PR has new commits since the review, and never posts the same review twice.
- `REQUEST_CHANGES` is sent only for verified blocking findings (disable with `[github] request_changes = false`). `APPROVE` is never sent unless policy allows it. GitHub rejects `REQUEST_CHANGES` on your own PR; the server then falls back to a comment, keeping the inline comments, and says why.

## Policy (`.review/policy.toml`, optional)

```toml
[scope]
include = ["**"]
ignore  = ["**/migrations/**", "**/generated/**"]
[rules]
blocking = ["api_contract_break"]
max_inline_comments = 10
[auto_approve]
paths = ["docs/**", "**/*.md"]
max_lines = 50
[index]
module_depth = 2
[github]
request_changes = true      # REQUEST_CHANGES only for verified blocking findings
approve = false             # never auto-approve unless you opt in
post_clean_reviews = false  # stay quiet when there is nothing to say
```

## Install (local, stdio)

```bash
uv pip install -e .
claude mcp add review -- review-context-mcp
```

The index is stored outside your repo in `~/.review-context-mcp` (override with `REVIEW_CONTEXT_HOME`) and never modifies the checkout.

## Known limits (be honest with your team)

- The call graph is static. Calls on instance variables (`obj.method()`), reflection, dynamic imports and re-exports through `__init__` are not resolved, so a claim can be missed but a verified one is real. `unused_symbol` is conservative for the same reason.
- Verification proves findings point at real code and real call sites. It cannot prove a judgement call is right.
- The repo must be checked out at `head` with a clean tree (`review_prepare_pr` does this in a worktree). GitHub only; GitLab and Jira are not supported yet.
- Reviews are stored per `repo_path`; use the same path for every call of one review.
- Only `breaks_callers` can currently justify blocking. Test, linter and security-scanner evidence are the next checkers to add.

## Test

```bash
.venv/bin/python tests/e2e.py        # fixture repo, real MCP server over stdio
.venv/bin/python tests/realworld.py  # indexes a 124-file real codebase
.venv/bin/python -m pytest -q          # 87 tests
RCM_LIVE_POST=1 python tests/live_github.py <clone> <pr>  # real PR, posts a review
```
