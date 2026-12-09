import subprocess
import pytest
from review_context_mcp import github
from review_context_mcp.github import GitHubError, parse_remote, post_review, prepare_pr
from review_context_mcp.repo import ReviewError, load_policy, resolve_repo
from review_context_mcp.review import blast_radius, submit_finding
from review_context_mcp.store import Store
from test_flow import finding, sig_change


@pytest.mark.parametrize("url,expected", [
    ("https://github.com/acme/widgets.git", ("acme", "widgets")),
    ("https://github.com/acme/widgets", ("acme", "widgets")),
    ("git@github.com:acme/widgets.git", ("acme", "widgets")),
    ("ssh://git@github.com/acme/widgets.git", ("acme", "widgets")),
    ("https://x-access-token:tok@github.com/acme/my.repo.git", ("acme", "my.repo")),
])
def test_parse_remote(url, expected):
    assert parse_remote(url) == expected


@pytest.mark.parametrize("url", ["https://gitlab.com/a/b.git", "https://evilgithub.com/a/b.git", "", "/local/path", "https://github.com/onlyowner"])
def test_parse_remote_rejects_non_github(url):
    with pytest.raises(ReviewError):
        parse_remote(url)


class FakeGH:
    def __init__(self, head, pr=7, reviews=None, fail_first_post_422=False, open_prs=None, fail_posts=0):
        self.head, self.pr, self.reviews = head, pr, reviews or []
        self.fail422, self.calls, self.fail_posts = fail_first_post_422, [], fail_posts
        self.open_prs = [pr] if open_prs is None else open_prs

    def __call__(self, method, path, body=None):
        self.calls.append((method, path, body))
        if method == "GET" and path.endswith("/pulls"[-6:]) and "/commits/" in path:
            return [{"number": n, "state": "open"} for n in self.open_prs]
        if method == "GET" and "/reviews" in path:
            return self.reviews
        if method == "GET" and "/pulls/" in path:
            return {"state": "open", "head": {"sha": self.head}, "base": {"ref": "main"}, "title": "t", "user": {"login": "dev"}, "draft": False}
        if method == "POST":
            if self.fail422 or self.fail_posts:
                self.fail422 = False
                self.fail_posts = max(0, self.fail_posts - 1)
                raise GitHubError(422, "Unprocessable: line not part of diff")
            return {"html_url": "https://github.com/acme/widgets/pull/7#pullrequestreview-1"}
        raise AssertionError((method, path))

    @property
    def posts(self):
        return [c for c in self.calls if c[0] == "POST"]


@pytest.fixture
def reviewed(base_repo, ctx, monkeypatch):
    base_repo.git("remote", "add", "origin", "https://github.com/acme/widgets.git")
    sig_change(base_repo)
    path, store, pol, br = ctx()
    rid = br["review_id"]
    submit_finding(path, store, finding(rid, claim_type="breaks_callers", symbol="app.billing.invoice.total"))
    submit_finding(path, store, finding(rid, category="design", severity="advisory",
                                         message="Consider giving currency a default value."))
    head = br["head"]
    full_head = base_repo.git("rev-parse", "HEAD").strip()
    gh = FakeGH(full_head)
    monkeypatch.setattr(github, "api", gh)
    return path, store, pol, rid, gh


def test_dry_run_sends_nothing_and_previews(reviewed):
    path, store, pol, rid, gh = reviewed
    r = post_review(path, store, pol, rid, 7, dry_run=True)
    assert r["posted"] is False and r["dry_run"] and r["would_post"]["event"] == "REQUEST_CHANGES"
    assert r["would_post"]["repo"] == "acme/widgets" and not gh.posts
    # dry run must not consume findings
    assert post_review(path, store, pol, rid, 7, dry_run=True)["would_post"]["inline_comments"] == 2


def test_posts_one_review_with_positions_and_markers(reviewed):
    path, store, pol, rid, gh = reviewed
    r = post_review(path, store, pol, rid, 7, dry_run=False)
    assert r["posted"] and r["event"] == "REQUEST_CHANGES" and r["review_url"].endswith("pullrequestreview-1")
    (method, url, payload), = gh.posts
    assert url == "repos/acme/widgets/pulls/7/reviews" and len(payload["commit_id"]) == 40
    c = payload["comments"][0]
    assert c["side"] == "RIGHT" and c["path"] == "app/billing/invoice.py" and "rcm-fp:" in c["body"] and c["body"].startswith("**BLOCKING")
    assert "review-context-mcp:" in payload["body"]
    # findings are consumed: a second post stays quiet
    again = post_review(path, store, pol, rid, 7, dry_run=False)
    assert again["posted"] is False and "No new findings" in again["reason"] and len(gh.posts) == 1


def test_existing_marker_makes_post_a_noop(reviewed):
    path, store, pol, rid, gh = reviewed
    post_review(path, store, pol, rid, 7, dry_run=False)
    marker = gh.posts[0][2]["body"].split("\n")[-1]
    # simulate DB loss: findings accepted again, but GitHub already has the review
    store.db.execute("UPDATE findings SET status='accepted'")
    store.db.commit()
    gh.reviews = [{"body": f"text\n\n{marker}"}]
    r = post_review(path, store, pol, rid, 7, dry_run=False)
    assert r["posted"] is False and "already posted" in r["reason"] and len(gh.posts) == 1


def test_stale_head_is_refused(reviewed):
    path, store, pol, rid, gh = reviewed
    gh.head = "f" * 40
    with pytest.raises(ReviewError, match="new commits"):
        post_review(path, store, pol, rid, 7, dry_run=False)
    assert not gh.posts


def test_422_on_event_keeps_inline_comments_and_says_why(reviewed):
    """GitHub refuses REQUEST_CHANGES on your own PR: downgrade only the event, keep the inline comments."""
    path, store, pol, rid, gh = reviewed
    gh.fail_posts = 1
    r = post_review(path, store, pol, rid, 7, dry_run=False)
    assert r["posted"] and r["event"] == "COMMENT" and r["downgraded_event"] and r["inline_comments"] == 2 and not r["fallback_to_summary_comment"]
    first, second = gh.posts
    assert first[2]["event"] == "REQUEST_CHANGES" and second[2]["event"] == "COMMENT" and len(second[2]["comments"]) == 2
    assert "Posted as a comment" in second[2]["body"] and "REQUEST_CHANGES" in second[2]["body"]


def test_422_twice_folds_inline_comments_into_summary(reviewed):
    path, store, pol, rid, gh = reviewed
    gh.fail_posts = 2
    r = post_review(path, store, pol, rid, 7, dry_run=False)
    assert r["posted"] and r["inline_comments"] == 0 and r["fallback_to_summary_comment"] and len(gh.posts) == 3
    last = gh.posts[2][2]
    assert last["comments"] == [] and "could not be attached" in last["body"] and "app/billing/invoice.py:1" in last["body"]


def test_422_on_plain_comment_skips_the_event_step(reviewed):
    path, store, pol, rid, gh = reviewed
    pol.gh_request_changes = False  # event is already COMMENT
    gh.fail_posts = 1
    r = post_review(path, store, pol, rid, 7, dry_run=False)
    assert r["fallback_to_summary_comment"] and len(gh.posts) == 2 and "Posted as a comment" not in gh.posts[1][2]["body"]


def test_422_on_every_attempt_raises(reviewed):
    path, store, pol, rid, gh = reviewed
    gh.fail_posts = 9
    with pytest.raises(GitHubError, match="422"):
        post_review(path, store, pol, rid, 7, dry_run=False)


def test_non_422_errors_propagate(reviewed):
    path, store, pol, rid, gh = reviewed
    orig = gh.__call__

    def boom(method, path_, body=None):
        if method == "POST":
            raise GitHubError(403, "Resource not accessible")
        return orig(method, path_, body)
    github.api = boom
    with pytest.raises(GitHubError, match="403"):
        post_review(path, store, pol, rid, 7, dry_run=False)


def test_policy_can_disable_request_changes(reviewed):
    path, store, pol, rid, gh = reviewed
    pol.gh_request_changes = False
    assert post_review(path, store, pol, rid, 7, dry_run=True)["would_post"]["event"] == "COMMENT"


def test_auto_detect_pr_number(reviewed):
    path, store, pol, rid, gh = reviewed
    assert post_review(path, store, pol, rid, None, dry_run=True)["would_post"]["pr_number"] == 7
    gh.open_prs = []
    with pytest.raises(ReviewError, match="0 open PRs"):
        post_review(path, store, pol, rid, None, dry_run=True)
    gh.open_prs = [7, 8]
    with pytest.raises(ReviewError, match="2 open PRs"):
        post_review(path, store, pol, rid, None, dry_run=True)


def test_skip_and_clean_reviews_stay_quiet_unless_policy_says_otherwise(base_repo, ctx, monkeypatch):
    base_repo.git("remote", "add", "origin", "https://github.com/acme/widgets.git")
    base_repo.branch("feature")
    base_repo.write("docs/readme.md", "# docs\nmore\n")
    base_repo.commit()
    path, store, pol, br = ctx()
    gh = FakeGH(base_repo.git("rev-parse", "HEAD").strip())
    monkeypatch.setattr(github, "api", gh)
    q = post_review(path, store, pol, br["review_id"], 7, dry_run=False)
    assert q["posted"] is False and "staying quiet" in q["reason"] and not gh.posts
    pol.gh_post_clean = True
    assert post_review(path, store, pol, br["review_id"], 7, dry_run=True)["would_post"]["event"] == "COMMENT"  # APPROVE off by default
    pol.gh_approve = True
    assert post_review(path, store, pol, br["review_id"], 7, dry_run=True)["would_post"]["event"] == "APPROVE"
    # skip mode
    base_repo.branch("feat2", "main")
    base_repo.write("app/migrations/0001.py", "x = 1\n")
    base_repo.commit()
    path, store, pol, br2 = ctx("feat2")
    assert post_review(path, store, pol, br2["review_id"], 7, dry_run=False)["reason"].startswith("Review mode is 'skip'")


def test_prepare_pr_creates_isolated_worktrees_and_reviews_in_parallel(base_repo, tmp_path, monkeypatch):
    bare = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    base_repo.git("remote", "add", "origin", "https://github.com/acme/widgets.git")
    base_repo.git("config", f"url.{bare}.insteadOf", "https://github.com/acme/widgets.git")
    base_repo.git("push", "-q", "origin", "main")
    heads = {}
    for n, change in ((7, "currency"), (8, "region")):
        base_repo.branch(f"pr{n}")
        base_repo.write("app/billing/invoice.py", f"def total(items, tax_rate, {change}):\n    return sum(items) * (1 + tax_rate)\n\n\ndef helper(x):\n    return x\n")
        base_repo.commit(f"pr{n}")
        sha = base_repo.git("rev-parse", "HEAD").strip()
        base_repo.git("push", "-q", "origin", f"HEAD:refs/pull/{n}/head")
        heads[n] = sha
        base_repo.git("checkout", "-q", "main")
    monkeypatch.setattr(github, "api", lambda m, p, b=None: {"state": "open", "base": {"ref": "main"}, "head": {"sha": heads[int(p.rsplit("/", 1)[1])]},
                                                            "title": "T", "user": {"login": "dev"}, "draft": False})
    repo = resolve_repo(str(base_repo.root))
    out = {n: prepare_pr(repo, n) for n in (7, 8)}
    assert out[7]["worktree_path"] != out[8]["worktree_path"]
    assert base_repo.git("rev-parse", "--abbrev-ref", "HEAD").strip() == "main"  # user's checkout untouched
    results = {}
    for n, o in out.items():
        wt = resolve_repo(o["worktree_path"])
        st = Store(wt)
        results[n] = blast_radius(wt, o["base"], o["head"], st, load_policy(wt))
        st.close()
    assert results[7]["api_changes"][0]["new_signature"].endswith("currency)")
    assert results[8]["api_changes"][0]["new_signature"].endswith("region)")  # separate indexes, no cross-talk
    assert results[7]["review_id"] != results[8]["review_id"]
    # re-preparing an existing worktree works (new push to same PR)
    assert prepare_pr(repo, 7)["worktree_path"] == out[7]["worktree_path"]
