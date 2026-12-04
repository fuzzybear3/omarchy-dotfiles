#!/usr/bin/env python3
"""gitea-merge against a fake Gitea on localhost: no live forge is touched.

    python3 tests/test_gitea_merge.py

The fake serves only the endpoints the tool uses, caps every page at two
items (so paging is exercised), refuses requests without the test token,
and records every write. Each test states a forge and checks the writes.
"""
import json
import os
import socket
import subprocess
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

TOOL = Path(__file__).resolve().parent.parent / "home/.local/bin/gitea-merge"
REPO = "nmc/server-systems"
TOKEN = "test-token"
BASE_SHA = "b" * 40
CLAUDE = "Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
ANTIGRAVITY = "Agent: antigravity\nAgent-Terminal: dev-box-0/t14"
PAGE_CAP = 2


def commit(sha, message=f"a change\n\n{CLAUDE}\n", parents=1):
    return {"sha": sha, "parents": [{"sha": "p" * 40}] * parents,
            "commit": {"message": message}}


def pull(n, *, title=None, draft=False, base="main", user="stevenguido",
         body="What it does.\r\n", mergeable=True, behind=False):
    return {"number": n, "title": title or f"thing {n}", "draft": draft,
            "base": {"ref": base, "sha": BASE_SHA}, "user": {"login": user},
            "body": body, "mergeable": mergeable, "head": {"sha": f"{n:040x}"},
            "merge_base": "a" * 40 if behind else BASE_SHA}


class Forge:
    """The fake's state: PRs, their commits, CI per SHA, canned write answers."""

    def __init__(self, *pulls):
        self.pulls = {p["number"]: p for p in pulls}
        self.commits = {n: [commit(p["head"]["sha"])] for n, p in self.pulls.items()}
        self.ci = {p["head"]["sha"]: "success" for p in pulls}
        self.answer = {}      # (n, "merge"|"update") -> (code, message)
        self.writes = []      # (path with query, json body or None)

    def head(self, n):
        return self.pulls[n]["head"]["sha"]


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def reply(self, code, payload=None):
        data = b"" if payload is None else json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def route(self):
        if self.headers.get("Authorization") != f"token {TOKEN}":
            return self.reply(401, {"message": "token required"})
        url = urlsplit(self.path)
        q = {k: v[0] for k, v in parse_qs(url.query).items()}
        parts = url.path.removeprefix("/api/v1/").split("/")
        return url, q, parts

    def page(self, items, q):
        size = min(int(q.get("limit", 30)), PAGE_CAP)
        start = (int(q.get("page", 1)) - 1) * size
        self.reply(200, items[start:start + size])

    def do_GET(self):
        routed = self.route()
        if routed is None:
            return
        _, q, parts = routed
        forge = self.server.forge
        match parts:
            case ["user"]:
                self.reply(200, {"login": "stevenguido"})
            case ["repos", _, _]:
                self.reply(200, {"default_branch": "main"})
            case ["repos", _, _, "pulls"]:
                self.page(list(forge.pulls.values()), q)
            case ["repos", _, _, "pulls", n]:
                self.reply(200, forge.pulls[int(n)])
            case ["repos", _, _, "pulls", n, "commits"]:
                self.page(forge.commits[int(n)], q)
            case ["repos", _, _, "commits", sha, "status"]:
                state = forge.ci.get(sha)
                self.reply(200, {"state": state or "", "total_count": 1 if state else 0})
            case _:
                self.reply(404, {"message": "not faked"})

    def do_POST(self):
        routed = self.route()
        if routed is None:
            return
        url, _, parts = routed
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length)) if length else None
        forge = self.server.forge
        forge.writes.append((self.path.removeprefix("/api/v1"), body))
        code, message = forge.answer.get((int(parts[4]), parts[5]), (200, None))
        self.reply(code, {"message": message} if message else None)


class GiteaMerge(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        (root / "token").write_text(TOKEN + "\n")
        (root / "gitea").mkdir()
        self.write_config(f"http://127.0.0.1:{self.server.server_port}")

    def write_config(self, url):
        root = Path(self.tmp.name)
        (root / "gitea/config").write_text(
            f'GITEA_URL="{url}"\n'
            f'GITEA_MERGE_TOKEN_FILE="{root}/token"\n'
            f'GITEA_MERGE_REPOS="{REPO}"\n')

    def run_tool(self, forge):
        self.server.forge = forge
        env = {"PATH": os.environ["PATH"], "HOME": self.tmp.name,
               "XDG_CONFIG_HOME": self.tmp.name, "XDG_RUNTIME_DIR": self.tmp.name}
        out = subprocess.run([TOOL], env=env, capture_output=True, text=True, timeout=60)
        return out.returncode, out.stdout + out.stderr

    def test_touches_nothing_that_is_not_agents_finished_work(self):
        forge = Forge(
            pull(1, draft=True),
            pull(2, title="WIP: thing 2"),
            pull(3, base="app-core-permissions-1-docs"),
            pull(4, user="k-tsuji"),
            pull(5))
        # Three commits, so paging is needed to see that none names an agent.
        forge.commits[5] = [commit(forge.head(5), "a hand-made fix\n"),
                            commit("c2" * 20, "another\n"),
                            commit("c3" * 20, "and a third\n\nAgent: bash\n")]
        code, out = self.run_tool(forge)
        self.assertEqual((code, forge.writes), (0, []), out)
        self.assertIn("2 WIP passed over", out)
        self.assertIn("based on app-core-permissions-1-docs", out)
        self.assertIn("opened by k-tsuji", out)
        self.assertIn("#5     passed over: no commit names an agent; merge it by hand", out)

    def test_antigravity_stamped_pr_merges_without_claude_footer(self):
        forge = Forge(pull(10, body="Summary only, no footer."))
        forge.commits[10] = [
            commit(forge.head(10), f"feat: wire up notify\n\n{ANTIGRAVITY}\n"),
            commit("c1" * 20, "fix: edge case\n\nAgent: claude-code\nAgent-Terminal: dev-box-0/t12\n"),
        ]
        code, out = self.run_tool(forge)
        self.assertEqual(code, 0, out)
        self.assertEqual(forge.writes, [(f"/repos/{REPO}/pulls/10/merge", {
            "do": "squash", "merge_title_field": "thing 10 (#10)",
            "merge_message_field": "Agent: antigravity\nAgent: claude-code",
            "head_commit_id": forge.head(10)})], out)

    def test_a_pr_naming_no_agent_is_left_and_unstamped_commits_beside_one_merge(self):
        forge = Forge(pull(10), pull(11))
        forge.commits[10] = [
            commit(forge.head(10), "chore: manual tweak\n\nAgent: bash\n"),
        ]
        # A Gemini co-author line names an agent; a human commit beside it is fine.
        forge.commits[11] = [
            commit(forge.head(11), "fix: plain human commit\n\nSigned-off-by: Steven <s@example.com>\n"),
            commit("d2" * 20, "feat: the change\n\nCo-Authored-By: Gemini <noreply@google.com>\n"),
        ]
        code, out = self.run_tool(forge)
        self.assertEqual(code, 0, out)
        self.assertIn("#10    passed over: no commit names an agent; merge it by hand", out)
        self.assertEqual(forge.writes, [(f"/repos/{REPO}/pulls/11/merge", {
            "do": "squash", "merge_title_field": "thing 11 (#11)",
            "merge_message_field": "Co-Authored-By: Gemini <noreply@google.com>",
            "head_commit_id": forge.head(11)})], out)

    def test_squash_merges_the_oldest_green_pr_pinned_to_its_head_and_stops(self):
        forge = Forge(pull(11), pull(10))
        # Gitea's own update makes a merge commit without the trailer.
        forge.commits[10] = [commit(forge.head(10), "Merge branch 'main' into x\n", parents=2),
                             commit("c1" * 20)]
        code, out = self.run_tool(forge)
        self.assertEqual(code, 0, out)
        self.assertEqual(forge.writes, [(f"/repos/{REPO}/pulls/10/merge", {
            "do": "squash", "merge_title_field": "thing 10 (#10)",
            "merge_message_field": CLAUDE, "head_commit_id": forge.head(10)})], out)
        self.assertIn("not looked at this run: #11", out)

    def test_a_conflict_is_passed_over_and_the_next_behind_pr_is_updated(self):
        forge = Forge(pull(10, mergeable=False), pull(11, behind=True), pull(12))
        code, out = self.run_tool(forge)
        self.assertEqual(code, 0, out)
        self.assertEqual(forge.writes,
                         [(f"/repos/{REPO}/pulls/11/update?style=merge", None)], out)
        self.assertIn("#10    blocked: Gitea cannot merge it", out)

    def test_an_update_refused_for_conflict_is_reported_and_passed_over(self):
        forge = Forge(pull(10, behind=True), pull(11))
        forge.answer[(10, "update")] = (409, "merge failed because of conflict")
        code, out = self.run_tool(forge)
        self.assertEqual(code, 0, out)
        self.assertEqual([w[0] for w in forge.writes],
                         [f"/repos/{REPO}/pulls/10/update?style=merge",
                          f"/repos/{REPO}/pulls/11/merge"], out)

    def test_pending_ci_holds_the_queue_and_failed_ci_does_not(self):
        forge = Forge(pull(10), pull(11))
        forge.ci[forge.head(10)] = "pending"
        code, out = self.run_tool(forge)
        self.assertEqual((code, forge.writes), (0, []), out)
        self.assertIn("waiting: CI pending", out)

        forge = Forge(pull(10), pull(11))
        forge.ci[forge.head(10)] = "failure"
        code, out = self.run_tool(forge)
        self.assertEqual([w[0] for w in forge.writes],
                         [f"/repos/{REPO}/pulls/11/merge"], out)

    def test_no_ci_status_yet_is_waited_on_not_merged(self):
        forge = Forge(pull(10))
        del forge.ci[forge.head(10)]
        code, out = self.run_tool(forge)
        self.assertEqual((code, forge.writes), (0, []), out)
        self.assertIn("waiting: CI has not reported", out)

    def test_a_head_that_moved_during_the_checks_is_not_merged(self):
        forge = Forge(pull(10))
        forge.commits[10] = [commit("c1" * 20)]   # commits no longer end at the head
        code, out = self.run_tool(forge)
        self.assertEqual((code, forge.writes), (0, []), out)
        self.assertIn("head moved", out)

    def test_exit_codes(self):
        forge = Forge(pull(10))
        forge.answer[(10, "merge")] = (409, "head out of date")
        self.assertEqual(self.run_tool(forge)[0], 0)

        forge = Forge(pull(10))
        forge.answer[(10, "merge")] = (405, "Not allowed to merge")
        code, out = self.run_tool(forge)
        self.assertEqual(code, 1, out)
        self.assertIn("Not allowed to merge", out)

        with socket.socket() as s:   # a port nothing listens on
            s.bind(("127.0.0.1", 0))
            self.write_config(f"http://127.0.0.1:{s.getsockname()[1]}")
            self.assertEqual(self.run_tool(Forge())[0], 2)

        (Path(self.tmp.name) / "gitea/config").unlink()
        self.assertEqual(self.run_tool(Forge())[0], 3)


if __name__ == "__main__":
    unittest.main()
