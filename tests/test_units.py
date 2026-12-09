import pytest
from review_context_mcp.repo import ReviewError, glob_to_re, load_codeowners, matches, module_of, owners_of, safe_ref, is_test_path
from review_context_mcp.review import parse_diff


@pytest.mark.parametrize("pat,path,ok", [
    ("**/migrations/**", "app/migrations/0001.py", True),
    ("**/migrations/**", "migrations/0001.py", True),
    ("**/migrations/**", "app/migration/0001.py", False),
    ("docs/**", "docs/a/b.md", True),
    ("docs/**", "xdocs/a.md", False),
    ("*.md", "README.md", True),
    ("*.md", "docs/README.md", False),
    ("**/*.md", "docs/README.md", True),
    ("**/*.md", "README.md", True),
    ("src/?.py", "src/a.py", True),
    ("a.b", "aXb", False),
])
def test_glob(pat, path, ok):
    assert matches(path, [pat]) is ok


def test_module_of():
    assert module_of("app/billing/invoice.py", 2) == "app/billing"
    assert module_of("app/billing/core/x.py", 2) == "app/billing"
    assert module_of("src/app/billing/x.py", 2) == "app/billing"
    assert module_of("setup.py", 2) == "(root)"
    assert module_of("app/x.py", 1) == "app"


def test_is_test_path():
    assert is_test_path("tests/unit/x.py") and is_test_path("app/test_x.py") and is_test_path("app/x_test.py")
    assert not is_test_path("app/contest.py") and not is_test_path("app/latest/x.py")


@pytest.mark.parametrize("ref", ["--output=/tmp/x", "-h", "a..b", "a b", "a;rm", "", "$(x)", "a\nb"])
def test_unsafe_refs_rejected(ref):
    with pytest.raises(ReviewError):
        safe_ref(ref)


@pytest.mark.parametrize("ref", ["main", "origin/main", "feature/x-1", "v1.2.3", "abc123", "HEAD~1", "HEAD^"])
def test_safe_refs_accepted(ref):
    assert safe_ref(ref) == ref


def test_codeowners_last_match_wins_and_anchoring(tmp_path):
    (tmp_path / ".github").mkdir()
    (tmp_path / ".github/CODEOWNERS").write_text("* @everyone\n/app/billing/ @billing # comment\n*.md @docs\n/app/billing/secret.py @sec @lead\n")
    rules = load_codeowners(tmp_path)
    assert owners_of(rules, "other/x.py") == ["@everyone"]
    assert owners_of(rules, "app/billing/x.py") == ["@billing"]
    assert owners_of(rules, "app/billing/secret.py") == ["@sec", "@lead"]
    assert owners_of(rules, "deep/dir/readme.md") == ["@docs"]
    assert owners_of(rules, "x/app/billing/y.py") == ["@everyone"]


def test_parse_diff_variants():
    diff = """diff --git a/a.py b/a.py
index 1..2 100644
--- a/a.py
+++ b/a.py
@@ -3 +3 @@ def f
-old
+new
@@ -10,0 +11,3 @@
+x
+y
+z
@@ -20,2 +23,0 @@
-gone
-gone2
diff --git a/new.py b/new.py
new file mode 100644
--- /dev/null
+++ b/new.py
@@ -0,0 +1,2 @@
+a
+b
diff --git a/dead.py b/dead.py
deleted file mode 100644
--- a/dead.py
+++ /dev/null
@@ -1,4 +0,0 @@
-a
diff --git a/o.py b/n.py
similarity index 90%
rename from o.py
rename to n.py
--- a/o.py
+++ b/n.py
@@ -1 +1 @@
-x
+y
diff --git a/img.png b/img.png
Binary files a/img.png and b/img.png differ
"""
    d = parse_diff(diff)
    assert d["a.py"].touch == [(3, 3), (11, 13), (23, 23)]  # single line, 3 added lines, pure deletion -> point
    assert d["new.py"].status == "added" and d["new.py"].touch == [(1, 2)]
    assert d["dead.py"].status == "deleted" and d["dead.py"].touch == [(1, 1)]
    assert d["n.py"].status == "renamed" and d["n.py"].old_path == "o.py"
    assert d["img.png"].touch == [] and d["img.png"].status == "modified"
