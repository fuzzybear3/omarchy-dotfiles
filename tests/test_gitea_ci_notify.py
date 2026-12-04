#!/usr/bin/env python3
"""gitea-ci-notify and prepare-commit-msg against a fake Gitea and stub hc/notify-send.

    python3 tests/test_gitea_ci_notify.py

No live forge, hc daemon, or desktop notification daemon is touched.
"""
import json
import os
import socket
import stat
import subprocess
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parent.parent
TOOL = ROOT / "home/.local/bin/gitea-ci-notify"
HOOK = ROOT / "home/.config/git/hooks/prepare-commit-msg"
REPO = "nmc/server-systems"
TOKEN = "test-token"
PAGE_CAP = 2


def commit(sha, message="feat: work\n", parents=1):
    return {"sha": sha, "parents": [{"sha": "p" * 40}] * parents,
            "commit": {"message": message}}


def pull(n, *, title=None, draft=False, base="main", user="stevenguido",
         head=None, html_url=None):
    return {
        "number": n,
        "title": title or f"thing {n}",
        "draft": draft,
        "base": {"ref": base},
        "user": {"login": user},
        "head": {"sha": head or f"{n:040x}"},
        "html_url": html_url,
    }


def status_entry(context, status="failure", target_url=""):
    return {"context": context, "status": status, "target_url": target_url}


class Forge:
    """Fake Gitea state for gitea-ci-notify."""

    def __init__(self, *pulls):
        self.pulls = {p["number"]: p for p in pulls}
        self.commits = {n: [commit(p["head"]["sha"])] for n, p in self.pulls.items()}
        self.statuses = {}   # sha -> {"state": ..., "total_count": ..., "statuses": [...]}
        self.comments = {n: [] for n in self.pulls}
        self.jobs = {}       # run_id (str) -> list of job dicts
        self.logs = {}       # job_id (str) -> plain text log
        self.comment_answer = {}  # n -> (code, message)
        self.posted_comments = []  # (n, body)

    def head(self, n):
        return self.pulls[n]["head"]["sha"]


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def reply_json(self, code, payload=None):
        data = b"" if payload is None else json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def reply_text(self, code, text):
        data = text.encode()
        self.send_response(code)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def route(self):
        if self.headers.get("Authorization") != f"token {TOKEN}":
            self.reply_json(401, {"message": "token required"})
            return None
        url = urlsplit(self.path)
        q = {k: v[0] for k, v in parse_qs(url.query).items()}
        parts = url.path.removeprefix("/api/v1/").split("/")
        return url, q, parts

    def page(self, items, q):
        size = min(int(q.get("limit", 30)), PAGE_CAP)
        start = (int(q.get("page", 1)) - 1) * size
        self.reply_json(200, items[start:start + size])

    def do_GET(self):
        routed = self.route()
        if routed is None:
            return
        _, q, parts = routed
        forge = self.server.forge
        match parts:
            case ["user"]:
                self.reply_json(200, {"login": "stevenguido"})
            case ["repos", _, _]:
                self.reply_json(200, {"default_branch": "main"})
            case ["repos", _, _, "pulls"]:
                self.page(list(forge.pulls.values()), q)
            case ["repos", _, _, "pulls", n, "commits"]:
                self.page(forge.commits[int(n)], q)
            case ["repos", _, _, "commits", sha, "status"]:
                st = forge.statuses.get(sha, {"state": "", "total_count": 0, "statuses": []})
                self.reply_json(200, st)
            case ["repos", _, _, "issues", n, "comments"]:
                self.page(forge.comments.get(int(n), []), q)
            case ["repos", _, _, "actions", "runs", run_id, "jobs"]:
                if run_id in forge.jobs:
                    self.reply_json(200, {"total_count": len(forge.jobs[run_id]),
                                          "jobs": forge.jobs[run_id]})
                else:
                    self.reply_json(404, {"message": "run not found"})
            case ["repos", _, _, "actions", "jobs", job_id, "logs"]:
                if job_id in forge.logs:
                    self.reply_text(200, forge.logs[job_id])
                else:
                    self.reply_json(404, {"message": "logs not found"})
            case _:
                self.reply_json(404, {"message": "not faked"})

    def do_POST(self):
        routed = self.route()
        if routed is None:
            return
        _, _, parts = routed
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length)) if length else None
        forge = self.server.forge
        match parts:
            case ["repos", _, _, "issues", n, "comments"]:
                num = int(n)
                code, message = forge.comment_answer.get(num, (201, None))
                if 200 <= code < 300:
                    forge.posted_comments.append((num, body["body"]))
                    forge.comments.setdefault(num, []).append(
                        {"id": len(forge.comments.get(num, [])) + 1, "body": body["body"]})
                    self.reply_json(code, {"id": len(forge.comments[num]), "body": body["body"]})
                else:
                    self.reply_json(code, {"message": message or "error"})
            case _:
                self.reply_json(404, {"message": "not faked"})


def write_executable(path: Path, content: str):
    path.write_text(content)
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


HC_STUB = """#!/usr/bin/env python3
import json, os, sys
from pathlib import Path

state = json.loads(Path(os.environ["STUB_HC_STATE"]).read_text())
log = Path(os.environ["STUB_LOG"])
with log.open("a") as fh:
    fh.write(json.dumps({"cmd": "hc", "argv": sys.argv[1:]}) + "\\n")

args = sys.argv[1:]
if len(args) >= 2 and args[0] == "get":
    addr = args[1]
    if addr in state:
        entry = state[addr]
        if isinstance(entry, dict) and entry.get("__exit__"):
            sys.stderr.write(entry.get("stderr", "error\\n"))
            sys.exit(entry["__exit__"])
        print(json.dumps(entry))
        sys.exit(0)
    sys.stderr.write(f"terminal {addr} not found\\n")
    sys.exit(1)
elif len(args) >= 3 and args[0] == "send":
    addr = args[1]
    if state.get("__send_fail__") == addr:
        sys.exit(1)
    sys.exit(0)
sys.exit(2)
"""

NOTIFY_STUB = """#!/usr/bin/env python3
import json, os, sys
from pathlib import Path

log = Path(os.environ["STUB_LOG"])
with log.open("a") as fh:
    fh.write(json.dumps({"cmd": "notify-send", "argv": sys.argv[1:]}) + "\\n")
"""


class GiteaCiNotify(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.base_url = f"http://127.0.0.1:{cls.server.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        (root / "token").write_text(TOKEN + "\n")
        (root / "gitea").mkdir()
        self.bin_dir = root / "bin"
        self.bin_dir.mkdir()
        write_executable(self.bin_dir / "hc", HC_STUB)
        write_executable(self.bin_dir / "notify-send", NOTIFY_STUB)
        self.hc_state_file = root / "hc_state.json"
        self.log_file = root / "stub.jsonl"
        self.write_config(self.base_url)
        self.host = socket.gethostname()

    def write_config(self, url):
        root = Path(self.tmp.name)
        (root / "gitea/config").write_text(
            f'GITEA_URL="{url}"\n'
            f'GITEA_MERGE_TOKEN_FILE="{root}/token"\n'
            f'GITEA_MERGE_REPOS="{REPO}"\n')

    def run_tool(self, forge, hc_state=None):
        self.server.forge = forge
        self.hc_state_file.write_text(json.dumps(hc_state or {}))
        self.log_file.write_text("")
        env = {
            "PATH": f"{self.bin_dir}:{os.environ['PATH']}",
            "HOME": self.tmp.name,
            "XDG_CONFIG_HOME": self.tmp.name,
            "XDG_RUNTIME_DIR": self.tmp.name,
            "STUB_HC_STATE": str(self.hc_state_file),
            "STUB_LOG": str(self.log_file),
        }
        out = subprocess.run([TOOL], env=env, capture_output=True, text=True, timeout=60)
        events = [json.loads(line) for line in self.log_file.read_text().splitlines() if line.strip()]
        return out.returncode, out.stdout + out.stderr, events

    def test_one_comment_per_head_sha_and_new_sha_gets_new_comment(self):
        pr = pull(42, html_url=f"{self.base_url}/{REPO}/pulls/42")
        forge = Forge(pr)
        head1 = forge.head(42)
        forge.commits[42] = [
            commit(head1, "Merge branch 'main' into feat\n", parents=2),
            commit("c1" * 20, f"feat: work\n\nAgent: antigravity\nAgent-Terminal: {self.host}/t14\n"),
        ]
        forge.statuses[head1] = {
            "state": "failure",
            "total_count": 2,
            "statuses": [
                status_entry("ci / rust (pull_request)", "success", f"/{REPO}/actions/runs/500/jobs/901"),
                status_entry("ci / integration (pull_request)", "failure", f"/{REPO}/actions/runs/500/jobs/902"),
            ],
        }
        forge.jobs["500"] = [
            {"id": 901, "name": "rust", "status": "completed", "conclusion": "success"},
            {"id": 902, "name": "integration", "status": "completed", "conclusion": "failure"},
        ]
        # 55 lines of log -> only last 40 lines should be included
        forge.logs["902"] = "\n".join(f"log-line-{i:02d}" for i in range(1, 56)) + "\n"
        # Pre-existing unrelated comments so paging (> PAGE_CAP) is exercised
        forge.comments[42] = [{"id": 1, "body": "first note"}, {"id": 2, "body": "second note"}]

        hc_state = {"t14": {"state": "live", "status": {"app": "antigravity", "state": "idle"},
                            "foreground": {"name": "agy"}}}
        code, out, events = self.run_tool(forge, hc_state)
        self.assertEqual(code, 0, out)
        self.assertEqual(len(forge.posted_comments), 1, out)
        num, body = forge.posted_comments[0]
        self.assertEqual(num, 42)
        self.assertIn(f"<!-- gitea-ci-notify sha={head1} -->", body)
        self.assertIn(f"[`ci / integration (pull_request)`]({self.base_url}/{REPO}/actions/runs/500/jobs/902)", body)
        self.assertIn("<details>", body)
        self.assertIn("log-line-55", body)
        self.assertIn("log-line-16", body)
        self.assertNotIn("log-line-15", body)

        sends = [e["argv"] for e in events if e["cmd"] == "hc" and e["argv"][0] == "send"]
        toasts = [e for e in events if e["cmd"] == "notify-send"]
        self.assertEqual(len(sends), 1, events)
        self.assertEqual(sends[0][1], "t14")
        self.assertIn(f"{REPO}#42 at {head1[:8]}", sends[0][2])
        self.assertIn("ci / integration (pull_request)", sends[0][2])
        self.assertIn(f"{self.base_url}/{REPO}/pulls/42", sends[0][2])
        self.assertEqual(toasts, [])

        # Second run on same head SHA: does nothing (dedupe comment is on page 2!)
        code, out, events = self.run_tool(forge, hc_state)
        self.assertEqual(code, 0, out)
        self.assertEqual(len(forge.posted_comments), 1)
        self.assertEqual(events, [])

        # New head SHA fails -> posts a new comment and notifies again
        head2 = "f" * 40
        forge.pulls[42]["head"]["sha"] = head2
        forge.commits[42] = [
            commit(head2, f"fix: retry\n\nAgent: antigravity\nAgent-Terminal: {self.host}/t14\n"),
        ]
        forge.statuses[head2] = {
            "state": "error",
            "total_count": 1,
            "statuses": [status_entry("ci / checks", "error", f"/{REPO}/actions/runs/501/jobs/903")],
        }
        forge.jobs["501"] = [{"id": 903, "name": "checks", "status": "completed", "conclusion": "failure"}]
        forge.logs["903"] = "boom on second commit\n"

        code, out, events = self.run_tool(forge, hc_state)
        self.assertEqual(code, 0, out)
        self.assertEqual(len(forge.posted_comments), 2)
        self.assertIn(f"<!-- gitea-ci-notify sha={head2} -->", forge.posted_comments[1][1])
        self.assertIn("boom on second commit", forge.posted_comments[1][1])
        sends = [e["argv"] for e in events if e["cmd"] == "hc" and e["argv"][0] == "send"]
        self.assertEqual(len(sends), 1)
        self.assertIn(head2[:8], sends[0][2])

    def test_owner_on_another_host_uses_host_slash_terminal(self):
        pr = pull(15)
        forge = Forge(pr)
        head = forge.head(15)
        forge.commits[15] = [
            commit(head, "feat: remote\n\nAgent: claude-code\nAgent-Terminal: server-1/t9\n"),
        ]
        forge.statuses[head] = {
            "state": "failure",
            "total_count": 1,
            "statuses": [status_entry("ci / rust", "failure")],
        }
        hc_state = {"server-1/t9": {"state": "live", "agent": "claude-code"}}
        code, out, events = self.run_tool(forge, hc_state)
        self.assertEqual(code, 0, out)
        gets = [e["argv"] for e in events if e["cmd"] == "hc" and e["argv"][0] == "get"]
        sends = [e["argv"] for e in events if e["cmd"] == "hc" and e["argv"][0] == "send"]
        self.assertEqual(gets, [["get", "server-1/t9", "--json"]])
        self.assertEqual(len(sends), 1)
        self.assertEqual(sends[0][1], "server-1/t9")
        self.assertEqual([e for e in events if e["cmd"] == "notify-send"], [])

    def test_owner_is_the_newest_stamped_commit_merges_included(self):
        pr = pull(16)
        forge = Forge(pr)
        head = forge.head(16)
        # Newest first, as Gitea lists them: Gitea's own update merge (no
        # trailers), an agent's merge of main (stamped), the original work.
        forge.commits[16] = [
            commit(head, "Merge branch 'main' into feat\n", parents=2),
            commit("m1" * 20, f"Merge branch 'main' into feat\n\nAgent: antigravity\nAgent-Terminal: {self.host}/t20\n", parents=2),
            commit("c1" * 20, f"feat: work\n\nAgent: claude-code\nAgent-Terminal: {self.host}/t9\n"),
        ]
        forge.statuses[head] = {
            "state": "failure",
            "total_count": 1,
            "statuses": [status_entry("ci / test", "failure")],
        }
        hc_state = {"t20": {"state": "live", "agent": "antigravity"},
                    "t9": {"state": "live", "agent": "claude-code"}}
        code, out, events = self.run_tool(forge, hc_state)
        self.assertEqual(code, 0, out)
        sends = [e["argv"] for e in events if e["cmd"] == "hc" and e["argv"][0] == "send"]
        self.assertEqual([s[1] for s in sends], ["t20"], events)

    def test_bash_terminal_never_gets_hc_send_and_toasts_instead(self):
        # Three PRs covering all non-agent / shell shapes:
        # 1: .agent == "bash", 2: real hc get shape (.status == null, fg bash),
        # 3: stale status.app == claude-code while foreground is bash
        p1, p2, p3 = pull(1), pull(2), pull(3)
        forge = Forge(p1, p2, p3)
        for n, term in [(1, "t1"), (2, "t2"), (3, "t3")]:
            head = forge.head(n)
            forge.commits[n] = [commit(head, f"work\n\nAgent-Terminal: {self.host}/{term}\n")]
            forge.statuses[head] = {
                "state": "failure",
                "total_count": 1,
                "statuses": [status_entry("ci / test", "failure")],
            }
        hc_state = {
            "t1": {"state": "live", "agent": "bash"},
            "t2": {"state": "live", "status": None, "foreground": {"name": "bash"}},
            "t3": {"state": "live", "status": {"app": "claude-code", "state": "done"},
                   "foreground": {"name": "bash"}},
        }
        code, out, events = self.run_tool(forge, hc_state)
        self.assertEqual(code, 0, out)
        sends = [e for e in events if e["cmd"] == "hc" and e["argv"][0] == "send"]
        toasts = [e["argv"] for e in events if e["cmd"] == "notify-send"]
        self.assertEqual(sends, [], "MUST NEVER hc send to a bash terminal")
        self.assertEqual(len(toasts), 3, toasts)
        for n, argv in zip([1, 2, 3], toasts):
            self.assertIn("-u", argv)
            self.assertEqual(argv[argv.index("-u") + 1], "critical")
            joined = " ".join(argv)
            self.assertIn(f"{self.base_url}/{REPO}/pulls/{n}", joined)
            self.assertIn(f"{self.host}/t{n}", joined)

    def test_no_trailer_or_gone_owner_sends_critical_toast(self):
        p1, p2 = pull(20), pull(21)
        forge = Forge(p1, p2)
        forge.commits[20] = [commit(forge.head(20), "old commit without trailers\n")]
        forge.commits[21] = [commit(forge.head(21), f"work\n\nAgent-Terminal: {self.host}/t99\n")]
        for n in (20, 21):
            forge.statuses[forge.head(n)] = {
                "state": "failure",
                "total_count": 1,
                "statuses": [status_entry("ci / test", "failure")],
            }
        # t99 is finished (not live)
        hc_state = {"t99": {"state": "finished", "status": {"app": "claude-code"}}}
        code, out, events = self.run_tool(forge, hc_state)
        self.assertEqual(code, 0, out)
        self.assertEqual(len(forge.posted_comments), 2)
        sends = [e for e in events if e["cmd"] == "hc" and e["argv"][0] == "send"]
        toasts = [e["argv"] for e in events if e["cmd"] == "notify-send"]
        self.assertEqual(sends, [])
        self.assertEqual(len(toasts), 2)
        self.assertIn(f"{self.base_url}/{REPO}/pulls/20", " ".join(toasts[0]))
        self.assertIn(f"{self.host}/t99", " ".join(toasts[1]))
        self.assertIn(f"{self.base_url}/{REPO}/pulls/21", " ".join(toasts[1]))

    def test_green_pending_none_and_ineligible_prs_do_nothing(self):
        forge = Forge(
            pull(1),                                    # green
            pull(2),                                    # pending
            pull(3),                                    # no status
            pull(4, draft=True),                        # failing but draft
            pull(5, title="WIP: broken"),               # failing but WIP
            pull(6, base="other-branch"),               # failing but stacked
            pull(7, user="k-tsuji"),                    # failing but other user
        )
        forge.statuses[forge.head(1)] = {"state": "success", "total_count": 1,
                                         "statuses": [status_entry("ci", "success")]}
        forge.statuses[forge.head(2)] = {"state": "pending", "total_count": 1,
                                         "statuses": [status_entry("ci", "pending")]}
        for n in (4, 5, 6, 7):
            forge.statuses[forge.head(n)] = {"state": "failure", "total_count": 1,
                                             "statuses": [status_entry("ci", "failure")]}
        code, out, events = self.run_tool(forge)
        self.assertEqual((code, forge.posted_comments, events), (0, [], []), out)

    def test_exit_codes(self):
        forge = Forge(pull(10))
        forge.statuses[forge.head(10)] = {"state": "failure", "total_count": 1,
                                          "statuses": [status_entry("ci", "failure")]}
        forge.comment_answer[10] = (403, "Forbidden")
        code, out, events = self.run_tool(forge)
        self.assertEqual(code, 1, out)
        self.assertIn("Forbidden", out)
        self.assertEqual(events, [])

        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.write_config(f"http://127.0.0.1:{s.getsockname()[1]}")
            self.assertEqual(self.run_tool(Forge())[0], 2)

        (Path(self.tmp.name) / "gitea/config").unlink()
        self.assertEqual(self.run_tool(Forge())[0], 3)


class PrepareCommitMsgHook(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.repo = root / "repo"
        self.repo.mkdir()
        self.bin_dir = root / "bin"
        self.bin_dir.mkdir()
        write_executable(self.bin_dir / "hc", HC_STUB)
        self.hc_state_file = root / "hc_state.json"
        self.log_file = root / "stub.jsonl"
        self.host = socket.gethostname()

        hooks_dir = root / "hooks"
        hooks_dir.mkdir()
        os.symlink(HOOK, hooks_dir / "prepare-commit-msg")

        self._git(["init", "-q"])
        self._git(["config", "user.name", "Test User"])
        self._git(["config", "user.email", "test@example.com"])
        self._git(["config", "core.hooksPath", str(hooks_dir)])

    def _git(self, args, *, hc_state=None, extra_env=None):
        self.hc_state_file.write_text(json.dumps(hc_state or {}))
        self.log_file.write_text("")
        env = {
            "PATH": f"{self.bin_dir}:{os.environ['PATH']}",
            "HOME": self.tmp.name,
            "STUB_HC_STATE": str(self.hc_state_file),
            "STUB_LOG": str(self.log_file),
        }
        if extra_env:
            env.update(extra_env)
        r = subprocess.run(["git", "-C", str(self.repo), *args],
                           env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return r.stdout

    def head_message(self):
        return self._git(["log", "-1", "--format=%B"])

    def test_agent_terminal_stamps_trailers_even_with_no_verify(self):
        (self.repo / "a.txt").write_text("one\n")
        self._git(["add", "a.txt"])
        hc_state = {"t12": {"state": "live", "status": {"app": "claude-code", "state": "working"}}}
        self._git(["commit", "--no-verify", "-q", "-m", "feat: first"],
                  hc_state=hc_state,
                  extra_env={"HC_TERMINAL_ID": "t12", "CLAUDE_CODE_SESSION_ID": "sess-abc"})
        msg = self.head_message()
        self.assertIn("Agent: claude-code\n", msg)
        self.assertIn(f"Agent-Terminal: {self.host}/t12\n", msg)
        self.assertIn("Agent-Session: sess-abc\n", msg)

        # Antigravity without session ID -> no Agent-Session trailer
        (self.repo / "b.txt").write_text("two\n")
        self._git(["add", "b.txt"])
        hc_state = {"t14": {"state": "live", "status": {"app": "antigravity", "state": "working"}}}
        self._git(["commit", "-q", "-m", "feat: second"],
                  hc_state=hc_state,
                  extra_env={"HC_TERMINAL_ID": "t14"})
        msg = self.head_message()
        self.assertIn("Agent: antigravity\n", msg)
        self.assertIn(f"Agent-Terminal: {self.host}/t14\n", msg)
        self.assertNotIn("Agent-Session:", msg)

    def test_bash_terminal_and_unreachable_hc_add_no_trailers_and_never_fail(self):
        (self.repo / "a.txt").write_text("one\n")
        self._git(["add", "a.txt"])
        self._git(["commit", "-q", "-m", "human commit in bash"],
                  hc_state={"t5": {"state": "live", "status": None}},
                  extra_env={"HC_TERMINAL_ID": "t5"})
        msg = self.head_message()
        self.assertNotIn("Agent:", msg)
        self.assertNotIn("Agent-Terminal:", msg)

        # hc returns non-zero (unreachable / not found) -> commit still succeeds unstamped
        (self.repo / "b.txt").write_text("two\n")
        self._git(["add", "b.txt"])
        self._git(["commit", "-q", "-m", "human commit with broken hc"],
                  hc_state={"t6": {"__exit__": 1, "stderr": "core unavailable\n"}},
                  extra_env={"HC_TERMINAL_ID": "t6"})
        msg = self.head_message()
        self.assertNotIn("Agent:", msg)
        self.assertNotIn("Agent-Terminal:", msg)

    def test_amend_from_another_terminal_replaces_trailers(self):
        (self.repo / "a.txt").write_text("one\n")
        self._git(["add", "a.txt"])
        self._git(
            ["commit", "-q", "-m",
             "feat: initial\n\nBody mentions Agent: prose.\n\nCo-Authored-By: Claude <noreply@anthropic.com>"],
            hc_state={"t12": {"state": "live", "status": {"app": "claude-code"}}},
            extra_env={"HC_TERMINAL_ID": "t12", "CLAUDE_CODE_SESSION_ID": "sess-old"},
        )

        # Amend from an antigravity terminal with no session ID
        (self.repo / "a.txt").write_text("two\n")
        self._git(["add", "a.txt"])
        self._git(
            ["commit", "--amend", "--no-edit", "-q"],
            hc_state={"t14": {"state": "live", "status": {"app": "antigravity"}}},
            extra_env={"HC_TERMINAL_ID": "t14"},
        )
        msg = self.head_message()
        self.assertIn("Body mentions Agent: prose.", msg)
        self.assertIn("Co-Authored-By: Claude <noreply@anthropic.com>", msg)
        self.assertEqual(msg.count("Agent: "), 2)  # 1 in prose + 1 in trailer
        self.assertIn("\nAgent: antigravity\n", msg)
        self.assertNotIn("Agent: claude-code", msg)
        self.assertEqual(msg.count("Agent-Terminal:"), 1)
        self.assertIn(f"Agent-Terminal: {self.host}/t14\n", msg)
        self.assertNotIn("Agent-Session:", msg)

        # Amend again from a third terminal WITH a session ID
        self._git(
            ["commit", "--amend", "--no-edit", "-q"],
            hc_state={"t20": {"state": "live", "agent": "claude-code"}},
            extra_env={"HC_TERMINAL_ID": "t20", "CLAUDE_CODE_SESSION_ID": "sess-new"},
        )
        msg = self.head_message()
        self.assertIn("\nAgent: claude-code\n", msg)
        self.assertNotIn("Agent: antigravity", msg)
        self.assertEqual(msg.count("Agent-Terminal:"), 1)
        self.assertIn(f"Agent-Terminal: {self.host}/t20\n", msg)
        self.assertEqual(msg.count("Agent-Session:"), 1)
        self.assertIn("Agent-Session: sess-new\n", msg)


if __name__ == "__main__":
    unittest.main()
