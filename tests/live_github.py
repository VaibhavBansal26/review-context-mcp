"""Manual live test against a real GitHub PR. Usage: RCM_LIVE_POST=1 python tests/live_github.py <local_clone> <pr_number>
Without RCM_LIVE_POST=1 it stops after the dry run."""
import asyncio, json, os, sys
from mcp import Client, StdioServerParameters

repo, pr = sys.argv[1], int(sys.argv[2])

def data(r):
    assert not r.is_error, r.content[0].text
    return r.structured_content or json.loads(r.content[0].text)

async def main():
    params = StdioServerParameters(command=sys.executable, args=["-m", "review_context_mcp.server"], env={**os.environ})
    async with Client(params) as c:
        prep = data(await c.call_tool("review_prepare_pr", {"repo_path": repo, "pr_number": pr}))
        print("prepared:", prep["worktree_path"].split("/")[-2:], prep["base"], prep["head"][:10], "| author:", prep["author"])
        wt = prep["worktree_path"]
        br = data(await c.call_tool("review_get_blast_radius", {"repo_path": wt, "base": prep["base"], "head": prep["head"]}))
        print("mode:", br["mode"], "| api:", [(a["symbol"], a["change"], a["untouched_callers"]) for a in br["api_changes"]], "| reviewers:", br["suggested_reviewers"])
        rid = br["review_id"]
        bad = data(await c.call_tool("review_submit_finding", {"repo_path": wt, "review_id": rid, "file": "app/billing/invoice.py", "line_start": 1, "line_end": 1,
              "quote": "def total(items, tax_rate, discount)", "category": "correctness", "severity": "advisory", "message": "discount param is never validated anywhere."}))
        print("hallucinated finding accepted?", bad["accepted"], "->", bad.get("reason"))
        good = data(await c.call_tool("review_submit_finding", {"repo_path": wt, "review_id": rid, "file": "app/billing/invoice.py", "line_start": 1, "line_end": 1,
              "quote": "def total(items, tax_rate, currency):", "category": "api_contract_break", "severity": "blocking",
              "message": "`currency` is a new required parameter, but `checkout()` in app/orders/checkout.py and tests/test_invoice.py still call total(items, rate). Give it a default or update the callers.",
              "claim_type": "breaks_callers", "symbol": "app.billing.invoice.total"}))
        print("real finding:", good["accepted"], good["severity"], "evidence callers:", [(x["file"], x["line"]) for x in good["evidence"]["untouched_callers"]])
        dry = data(await c.call_tool("review_post_to_github", {"repo_path": wt, "review_id": rid, "pr_number": pr}))
        print("dry run:", {k: v for k, v in dry["would_post"].items() if k != "summary_markdown"})
        if os.environ.get("RCM_LIVE_POST") != "1":
            return
        real = data(await c.call_tool("review_post_to_github", {"repo_path": wt, "review_id": rid, "pr_number": pr, "dry_run": False}))
        print("POSTED:", real)
        again = data(await c.call_tool("review_post_to_github", {"repo_path": wt, "review_id": rid, "pr_number": pr, "dry_run": False}))
        print("second post:", again["posted"], "-", again["reason"])

asyncio.run(main())
