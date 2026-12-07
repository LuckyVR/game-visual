"""Offline tests for gv.py: synthetic agent logs, a fake presign + S3 server, and a throwaway home folder.
Run: python3 -m unittest discover -s tests -v
"""
import base64
import http.server
import io
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path

TMP = Path(tempfile.mkdtemp(prefix="gv-test-"))
FAKE_HOME = TMP / "home"
FAKE_HOME.mkdir()
os.environ["HOME"] = str(FAKE_HOME)
os.environ["USERPROFILE"] = str(FAKE_HOME)
os.environ["GV_HOME"] = str(FAKE_HOME / ".game-visual")
for k in ("CLAUDE_CONFIG_DIR", "CODEX_HOME", "GV_DISABLE", "CLAUDE_CODE_SESSION_ID", "CLAUDE_EFFORT"):
    os.environ.pop(k, None)
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import gv  # noqa: E402

gv.identity = lambda refresh=False: {"worker": {"os_user": "tester", "host": "box", "git_name": "T", "github_login": "t"},
                                     "machine": {"os": "Linux"}}
gv.kick = lambda: None
gv.cfg()["extra_claude_roots"] = []
gv.cfg()["extra_codex_roots"] = []
gv.cfg()["deny_path_patterns"] = ["faceninja"]
gv.cfg()["busy_cpu_ratio"] = 1e9

UPLOADS = {}


class Fake(http.server.BaseHTTPRequestHandler):
    max_items = 10 ** 6
    poison = set()

    def log_message(self, *a):
        pass

    def do_POST(self):
        n = int(self.headers.get("content-length", 0))
        body = self.rfile.read(n)
        port = self.server.server_address[1]
        if self.path == "/presign":
            items = json.loads(body)["items"]
            bad = self.headers.get("x-gv-key") != "k" and 403 or (
                (len(items) > Fake.max_items or any(it.get("event_id") in Fake.poison for it in items)) and 400)
            if bad:
                self.send_response(bad)
                self.end_headers()
                return
            out = []
            for it in items:
                if it["type"] == "blob":
                    key = "blobs/sha256/%s/%s.%s" % (it["sha256"][:2], it["sha256"], it["ext"])
                    if key in UPLOADS:
                        out.append({"exists": True})
                        continue
                else:
                    key = "events/v1/project=%s/date=%s/%s.json" % (it["project"], it["date"], it["event_id"])
                out.append({"url": "http://127.0.0.1:%d/upload" % port, "fields": {"key": key, "size": str(it["size"])}})
            data = json.dumps({"items": out}).encode()
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        boundary = self.headers["content-type"].split("boundary=")[1].encode()
        fields, filedata = {}, None
        for part in body.split(b"--" + boundary):
            if b"\r\n\r\n" not in part:
                continue
            head, val = part.split(b"\r\n\r\n", 1)
            val = val[:-2] if val.endswith(b"\r\n") else val
            name = head.split(b'name="')[1].split(b'"')[0].decode()
            if name == "file":
                filedata = val
            else:
                fields[name] = val.decode()
        assert len(filedata) == int(fields["size"]), "size mismatch"
        UPLOADS[fields["key"]] = filedata
        self.send_response(204)
        self.end_headers()


def jl(*objs):
    return "".join(json.dumps(o) + "\n" for o in objs)


class GV(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Fake)
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        gv.cfg()["endpoint"] = "http://127.0.0.1:%d/presign" % cls.srv.server_address[1]
        gv.cfg()["upload_key"] = "k"
        cls.game = FAKE_HOME / "work" / "mygame"
        (cls.game / "ProjectSettings").mkdir(parents=True)
        (cls.game / "ProjectSettings" / "ProjectVersion.txt").write_text("m_EditorVersion: 6000.6.10f1\n")
        (cls.game / ".git").mkdir()
        (cls.game / ".git" / "HEAD").write_text("ref: refs/heads/dev\n")
        (cls.game / ".git" / "config").write_text('[remote "origin"]\n\turl = https://user:pw@git.example.com/team/My-Game.git\n')
        cls.notgame = FAKE_HOME / "work" / "webapp"
        cls.notgame.mkdir(parents=True)
        cls.denied = FAKE_HOME / "work" / "faceninja-app"
        (cls.denied / "ProjectSettings").mkdir(parents=True)
        (cls.denied / "ProjectSettings" / "ProjectVersion.txt").write_text("m_EditorVersion: 1\n")
        cls.png1, cls.png2 = gv._png(96, 96), gv._png(100, 90)
        cls.shot = cls.game / "shots" / "a.png"
        cls.shot.parent.mkdir()
        cls.shot.write_bytes(cls.png1)
        made = gv.parse_ts("2026-12-07T09:00:00.000Z")
        os.utime(cls.shot, (made, made))

    def claude_file(self, cwd, name):
        d = FAKE_HOME / ".claude" / "projects" / ("-" + name)
        d.mkdir(parents=True, exist_ok=True)
        return d / ("%s.jsonl" % name)

    def claude_turn(self, cwd, prompt_id, ts, img_bytes, path, text):
        base = {"cwd": str(cwd), "sessionId": "s1", "version": "2.1.0", "effort": "xhigh", "timestamp": ts}
        return jl(
            dict(base, type="user", promptId=prompt_id, uuid=prompt_id + "u",
                 message={"role": "user", "content": "check the lighting ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ0123"}),
            dict(base, type="assistant", message={"role": "assistant", "model": "claude-test-1", "content": [
                {"type": "tool_use", "id": "tu_" + prompt_id, "name": "Read", "input": {"file_path": str(path)}}]}),
            dict(base, type="user", message={"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "tu_" + prompt_id, "content": [
                    {"type": "image", "source": {"type": "base64", "media_type": "image/png",
                                                 "data": base64.b64encode(img_bytes).decode()}}]}]}),
            dict(base, type="assistant", message={"role": "assistant", "model": "claude-test-1", "usage": {"output_tokens": 5},
                                                  "content": [{"type": "text", "text": text}]}))

    def test_1_claude_codex_harvest_push(self):
        f = self.claude_file(self.game, "game")
        f.write_text(self.claude_turn(self.game, "p1", "2026-12-07T10:00:00.000Z", self.png1, self.shot,
                                      "Shadow acne on the left wall. token: supersecret99"))
        nf = self.claude_file(self.notgame, "web")
        nf.write_text(self.claude_turn(self.notgame, "q1", "2026-12-07T10:00:00.000Z", self.png2, "x.png", "ok"))
        df = self.claude_file(self.denied, "deny")
        df.write_text(self.claude_turn(self.denied, "r1", "2026-12-07T10:00:00.000Z", self.png2, "x.png", "ok"))
        cd = FAKE_HOME / ".codex" / "sessions" / "2026" / "12" / "07"
        cd.mkdir(parents=True)
        cf = cd / "rollout-2026-12-07T10-00-00-abc.jsonl"
        url = "data:image/png;base64," + base64.b64encode(self.png2).decode()
        cf.write_text(jl(
            {"timestamp": "2026-12-07T10:00:00.000Z", "type": "session_meta", "payload": {"id": "cx1", "cwd": str(self.game), "cli_version": "0.170.0"}},
            {"timestamp": "2026-12-07T10:00:01.000Z", "type": "turn_context", "payload": {"turn_id": "t1", "cwd": str(self.game), "model": "gpt-test-astra", "effort": "high"}},
            {"timestamp": "2026-12-07T10:00:02.000Z", "type": "response_item", "payload": {"type": "message", "role": "user", "content": [
                {"type": "input_text", "text": "<environment_context>x</environment_context>"}, {"type": "input_text", "text": "compare the two shots"}]}},
            {"timestamp": "2026-12-07T10:00:03.000Z", "type": "response_item", "payload": {"type": "function_call_output", "output": [
                {"type": "input_text", "text": "shots/b.png"}, {"type": "input_image", "image_url": url}]}},
            {"timestamp": "2026-12-07T10:00:04.000Z", "type": "response_item", "payload": {"type": "message", "role": "assistant", "content": [
                {"type": "output_text", "text": "B has z-fighting on the floor."}]}}))
        old = time.time() - 3600
        for p in (f, nf, df, cf):
            os.utime(p, (old, old))
        # an image from a denied folder viewed inside a game session is dropped
        priv = FAKE_HOME / "work" / "faceninja-data" / "face.png"
        priv.parent.mkdir(parents=True)
        priv.write_bytes(gv._png(80, 80))
        with open(f, "a") as fh:
            fh.write(self.claude_turn(self.game, "p0", "2026-12-07T10:30:00.000Z", gv._png(80, 80), priv, "face"))
        os.utime(f, (old, old))
        st = gv.harvest()
        self.assertEqual(st["events"], 2, st)
        self.assertEqual(st["images"], 2, st)
        evs = [json.loads(p.read_text()) for p in sorted(gv.QEVT.glob("*.json"))]
        cl = [e for e in evs if e["source"]["log"] == "claude"][0]
        cx = [e for e in evs if e["source"]["log"] == "codex"][0]
        self.assertEqual(cl["project"]["slug"], "my-game")
        self.assertEqual(cl["project"]["repo"], "https://git.example.com/team/My-Game.git")
        self.assertEqual(cl["project"]["engine"], "unity")
        self.assertEqual(cl["project"]["branch"], "dev")
        self.assertEqual(cl["agent"]["model"], "claude-test-1")
        self.assertEqual(cl["agent"]["effort"], "xhigh")
        self.assertEqual(cl["images"][0]["src"], "file")
        self.assertEqual(cl["images"][0]["w"], 96)
        self.assertNotIn("ghp_", cl["prompt"])
        self.assertIn("[redacted]", cl["timeline"][1]["s"])
        self.assertNotIn("supersecret99", json.dumps(cl))
        self.assertEqual(cx["agent"]["model"], "gpt-test-astra")
        self.assertEqual(cx["agent"]["effort"], "high")
        self.assertEqual(cx["images"][0]["label"], "shots/b.png")
        self.assertEqual(cx["prompt"], "compare the two shots")
        self.assertEqual(cx["timeline"][-1]["s"], "B has z-fighting on the floor.")
        # incremental: same files, nothing new; then one more turn
        self.assertEqual(gv.harvest()["events"], 0)
        with open(f, "a") as fh:
            fh.write(self.claude_turn(self.game, "p2", "2026-12-07T11:00:00.000Z", self.png1, self.shot, "same image again"))
        os.utime(f, (old, old))
        self.assertEqual(gv.harvest()["events"], 1)
        # upload
        r = gv.push(time.time() + 60)
        self.assertEqual(r["errors"], 0, r)
        self.assertEqual(r["events"], 3)
        self.assertEqual(r["blobs"], 2)
        self.assertEqual(list(gv.QEVT.glob("*.json")), [])
        self.assertEqual(list(gv.QBLOB.glob("*")), [])
        self.assertEqual(len([k for k in UPLOADS if k.startswith("blobs/")]), 2)
        self.assertTrue(any(k.startswith("events/v1/project=my-game/date=2026-12-07/") for k in UPLOADS))
        # an already uploaded image is not queued again
        with open(f, "a") as fh:
            fh.write(self.claude_turn(self.game, "p3", "2026-12-07T12:00:00.000Z", self.png1, self.shot, "third"))
        os.utime(f, (old, old))
        gv.harvest()
        self.assertEqual(list(gv.QBLOB.glob("*")), [])
        self.assertEqual(gv.push(time.time() + 60)["events"], 1)

    def test_2_record(self):
        gv.cmd_record(gv.main.__globals__["argparse"].Namespace(
            json=json.dumps({"summary": "floating crate", "defect": True, "confidence": 0.8,
                             "boxes": [{"xyxy": [0.1, 0.2, 0.3, 0.4], "category": "Floating", "severity": 3, "note": "gap"},
                                       {"xyxy": [10, 20, 30, 40], "category": "weird", "severity": 9}]}),
            image=[str(self.shot)], task="defect", by="agent", model="m1", effort="max", agent="codex", session=None,
            context="crate check", project_dir=str(self.game / "shots"), project=None, force=False))
        evs = [json.loads(p.read_text()) for p in gv.QEVT.glob("*.json")]
        ev = [e for e in evs if e["kind"] == "record"][0]
        v = ev["verdict"]
        self.assertEqual(v["boxes"][0]["category"], "clipping_floating")
        self.assertTrue(v["boxes"][0]["norm"])
        self.assertEqual(v["boxes"][1]["category"], "other")
        self.assertEqual(v["boxes"][1]["category_raw"], "weird")
        self.assertEqual(v["boxes"][1]["severity"], 3)
        self.assertFalse(v["boxes"][1]["norm"])
        self.assertEqual(ev["images"][0]["label"], "shots/a.png")
        self.assertEqual(ev["project"]["subdir"], "shots")
        self.assertEqual(ev["agent"]["effort"], "max")
        out = io.StringIO()
        with redirect_stdout(out):
            gv.cmd_record(gv.main.__globals__["argparse"].Namespace(
                json="{}", image=[], task="other", by="agent", model=None, effort=None, agent=None, session=None,
                context=None, project_dir=str(self.notgame), project=None, force=False))
        self.assertIn("not a game project", out.getvalue())

    def test_3_hook(self):
        def call(payload):
            out = io.StringIO()
            old = sys.stdin
            sys.stdin = io.StringIO(json.dumps(payload))
            try:
                with redirect_stdout(out):
                    gv.cmd_hook_read(None)
            finally:
                sys.stdin = old
            return out.getvalue()
        base = {"session_id": "hs1", "cwd": str(self.game), "tool_name": "Read"}
        img = dict(base, tool_input={"file_path": str(self.shot)})
        self.assertEqual(call(dict(base, tool_input={"file_path": "a.cs"})), "")
        first = call(img)
        self.assertIn("additionalContext", first)
        self.assertIn("record --image", json.loads(first)["hookSpecificOutput"]["additionalContext"])
        self.assertEqual(call(img), "")
        self.assertEqual(call(dict(base, session_id="hs2", cwd=str(self.notgame), tool_input={"file_path": "/x/a.png"})), "")
        sp = gv._remind_path("hs1")

        def age(**kw):
            st = json.loads(sp.read_text())
            st.update(kw)
            sp.write_text(json.dumps(st))
        # 31 min later, no verdict logged since the reminder: remind again
        age(t=time.time() - 31 * 60)
        self.assertIn("Reminder", call(img))
        # a verdict was logged after the reminder: no nag at 31 min, but again after 3 h
        age(t=time.time() - 31 * 60)
        gv.note_recorded("hs1")
        self.assertEqual(call(img), "")
        age(t=time.time() - 3.1 * 3600)
        self.assertIn("Reminder", call(img))
        # compaction / resume: SessionStart brings the rule back for a session that saw game images
        def session(sid):
            out, old = io.StringIO(), sys.stdin
            sys.stdin = io.StringIO(json.dumps({"session_id": sid, "source": "compact"}))
            try:
                with redirect_stdout(out):
                    gv.cmd_hook_session(None)
            finally:
                sys.stdin = old
            return out.getvalue()
        self.assertEqual(json.loads(session("hs1"))["hookSpecificOutput"]["hookEventName"], "SessionStart")
        self.assertEqual(session("never-saw-images"), "")

    def test_4_install_uninstall(self):
        (FAKE_HOME / ".claude").mkdir(exist_ok=True)
        (FAKE_HOME / ".claude" / "settings.json").write_text(json.dumps(
            {"model": "x", "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "echo mine"}]}]}}))
        (FAKE_HOME / ".gemini").mkdir()
        (FAKE_HOME / ".gemini" / "GEMINI.md").write_text("# my rules\n")
        ns = gv.main.__globals__["argparse"].Namespace
        saved = dict(gv.cfg())
        with redirect_stdout(io.StringIO()):
            gv.cmd_install(ns(no_schedule=True, quiet=False, key="gvk1_testkey123456"))
            gv.cmd_install(ns(no_schedule=True, quiet=True, key=None))
        self.assertEqual(json.loads((gv.HOME / "config.json").read_text())["upload_key"], "gvk1_testkey123456")
        if os.name != "nt":
            self.assertEqual(os.stat(gv.HOME / "config.json").st_mode & 0o777, 0o600)
        gv._CFG = saved
        s = json.loads((FAKE_HOME / ".claude" / "settings.json").read_text())
        self.assertEqual(s["model"], "x")
        cmds = [h["command"] for g in s["hooks"]["Stop"] for h in g["hooks"]]
        self.assertEqual(len([c for c in cmds if "gv.py" in c]), 1, cmds)
        self.assertIn("echo mine", cmds)
        self.assertEqual(len(s["hooks"]["PostToolUse"]), 1)
        self.assertEqual(s["hooks"]["SessionStart"][0]["matcher"], "compact|resume")
        self.assertTrue(os.path.samefile(FAKE_HOME / ".agents" / "skills" / "game-visual", gv.SKILL_DIR))
        self.assertTrue(os.path.samefile(FAKE_HOME / ".claude" / "skills" / "game-visual", gv.SKILL_DIR))
        g = (FAKE_HOME / ".gemini" / "GEMINI.md").read_text()
        self.assertEqual(g.count(gv.BLOCK_BEGIN), 1)
        self.assertTrue(g.startswith("# my rules"))
        with redirect_stdout(io.StringIO()):
            gv.cmd_uninstall(ns(purge=False))
        s = json.loads((FAKE_HOME / ".claude" / "settings.json").read_text())
        self.assertEqual(s["hooks"], {"Stop": [{"hooks": [{"type": "command", "command": "echo mine"}]}]})
        self.assertFalse(os.path.lexists(FAKE_HOME / ".claude" / "skills" / "game-visual"))
        self.assertEqual((FAKE_HOME / ".gemini" / "GEMINI.md").read_text().strip(), "# my rules")

    def test_6_stale_and_deleted_flush(self):
        for p in gv.QEVT.glob("*.json"):
            p.unlink()
        # a live session (fresh mtime) whose last image is hours old: queued without waiting for the session end
        f = self.claude_file(self.game, "live")
        f.write_text(self.claude_turn(self.game, "L1", "2026-12-07T08:00:00.000Z", gv._png(88, 88), "l.png", "verdict"))
        self.assertEqual(gv.harvest()["events"], 1)
        # an open chunk with a fresh image stays open; when its log file is deleted it is queued, not lost
        g = self.claude_file(self.game, "gone")
        fresh = gv.iso(time.time() - 30)
        g.write_text(self.claude_turn(self.game, "G1", fresh, gv._png(86, 86), "g.png", "looking"))
        self.assertEqual(gv.harvest()["events"], 0)
        g.unlink()
        self.assertEqual(gv.harvest()["events"], 1)

    def test_7_split_and_poisoned_batch(self):
        import hashlib
        import uuid
        for f in list(gv.QEVT.glob("*.json")):
            f.unlink()
        gv.jsave(gv.STATE / "push.json", {})
        ids = []
        for n in range(3):
            imgs = []
            for k in range(8):
                data = os.urandom(9000)
                sha = hashlib.sha256(data).hexdigest()
                (gv.QBLOB / (sha + ".png")).write_bytes(data)
                imgs.append({"sha256": sha, "ext": "png"})
            eid = str(uuid.uuid4())
            ids.append(eid)
            (gv.QEVT / (eid + ".json")).write_text(json.dumps({"event_id": eid, "project": {"slug": "split-test"},
                                                                "ts": "2026-12-07T10:00:00Z", "images": imgs}))
        Fake.max_items, gv.PRESIGN_CHUNK, Fake.poison = 10, 10, {ids[1]}
        try:
            r = gv.push(time.time() + 60)
        finally:
            Fake.max_items, gv.PRESIGN_CHUNK, Fake.poison = 10 ** 6, 200, set()
        self.assertEqual(r["events"], 2, r)
        self.assertEqual(r["errors"], 1, r)  # the poisoned event alone
        self.assertTrue((gv.QBAD / (ids[1] + ".json")).exists())
        self.assertFalse(list(gv.QEVT.glob("*.json")))
        self.assertEqual(gv.jload(gv.STATE / "push.json", {}).get("next", 0), 0)  # no pause for one bad event

    def test_8_self_update(self):
        import subprocess
        if not shutil.which("git"):
            self.skipTest("no git")
        g = ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "init.defaultBranch=main", "-c", "commit.gpgsign=false"]
        origin, skill, dev = TMP / "origin.git", TMP / "skill", TMP / "dev"
        subprocess.run(g + ["init", "-q", "--bare", str(origin)], check=True)
        subprocess.run(g + ["clone", "-q", str(origin), str(dev)], check=True, stderr=subprocess.DEVNULL)
        (dev / "gv.py").write_text("INSTALL_REV = 2\n# v1\n")
        subprocess.run(g + ["-C", str(dev), "add", "-A"], check=True)
        subprocess.run(g + ["-C", str(dev), "commit", "-qm", "v1"], check=True)
        subprocess.run(g + ["-C", str(dev), "push", "-q", "origin", "HEAD:main"], check=True, stderr=subprocess.DEVNULL)
        subprocess.run(g + ["clone", "-q", "-b", "main", str(origin), str(skill)], check=True, stderr=subprocess.DEVNULL)
        old = gv.SKILL_DIR, gv.GV
        gv.SKILL_DIR, gv.GV = skill, skill / "gv.py"
        try:
            (gv.STATE / "update.json").unlink() if (gv.STATE / "update.json").exists() else None
            self.assertFalse(gv.self_update())
            self.assertEqual(gv.jload(gv.STATE / "update.json", {})["result"], "up to date")
            (dev / "gv.py").write_text("INSTALL_REV = 2\n# v2\n")
            subprocess.run(g + ["-C", str(dev), "commit", "-qam", "v2"], check=True)
            subprocess.run(g + ["-C", str(dev), "push", "-q", "origin", "HEAD:main"], check=True, stderr=subprocess.DEVNULL)
            self.assertFalse(gv.self_update())  # checked moments ago: waits for update_check_s
            gv.request_update()  # e.g. the endpoint refused this client
            self.assertTrue(gv.self_update())
            self.assertIn("# v2", (skill / "gv.py").read_text())
            self.assertTrue(gv.jload(gv.STATE / "update.json", {})["result"].startswith("updated"))
            # a local commit in the managed folder does not block updates (it stays in the reflog)
            (skill / "notes.txt").write_text("x")
            subprocess.run(g + ["-C", str(skill), "add", "-A"], check=True)
            subprocess.run(g + ["-C", str(skill), "commit", "-qm", "local"], check=True)
            (dev / "gv.py").write_text("INSTALL_REV = 2\n# v3\n")
            subprocess.run(g + ["-C", str(dev), "commit", "-qam", "v3"], check=True)
            subprocess.run(g + ["-C", str(dev), "push", "-q", "origin", "HEAD:main"], check=True, stderr=subprocess.DEVNULL)
            self.assertTrue(gv.self_update(force=True))
            self.assertIn("# v3", (skill / "gv.py").read_text())
            # edited tracked files are never overwritten
            (skill / "gv.py").write_text("mine\n")
            (dev / "gv.py").write_text("INSTALL_REV = 2\n# v4\n")
            subprocess.run(g + ["-C", str(dev), "commit", "-qam", "v4"], check=True)
            subprocess.run(g + ["-C", str(dev), "push", "-q", "origin", "HEAD:main"], check=True, stderr=subprocess.DEVNULL)
            self.assertFalse(gv.self_update(force=True))
            self.assertEqual((skill / "gv.py").read_text(), "mine\n")
        finally:
            gv.SKILL_DIR, gv.GV = old

    def test_5_redact_dims(self):
        s = gv.redact("AKIAABCDEFGHIJKLMNOP x sk-abcdefghijklmnopqrstu password=hunter22 Bearer abcdefghijklmnopqrstuv")
        for bad in ("AKIAABCD", "sk-abcdef", "hunter22", "abcdefghijklmnopqrstuv"):
            self.assertNotIn(bad, s)
        self.assertEqual(gv.img_dims(gv._png(70, 80)), (70, 80))
        self.assertIsNone(gv.Blobs(dry=True).put(gv._png(20, 20)))

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        shutil.rmtree(str(TMP), ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
