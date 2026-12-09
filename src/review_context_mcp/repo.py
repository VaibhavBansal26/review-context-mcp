"""Git access, policy loading, scope matching, CODEOWNERS and incremental indexing."""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from mcp.server.mcpserver.exceptions import ToolError

from .parser import TS_EXTS, parse_source
from .parser_ts import INSTALL_HINT
from .store import Store

MAX_FILE_BYTES = 1_000_000
_REF_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_./@^~-]*$")


class ReviewError(ToolError):
    """User-facing error: the message says how to recover."""


# ---- git ---------------------------------------------------------------

def git(repo: Path, *args: str, check: bool = True) -> str:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C"}
    p = subprocess.run(["git", "-c", "core.quotepath=false", "-C", str(repo), *args],
                       capture_output=True, text=True, timeout=120, env=env)
    if p.returncode != 0 and check:
        raise ReviewError(f"git {args[0]} failed: {p.stderr.strip() or p.stdout.strip()}")
    return p.stdout


def resolve_repo(path: str) -> Path:
    p = Path(path).expanduser()
    if not p.is_dir():
        raise ReviewError(f"repo_path '{path}' is not a directory. Pass the absolute path of a local git checkout.")
    try:
        top = git(p, "rev-parse", "--show-toplevel").strip()
    except (ReviewError, FileNotFoundError):
        raise ReviewError(f"'{path}' is not inside a git repository (or git is not installed).")
    return Path(top).resolve()


def safe_ref(ref: str) -> str:
    if not _REF_RE.match(ref) or ".." in ref:
        raise ReviewError(f"Invalid git ref '{ref}'. Use a branch name, tag or commit SHA.")
    return ref


def rev(repo: Path, ref: str) -> str:
    out = git(repo, "rev-parse", "--verify", "--quiet", safe_ref(ref) + "^{commit}", check=False).strip()
    if not out:
        raise ReviewError(f"Cannot resolve ref '{ref}'. Check the name, or `git fetch` it first (remote branches look like 'origin/main'), or pass a commit SHA.")
    return out


# ---- glob / policy ------------------------------------------------------

def glob_to_re(pattern: str) -> re.Pattern[str]:
    i, out = 0, ""
    while i < len(pattern):
        c = pattern[i]
        if pattern.startswith("**/", i):
            out += "(?:.*/)?"; i += 3; continue
        if pattern.startswith("**", i):
            out += ".*"; i += 2; continue
        if c == "*":
            out += "[^/]*"
        elif c == "?":
            out += "[^/]"
        else:
            out += re.escape(c)
        i += 1
    return re.compile("^" + out + "$")


def matches(path: str, patterns: list[str]) -> bool:
    return any(glob_to_re(p).match(path) for p in patterns)


@dataclass
class Policy:
    include: list[str] = field(default_factory=lambda: ["**"])
    ignore: list[str] = field(default_factory=lambda: [
        "**/migrations/**", "**/*_pb2.py", "**/*_pb2_grpc.py", "**/generated/**", "**/vendor/**", "**/node_modules/**"])
    blocking: list[str] = field(default_factory=lambda: ["api_contract_break"])
    max_inline_comments: int = 10
    auto_approve_paths: list[str] = field(default_factory=lambda: ["docs/**", "**/*.md", "**/*.rst", "**/*.txt"])
    auto_approve_max_lines: int = 50
    light_max_lines: int = 20
    module_depth: int = 2
    gh_request_changes: bool = True   # allow REQUEST_CHANGES when a verified blocking finding exists
    gh_approve: bool = False          # allow APPROVE on clean light reviews (off by default)
    gh_post_clean: bool = False       # post a review even when there is nothing to say
    checks: dict = field(default_factory=dict)   # name -> {command, parser, kind, timeout, ...}; run only if the operator opts in
    jira: dict = field(default_factory=dict)     # {project_keys, require_ticket}

    def in_scope(self, path: str) -> bool:
        return matches(path, self.include) and not matches(path, self.ignore)

    def as_dict(self) -> dict:
        return self.__dict__.copy()


def load_policy(repo: Path, ref: str | None = None) -> Policy:
    """Load .review/policy.toml from the working tree, or from commit `ref` when given.

    Reviews load it from the base branch tip so a pull request cannot rewrite the rules (scope, blocking categories,
    check commands) that are used to judge it. A policy that does not exist at `ref` means defaults."""
    pol = Policy()
    if ref is None:
        f = repo / ".review" / "policy.toml"
        if not f.is_file():
            return pol
        try:
            text = f.read_text()
        except OSError as e:
            raise ReviewError(f".review/policy.toml is invalid: {e}")
    else:
        text = git(repo, "show", f"{ref}:.review/policy.toml", check=False)
        if not text:
            return pol
    try:
        d = tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        raise ReviewError(f".review/policy.toml is invalid: {e}")
    s, r, a, ix = d.get("scope", {}), d.get("rules", {}), d.get("auto_approve", {}), d.get("index", {})
    pol.include = s.get("include", pol.include)
    pol.ignore = s.get("ignore", pol.ignore)
    pol.blocking = r.get("blocking", pol.blocking)
    pol.max_inline_comments = int(r.get("max_inline_comments", pol.max_inline_comments))
    pol.light_max_lines = int(r.get("light_max_lines", pol.light_max_lines))
    pol.auto_approve_paths = a.get("paths", pol.auto_approve_paths)
    pol.auto_approve_max_lines = int(a.get("max_lines", pol.auto_approve_max_lines))
    pol.module_depth = int(ix.get("module_depth", pol.module_depth))
    gh = d.get("github", {})
    pol.gh_request_changes = bool(gh.get("request_changes", pol.gh_request_changes))
    pol.gh_approve = bool(gh.get("approve", pol.gh_approve))
    pol.gh_post_clean = bool(gh.get("post_clean_reviews", pol.gh_post_clean))
    pol.checks = _parse_checks(d.get("checks", {}))
    pol.jira = _parse_jira(d.get("jira", {}))
    return pol


CHECK_PARSERS = {"ruff", "eslint", "sarif", "junit", "exit_code"}
CHECK_KINDS = {"test", "lint", "security"}


def _parse_checks(raw: dict) -> dict:
    out = {}
    for name, c in (raw or {}).items():
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,40}", name):
            raise ReviewError(f"[checks.{name}] has an invalid name: use letters, digits, '_', '-', '.'")
        cmd = c.get("command")
        if not (isinstance(cmd, list) and cmd and all(isinstance(x, str) for x in cmd)):
            raise ReviewError(f"[checks.{name}] command must be a list of strings (an argv, no shell), e.g. [\"ruff\", \"check\", \"--output-format=json\"]")
        parser = c.get("parser", "exit_code")
        kind = c.get("kind", "lint")
        if parser not in CHECK_PARSERS or kind not in CHECK_KINDS:
            raise ReviewError(f"[checks.{name}] parser must be one of {sorted(CHECK_PARSERS)} and kind one of {sorted(CHECK_KINDS)}")
        out[name] = {"command": cmd, "parser": parser, "kind": kind, "timeout": min(int(c.get("timeout", 300)), 1800),
                     "output_file": c.get("output_file"), "env": [str(e) for e in c.get("env", [])],
                     "ok_exit_codes": [int(x) for x in c.get("ok_exit_codes", [0])]}
    return out


def _parse_jira(raw: dict) -> dict:
    if not raw:
        return {}
    keys = [str(k).upper() for k in raw.get("project_keys", [])]
    if any(not re.fullmatch(r"[A-Z][A-Z0-9_]{1,15}", k) for k in keys):
        raise ReviewError("[jira] project_keys must look like ['PAY', 'CORE']")
    field_ = raw.get("acceptance_field")
    if field_ is not None and not re.fullmatch(r"customfield_\d{3,8}", str(field_)):
        raise ReviewError("[jira] acceptance_field must look like 'customfield_10042'")
    return {"project_keys": keys, "require_ticket": bool(raw.get("require_ticket", False)), "acceptance_field": field_}


# ---- CODEOWNERS ----------------------------------------------------------

def load_codeowners(repo: Path) -> list[tuple[re.Pattern[str], list[str]]]:
    for rel in (".github/CODEOWNERS", "CODEOWNERS", "docs/CODEOWNERS"):
        f = repo / rel
        if f.is_file():
            rules = []
            for line in f.read_text(errors="replace").splitlines():
                line = line.split("#", 1)[0].strip()
                if not line:
                    continue
                pat, *owners = line.split()
                if not owners:
                    continue
                anchored = pat.startswith("/")
                p = pat.lstrip("/")
                if p.endswith("/"):
                    p += "**"
                if not anchored and "/" not in p:
                    p = "**/" + p
                rules.append((glob_to_re(p), owners))
            return rules
    return []


def owners_of(rules, path: str) -> list[str]:
    result: list[str] = []
    for rx, owners in rules:
        if rx.match(path):
            result = owners
    return result


# ---- modules / indexing ---------------------------------------------------

def module_of(rel: str, depth: int) -> str:
    parts = rel.split("/")[:-1]
    if parts and parts[0] == "src":
        parts = parts[1:]
    return "/".join(parts[:depth]) or "(root)"


def is_test_path(rel: str) -> bool:
    parts = rel.split("/")
    name = parts[-1]
    return (any(p in ("tests", "test", "testing") for p in parts[:-1])
            or name.startswith("test_") or name.endswith("_test.py") or name == "conftest.py"
            or any(p == "__tests__" for p in parts[:-1]) or bool(re.search(r"\.(test|spec)\.[cm]?[jt]sx?$", name)))


def list_py_files(repo: Path) -> list[str]:
    out = git(repo, "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", "*.py")
    return sorted({p for p in out.split("\0") if p and (repo / p).is_file()})


def list_ts_files(repo: Path) -> list[str]:
    out = git(repo, "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", *[f"*{e}" for e in TS_EXTS])
    return sorted({p for p in out.split("\0") if p and (repo / p).is_file()})


def list_source_files(repo: Path, pol: Policy | None = None) -> tuple[list[str], list[str]]:
    """(files to index, TypeScript/JavaScript files skipped because the optional parser is not installed)."""
    py = list_py_files(repo)
    ts = [p for p in list_ts_files(repo) if pol is None or pol.in_scope(p)]
    from .parser_ts import available
    return (sorted(py + ts), []) if available() else (py, ts)


def index_repo(repo: Path, store: Store, pol: Policy, force: bool = False) -> dict:
    db = store.db
    existing = {r["path"]: (r["sha"], r["module"]) for r in db.execute("SELECT path, sha, module FROM files")}
    current, skipped_ts = list_source_files(repo, pol)
    parsed_n = unchanged = errors = 0
    for rel in current:
        module = module_of(rel, pol.module_depth)
        full = repo / rel
        try:
            if full.stat().st_size > MAX_FILE_BYTES:
                raise ValueError("skipped: file larger than 1MB")
            data = full.read_bytes()
        except (OSError, ValueError) as e:
            store.delete_file(rel)
            db.execute("INSERT INTO files(path,module,dotted,sha,is_test,error,exports) VALUES(?,?,?,?,?,?,NULL)",
                       (rel, module, "", "", int(is_test_path(rel)), str(e)))
            errors += 1
            continue
        sha = hashlib.sha256(data).hexdigest()
        if not force and existing.get(rel) == (sha, module):
            unchanged += 1
            continue
        p = parse_source(data.decode("utf-8", errors="replace"), rel)
        store.delete_file(rel)
        db.execute("INSERT INTO files(path,module,dotted,sha,is_test,error,exports) VALUES(?,?,?,?,?,?,?)",
                   (rel, module, p.dotted, sha, int(is_test_path(rel)), p.error,
                    json.dumps(p.exports) if p.exports is not None else None))
        db.executemany("INSERT INTO symbols(qualname,file,kind,line,end_line,public,signature,decorators) VALUES(?,?,?,?,?,?,?,?)",
                       [(s.qualname, rel, s.kind, s.line, s.end_line, int(s.public), s.signature, json.dumps(s.decorators)) for s in p.symbols])
        db.executemany("INSERT INTO refs(src_file,target,kind,line) VALUES(?,?,?,?)", [(rel, r.target, r.kind, r.line) for r in p.refs])
        db.executemany("INSERT INTO idents(file,name) VALUES(?,?)", [(rel, n) for n in p.idents])
        parsed_n += 1
        errors += 1 if p.error else 0
    removed = [p for p in existing if p not in set(current)]
    for p in removed:
        store.delete_file(p)
    store.set_meta("indexed_head", git(repo, "rev-parse", "HEAD", check=False).strip())
    store.set_meta("module_depth", str(pol.module_depth))
    db.commit()
    return {"files_total": len(current), "parsed": parsed_n, "unchanged": unchanged,
            "removed": len(removed), "parse_errors": errors,
            **({"typescript_files_skipped": len(skipped_ts), "hint": INSTALL_HINT} if skipped_ts else {})}
