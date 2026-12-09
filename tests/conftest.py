import os, subprocess
from pathlib import Path
import pytest

ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}


class Repo:
    def __init__(self, root: Path):
        self.root = root
        root.mkdir(parents=True, exist_ok=True)
        self.git("init", "-q", "-b", "main")

    def git(self, *a):
        return subprocess.run(["git", *a], cwd=self.root, check=True, capture_output=True, text=True, env={**os.environ, **ENV}).stdout

    def write(self, rel, text):
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)

    def commit(self, msg="c"):
        self.git("add", "-A")
        self.git("commit", "-qm", msg)

    def branch(self, name, frm="main"):
        self.git("checkout", "-q", "-b", name, frm)


@pytest.fixture(autouse=True)
def _home(tmp_path, monkeypatch):
    monkeypatch.setenv("REVIEW_CONTEXT_HOME", str(tmp_path / "home"))
    for k, v in ENV.items():
        monkeypatch.setenv(k, v)


@pytest.fixture
def repo(tmp_path):
    return Repo(tmp_path / "repo")


@pytest.fixture
def base_repo(repo):
    """main has a small package; caller modules and a test."""
    repo.root.mkdir(parents=True, exist_ok=True)
    repo.write("app/__init__.py", "")
    repo.write("app/billing/__init__.py", "")
    repo.write("app/orders/__init__.py", "")
    repo.write("app/billing/invoice.py", "def total(items, tax_rate):\n    return sum(items) * (1 + tax_rate)\n\n\ndef helper(x):\n    return x\n")
    repo.write("app/orders/checkout.py", "from app.billing.invoice import total, helper\n\n\ndef checkout(items):\n    return total(items, 0.1) + helper(1)\n")
    repo.write("tests/test_invoice.py", "from app.billing.invoice import total\n\n\ndef test_total():\n    assert total([1], 0) == 1\n")
    repo.write("docs/readme.md", "# docs\n")
    repo.commit("base")
    return repo


@pytest.fixture
def ctx(base_repo):
    """Returns a function review(head) -> (repo_path, store, policy, blast_radius_result) for a branch already created."""
    from review_context_mcp.repo import load_policy, resolve_repo
    from review_context_mcp.review import blast_radius
    from review_context_mcp.store import Store

    def run(head="feature", base="main"):
        base_repo.git("checkout", "-q", head)
        path = resolve_repo(str(base_repo.root))
        store, pol = Store(path), load_policy(path)
        return path, store, pol, blast_radius(path, base, head, store, pol)
    return run
