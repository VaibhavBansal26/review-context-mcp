import os, shutil, subprocess, tempfile, time, sys, json
from pathlib import Path
import mcp
src = Path(mcp.__file__).parent
root = Path(tempfile.mkdtemp(prefix="rw_")); shutil.copytree(src, root / "mcp", ignore=shutil.ignore_patterns("__pycache__"))
env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t", "REVIEW_CONTEXT_HOME": tempfile.mkdtemp()}
os.environ.update(env)
def sh(*a): subprocess.run(a, cwd=root, check=True, capture_output=True)
sh("git", "init", "-q", "-b", "main"); sh("git", "add", "-A"); sh("git", "commit", "-qm", "base")
from review_context_mcp.repo import resolve_repo, load_policy, index_repo
from review_context_mcp.store import Store
from review_context_mcp.review import Graph, blast_radius
repo = resolve_repo(str(root)); st = Store(repo); pol = load_policy(repo)
t = time.time(); stats = index_repo(repo, st, pol); print("cold index:", stats, f"{time.time()-t:.2f}s")
t = time.time(); stats = index_repo(repo, st, pol); print("warm index:", stats, f"{time.time()-t:.2f}s")
g = Graph(st)
cands = sorted(((len([r for r in rs if g.files[r['src_file']]['module'] != g.module(g.sym_by_q[q][0]['file'])]), q)
                for q, rs in g.refs_by_target.items() if q in g.sym_by_q and g.sym_by_q[q][0]["kind"] == "function" and g.sym_by_q[q][0]["public"]), reverse=True)[:5]
print("most-used public functions (cross-module refs):", cands)
target = cands[0][1]; sym = g.sym_by_q[target][0]; print("breaking:", target, sym["signature"], "in", sym["file"])
f = root / sym["file"]; bare = target.rsplit(".", 1)[-1]
txt = f.read_text(); new = txt.replace(f"def {bare}(", f"def {bare}(strict_mode: bool, ", 1); assert new != txt; f.write_text(new)
sh("git", "checkout", "-q", "-b", "feat"); sh("git", "commit", "-qam", "break it")
t = time.time(); br = blast_radius(repo, "main", "feat", st, pol); print(f"blast radius: {time.time()-t:.2f}s", "| parsed:", br["index"]["parsed"])
print("mode:", br["mode"]); a = br["api_changes"]; print("api_changes:", [(x["symbol"], x["change"], x["callers_total"], x["untouched_callers"]) for x in a])
print("dependents:", br["impacted_modules"]["dependents"]); print("tests referencing:", br["tests_referencing_changes"][:5])
print("parse errors in repo:", st.db.execute("select count(*) from files where error is not null").fetchone()[0])
