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

    def test_2b_record_method(self):
        m = {"pipeline": "visual-critic-skill/abc", "level": "best", "role": "recheck", "protocol": "blind-crop-overlay-v1",
             "blind": True, "final": "yes", "judges": [{"model": "claude-sonnet-5-5", "effort": "high", "role": "judge"}, "claude-opus-5-5"],
             "critic": {"used": True, "version": "p5c-critic 1.6.0", "options": {"topk": 5, "hud": "demote", "api_key": "vck_secret123"},
                        "shown_to_judge": False, "frame_score": "0.63",
                        "candidates": [{"xyxy": [0.1, 0.2, 0.3, 0.4], "score": 0.6, "category": "shadow", "hud": False, "dup_of": None, "hit": True},
                                       {"xyxy": [1, 2, "x", 4], "score": "n/a"}]},
             "run": {"id": "r1", "item": "f001"}, "timing": {"judge_s": 21.5}, "custom": "kept", "final_bad": 1}
        out = io.StringIO()
        with redirect_stdout(out):
            gv.cmd_record(gv.main.__globals__["argparse"].Namespace(
                json=json.dumps({"summary": "s", "defect": True, "boxes": [{"xyxy": [0.1, 0.1, 0.2, 0.2], "category": "shadow",
                                                                             "severity": 2, "subtype": "Shadow No-Caster"}]}),
                method=json.dumps(m), image=[str(self.shot)], task="defect", by="agent", model="claude-opus-5-5", effort=None,
                agent="claude-code", session=None, context=None, project_dir=str(self.game), project=None, force=False))
        evs = [json.loads(p.read_text()) for p in gv.QEVT.glob("*.json")]
        ev = [e for e in evs if e["kind"] == "record" and e.get("method")][0]
        me = ev["method"]
        self.assertEqual(me["level"], "best")
        self.assertIs(me["final"], True)
        self.assertEqual(me["judges"][1], {"model": "claude-opus-5-5"})
        self.assertEqual(me["critic"]["frame_score"], 0.63)
        self.assertEqual(me["critic"]["options"]["api_key"], "[redacted]")
        self.assertIs(me["critic"]["shown_to_judge"], False)
        self.assertEqual(me["critic"]["candidates"][0]["xyxy"], [0.1, 0.2, 0.3, 0.4])
        self.assertIs(me["critic"]["candidates"][0]["hit"], True)
        self.assertNotIn("xyxy", me["critic"]["candidates"][1])
        self.assertEqual(me["extra"]["custom"], "kept")
        self.assertEqual(ev["verdict"]["boxes"][0]["subtype"], "shadow_no_caster")
        self.assertNotIn("method", ev["verdict"].get("extra", {}))
        self.assertNotIn("note:", out.getvalue())
        # a method inside --json works too; a bad one is dropped with a note
        out = io.StringIO()
        with redirect_stdout(out):
            gv.cmd_record(gv.main.__globals__["argparse"].Namespace(
                json=json.dumps({"summary": "t", "method": "not an object"}), method=None, image=[], task="defect", by="agent",
                model=None, effort=None, agent=None, session=None, context=None, project_dir=str(self.game), project=None, force=False))
        self.assertIn("method must be a JSON object", out.getvalue())

    def ns(self, **kw):
        d = dict(json="{}", method=None, image=[], task="defect", by="agent", model=None, effort=None, agent=None, session=None,
                 context=None, project_dir=str(self.game), project=None, force=False)
        d.update(kw)
        return gv.main.__globals__["argparse"].Namespace(**d)

    def record_out(self, **kw):
        before = set(gv.QEVT.glob("*.json"))
        out = io.StringIO()
        with redirect_stdout(out):
            gv.cmd_record(self.ns(**kw))
        new = [json.loads(p.read_text()) for p in set(gv.QEVT.glob("*.json")) - before]
        return (new[0] if new else None), out.getvalue()

    def test_2c_record_capture_receipt(self):
        """1.5.0: the <image>.receipt.json sidecar is stored in event.capture; old callers (no capture args) still work."""
        import hashlib
        side = self.shot.with_name(self.shot.name + ".receipt.json")
        rec = {"schema": "receipt/v1", "project": "my-game", "capture_time": "2026-12-14T05:12:09.418Z",
               "image": {"file": "a.png", "sha256": hashlib.sha256(self.png1).hexdigest(), "w": 96, "h": 96},
               "commit": "4be1c0d2a9", "build_tag": "b-0500", "map": "ColdStake", "area": "sp", "shot_id": "sp-03", "seed": 1234,
               "camera": {"position": [12.4, 1.7, -33], "rotation": {"pitch": 8, "yaw": 145, "roll": 0}, "fov": 60,
                          "fov_axis": "vertical", "coords": "Unity", "units": "m"},
               "resolution": [1920, 1080], "host": "r3060", "frame": 5121, "time_s": 85.3,
               "run_command": "br1-vgate b-0500 --key ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ0123 --log %s/x.log" % FAKE_HOME,
               "lap": 2}
        side.write_text(json.dumps(rec))
        try:
            ev, out = self.record_out(json=json.dumps({"summary": "s", "defect": False}), image=[str(self.shot)])
            self.assertIn("1 capture receipt(s)", out)
            self.assertNotIn("note:", out)
            cap = ev["capture"]
            self.assertEqual(cap["schema"], "receipt/v1")
            r0 = cap["receipts"][0]
            self.assertEqual((r0["image"], r0["from"], r0["file"]), (0, "sidecar", "a.png.receipt.json"))
            r = r0["receipt"]
            self.assertEqual(r["shot_id"], "sp-03")
            self.assertIs(r["sha256_match"], True)
            self.assertEqual(r["camera"]["position"], [12.4, 1.7, -33.0])
            self.assertEqual(r["camera"]["coords"], "unity")
            self.assertEqual(r["seed"], 1234)
            self.assertEqual(r["extra"], {"lap": 2})
            self.assertNotIn("ghp_", r["run_command"])
            self.assertNotIn(str(FAKE_HOME), r["run_command"])
            self.assertNotIn("capture", ev["verdict"].get("extra", {}))
            # --no-receipt skips it; a receipt by hand (in --json) replaces the sidecar, with a note
            ev, out = self.record_out(json="{}", image=[str(self.shot)], no_receipt=True)
            self.assertNotIn("capture", ev)
            ev, out = self.record_out(json=json.dumps({"summary": "t", "capture": {"project": "my-game", "capture_time": "2026-12-14T06:00:00Z",
                                                                                   "shot_id": "manual-1"}}), image=[str(self.shot)])
            self.assertEqual(ev["capture"]["receipts"][0]["receipt"]["shot_id"], "manual-1")
            self.assertEqual(ev["capture"]["receipts"][0]["from"], "record")
            self.assertIn("given by hand", out)
            # --capture with no image (a frame from an MCP tool); bad values dropped with notes, never guessed
            ev, out = self.record_out(json="{}", capture=json.dumps({"project": "my-game", "capture_time": "yesterday",
                                                                    "camera": {"position": [1, 2], "coords": "maya"}, "seed": True}))
            r = ev["capture"]["receipts"][0]["receipt"]
            self.assertNotIn("capture_time", r)
            self.assertNotIn("camera", r)
            self.assertNotIn("seed", r)
            self.assertIn("capture_time must be UTC", out)
            # a stale receipt (another image's sha256) is kept, marked
            side.write_text(json.dumps(dict(rec, image={"file": "a.png", "sha256": "0" * 64})))
            ev, out = self.record_out(json="{}", image=[str(self.shot)])
            self.assertIs(ev["capture"]["receipts"][0]["receipt"]["sha256_match"], False)
            self.assertIn("does not match", out)
            # <stem>.receipt.json is accepted too; an unreadable one is ignored with a note
            side.unlink()
            stem = self.shot.with_name("a.receipt.json")
            stem.write_text("{not json")
            ev, out = self.record_out(json="{}", image=[str(self.shot)])
            self.assertNotIn("capture", ev)
            self.assertIn("unreadable", out)
            stem.unlink()
        finally:
            for f in (side, self.shot.with_name("a.receipt.json")):
                if f.exists():
                    f.unlink()

    def test_2d_schema_and_view_receipt(self):
        """Every queued event validates against schema/event-v1.json (1.4.0-shaped ones too); a harvested view picks up the sidecar."""
        b = self.game / "shots" / "b.png"
        png = gv._png(110, 100)
        b.write_bytes(png)
        made = gv.parse_ts("2026-12-07T13:00:00.000Z")
        os.utime(b, (made, made))
        (self.game / "shots" / "b.png.receipt.json").write_text(json.dumps(
            {"project": "my-game", "capture_time": "2026-12-07T12:59:00Z", "shot_id": "sp-07", "map": "ColdStake",
             "camera": {"position": [1, 2, 3], "coords": "unity", "units": "m"}}))
        f = self.claude_file(self.game, "game2")
        f.write_text(self.claude_turn(self.game, "v1", "2026-12-07T13:05:00.000Z", png, b, "Looks fine."))
        old = time.time() - 3600
        os.utime(f, (old, old))
        gv.harvest()
        evs = [json.loads(p.read_text()) for p in gv.QEVT.glob("*.json")]
        views = [e for e in evs if e["kind"] == "view" and e.get("capture")]
        self.assertEqual(len(views), 1)
        self.assertEqual(views[0]["capture"]["receipts"][0]["receipt"]["shot_id"], "sp-07")
        self.assertEqual(views[0]["capture"]["receipts"][0]["image"], 0)
        try:
            import jsonschema
        except ImportError:
            self.skipTest("jsonschema not installed")
        schema = json.loads((Path(gv.__file__).parent / "schema" / "event-v1.json").read_text())
        v = jsonschema.Draft202012Validator(schema)
        old_style = [e for e in evs if "capture" not in e]
        self.assertTrue(old_style)
        for e in evs:
            e.pop("_local", None)
            v.validate(e)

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
            {"model": "x", "permissions": {"allow": ["Bash(ls *)"]},
             "hooks": {"Stop": [{"hooks": [{"type": "command", "command": "echo mine"}]}]}}))
        os.chmod(str(FAKE_HOME / ".claude" / "settings.json"), 0o600)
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
        self.assertTrue(any("gv.py record" in r for r in s["permissions"]["allow"]))
        if os.name != "nt":
            self.assertEqual(os.stat(FAKE_HOME / ".claude" / "settings.json").st_mode & 0o777, 0o600)
        cmds = [h["command"] for g in s["hooks"]["Stop"] for h in g["hooks"]]
        self.assertEqual(len([c for c in cmds if "entry.py" in c]), 1, cmds)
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
        self.assertEqual(s["permissions"], {"allow": ["Bash(ls *)"]})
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
            self.assertEqual((r["events"], r["errors"], r["rejected"]), (2, 0, 0), r)  # the others go on
            self.assertEqual(len(list(gv.QEVT.glob("*.json"))), 1)  # the refused one waits: maybe a passing fault
            for run in ("r2", "r3"):
                gv.RUN_ID[0] = run
                r = gv.push(time.time() + 60)
        finally:
            Fake.max_items, gv.PRESIGN_CHUNK, Fake.poison = 10 ** 6, 200, set()
            gv.RUN_ID[0] = str(os.getpid())
        self.assertEqual(r["rejected"], 1, r)  # refused in 3 runs: parked
        self.assertTrue((gv.QBAD / (ids[1] + ".json")).exists())
        self.assertFalse(list(gv.QEVT.glob("*.json")))
        self.assertEqual(gv.jload(gv.STATE / "push.json", {}).get("next", 0), 0)  # no pause for one bad event

    def test_8_self_update(self):
        import subprocess
        if not shutil.which("git") or not shutil.which("ssh-keygen"):
            self.skipTest("no git / ssh-keygen")
        key = TMP / "release_key"
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "rel", "-f", str(key)], check=True)
        signers = 'rel namespaces="git" ' + (TMP / "release_key.pub").read_text().strip() + "\n"
        g = ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-c", "init.defaultBranch=main", "-c", "commit.gpgsign=false"]
        gs = g + ["-c", "gpg.format=ssh", "-c", "user.signingkey=" + str(key), "-c", "commit.gpgsign=true"]
        origin, skill, dev = TMP / "origin.git", TMP / "skill", TMP / "dev"
        subprocess.run(g + ["init", "-q", "--bare", str(origin)], check=True)
        subprocess.run(g + ["clone", "-q", str(origin), str(dev)], check=True, stderr=subprocess.DEVNULL)

        def ship(text, signed=True):
            (dev / "gv.py").write_text("INSTALL_REV = 2\n" + text + "\n")
            subprocess.run((gs if signed else g) + ["-C", str(dev), "add", "-A"], check=True)
            subprocess.run((gs if signed else g) + ["-C", str(dev), "commit", "-qm", text], check=True)
            subprocess.run(g + ["-C", str(dev), "push", "-q", "origin", "HEAD:main"], check=True, stderr=subprocess.DEVNULL)

        (dev / "release-signers").write_text(signers)
        ship("# v1")
        subprocess.run(g + ["clone", "-q", "-b", "main", str(origin), str(skill)], check=True, stderr=subprocess.DEVNULL)
        old = gv.SKILL_DIR, gv.GV
        gv.SKILL_DIR, gv.GV = skill, skill / "gv.py"
        for f in ("update.json",):
            if (gv.STATE / f).exists():
                (gv.STATE / f).unlink()
        if (gv.HOME / "release-signers").exists():
            (gv.HOME / "release-signers").unlink()
        try:
            self.assertFalse(gv.self_update())
            self.assertEqual(gv.jload(gv.STATE / "update.json", {})["result"], "up to date")
            self.assertEqual((gv.HOME / "release-signers").read_text(), signers)  # pinned before any update
            ship("# v2")
            self.assertFalse(gv.self_update())  # checked moments ago: waits for update_check_s
            gv.request_update()  # e.g. the endpoint refused this client
            self.assertTrue(gv.self_update())
            self.assertIn("# v2", (skill / "gv.py").read_text())
            self.assertTrue(gv.jload(gv.STATE / "update.json", {})["result"].startswith("updated"))
            # an unsigned push (stolen push access) is not applied
            ship("# evil", signed=False)
            self.assertFalse(gv.self_update(force=True))
            self.assertIn("# v2", (skill / "gv.py").read_text())
            self.assertIn("not signed", gv.jload(gv.STATE / "update.json", {})["result"])
            # a repo copy of release-signers swapped by an attacker does not change whom this machine trusts
            other = TMP / "other_key"
            subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(other)], check=True)
            (dev / "release-signers").write_text('rel namespaces="git" ' + (TMP / "other_key.pub").read_text())
            (dev / "gv.py").write_text("INSTALL_REV = 2\n# evil2\n")
            subprocess.run(g + ["-C", str(dev), "add", "-A"], check=True)
            subprocess.run(g + ["-c", "gpg.format=ssh", "-c", "user.signingkey=" + str(other), "-C", str(dev),
                                "commit", "-S", "-qm", "evil2"], check=True)
            subprocess.run(g + ["-C", str(dev), "push", "-q", "origin", "HEAD:main"], check=True, stderr=subprocess.DEVNULL)
            self.assertFalse(gv.self_update(force=True))
            self.assertNotIn("evil", (skill / "gv.py").read_text())
            (dev / "release-signers").write_text(signers)
            ship("# v3")
            # a local commit in the managed folder does not block a signed update
            (skill / "notes.txt").write_text("x")
            subprocess.run(g + ["-C", str(skill), "add", "-A"], check=True)
            subprocess.run(g + ["-C", str(skill), "commit", "-qm", "local"], check=True)
            ship("# v4")
            self.assertTrue(gv.self_update(force=True))
            self.assertIn("# v4", (skill / "gv.py").read_text())
            # edited tracked files are never overwritten
            (skill / "gv.py").write_text("mine\n")
            ship("# v5")
            self.assertFalse(gv.self_update(force=True))
            self.assertEqual((skill / "gv.py").read_text(), "mine\n")
            # a signed release that does not even load: hooks stay silent, the batch repairs itself
            subprocess.run(g + ["-C", str(skill), "checkout", "-q", "--", "gv.py"], check=True)
            shutil.copy(str(Path(gv.__file__).with_name("entry.py")), str(dev / "entry.py"))
            ship("def broken(:")
            self.assertTrue(gv.self_update(force=True))
            env = dict(os.environ, GV_HOME=str(gv.HOME))
            r = subprocess.run([sys.executable, str(skill / "entry.py"), "hook-read"], input=b'{"tool_name":"Read",'
                               b'"tool_input":{"file_path":"/x/a.png"}}', stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
            self.assertEqual((r.returncode, r.stdout, r.stderr), (0, b"", b""))
            ship("# v6 fixed")
            r = subprocess.run([sys.executable, str(skill / "entry.py"), "run", "--quiet"], stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, env=env, timeout=120)
            self.assertEqual(r.returncode, 0)
            self.assertIn("# v6 fixed", (skill / "gv.py").read_text())
        finally:
            gv.SKILL_DIR, gv.GV = old

    def test_95_redaction_formats(self):
        F = "AbCdEfGhIjKlMnOpQrStUvWxYz0123456789aBcDeFgHiJkLmNoPqRsTuVwXyZ9876"
        cases = {
            "aws_secret_access_key = wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY": "wJalrXUtnFEMI",
            "AWS_SECRET_ACCESS_KEY=wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY": "wJalrXUtnFEMI",
            "aws_session_token = IQoJb3JpZ2luX2VjEXAMPLEfakeTOKENvalue1234": "IQoJb3J",
            "id ASIAIOSFODNN7EXAMPLE": "ASIAIOSFODNN7",
            "GITHUB_TOKEN=" + F[:30]: F[:20],
            "gldt-" + F[:20]: F[:16], "glrt-" + F[:20]: F[:16], "sk_live_" + F[:24]: F[:16],
            "AIzaSy" + F[:33]: F[:20], "hf_" + F[:34]: F[:20],
            "https://hooks.slack.com/services/T0000FAKE/B0000FAKE/" + F[:24]: "B0000FAKE",
            '{"password": "hunter2hunter2"}': "hunter2", '{"api_key": "' + F[:24] + '"}': F[:16],
            "client_secret=" + F[:24]: F[:16],
            "DATABASE_URL=postgres://admin:S3cretPw0rd@db.internal:5432/app": "S3cretPw0rd",
            "git clone https://deploy:" + F[:20] + "@git.example.com/x.git": F[:16],
            "Authorization: Basic ZGVwbG95OlMzY3JldFB3MHJk": "ZGVwbG95",
            "//registry.npmjs.org/:_authToken=npm_" + F[:36]: F[:20],
            "ghp_" + F[:36]: F[:20], "sk-ant-api03-" + F[:30]: F[:20], "password=hunter2hunter2": "hunter2",
            "export OPENAI_API_KEY='sk" + F[:30] + "'": F[:20],
        }
        for text, secret in cases.items():
            for cap in (None, 40):
                self.assertNotIn(secret, gv.redact(text, cap) or "", "%r (cap %s)" % (text, cap))
        pem = "-----BEGIN RSA PRIVATE KEY-----\n" + "\n".join(["MIIEow" + F[:58]] * 26) + "\n-----END RSA PRIVATE KEY-----"
        self.assertNotIn("MIIEow", gv.redact("key:\n" + pem, 1500))
        self.assertNotIn("MIIEow", gv.redact("key:\n" + pem[:900], 1500))  # a cut-off key is still removed
        # ordinary text survives
        keep = "max_tokens: 4096, output_tokens: 12, the author: Kim, shadow pass 3, password field is empty"
        self.assertIn("4096", gv.redact(keep))
        self.assertIn("author: Kim", gv.redact(keep))
        v = gv.norm_verdict({"summary": "ok", "creds": {"password": "hunter2hunter2", "aws_secret_access_key": "wJalrXUtnFEMI/K7"}}, "other")
        self.assertNotIn("hunter2", json.dumps(v))
        self.assertNotIn("wJalrXUtnFEMI", json.dumps(v))

    def test_99_optouts_and_guards(self):
        import uuid
        # disable file stops the scheduled batch (which never sees a shell's GV_DISABLE)
        gv.HOME.mkdir(parents=True, exist_ok=True)
        (gv.HOME / "disabled").write_text("x")
        try:
            self.assertTrue(gv.disabled())
        finally:
            (gv.HOME / "disabled").unlink()
        self.assertFalse(gv.disabled())
        # a .game-visual-ignore added after an event was queued drops it at upload time
        proj = FAKE_HOME / "work" / "optgame"
        (proj / "ProjectSettings").mkdir(parents=True)
        (self.game / "shots").mkdir(parents=True, exist_ok=True)
        for f in list(gv.QEVT.glob("*.json")):
            f.unlink()
        gv.jsave(gv.STATE / "push.json", {})
        eid = str(uuid.uuid4())
        gv.write_event({"event_id": eid, "project": {"slug": "opt"}, "ts": "2026-12-07T10:00:00Z", "images": []}, proj)
        self.assertIn("_local", json.loads(next(gv.QEVT.glob("*.json")).read_text()))
        (FAKE_HOME / "work" / ".game-visual-ignore").write_text("")  # in a parent folder
        try:
            r = gv.push(time.time() + 30)
            self.assertEqual(r["events"], 0)
            self.assertFalse(list(gv.QEVT.glob("*.json")))
            self.assertFalse(any(eid in k for k in UPLOADS))
            self.assertIsNone(gv.project_for(str(proj)))
        finally:
            (FAKE_HOME / "work" / ".game-visual-ignore").unlink()
        # the local cwd never leaves the machine
        eid2 = str(uuid.uuid4())
        gv.write_event({"event_id": eid2, "project": {"slug": "opt"}, "ts": "2026-12-07T10:00:00Z", "images": []}, proj)
        gv._OPT.clear()
        gv.push(time.time() + 30)
        sent = [v for k, v in UPLOADS.items() if eid2 in k]
        self.assertEqual(len(sent), 1)
        self.assertNotIn(b"_local", sent[0])
        self.assertNotIn(str(proj).encode(), sent[0])
        # a symlinked screenshot pointing into a denied folder is not read; a FIFO is not read
        den = FAKE_HOME / "work" / "faceninja-data"
        den.mkdir(parents=True, exist_ok=True)
        (den / "face.png").write_bytes(self.png1)
        link = self.game / "shots" / "link.png"
        if not link.exists():
            os.symlink(str(den / "face.png"), str(link))
        self.assertIsNone(gv.read_original(str(link), str(self.game), None))
        if hasattr(os, "mkfifo"):
            fifo = self.game / "shots" / "pipe.png"
            if not fifo.exists():
                os.mkfifo(str(fifo))
            self.assertIsNone(gv.read_original(str(fifo), str(self.game), None))
        # hooks are found by subcommand wherever the skill lives
        self.assertTrue(gv._is_gv_hook({"command": '"/usr/bin/python3" "/opt/tools/qa-skill/gv.py" hook-read'}))
        self.assertTrue(gv._is_gv_hook({"command": 'py -3 C:\\x\\gv.py kick'}))
        self.assertFalse(gv._is_gv_hook({"command": "python3 other.py hook-read"}))
        # the key is never sent to plain http or across a redirect
        old = gv.cfg()["endpoint"]
        gv.cfg()["endpoint"] = "http://example.com/presign"
        try:
            with self.assertRaises(ValueError):
                gv.presign([{"type": "blob"}])
        finally:
            gv.cfg()["endpoint"] = old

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
