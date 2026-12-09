"""Index status and per-module context."""
from __future__ import annotations

import hashlib
import json

from .repo import Policy, ReviewError, git, list_source_files, load_codeowners, owners_of
from .parser_ts import INSTALL_HINT
from .review import CAP, Graph
from .store import Store


def index_status(repo, store: Store, pol: Policy) -> dict:
    g = Graph(store)
    on_disk, skipped_ts = list_source_files(repo, pol)
    stale = []
    for rel in on_disk:
        row = g.files.get(rel)
        if row is None:
            stale.append(rel)
        elif row["sha"] != hashlib.sha256((repo / rel).read_bytes()).hexdigest():
            stale.append(rel)
    missing = [p for p in g.files if p not in set(on_disk)]
    modules: dict[str, dict] = {}
    for p, f in g.files.items():
        m = modules.setdefault(f["module"], {"module": f["module"], "files": 0, "symbols": 0, "is_test": bool(f["is_test"])})
        m["files"] += 1
        m["symbols"] += len(g.syms_by_file.get(p, []))
    head = git(repo, "rev-parse", "HEAD", check=False).strip()
    return {
        "indexed": bool(g.files), "up_to_date": bool(g.files) and not stale and not missing,
        "indexed_head": (store.get_meta("indexed_head") or "")[:10], "current_head": head[:10],
        "files": len(g.files), "stale_or_unindexed_files": stale[:CAP], "stale_count": len(stale), "deleted_since_index": len(missing),
        "parse_errors": [{"file": p, "error": f["error"]} for p, f in g.files.items() if f["error"]][:CAP],
        "modules": sorted(modules.values(), key=lambda m: m["module"]),
        "typescript_files_skipped": len(skipped_ts),
        "hint": (INSTALL_HINT if skipped_ts else None) or (None if g.files and not stale and not missing else "Run review_index_repo (incremental, only changed files are re-parsed)."),
    }


def module_context(repo, store: Store, pol: Policy, module: str) -> dict:
    g = Graph(store)
    files = [p for p, f in g.files.items() if f["module"] == module]
    if not files:
        known = sorted({f["module"] for f in g.files.values()})
        raise ReviewError(f"Unknown module '{module}'. Known modules: {known[:40]}. Run review_index_repo if the index is empty.")
    out_deps: dict[str, int] = {}
    in_deps: dict[str, int] = {}
    tests: set[str] = set()
    for src, rs in g.refs_by_file.items():
        for r in rs:
            dst = g.target_file(r["target"])
            if not dst or dst == src:
                continue
            sm, dm = g.module(src), g.module(dst)
            if sm == dm:
                continue
            if sm == module:
                out_deps[dm] = out_deps.get(dm, 0) + 1
            if dm == module:
                in_deps[sm] = in_deps.get(sm, 0) + 1
                if g.files[src]["is_test"]:
                    tests.add(src)
    syms = [s for p in files for s in g.syms_by_file.get(p, []) if s["public"]]
    rules = load_codeowners(repo)
    owners = sorted({o for p in files for o in owners_of(rules, p)})
    return {
        "module": module,
        "files": [{"path": p, "is_test": bool(g.files[p]["is_test"])} for p in sorted(files)][:60],
        "public_api": [{"symbol": s["qualname"], "kind": s["kind"], "signature": s["signature"], "file": s["file"], "line": s["line"],
                        "external_callers": len([r for r in g.refs_by_target.get(s["qualname"], []) if g.module(r["src_file"]) != module])}
                       for s in sorted(syms, key=lambda s: s["qualname"])][:80],
        "depends_on": dict(sorted(out_deps.items(), key=lambda kv: -kv[1])[:CAP]),
        "depended_on_by": dict(sorted(in_deps.items(), key=lambda kv: -kv[1])[:CAP]),
        "tests_touching_module": sorted(tests)[:CAP],
        "owners": owners,
        "caveat": "Graph is built statically; dynamic dispatch, reflection and instance-method calls on variables are not resolved.",
    }
