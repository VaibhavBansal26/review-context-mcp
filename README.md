# review-context-mcp

<!-- mcp-name: io.github.VaibhavBansal26/review-context-mcp -->

mcp-name: io.github.VaibhavBansal26/review-context-mcp

An MCP server that gives an AI code reviewer **whole-repo context** and refuses to publish findings it cannot verify.

The server runs no LLM. Your client's model reasons; the server supplies scoped context, enforces policy, and verifies every finding against the real diff and a static call graph. Python, plus TypeScript/JavaScript with the optional `[typescript]` extra.

## How a review works

1. `review_get_blast_radius(base, head)` indexes the repo (incrementally), diffs `base...head`, and returns: review mode (`skip` / `light` / `full`), in-scope changed lines, removed or signature-changed public symbols **with their callers**, impacted modules, tests that reference the change, and CODEOWNERS reviewers.
2. The model reviews only that, and submits each issue with `review_submit_finding`.
3. Optionally add evidence: `review_run_checks` (tests, linters, security scanners) and `review_get_ticket_context` + `review_submit_coverage` (Jira acceptance criteria).
4. `review_publish` returns ONE consolidated review (decision, summary, capped inline comments).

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

`review_index_repo` · `review_index_status` · `review_get_module_context` · `review_get_blast_radius` · `review_submit_finding` · `review_dismiss_finding` · `review_run_checks` · `review_get_ticket_context` · `review_submit_coverage` · `review_publish` · `review_prepare_pr` · `review_post_to_github`

## GitHub (parallel PRs, one consolidated review)

- `review_prepare_pr(repo_path, pr_number)` fetches the PR into its **own worktree and index** (outside your checkout), so several PRs and repos can be reviewed at once. Use the returned `worktree_path` as `repo_path` for every later call.
- `review_post_to_github(..., dry_run=true)` previews the exact review. Posting needs `dry_run=false`, which the model should only set after you approve.
- It posts to the repo named by the local `origin` remote only (never model input), using your `gh` login or `GITHUB_TOKEN`.
- It stays quiet for skip-mode, clean, and already-posted reviews, refuses if the PR has new commits since the review, and never posts the same review twice.
- `REQUEST_CHANGES` is sent only for verified blocking findings (disable with `[github] request_changes = false`). `APPROVE` is never sent unless policy allows it. GitHub rejects `REQUEST_CHANGES` on your own PR; the server then falls back to a comment, keeping the inline comments, and says why.

## Evidence from your own tools (tests, linters, security scanners)

A model's opinion never justifies blocking, but a tool your team chose can. `review_run_checks` runs the commands in `[checks.*]`, parses the output, and turns it into evidence:

```toml
[rules]
blocking = ["api_contract_break", "check:semgrep", "check:tests"]   # 'check:<name>' lets that tool block
[checks.ruff]
kind = "lint"
parser = "ruff"            # ruff | eslint | sarif | junit | exit_code
command = ["ruff", "check", "--output-format=json"]
[checks.semgrep]
kind = "security"
parser = "sarif"
command = ["semgrep", "scan", "--sarif", "--quiet"]
[checks.tests]
kind = "test"
parser = "junit"
output_file = "report.xml"             # removed after reading; must stay inside the repo
command = ["pytest", "-q", "--junitxml=report.xml"]
timeout = 600
```

- **Quiet by design.** Tool findings become comments only on lines the PR changed; pre-existing warnings are counted, never posted. A tool that is missing, times out or prints something unparseable is reported as *inconclusive* and **never blocks**.
- **Safe by design.** Running tests executes the reviewed code, so it is **off** unless the server is started with `REVIEW_CONTEXT_ALLOW_CHECKS=1` (use a sandbox or CI for untrusted PRs). Commands are an argv list (no shell), run with a minimal environment (no tokens unless named in `env = [...]`), and are read **only from the base branch's policy**. A pull request cannot add or change them. The same applies to the scope and blocking rules: policy is always loaded from the base branch, so a PR cannot hide its own files from review.
- A failed test or exit-code check that is listed as `check:<name>` makes the decision `request_changes`. It cannot tell a new failure from a pre-existing one, so only list tests that are green on your base branch.

## Jira ticket context and requirements coverage

`review_get_ticket_context` finds ticket keys in the commit messages (plus an optional PR title or branch you pass), fetches them read-only, and splits the acceptance criteria into `AC1, AC2, ...`. The model then calls `review_submit_coverage` per criterion. The server **verifies the evidence**: it must be on lines the PR changed and quoted verbatim. `not_covered` can't be proven by a quote, so it is advisory, shown in the summary as "no evidence found in this change", and never blocks (it only stops an auto-approve).

```toml
[jira]
project_keys = ["PAY", "CORE"]     # only these keys are looked up
require_ticket = false             # true: note a missing ticket reference in the review
acceptance_field = "customfield_10042"   # optional: where your Jira keeps acceptance criteria
```

Credentials come from the server's environment only: `JIRA_BASE_URL` (https), `JIRA_API_TOKEN`, and `JIRA_EMAIL` for Jira Cloud (omit it for a Data Center personal access token). Ticket text is written by other people, so it is returned flagged as untrusted data. If Jira is unreachable, the review continues without it.

## TypeScript / JavaScript

```bash
pip install "review-context-mcp[typescript]"      # or: uvx --with tree-sitter --with tree-sitter-typescript review-context-mcp
```

`.ts .tsx .js .jsx .mjs .cjs` files join the same call graph and blast radius (exported functions, classes, methods, interfaces and types, with callers). Relative imports, `import * as ns`, default imports, `this.method()` and `new X()` are resolved. Package imports and tsconfig path aliases are not, so those produce no edge rather than a wrong one. Without the extra, TypeScript files are skipped and `review_index_status` says how to enable them.

## Policy (`.review/policy.toml`, optional)

Loaded from the **base branch**, so a pull request cannot change the rules used to review it.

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
- The repo must be checked out at `head` with a clean tree (`review_prepare_pr` does this in a worktree). GitHub only for posting; GitLab is not supported yet, and Jira is the only ticket system.
- Reviews are stored per `repo_path`; use the same path for every call of one review.
- Blocking evidence is limited to `breaks_callers` and the tools you list as `check:<name>`. Requirement coverage and model opinions never block.
- TypeScript parsing is best effort (a few valid files may be flagged as syntax errors when the grammar lags newer syntax). Python and TypeScript are not linked across languages.

## Test

```bash
.venv/bin/python tests/e2e.py        # fixture repo, real MCP server over stdio
.venv/bin/python tests/realworld.py  # indexes a 124-file real codebase
.venv/bin/python -m pytest -q          # 116 tests
RCM_LIVE_POST=1 python tests/live_github.py <clone> <pr>  # real PR, posts a review
```
