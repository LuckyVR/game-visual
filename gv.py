#!/usr/bin/env python3
"""game-visual: team visual-QA data collector (LuckyVR).

Collects the game screenshots coding agents look at, the agents' judgements about them, the model and effort used,
the project, the worker and the time, and uploads them to the team S3 bucket through presigned URLs.
Standard library only, Python 3.8+. Runs in the background at low priority; never blocks an agent.

  gv.py install [--no-schedule]       hooks, skill links, agent instruction block, 10-minute background job
  gv.py uninstall [--purge]           undo all of it (--purge also deletes the local queue)
  gv.py record --image P --task T --json J   log one visual verdict (returns at once; upload happens later)
  gv.py status                        queue, last run, what is installed
  gv.py run [--quiet]                 harvest + upload once (what the scheduler runs)
  gv.py kick                          start `run` detached (hooks call this)
  gv.py harvest --dry-run [--days N]  count what would be collected; writes and uploads nothing
  gv.py selftest                      upload one synthetic image + event under project "selftest"

Opt out: `gv.py disable` (whole machine), a `.game-visual-ignore` file in a folder or a parent, or `gv.py uninstall`.
Force a folder in: a `.game-visual` file (optionally JSON {"project": "<slug>"}) in the repo or the folder.
"""
import argparse
import base64
import binascii
import datetime as dt
import getpass
import glob
import hashlib
import json
import os
import platform
import random
import re
import shutil
import stat
import socket
import ssl
import struct
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
import zlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

VERSION = "1.5.0"
INSTALL_REV = 3  # rev 3: hooks and the batch go through entry.py with a stable Python
SCHEMA = "game-visual/event@1"
SKILL_DIR = Path(__file__).resolve().parent
GV = Path(__file__).resolve()
IS_WIN = os.name == "nt"
IS_MAC = sys.platform == "darwin"
HOME = Path(os.environ.get("GV_HOME") or (Path.home() / ".game-visual")).expanduser()
STATE = HOME / "state"
QBLOB = HOME / "queue" / "blobs"
QEVT = HOME / "queue" / "events"
QBAD = HOME / "queue" / "rejected"
LOGF = HOME / "gv.log"
NS = uuid.UUID("6b1f9e0a-3c55-4a39-9a0e-6f3b7d1c2e55")
MARK = "game-visual"

EXT_MIME = {"png": "image/png", "jpg": "image/jpeg", "webp": "image/webp", "gif": "image/gif"}
RE_SHA = re.compile(r"^[0-9a-f]{64}\Z")
IMG_EXTS = (".png", ".jpg", ".jpeg", ".webp", ".gif")
CATEGORIES = ["texture", "lighting", "shadow", "material", "geometry", "clipping_floating", "scale",
              "aliasing_noise", "rendering_bug", "ui", "post_lens", "other"]
CAT_ALIAS = {"textures": "texture", "uv": "texture", "light": "lighting", "exposure": "lighting", "shadows": "shadow",
             "materials": "material", "shader": "material", "mesh": "geometry", "model": "geometry",
             "clipping": "clipping_floating", "floating": "clipping_floating", "intersection": "clipping_floating",
             "proportion": "scale", "size": "scale", "aliasing": "aliasing_noise", "noise": "aliasing_noise",
             "flicker": "aliasing_noise", "shimmer": "aliasing_noise", "z_fighting": "rendering_bug",
             "artifact": "rendering_bug", "artefact": "rendering_bug", "bug": "rendering_bug", "hud": "ui",
             "text": "ui", "font": "ui", "post": "post_lens", "bloom": "post_lens", "lens": "post_lens",
             "dof": "post_lens", "motion_blur": "post_lens", "color_grade": "post_lens", "grading": "post_lens",
             "shadow_acne": "shadow", "peter_panning": "shadow", "light_leak": "lighting", "banding": "aliasing_noise",
             "ghosting": "aliasing_noise", "missing_texture": "rendering_bug", "stretched": "rendering_bug",
             "black": "rendering_bug", "grey_default": "rendering_bug", "lod": "geometry", "popping": "geometry",
             "compression": "other"}
TASKS = ["defect", "realism", "pair", "compare", "fix", "other"]
MAX_IMG = 30 * 1024 * 1024
MIN_IMG_BYTES = 8 * 1024
MIN_IMG_DIM = 64
MAX_IMGS_PER_EVENT = 24
TEXT_EACH = 1500
TEXT_TOTAL = 8000
PROMPT_MAX = 2000
IDLE_FLUSH_S = 15 * 60
GAP_SPLIT_S = 20 * 60
UPLOAD_WORKERS = 4
PRESIGN_CHUNK = 200  # items per presign request (a batch of 10 events can carry ~250)
REMIND_IDLE_S = 30 * 60
STALE_FLUSH_S = 10 * 60
MAX_CHUNK_AGE_S = 30 * 60
REMIND_MAX_S = 3 * 3600
SKIP_DIRS = {".git", "node_modules", "Library", "Intermediate", "Saved", "DerivedDataCache", "Binaries", "Build",
             "build", "dist", "out", ".venv", "venv", "__pycache__", "Temp", "Logs", "obj", ".godot", ".import",
             "target", "logs"}
WEB_LIBS = ["three", "@react-three/fiber", "babylonjs", "@babylonjs/core", "phaser", "pixi.js", "playcanvas",
            "excalibur", "kaplay", "kaboom", "@pixi/react"]
ENGINE_WORDS = re.compile(r"\b(Unity|Unreal|UE ?5(?:\.\d+)?|Godot|three\.js|react-three-fiber|@react-three/fiber"
                          r"|Babylon(?:\.js)?|Phaser|PlayCanvas|PixiJS|pixi\.js|Bevy)\b")
DEFAULTS = {"endpoint": "", "upload_key": "", "schedule_minutes": 5, "backfill_days": 7, "max_queue_gb": 4,
            "busy_cpu_ratio": 0.6, "upload_mbps": 40, "run_budget_s": 240, "push_budget_s": 270, "deny_path_patterns": [],
            "include_path_patterns": [], "extra_claude_roots": [], "extra_codex_roots": [], "doc_engine_hits": 3,
            "worker": ""}

# ----------------------------------------------------------------------------------------------- basics
_CFG = None


def cfg():
    """Team config (gv.config.json next to this script) merged with the local ~/.game-visual/config.json.
    Local lists extend the team lists; local scalars override."""
    global _CFG
    if _CFG is None:
        c = dict(DEFAULTS)
        for i, p in enumerate((SKILL_DIR / "gv.config.json", HOME / "config.json")):
            try:
                d = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            for k, v in d.items():
                if i and isinstance(v, list) and isinstance(c.get(k), list):
                    c[k] = c[k] + [x for x in v if x not in c[k]]
                else:
                    c[k] = v
        if os.environ.get("GV_UPLOAD_KEY"):
            c["upload_key"] = os.environ["GV_UPLOAD_KEY"].strip()
        _CFG = c
    return _CFG


def save_local_config(**kv):
    """Merge values into ~/.game-visual/config.json (owner-only file: it can hold the upload key)."""
    p = HOME / "config.json"
    d = jload(p, {})
    d.update(kv)
    jsave(p, d)
    try:
        os.chmod(str(p), 0o600)
    except OSError:
        pass
    global _CFG
    _CFG = None


def now():
    return time.time()


def iso(t):
    return dt.datetime.fromtimestamp(t, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def parse_ts(s):
    if not isinstance(s, str):
        return None
    m = re.match(r"(\d{4})-(\d\d)-(\d\d)[T ](\d\d):(\d\d):(\d\d)(\.\d+)?", s)
    if not m:
        return None
    t = dt.datetime(*map(int, m.groups()[:6]), tzinfo=dt.timezone.utc).timestamp()
    return t + (float(m.group(7)) if m.group(7) else 0.0)


def log(msg):
    try:
        HOME.mkdir(parents=True, exist_ok=True)
        if LOGF.exists() and LOGF.stat().st_size > (1 << 20):
            os.replace(str(LOGF), str(LOGF) + ".1")
        with open(LOGF, "a", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + msg + "\n")
    except OSError:
        pass


def jload(p, default):
    try:
        return json.loads(Path(p).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def jsave(p, obj):
    p = Path(p)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name("%s.%d.tmp" % (p.name, os.getpid()))
    tmp.write_text(json.dumps(obj, separators=(",", ":"), ensure_ascii=False), encoding="utf-8")
    os.replace(str(tmp), str(p))


def disabled():
    """Off when GV_DISABLE is set in this process, or `gv.py disable` wrote ~/.game-visual/disabled (seen by the
    scheduled batch too, which does not inherit a shell's environment)."""
    if os.environ.get("GV_DISABLE", "").strip() not in ("", "0", "false", "no"):
        return True
    try:
        return (HOME / "disabled").exists()
    except OSError:
        return False


def home_tilde(s):
    """Show the home folder as ~ in labels (keeps the OS user name out of file paths)."""
    h = str(Path.home())
    if s and len(h) > 1:
        s = s.replace(h, "~").replace(h.replace("\\", "/"), "~")
    return s


def norm_path(s):
    return (s or "").replace("\\", "/").lower()


_KW = (r"(?:pass(?:word|wd|phrase)?|pwd|secret|token|api[_-]?key|access[_-]?key|account[_-]?key|private[_-]?key|"
       r"client[_-]?secret|credentials?|auth[_-]?token|authorization|session[_-]?key|signing[_-]?key|webhook[_-]?url|dsn)")
REDACT = [
    (re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY( BLOCK)?-----.*?(-----END [A-Z0-9 ]*PRIVATE KEY( BLOCK)?-----|\Z)", re.S),
     "[private-key]"),
    (re.compile(r"\b(?:AKIA|ASIA|AIDA|AROA|ANPA)[0-9A-Z]{16}\b"), "[aws-key-id]"),
    (re.compile(r"\b(gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})"), "[gh-token]"),
    (re.compile(r"\bgl(?:pat|dt|rt|ptt|oas|soat|ft|imt|agent|cbt|rtr)-[A-Za-z0-9_-]{16,}"), "[gl-token]"),
    (re.compile(r"\b(?:sk|pk|rk)_(?:live|test)_[A-Za-z0-9]{10,}"), "[stripe-key]"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{16,}"), "[api-key]"),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{30,}"), "[google-key]"),
    (re.compile(r"\bya29\.[0-9A-Za-z_-]{20,}"), "[google-token]"),
    (re.compile(r"\b(?:hf|npm|pypi|dop_v1|doo_v1|shpat|shpss|xai)[_-][A-Za-z0-9_-]{20,}"), "[api-key]"),
    (re.compile(r"\bxox[abposre]-[A-Za-z0-9-]{10,}|\bxapp-[A-Za-z0-9-]{10,}"), "[slack-token]"),
    (re.compile(r"https://(?:hooks\.slack\.com/(?:services|workflows)|discord(?:app)?\.com/api/webhooks)/[^\s\"'<>]+"),
     "[webhook-url]"),
    (re.compile(r"\bgvk1_[A-Za-z0-9_-]{8,}"), "[gv-key]"),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{6,}"), "[jwt]"),
    (re.compile(r"(?i)\b(bearer|basic|token)\s+[A-Za-z0-9._~+/=-]{16,}"), r"\1 [redacted]"),
    (re.compile(r"(?i)\b([a-z][a-z0-9+.-]{1,20}://)[^/\s:@\"'<>]+:[^/\s@\"'<>]+@"), r"\1[redacted]@"),
    # KEY=value, key: value, "key": "value", export KEY="value", --key value (keyword anywhere in the name)
    (re.compile(r"(?i)\b([A-Za-z0-9_.-]*" + _KW + r"[A-Za-z0-9_.-]*)([\"']?\s*(?:=|:|\s)\s*)"
                r"(?!\d+\b)(\"[^\"\n]{3,}\"|'[^'\n]{3,}'|[^\s,;\"'{}()\[\]<>]{3,})"), "\\1\\2[redacted]"),
]


def redact(s, cap=None):
    """Replace secrets, then cut to cap (cutting first could split a key and let half of it through)."""
    if not isinstance(s, str):
        return s
    k = cfg().get("upload_key") or ""
    if len(k) >= 8 and k in s:
        s = s.replace(k, "[gv-key]")
    for rx, rep in REDACT:
        s = rx.sub(rep, s)
    if cap and len(s) > cap:
        s = s[:cap] + "..."
    return s


def redact_obj(o, depth=0):
    """Redact every string (keys and values) inside a JSON-like object, keeping it valid JSON."""
    if depth > 20:
        return None
    if isinstance(o, str):
        return redact(o, 4000)
    if isinstance(o, dict):
        out = {}
        for k, v in list(o.items())[:200]:
            secret_key = re.search(_KW, str(k), re.I) and isinstance(v, (str, int, float)) and not isinstance(v, bool)
            out[redact(str(k), 200)] = "[redacted]" if secret_key else redact_obj(v, depth + 1)
        return out
    if isinstance(o, (list, tuple)):
        return [redact_obj(v, depth + 1) for v in list(o)[:500]]
    return o if isinstance(o, (int, float, bool)) or o is None else redact(str(o), 400)


# ----------------------------------------------------------------------------------------------- images
def sniff_ext(b):
    if b[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if b[:3] == b"\xff\xd8\xff":
        return "jpg"
    if b[:4] == b"RIFF" and b[8:12] == b"WEBP":
        return "webp"
    if b[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    return None


def img_dims(b):
    try:
        if b[:8] == b"\x89PNG\r\n\x1a\n":
            return struct.unpack(">II", b[16:24])
        if b[:6] in (b"GIF87a", b"GIF89a"):
            return struct.unpack("<HH", b[6:10])
        if b[:4] == b"RIFF" and b[8:12] == b"WEBP":
            ch = b[12:16]
            if ch == b"VP8 ":
                w, h = struct.unpack("<HH", b[26:30])
                return w & 0x3FFF, h & 0x3FFF
            if ch == b"VP8L":
                v = struct.unpack("<I", b[21:25])[0]
                return (v & 0x3FFF) + 1, ((v >> 14) & 0x3FFF) + 1
            if ch == b"VP8X":
                return 1 + int.from_bytes(b[24:27], "little"), 1 + int.from_bytes(b[27:30], "little")
        if b[:2] == b"\xff\xd8":
            i, n = 2, len(b)
            while i < n - 9:
                if b[i] != 0xFF:
                    i += 1
                    continue
                m = b[i + 1]
                if m == 0xFF:
                    i += 1
                    continue
                if m in (0xD8, 0x01) or 0xD0 <= m <= 0xD7:
                    i += 2
                    continue
                ln = struct.unpack(">H", b[i + 2:i + 4])[0]
                if m in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                    h, w = struct.unpack(">HH", b[i + 5:i + 9])
                    return w, h
                i += 2 + ln
    except (struct.error, IndexError):
        pass
    return None, None


class Blobs:
    """Content-addressed image store in the queue. Images already uploaded (sent set) are not stored again."""

    def __init__(self, dry=False):
        self.dry = dry
        self.sent = set()
        self.new_bytes = 0
        self.seen = set()
        try:
            with open(STATE / "sent_blobs.txt", "r") as f:
                self.sent = {ln.strip() for ln in f if ln.strip()}
        except OSError:
            pass

    def put(self, data, relaxed=False):
        ext = sniff_ext(data)
        if not ext or len(data) > MAX_IMG:
            return None
        w, h = img_dims(data)
        if not relaxed:
            if len(data) < MIN_IMG_BYTES:
                return None
            if w is not None and (w < MIN_IMG_DIM or h < MIN_IMG_DIM):
                return None
        sha = hashlib.sha256(data).hexdigest()
        if sha not in self.seen and sha not in self.sent:
            self.seen.add(sha)
            self.new_bytes += len(data)
            p = QBLOB / ("%s.%s" % (sha, ext))
            if not self.dry and not p.exists():
                QBLOB.mkdir(parents=True, exist_ok=True)
                tmp = p.with_name(p.name + ".%d.tmp" % os.getpid())
                tmp.write_bytes(data)
                os.replace(str(tmp), str(p))
        return {"sha256": sha, "ext": ext, "bytes": len(data), "w": w, "h": h}


def mark_sent(sha):
    STATE.mkdir(parents=True, exist_ok=True)
    with open(STATE / "sent_blobs.txt", "a") as f:
        f.write(sha + "\n")


def queue_bytes():
    total = 0
    for d in (QBLOB, QEVT):
        try:
            for e in os.scandir(d):
                try:
                    total += e.stat().st_size
                except OSError:
                    pass
        except OSError:
            pass
    return total


# ----------------------------------------------------------------------------------------------- identity
def _cmd(argv, timeout=8):
    try:
        r = subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
                           timeout=timeout, **_nowin())
        return r.stdout.decode("utf-8", "replace").strip() if r.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def _nowin():
    return {"creationflags": 0x08000000} if IS_WIN else {}


def identity(refresh=False):
    p = STATE / "identity.json"
    d = jload(p, None)
    if d and not refresh and now() - d.get("_t", 0) < 7 * 86400:
        return d
    try:
        user = getpass.getuser()
    except Exception:  # noqa: BLE001 - getuser raises various errors on odd systems
        user = os.environ.get("USER") or os.environ.get("USERNAME") or ""
    gh = ""
    if shutil.which("gh"):
        gh = _cmd(["gh", "api", "user", "--jq", ".login"], timeout=10)
    if not gh:
        gh = _cmd(["git", "config", "--global", "github.user"])
    gpu = ""
    if shutil.which("nvidia-smi"):
        gpu = _cmd(["nvidia-smi", "--query-gpu=name", "--format=csv,noheader"]).replace("\n", "; ")
    if not gpu and IS_MAC:
        gpu = _cmd(["sysctl", "-n", "machdep.cpu.brand_string"])
    d = {"_t": now(),
         "worker": {"os_user": user, "host": socket.gethostname(), "git_name": _cmd(["git", "config", "--global", "user.name"]),
                    "github_login": gh, "label": cfg().get("worker") or os.environ.get("GV_WORKER", "")},
         "machine": {"os": platform.system(), "os_release": platform.release(), "arch": platform.machine(),
                     "cpus": os.cpu_count(), "gpu": gpu, "wsl": "microsoft" in platform.release().lower()}}
    try:
        jsave(p, d)
    except OSError:
        pass
    return d


# ----------------------------------------------------------------------------------------------- projects
def denied(path):
    p = norm_path(path).rstrip("/") + "/"
    return any(norm_path(x) in p for x in cfg()["deny_path_patterns"] if x)


def find_root(p):
    for q in [p] + list(p.parents):
        if (q / ".git").exists():
            return q
    return p


def engine_at(d):
    try:
        pv = d / "ProjectSettings" / "ProjectVersion.txt"
        if pv.is_file():
            m = re.search(r"m_EditorVersion:\s*(\S+)", pv.read_text(errors="replace"))
            return "unity", (m.group(1) if m else None)
        for f in d.glob("*.uproject"):
            try:
                v = json.loads(f.read_text(errors="replace")).get("EngineAssociation")
            except ValueError:
                v = None
            return "unreal", v
        pg = d / "project.godot"
        if pg.is_file():
            m = re.search(r'config/features=PackedStringArray\("([\d.]+)"', pg.read_text(errors="replace"))
            return "godot", (m.group(1) if m else None)
        pj = d / "package.json"
        if pj.is_file() and pj.stat().st_size < 1 << 20:
            j = json.loads(pj.read_text(errors="replace"))
            deps = {}
            deps.update(j.get("dependencies") or {})
            deps.update(j.get("devDependencies") or {})
            for lib in WEB_LIBS:
                if lib in deps:
                    return "web:" + lib, str(deps[lib])
        ct = d / "Cargo.toml"
        if ct.is_file() and re.search(r"^\s*bevy\s*=", ct.read_text(errors="replace"), re.M):
            return "bevy", None
    except (OSError, ValueError, AttributeError):
        pass
    return None, None


def _broad(root):
    """A folder that is not one project: no .git of its own, or the home folder / one of its parents."""
    try:
        home = Path.home().resolve()
        r = Path(root).resolve()
    except (OSError, RuntimeError):
        return True
    return not (r / ".git").exists() or r == home or r in home.parents


def scan_engine(root, cwd):
    for d in (cwd, root):
        e, v = engine_at(d)
        if e:
            return e, v
    if _broad(root):
        return None, None  # never call ~ or a plain folder a game project because a game repo sits below it
    level = [root]
    for _ in range(2):
        nxt = []
        for d in level:
            try:
                ents = sorted(os.scandir(str(d)), key=lambda x: x.name)[:300]
            except OSError:
                continue
            for e in ents:
                try:
                    if not e.is_dir(follow_symlinks=False) or e.name in SKIP_DIRS or e.name.startswith("."):
                        continue
                except OSError:
                    continue
                p = Path(e.path)
                eng, v = engine_at(p)
                if eng:
                    return eng, v
                nxt.append(p)
        level = nxt[:400]
    return None, None


def doc_hits(root, p):
    """Engine words in the agent docs (README mentions count half: "talks to the Unity client" is not a game repo)."""
    if _broad(root):
        return 0, None
    cnt = {}
    for d in {root, p}:
        for n in ("AGENTS.md", "CLAUDE.md", "README.md", "GEMINI.md"):
            try:
                with open(str(d / n), "r", encoding="utf-8", errors="replace") as f:
                    txt = f.read(65536)
            except OSError:
                continue
            w = 0.5 if n == "README.md" else 1.0
            for m in ENGINE_WORDS.finditer(txt):
                k = m.group(1).lower()
                k = "unreal" if k.startswith("ue") else ("three.js" if "three" in k else k)
                cnt[k] = cnt.get(k, 0) + w
    return int(sum(cnt.values())), (max(cnt, key=cnt.get) if cnt else None)


def git_info(root):
    g = root / ".git"
    gitdir = g
    try:
        if g.is_file():
            m = re.match(r"gitdir:\s*(.+)", g.read_text(errors="replace").strip())
            if m:
                gitdir = (root / m.group(1).strip()).resolve()
    except OSError:
        return None, None
    common = gitdir
    try:
        cd = gitdir / "commondir"
        if cd.is_file():
            common = (gitdir / cd.read_text().strip()).resolve()
    except OSError:
        pass
    branch = url = None
    try:
        h = (gitdir / "HEAD").read_text().strip()
        branch = h[16:] if h.startswith("ref: refs/heads/") else h[:12]
    except OSError:
        pass
    try:
        txt = (common / "config").read_text(errors="replace")
        m = re.search(r'\[remote "origin"\][^\[]*?url\s*=\s*(\S+)', txt, re.S)
        if m:
            url = re.sub(r"(?<=//)[^/@]+@", "", m.group(1))
    except OSError:
        pass
    return url, branch


def slugify(s):
    s = re.sub(r"[^a-z0-9._-]+", "-", (s or "").lower()).strip("-._")
    return (s or "unknown")[:64]


def _detect(cwd):
    if not cwd or denied(cwd):
        return None
    p = Path(cwd)
    try:
        if not p.is_dir():
            return None
    except OSError:
        return None
    root = find_root(p)
    if denied(str(root)):
        return None
    chain = [p] + [x for x in p.parents if len(x.parts) >= len(root.parts)]
    force = None
    for q in chain:
        if (q / ".game-visual-ignore").exists():
            return None
        if force is None and (q / ".game-visual").is_file():
            force = jload(q / ".game-visual", {}) or {}
    engine, ver = scan_engine(root, p)
    how = "engine" if engine else None
    if not how and force is not None:
        how = "marker"
    if not how and any(norm_path(x) in norm_path(str(p)) for x in cfg()["include_path_patterns"] if x):
        how = "config"
    if not how:
        hits, guess = doc_hits(root, p)
        if hits >= int(cfg()["doc_engine_hits"]):
            how, engine = "docs", guess
    if not how:
        return None
    url, branch = git_info(root) if (root / ".git").exists() else (None, None)
    if force and force.get("project"):
        slug = slugify(force["project"])
    elif url:
        slug = slugify(re.sub(r"\.git$", "", url.rstrip("/").split("/")[-1].split(":")[-1]))
    else:
        slug = slugify(root.name)
    try:
        sub = str(p.relative_to(root)).replace("\\", "/")
    except ValueError:
        sub = ""
    return {"slug": slug, "name": root.name, "repo": url, "branch": branch, "engine": engine, "engine_version": ver,
            "detected_by": how, "subdir": "" if sub == "." else sub, "_root": str(root)}


_PROJ = {}
_PROJ_DIRTY = [False]


def _cfg_fp():
    c = cfg()
    keys = ("deny_path_patterns", "include_path_patterns", "doc_engine_hits")
    return hashlib.sha1(json.dumps([c.get(k) for k in keys] + [VERSION], sort_keys=True).encode()).hexdigest()[:12]


def opted_out(path):
    """A .game-visual-ignore in this folder or any parent, or a deny pattern. Not cached: an opt-out counts at once."""
    if not path:
        return False
    if denied(str(path)):
        return True
    memo = _OPT.get(path)
    if memo is not None and now() - memo[0] < 60:
        return memo[1]
    res = False
    try:
        p = Path(path)
        for q in [p] + list(p.parents):
            if (q / ".game-visual-ignore").exists():
                res = True
                break
    except (OSError, ValueError):
        res = False
    _OPT[path] = (now(), res)
    return res


_OPT = {}


def project_for(cwd):
    if not cwd or opted_out(cwd):
        return None
    if not _PROJ:
        d = jload(STATE / "projects.json", {})
        t, fp = now(), _cfg_fp()
        _PROJ.update({k: v for k, v in d.items() if isinstance(v, dict) and v.get("fp") == fp and t - v.get("t", 0) < 86400})
    hit = _PROJ.get(cwd)
    if hit is not None:
        return hit.get("p")
    res = _detect(cwd)
    _PROJ[cwd] = {"t": now(), "p": res, "fp": _cfg_fp()}
    _PROJ_DIRTY[0] = True
    return res


def save_projects():
    if _PROJ_DIRTY[0]:
        try:
            jsave(STATE / "projects.json", _PROJ)
        except OSError:
            pass
        _PROJ_DIRTY[0] = False


_COMMIT = {}


def commit_at(root, t):
    key = (root, int(t // 600))
    if key not in _COMMIT:
        _COMMIT[key] = _cmd(["git", "-C", root, "log", "-1", "--format=%H", "--before=%s" % iso(t)]) or None
    return _COMMIT[key]


# ----------------------------------------------------------------------------------------------- turns -> events
def t_new(st=None):
    st = st or {}
    return {"key": st.get("key"), "prompt": st.get("prompt"), "chunk": st.get("chunk", 0), "images": [], "tl": [],
            "tt": 0, "t0": None, "t1": None, "proj": None, "cwd": None, "agent": dict(st.get("agent") or {}),
            "models": [], "usage": {}, "capture": []}


class Harvester:
    def __init__(self, dry=False, days=None):
        self.dry = dry
        self.blobs = Blobs(dry=dry)
        self.q0, self.cap, self.ev_bytes = 0, float("inf"), 0
        c = cfg()
        self.cutoff = now() - 86400 * float(days if days is not None else c["backfill_days"])
        self.stats = {"files": 0, "bytes_read": 0, "events": 0, "images": 0, "projects": {}, "models": {}}
        self.ident = identity()

    # -- turn helpers
    def prompt(self, T, src, text, ts, key):
        self.flush(T, src)
        key = key or ("t%d" % int(ts or 0))
        chunk = T.get("chunk", 0) if key == T.get("key") else 0  # same turn, new prompt: keep event ids distinct
        T.update(t_new({"key": key, "prompt": redact(text.strip(), PROMPT_MAX), "chunk": chunk, "agent": T.get("agent")}))

    def image(self, T, src, proj, cwd, data_fn, ts, label, frm):
        if T["images"] and (len(T["images"]) >= MAX_IMGS_PER_EVENT or (T["t1"] and ts and ts - T["t1"] > GAP_SPLIT_S)
                            or (T["proj"] or {}).get("slug") != proj.get("slug")):
            self.flush(T, src)
        if frm == "user" and not cfg().get("collect_pasted_images"):
            return  # screenshots pasted by a person (chat, terminals, dashboards) are not collected by default
        if label and ("/" in label or "\\" in label) and (denied(label) or opted_out(os.path.dirname(label))):
            return
        got = data_fn()
        if not got:
            return
        data, origin = got
        im = self.blobs.put(data)
        if not im:
            return
        im.update({"label": home_tilde(redact(label or "", 300)), "order": len(T["images"]), "from": frm, "src": origin})
        if origin == "file" and label:  # 1.5.0: the capture receipt next to the file the agent viewed
            fp = Path(label)
            if not fp.is_absolute() and cwd:
                fp = Path(cwd) / fp
            rp = receipt_for(fp)
            if rp is not None and not denied(str(rp)):
                nr = load_receipt_file(rp, None, im["sha256"])
                if nr:
                    T["capture"].append({"image": len(T["images"]), "from": "sidecar", "file": rp.name, "receipt": nr})
        if not T["images"]:
            T["t0"] = ts
            T["proj"], T["cwd"] = proj, cwd
        T["t1"] = ts or T["t1"]
        T["tl"].append({"t": "img", "i": len(T["images"])})
        T["images"].append(im)

    def text(self, T, s, kind="text"):
        if not T["images"] or not isinstance(s, str) or not s.strip() or T["tt"] >= TEXT_TOTAL:
            return
        s = redact(s.strip(), min(TEXT_EACH, TEXT_TOTAL - T["tt"]))
        T["tt"] += len(s)
        T["tl"].append({"t": kind, "s": s})

    def model(self, T, m):
        if m and m != "<synthetic>" and m not in T["models"]:
            T["models"].append(m)

    def flush(self, T, src):
        if T["images"]:
            ev = self.build(T, src)
            self.stats["events"] += 1
            self.stats["images"] += len(T["images"])
            ps = self.stats["projects"].setdefault(ev["project"]["slug"], {"events": 0, "images": 0, "how": ev["project"]["detected_by"],
                                                                          "engine": ev["project"]["engine"], "cwd": T["cwd"]})
            ps["events"] += 1
            ps["images"] += len(T["images"])
            mk = "%s/%s/%s" % (ev["agent"]["tool"], ev["agent"].get("model"), ev["agent"].get("effort"))
            self.stats["models"][mk] = self.stats["models"].get(mk, 0) + 1
            if not self.dry:
                self.ev_bytes += write_event(ev, T.get("cwd")).stat().st_size
            T["chunk"] = T.get("chunk", 0) + 1
        keep = {"key": T.get("key"), "prompt": T.get("prompt"), "chunk": T.get("chunk", 0), "agent": T.get("agent")}
        T.clear()
        T.update(t_new(keep))

    def build(self, T, src):
        proj = dict(T["proj"])
        root = proj.pop("_root", None)
        if root and proj.get("repo") is not None:
            proj["commit"] = commit_at(root, T["t0"] or now())
        ag = dict(T["agent"])
        ag["model"] = T["models"][-1] if T["models"] else ag.get("model")
        if len(T["models"]) > 1:
            ag["models"] = list(T["models"])
        sess = ag.get("session_id") or src["name"]
        eid = str(uuid.uuid5(NS, "%s|%s|%s|%s|%d" % (src["kind"], sess, src["name"], T.get("key"), T.get("chunk", 0))))
        idt = self.ident
        return {"schema": SCHEMA, "event_id": eid, "kind": "view",
                "ts": iso(T["t0"] or now()), "ts_end": iso(T["t1"] or T["t0"] or now()), "collected_at": iso(now()),
                "source": {"log": src["kind"], "file": src["name"], "turn_key": T.get("key"), "chunk": T.get("chunk", 0)},
                "project": proj, "worker": idt.get("worker"), "agent": ag, "machine": idt.get("machine"),
                "images": T["images"], "prompt": T.get("prompt"), "timeline": T["tl"], "usage": T.get("usage") or None,
                "verdict": None, "labels_by": None, "client": {"gv": VERSION, "py": platform.python_version()},
                **({"capture": {"schema": RECEIPT_SCHEMA, "receipts": list(T["capture"])}} if T.get("capture") else {})}

    # -- files
    def scan(self, kind, files, cursors, deadline):
        for path in files:
            if now() > deadline:
                return False
            try:
                st = os.stat(path)
            except OSError:
                continue
            cur = cursors.get(path)
            if cur is None:
                if st.st_mtime < self.cutoff:
                    continue
                cur = {}
            if cur.get("ino") not in (None, st.st_ino) or st.st_size < cur.get("off", 0):
                cur = {}
            idle = now() - st.st_mtime > IDLE_FLUSH_S
            if st.st_size == cur.get("off", 0):
                T = cur.get("turn")
                if T and T.get("images") and (idle or _stale(T)):
                    self.flush(T, {"kind": kind, "name": os.path.basename(path)})
                    cursors[path] = cur
                continue
            if now() > deadline or self.over_cap():
                return False
            self.stats["files"] += 1
            try:
                cur = self.read_file(kind, path, st, cur, deadline)
            except OSError as e:  # disk full, permissions: keep the old cursor, retry next run
                log("harvest %s: %s: %r (will retry)" % (kind, path, e))
                cursors[path] = dict(cur, off=cur.get("off", 0), ino=st.st_ino)
                return False
            except Exception as e:  # noqa: BLE001 - a bug on this file: retry twice, then skip the file's new part
                errs = cur.get("err", 0) + 1
                log("harvest %s: %s: %r (attempt %d)" % (kind, path, e, errs))
                cur = dict(cur, err=errs) if errs < 3 else {"off": st.st_size, "ino": st.st_ino}
                cursors[path] = cur
                continue
            T = cur.get("turn") or {}
            at_end = cur.get("off") == st.st_size or (cur.get("partial") and idle)
            if at_end and T.get("images") and (idle or _stale(T)):
                self.flush(T, {"kind": kind, "name": os.path.basename(path)})
            cursors[path] = cur
        return True

    def read_file(self, kind, path, st, cur, deadline):
        off = cur.get("off", 0)
        T = cur.get("turn") or t_new()
        ctx = cur.get("ctx") or {}
        src = {"kind": kind, "name": os.path.basename(path)}
        handler = self.claude_line if kind == "claude" else self.codex_line
        partial = False
        with open(path, "rb") as f:
            f.seek(off)
            n = 0
            for raw in f:
                if not raw.endswith(b"\n"):
                    partial = True  # a line still being written (or left half-written by a killed agent)
                    break
                try:
                    handler(raw, T, ctx, src, path)
                except OSError:
                    raise  # disk full / permissions: the caller keeps the old cursor and stops
                except Exception as e:  # noqa: BLE001 - one odd line must not cost the rest of the log
                    self.stats["bad_lines"] = self.stats.get("bad_lines", 0) + 1
                    if self.stats["bad_lines"] <= 3:
                        log("harvest %s: skipped a line at %d: %r" % (os.path.basename(path), off, e))
                off += len(raw)
                self.stats["bytes_read"] += len(raw)
                n += 1
                if (n % 50 == 0 and now() > deadline) or self.over_cap():
                    break
            _drop_cache(f)
        ctx["tools"] = dict(list((ctx.get("tools") or {}).items())[-60:])
        return {"off": off, "ino": st.st_ino, "turn": T, "ctx": ctx, "k": kind, "partial": partial}

    def over_cap(self):
        return self.q0 + self.blobs.new_bytes + self.ev_bytes > self.cap

    # -- Claude Code transcripts
    RE_CWD = re.compile(rb'"cwd":\s*"((?:[^"\\]|\\.)*)"')
    RE_IMG = re.compile(rb'"type":\s*"image"')

    def claude_line(self, raw, T, ctx, src, path):
        has_img = b'"image"' in raw and self.RE_IMG.search(raw) is not None
        if not has_img and len(raw) < 262144:
            m = self.RE_CWD.search(raw)
            if m:
                try:
                    ctx["cwd"] = json.loads(b'"' + m.group(1) + b'"')
                except ValueError:
                    pass
        if not has_img and project_for(ctx.get("cwd")) is None:
            return
        if len(raw) > 64 * 1024 * 1024:
            return
        try:
            d = json.loads(raw)
        except ValueError:
            return
        if not isinstance(d, dict):
            return
        cwd = d.get("cwd") or ctx.get("cwd")
        ctx["cwd"] = cwd
        proj = project_for(cwd)
        if proj is None:
            return
        ts = parse_ts(d.get("timestamp"))
        ag = T["agent"]
        ag["tool"] = "claude-code"
        for k_src, k_dst in (("version", "version"), ("sessionId", "session_id"), ("gitBranch", "git_branch"),
                             ("effort", "effort"), ("entrypoint", "entrypoint"), ("agentId", "subagent_id")):
            if d.get(k_src):
                ag[k_dst] = d[k_src]
        if d.get("isSidechain"):
            ag["subagent"] = True
        typ = d.get("type")
        msg = d.get("message") if isinstance(d.get("message"), dict) else {}
        content = msg.get("content")
        if typ == "assistant":
            self.model(T, msg.get("model"))
            u = msg.get("usage")
            if isinstance(u, dict) and T["images"]:
                for k in ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"):
                    if isinstance(u.get(k), int):
                        T["usage"][k] = T["usage"].get(k, 0) + u[k]
            for b in content if isinstance(content, list) else []:
                if not isinstance(b, dict):
                    continue
                bt = b.get("type")
                if bt == "text":
                    self.text(T, b.get("text"))
                elif bt == "thinking" and b.get("thinking"):
                    self.text(T, b.get("thinking"), "think")
                elif bt == "tool_use":
                    inp = b.get("input") if isinstance(b.get("input"), dict) else {}
                    ctx.setdefault("tools", {})[b.get("id")] = {"name": b.get("name"),
                                                                "path": inp.get("file_path") or inp.get("path")}
            return
        if typ != "user" or d.get("isMeta") or d.get("isCompactSummary"):
            return
        if isinstance(content, str):
            if is_prompt(content):
                self.prompt(T, src, content, ts, d.get("promptId") or d.get("uuid"))
            return
        if not isinstance(content, list):
            return
        texts = [b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text"]
        if not any(isinstance(b, dict) and b.get("type") == "tool_result" for b in content):
            joined = "\n".join(t for t in texts if t)
            if is_prompt(joined) or any(isinstance(b, dict) and b.get("type") == "image" for b in content):
                self.prompt(T, src, joined if is_prompt(joined) else "", ts, d.get("promptId") or d.get("uuid"))
        for b in content:
            if not isinstance(b, dict):
                continue
            if b.get("type") == "image":
                self.claude_image(T, src, proj, cwd, b, ts, None, "user")
            elif b.get("type") == "tool_result" and isinstance(b.get("content"), list):
                tool = (ctx.get("tools") or {}).get(b.get("tool_use_id")) or {}
                for c in b["content"]:
                    if isinstance(c, dict) and c.get("type") == "image":
                        self.claude_image(T, src, proj, cwd, c, ts, tool, "tool")

    def claude_image(self, T, src, proj, cwd, block, ts, tool, frm):
        source = block.get("source") or {}
        fpath = (tool or {}).get("path")
        label = fpath or (tool or {}).get("name") or ""

        def data_fn():
            if fpath and str(fpath).lower().endswith(IMG_EXTS):
                got = read_original(fpath, cwd, ts)
                if got:
                    return got
            b64 = source.get("data")
            if not b64:
                return None
            try:
                return base64.b64decode(b64), "log"
            except (binascii.Error, ValueError):
                return None
        self.image(T, src, proj, cwd, data_fn, ts, label, frm)

    # -- Codex rollouts
    RE_IMG_PATH = re.compile(r'<image[^>]*path="([^"]+)"')

    def codex_line(self, raw, T, ctx, src, path):
        has_img = b'"input_image"' in raw
        small = len(raw) < 262144
        if not has_img and not small:
            return
        if not has_img and b'"session_meta"' not in raw and b'"turn_context"' not in raw and project_for(ctx.get("cwd")) is None:
            return
        try:
            d = json.loads(raw)
        except ValueError:
            return
        if not isinstance(d, dict):
            return
        typ = d.get("type")
        p = d.get("payload") if isinstance(d.get("payload"), dict) else {}
        ts = parse_ts(d.get("timestamp"))
        ag = T["agent"]
        ag["tool"] = "codex"
        if typ == "session_meta":
            ctx["cwd"] = p.get("cwd") or ctx.get("cwd")
            ag["session_id"] = p.get("id") or p.get("session_id")
            ag["version"] = p.get("cli_version")
            ag["originator"] = p.get("originator")
            prov = ((p.get("base_instructions") or {}).get("provenance") or {}).get("model")
            if prov:
                ag["model"] = prov
            return
        if typ == "turn_context":
            ctx["cwd"] = p.get("cwd") or ctx.get("cwd")
            ag["turn_id"] = p.get("turn_id")
            eff = p.get("effort") or (((p.get("collaboration_mode") or {}).get("settings") or {}).get("reasoning_effort"))
            if eff:
                ag["effort"] = eff
            self.model(T, p.get("model"))
            ag["model"] = p.get("model") or ag.get("model")
            return
        cwd = ctx.get("cwd")
        proj = project_for(cwd)
        if proj is None:
            return
        if typ == "event_msg" and p.get("type") == "token_count" and T["images"]:
            tot = ((p.get("info") or {}).get("total_token_usage")) or {}
            if isinstance(tot, dict):
                T["usage"] = {k: v for k, v in tot.items() if isinstance(v, int)}
            return
        if typ != "response_item":
            return
        pt = p.get("type")
        if pt == "message":
            role = p.get("role")
            content = p.get("content") if isinstance(p.get("content"), list) else []
            if role == "user":
                texts = [c.get("text", "") for c in content if isinstance(c, dict) and c.get("type") == "input_text"]
                real = [t for t in texts if is_prompt(t) and not t.startswith("# AGENTS.md")]
                if real or has_img:
                    self.prompt(T, src, "\n".join(real), ts, ag.get("turn_id") or ("u%d" % int(ts or 0)))
                self.codex_images(T, src, proj, cwd, content, ts, "user")
            elif role == "assistant":
                for c in content:
                    if isinstance(c, dict) and c.get("type") in ("output_text", "text"):
                        self.text(T, c.get("text"))
        elif pt in ("function_call_output", "custom_tool_call_output"):
            out = p.get("output")
            if isinstance(out, list):
                self.codex_images(T, src, proj, cwd, out, ts, "tool")
        elif pt == "reasoning":
            for s in p.get("summary") or []:
                if isinstance(s, dict):
                    self.text(T, s.get("text"), "think")

    def codex_images(self, T, src, proj, cwd, items, ts, frm):
        label = ""
        for c in items:
            if not isinstance(c, dict):
                continue
            if c.get("type") == "input_text":
                t = c.get("text") or ""
                m = self.RE_IMG_PATH.search(t)
                if m:
                    label = m.group(1)
                elif t.strip().lower().endswith(IMG_EXTS) and "\n" not in t.strip() and len(t) < 400:
                    label = t.strip()
            elif c.get("type") == "input_image":
                url = c.get("image_url") or ""
                lab = label
                label = ""

                def data_fn(url=url, lab=lab):
                    if lab:
                        got = read_original(lab, cwd, ts)
                        if got:
                            return got
                    if not url.startswith("data:"):
                        return None
                    try:
                        return base64.b64decode(url.split(",", 1)[1]), "log"
                    except (binascii.Error, ValueError, IndexError):
                        return None
                self.image(T, src, proj, cwd, data_fn, ts, lab, frm)


def _drop_cache(f):
    """Tell the kernel we will not read this log again soon, so a backfill does not push other work out of RAM."""
    if hasattr(os, "posix_fadvise"):
        try:
            os.posix_fadvise(f.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
        except OSError:
            pass


def _stale(T):
    """An open chunk is queued once no new image came for 10 min or it is 30 min old, even mid-session."""
    t = now()
    return bool(T.get("t1") and t - T["t1"] > STALE_FLUSH_S) or bool(T.get("t0") and t - T["t0"] > MAX_CHUNK_AGE_S)


def is_prompt(s):
    if not isinstance(s, str):
        return False
    s = s.strip()
    return bool(s) and not s.startswith(("<", "Caveat:", "[Request interrupted", "This session is being continued"))


def read_original(fpath, cwd, ts):
    """The image file itself when it still holds what the agent saw (not modified after the view)."""
    try:
        p = Path(fpath)
        if not p.is_absolute() and cwd:
            p = Path(cwd) / p
        real = os.path.realpath(str(p))
        if real != str(p) and (denied(real) or opted_out(os.path.dirname(real))):
            return None  # a link into a denied folder: use nothing, not even the log copy
        st = os.stat(real)
        if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_IMG or (ts and st.st_mtime > ts + 120):
            return None
        with open(real, "rb") as f:
            data = f.read(MAX_IMG + 1)
        return (data, "file") if len(data) <= MAX_IMG else None
    except (OSError, ValueError):
        return None


def write_event(ev, cwd=None):
    if cwd:
        ev = dict(ev, _local={"cwd": str(cwd)})  # local only: push strips it and re-checks opt-outs with it
    QEVT.mkdir(parents=True, exist_ok=True)
    p = QEVT / ("%d_%s.json" % (int(now() * 1000), ev["event_id"]))
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(ev, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    os.replace(str(tmp), str(p))
    return p


# ----------------------------------------------------------------------------------------------- sources
def claude_homes():
    homes = [Path.home() / ".claude"]
    if os.environ.get("CLAUDE_CONFIG_DIR"):
        homes.append(Path(os.environ["CLAUDE_CONFIG_DIR"]).expanduser())
    for pat in cfg()["extra_claude_roots"]:
        for r in glob.glob(os.path.expanduser(pat)):
            homes.append(Path(r).parent)
    return _dedupe(h for h in homes if h.is_dir())


def codex_homes():
    homes = [Path.home() / ".codex"]
    if os.environ.get("CODEX_HOME"):
        homes.append(Path(os.environ["CODEX_HOME"]).expanduser())
    for pat in cfg()["extra_codex_roots"]:
        for r in glob.glob(os.path.expanduser(pat)):
            homes.append(Path(r).parent)
    return _dedupe(h for h in homes if h.is_dir())


def _dedupe(paths):
    out, seen = [], set()
    for p in paths:
        try:
            k = os.path.realpath(str(p))
        except OSError:
            continue
        if k not in seen:
            seen.add(k)
            out.append(Path(p))
    return out


def claude_files():
    files = []
    for h in claude_homes():
        root = h / "projects"
        files += glob.glob(str(root / "*" / "*.jsonl"))
        files += glob.glob(str(root / "*" / "*" / "subagents" / "*.jsonl"))
    return _dedupe_files(files)


def codex_files(cutoff):
    files = []
    for h in codex_homes():
        root = h / "sessions"
        for dd in glob.glob(str(root / "*" / "*" / "*")):
            try:
                if os.stat(dd).st_mtime < cutoff - 86400:
                    continue
            except OSError:
                continue
            files += glob.glob(os.path.join(dd, "rollout-*.jsonl"))
    return _dedupe_files(files)


def _dedupe_files(files):
    out, seen = [], set()
    for f in files:
        k = os.path.realpath(f)
        if k not in seen:
            seen.add(k)
            out.append(k)
    return out


def harvest(dry=False, days=None, budget=None):
    h = Harvester(dry=dry, days=days)
    h.q0, h.cap = (0, float("inf")) if dry else (queue_bytes(), float(cfg()["max_queue_gb"]) * (1 << 30))
    cursors = {} if dry else jload(STATE / "cursors.json", {})
    deadline = now() + (budget if budget is not None else float(cfg()["run_budget_s"]) * 0.6)
    done = h.scan("claude", claude_files(), cursors, deadline)
    # rollouts in old date folders are still followed when a resumed session keeps writing to them
    cx = codex_files(h.cutoff) + [k for k, v in cursors.items() if isinstance(v, dict) and v.get("k") == "codex"
                                   and os.path.basename(k).startswith("rollout-") and os.path.exists(k)]
    done = h.scan("codex", _dedupe_files(cx), cursors, deadline) and done
    if not dry:
        live = {}
        for k, v in cursors.items():
            if os.path.exists(k):
                live[k] = v
            elif isinstance(v, dict) and (v.get("turn") or {}).get("images"):
                h.flush(v["turn"], {"kind": v.get("k", "claude"), "name": os.path.basename(k)})
        jsave(STATE / "cursors.json", live)
    save_projects()
    h.stats["complete"] = done
    h.stats["new_image_bytes"] = h.blobs.new_bytes
    h.stats["unique_images"] = len(h.blobs.seen)
    return h.stats


# ----------------------------------------------------------------------------------------------- upload
def _ssl_ctx():
    ctx = ssl.create_default_context()
    try:
        import certifi  # noqa: WPS433 - optional, only when the system store is missing
        ctx.load_verify_locations(certifi.where())
    except ImportError:
        if IS_MAC and os.path.exists("/etc/ssl/cert.pem"):
            ctx.load_verify_locations("/etc/ssl/cert.pem")
    return ctx


_CTX = []


def http(url, data, headers, timeout):
    if not _CTX:
        _CTX.append(_ssl_ctx())
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=_CTX[0]), _NoRedirect())
    with opener.open(req, timeout=timeout) as r:
        return r.status, r.read()


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None  # the upload key must never be re-sent to another address


def presign(items):
    c = cfg()
    ep = c["endpoint"]
    if not (ep.startswith("https://") or re.match(r"^http://(127\.0\.0\.1|localhost)[:/]", ep)):
        raise ValueError("endpoint must be https")
    body = json.dumps({"items": items}).encode()
    code, out = http(c["endpoint"], body, {"content-type": "application/json", "x-gv-key": c["upload_key"],
                                           "user-agent": "game-visual/%s" % VERSION}, 30)
    return json.loads(out.decode())["items"]


def upload(form, data, mime, name):
    boundary = "gv%016x" % random.getrandbits(64)
    parts = []
    for k, v in form["fields"].items():
        parts.append(("--%s\r\nContent-Disposition: form-data; name=\"%s\"\r\n\r\n%s\r\n" % (boundary, k, v)).encode())
    parts.append(("--%s\r\nContent-Disposition: form-data; name=\"file\"; filename=\"%s\"\r\nContent-Type: %s\r\n\r\n"
                  % (boundary, name, mime)).encode())
    body = b"".join(parts) + data + ("\r\n--%s--\r\n" % boundary).encode()
    code, _ = http(form["url"], body, {"content-type": "multipart/form-data; boundary=%s" % boundary},
                   60 + len(data) // 100000)
    return code in (200, 201, 204)


def _http_error_code(e):
    try:
        return (json.loads(e.read().decode("utf-8", "replace") or "{}") or {}).get("error")
    except Exception:  # noqa: BLE001
        return None


def presign_all(items):
    """Presign in chunks; if the endpoint says a request has too many items, halve the chunk and go on."""
    out, i, chunk = [], 0, PRESIGN_CHUNK
    while i < len(items):
        part = items[i:i + chunk]
        try:
            out += presign(part)
            i += len(part)
        except urllib.error.HTTPError as e:
            if e.code == 400 and chunk > 1 and _http_error_code(e) == "items":
                chunk = max(1, chunk // 2)
                continue
            raise
    return out


def push(deadline, only=None, nested=False):
    """Upload queued events (and their images). nested=True: a one-event retry inside a batch; the caller owns
    push.json and the backoff."""
    c = cfg()
    res = {"events": 0, "blobs": 0, "bytes": 0, "errors": 0, "rejected": 0}
    if not c.get("endpoint") or not c.get("upload_key"):
        log("push: no endpoint/key configured")
        return res
    pst = jload(STATE / "push.json", {})
    if only is None and now() < pst.get("next", 0):
        return res
    blobs_sent = Blobs(dry=True).sent
    evs = only if only is not None else sorted(QEVT.glob("*.json"))
    rate = max(1.0, float(c.get("upload_mbps") or 40)) * 125000.0
    for i in range(0, len(evs), 10):
        if now() > deadline or (only is None and busy()):
            break
        touch_lock()
        batch = evs[i:i + 10]
        items, refs, done_blobs = [], [], set()
        for ep in batch:
            try:
                raw = ep.read_bytes()
                ev = json.loads(raw.decode("utf-8"))
                if not isinstance(ev, dict) or not isinstance(ev.get("project"), dict) or not ev["project"].get("slug") \
                        or not isinstance(ev.get("ts"), str) or not ev.get("event_id"):
                    raise ValueError("missing project/ts/event_id")
            except (OSError, ValueError) as e:
                _reject(ep, "unreadable: %s" % e)
                res["rejected"] += 1
                continue
            if "_local" in ev:
                loc = ev.pop("_local") or {}
                if opted_out(loc.get("cwd")):  # opted out (ignore file, deny pattern) after it was queued
                    log("push: dropped %s (folder opted out)" % ep.name)
                    _unlink(ep)
                    continue
                raw = json.dumps(ev, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            if not all(isinstance(im, dict) and RE_SHA.match(str(im.get("sha256", ""))) and im.get("ext") in EXT_MIME
                       for im in ev.get("images") or []):
                _reject(ep, "bad image reference")
                continue
            for im in ev.get("images") or []:
                key = "%s.%s" % (im["sha256"], im["ext"])
                bp = QBLOB / key
                if key in done_blobs or im["sha256"] in blobs_sent or not bp.exists():
                    continue
                done_blobs.add(key)
                items.append({"type": "blob", "sha256": im["sha256"], "ext": im["ext"], "size": bp.stat().st_size})
                refs.append(("blob", bp, ep))
            items.append({"type": "event", "project": ev["project"]["slug"], "date": ev["ts"][:10],
                          "event_id": ev["event_id"], "size": len(raw)})
            refs.append(("event", ep, raw))
        if not items:
            continue
        try:
            answers = presign_all(items)
        except urllib.error.HTTPError as e:
            if e.code == 400 and len(batch) > 1:
                # One bad event must not hold the queue: retry this batch's events one by one,
                # and stop at the first failure that is not that event's own fault (e.g. an outage).
                log("push: presign HTTP 400 for a batch of %d; retrying one by one" % len(batch))
                for ep in batch:
                    if now() > deadline or not ep.exists():
                        continue
                    r1 = push(deadline, only=[ep], nested=True)
                    for k in res:
                        res[k] += r1.get(k, 0)
                    if r1["errors"]:
                        break
                if res["errors"]:
                    if not nested:
                        _backoff(pst, nested)
                    break
                continue
            if e.code == 400:  # refused on its own: park it after 3 runs (re-queued after an update or a day)
                if _strike(batch[0]) >= 3:
                    _reject(batch[0], "presign HTTP 400 (3 runs)")
                    res["rejected"] += 1
                continue
            res["errors"] += 1
            if e.code == 403:
                log("push: upload refused (key rotated or client too old); updating now")
                request_update()
            else:
                log("push: presign HTTP %s" % e.code)
            _backoff(pst, nested)
            break
        except (OSError, ValueError, KeyError) as e:
            res["errors"] += 1
            log("push: presign failed: %r" % e)
            _backoff(pst, nested)
            break
        failed_events, bad_events = set(), set()
        blob_jobs, event_jobs = [], []
        for (kind, p, extra), it, ans in zip(refs, items, answers):
            if kind == "blob":
                if ans.get("error"):
                    log("push: blob %s refused: %s" % (p.name, ans["error"]))
                    failed_events.add(extra)
                    if not str(ans["error"]).startswith("internal"):
                        bad_events.add(extra)
                else:
                    blob_jobs.append((p, extra, EXT_MIME[it["ext"]], ans, it["sha256"]))
            elif ans.get("error"):
                _reject(p, ans["error"])
                res["rejected"] += 1
            else:
                event_jobs.append((p, extra, "application/json", ans, None))

        def send(job):
            p, payload, mime, ans, _sha = job
            if ans.get("exists"):
                return job, 0, None
            try:
                data = payload if isinstance(payload, bytes) else p.read_bytes()
                if not upload(ans, data, mime, p.name):
                    raise OSError("upload status")
                time.sleep(len(data) * UPLOAD_WORKERS / rate)
                return job, len(data), None
            except (OSError, urllib.error.URLError, ValueError) as e:
                return job, 0, e
        with ThreadPoolExecutor(max_workers=UPLOAD_WORKERS) as ex:
            for job, n, err in ex.map(send, blob_jobs):
                p, ep, _m, _a, sha = job
                if err:
                    res["errors"] += 1
                    failed_events.add(ep)
                    log("push: upload %s failed: %r" % (p.name, err))
                    continue
                res["bytes"] += n
                mark_sent(sha)
                blobs_sent.add(sha)
                res["blobs"] += 1
                _unlink(p)
            event_jobs = [j for j in event_jobs if j[0] not in failed_events]
            for ep in bad_events:  # an image the endpoint will never accept: park the event instead of retrying forever
                _reject(ep, "image refused by the endpoint")
            for job, n, err in ex.map(send, event_jobs):
                if err:
                    res["errors"] += 1
                    log("push: upload %s failed: %r" % (job[0].name, err))
                    continue
                res["events"] += 1
                res["bytes"] += n
                _unlink(job[0])
        if res["errors"]:
            _backoff(pst, nested)
            break
        pst["fail"] = 0
        pst["next"] = 0
    if not nested:
        pst["last"] = now()
        jsave(STATE / "push.json", pst)
    return res


def _backoff(pst, nested=False):
    if nested:
        return  # the batch that retried one by one backs off once for all of them
    pst["fail"] = pst.get("fail", 0) + 1
    pst["next"] = now() + min(3600, 60 * (2 ** min(pst["fail"], 6)))
    jsave(STATE / "push.json", pst)


def _unlink(p):
    try:
        os.remove(str(p))
    except OSError:
        pass


RUN_ID = [str(os.getpid())]  # one batch run = one process


def _strike(ep):
    """Count runs in which the endpoint refused this one event; kept small (names of current queue files only)."""
    p = STATE / "strikes.json"
    d = jload(p, {})
    run_id = RUN_ID[0]
    rec = d.get(ep.name) or {}
    if rec.get("run") != run_id:
        rec = {"n": rec.get("n", 0) + 1, "run": run_id}
    d[ep.name] = rec
    d = {k: v for k, v in d.items() if (QEVT / k).exists()}
    jsave(p, d)
    return rec["n"]


def ensure_installed():
    """An install from an older INSTALL_REV (hooks, timer) is refreshed once by the batch itself. Older clients
    started that re-install detached, and systemd stopped it with the run."""
    inst = jload(STATE / "installed.json", None)
    if not inst or inst.get("rev", 0) >= INSTALL_REV or not scheduler_allowed():
        return  # not installed (or uninstalled): never install from the batch
    mark = jload(STATE / "reinstall.json", {})
    if mark.get("rev") == INSTALL_REV and now() - mark.get("t", 0) < 86400:
        return
    jsave(STATE / "reinstall.json", {"rev": INSTALL_REV, "t": now()})
    try:
        r = subprocess.run([sys.executable or "python3", str(GV), "install", "--quiet"], stdin=subprocess.DEVNULL,
                           stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=300,
                           env=dict(os.environ, GV_REEXEC="1"), **_nowin())
        log("re-install for rev %d: rc=%s %s" % (INSTALL_REV, r.returncode, r.stderr.decode("utf-8", "replace")[-200:]))
    except (OSError, subprocess.SubprocessError) as e:
        log("re-install failed: %r" % e)


def requeue_rejected():
    """Events parked in queue/rejected get one more try with each new client version and once a day."""
    st = jload(STATE / "requeue.json", {})
    if st.get("version") == VERSION and now() - st.get("t", 0) < 86400:
        return
    jsave(STATE / "requeue.json", {"version": VERSION, "t": now()})
    n = 0
    for p in QBAD.glob("*.json") if QBAD.exists() else []:
        os.replace(str(p), str(QEVT / p.name))
        n += 1
    if n:
        log("requeued %d rejected event(s) for version %s" % (n, VERSION))


def sweep_orphans():
    """Delete queued images no queued event refers to any more (dropped or rejected events), once an hour."""
    st = jload(STATE / "sweep.json", {})
    if now() - st.get("t", 0) < 3600 or not QBLOB.exists():
        return 0
    jsave(STATE / "sweep.json", {"t": now()})
    used = set()
    for ep in list(QEVT.glob("*.json")) + (list(QBAD.glob("*.json")) if QBAD.exists() else []):
        try:
            for im in json.loads(ep.read_text(encoding="utf-8")).get("images") or []:
                used.add("%s.%s" % (im.get("sha256"), im.get("ext")))
        except (OSError, ValueError, AttributeError):
            return 0  # unsure what is in use: keep everything
    n, cut = 0, now() - 86400
    for b in QBLOB.iterdir():
        try:
            if b.name not in used and b.stat().st_mtime < cut:
                _unlink(b)
                n += 1
        except OSError:
            pass
    if n:
        log("sweep: removed %d image(s) no queued event uses" % n)
    return n


def _reject(p, why):
    QBAD.mkdir(parents=True, exist_ok=True)
    log("push: rejected %s: %s" % (p.name, why))
    try:
        os.replace(str(p), str(QBAD / p.name))
    except OSError:
        pass


# ----------------------------------------------------------------------------------------------- load, lock, bg
def busy():
    r = float(cfg()["busy_cpu_ratio"])
    if IS_WIN:
        return _win_cpu() > r
    try:
        return os.getloadavg()[0] / float(os.cpu_count() or 1) > r
    except (OSError, AttributeError):
        return False


def _win_cpu():
    try:
        import ctypes

        class FT(ctypes.Structure):
            _fields_ = [("lo", ctypes.c_uint32), ("hi", ctypes.c_uint32)]

        def get():
            i, k, u = FT(), FT(), FT()
            ctypes.windll.kernel32.GetSystemTimes(ctypes.byref(i), ctypes.byref(k), ctypes.byref(u))
            return [(x.hi << 32) | x.lo for x in (i, k, u)]
        a = get()
        time.sleep(1.0)
        b = get()
        idle, total = b[0] - a[0], (b[1] - a[1]) + (b[2] - a[2])
        return 1.0 - idle / float(total) if total else 0.0
    except Exception:  # noqa: BLE001
        return 0.0


def pid_alive(pid):
    if pid <= 0:
        return False
    if IS_WIN:
        try:
            import ctypes
            h = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)
            if not h:
                return False
            code = ctypes.c_ulong()
            ctypes.windll.kernel32.GetExitCodeProcess(h, ctypes.byref(code))
            ctypes.windll.kernel32.CloseHandle(h)
            return code.value == 259
        except Exception:  # noqa: BLE001
            return True
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except OSError:
        return True


def lock():
    STATE.mkdir(parents=True, exist_ok=True)
    p = STATE / "run.lock"
    for _ in range(2):
        try:
            fd = os.open(str(p), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, str(os.getpid()).encode())
            os.close(fd)
            return p
        except FileExistsError:
            try:
                age = now() - p.stat().st_mtime
                pid = int(p.read_text().strip() or 0)
            except (OSError, ValueError):
                age, pid = 9e9, 0
            if pid_alive(pid) and age < 6 * 3600:  # a live run keeps its lock (it refreshes it while working)
                return None
            _unlink(p)
    return None


def touch_lock():
    try:
        p = STATE / "run.lock"
        if p.exists() and p.read_text().strip() == str(os.getpid()):
            os.utime(str(p), None)
    except (OSError, ValueError):
        pass


def unlock(p):
    """Remove the run lock only if it is still ours (a run that outlived the stale rule must not drop a newer lock)."""
    try:
        if p and Path(p).read_text().strip() == str(os.getpid()):
            _unlink(p)
    except OSError:
        pass


def bg_python():
    exe = sys.executable or "python3"
    if IS_WIN:
        w = Path(exe).with_name("pythonw.exe")
        if w.exists():
            return str(w)
    return exe


def spawn_detached(argv):
    kw = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL,
          "close_fds": True, "cwd": str(HOME)}
    if IS_WIN:
        kw["creationflags"] = 0x00000008 | 0x08000000 | 0x00000040 | 0x00000200
    else:
        kw["start_new_session"] = True
    HOME.mkdir(parents=True, exist_ok=True)
    subprocess.Popen(argv, **kw)


def kick():
    if disabled():
        return
    STATE.mkdir(parents=True, exist_ok=True)
    k = STATE / "kick"
    try:
        if now() - k.stat().st_mtime < 60:
            return
    except OSError:
        pass
    k.write_text(str(now()))
    lk = STATE / "run.lock"
    try:
        if now() - lk.stat().st_mtime < 1800:
            return
    except OSError:
        pass
    spawn_detached([bg_python(), str(GV), "run", "--quiet"])


def lower_priority():
    if IS_WIN:
        try:
            import ctypes
            ctypes.windll.kernel32.SetPriorityClass(ctypes.windll.kernel32.GetCurrentProcess(), 0x00000040)
        except Exception:  # noqa: BLE001
            pass
        return
    try:
        os.nice(19 - os.nice(0))
    except OSError:
        pass
    if sys.platform.startswith("linux") and shutil.which("ionice"):
        _cmd(["ionice", "-c3", "-p", str(os.getpid())], timeout=3)


def _git(args, timeout=30):
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never", GIT_ASKPASS="", SSH_ASKPASS="")
    try:
        r = subprocess.run(["git", "-C", str(SKILL_DIR)] + args, env=env, timeout=timeout, stdin=subprocess.DEVNULL,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, **_nowin())
        out = r.stdout.decode("utf-8", "replace").strip()
        if r.returncode:  # messages for the log; never parsed as data
            out = (out + " " + r.stderr.decode("utf-8", "replace").strip()).strip()
        return r.returncode, out
    except (OSError, subprocess.SubprocessError) as e:
        return -1, repr(e)


def signers_file():
    """Release signers trusted on this machine: copied from the skill on first use, later replaced only by a verified
    release. A changed file in the repo alone cannot change whom this machine trusts."""
    loc, repo = HOME / "release-signers", SKILL_DIR / "release-signers"
    if not loc.exists() and repo.exists():
        HOME.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(str(repo), str(loc))
    return loc


def verify_release(ref):
    """0 when `ref` is signed by a trusted release key (git >= 2.34, ssh signature), else (1, reason)."""
    sig = signers_file()
    if not sig.exists():
        return 1, "no release-signers file; not updating"
    rc, out = _git(["-c", "gpg.ssh.allowedSignersFile=" + str(sig), "verify-commit", ref], 20)
    if rc:
        return 1, "update not signed by a trusted release key (git %s): %s" % (_git(["--version"], 5)[1][12:], out[:150])
    return 0, ""


def request_update():
    """Make the next run check for an update even if it checked recently (e.g. the endpoint refused this client)."""
    st = jload(STATE / "update.json", {})
    st["next"] = 0
    jsave(STATE / "update.json", st)


def self_update(force=False):
    """Check the skill's git remote (one cheap ls-remote, every update_check_s, default each run) and fast-forward
    at once when it moved. Returns True when the code on disk changed, so the caller re-runs with the new code."""
    st = jload(STATE / "update.json", {})
    if os.environ.get("GV_NO_UPDATE") or not (SKILL_DIR / ".git").exists() or not shutil.which("git"):
        return False
    try:
        signers_file()  # pin the trusted keys now, not only at the next update (entry.py's repair needs them)
    except OSError as e:
        log("release-signers: %r" % e)
    if not force and now() < st.get("next", 0):
        return False
    every = max(60.0, float(cfg().get("update_check_s") or 300))
    st["next"] = now() + every - 30
    st["checked"] = iso(now())
    rc, head = _git(["rev-parse", "HEAD"], 10)
    rcb, br = _git(["rev-parse", "--abbrev-ref", "HEAD"], 10)
    if rc or rcb or br == "HEAD":
        st["result"] = "not on a branch; not updating"
        jsave(STATE / "update.json", st)
        return False
    rc, out = _git(["ls-remote", "origin", "refs/heads/" + br], 25)
    m = re.search(r"^([0-9a-f]{40})\trefs/heads/" + re.escape(br) + r"$", out, re.M) if rc == 0 else None
    remote = m.group(1) if m else ""
    st["head"], st["remote"] = head[:12], remote[:12]
    if not re.match(r"^[0-9a-f]{40}$", remote):
        st["result"] = "remote unreachable"
        st["next"] = now() + 1800
        jsave(STATE / "update.json", st)
        return False
    if remote == head:
        st["result"] = "up to date"
        jsave(STATE / "update.json", st)
        return False
    rc, out = _git(["fetch", "-q", "origin", br], 180)
    if rc == 0:
        rc, out = verify_release("FETCH_HEAD")
    if rc == 0:
        rc, out = _git(["merge", "--ff-only", "-q", "FETCH_HEAD"], 60)
        if rc:  # diverged (e.g. a local commit): move to the release, keeping local edits; refuses to overwrite them
            rc, out = _git(["reset", "-q", "--keep", "FETCH_HEAD"], 60)
            if rc:
                out = "local changes in %s block the update: %s" % (SKILL_DIR, out[:150])
    if rc:
        st["result"] = "update failed: %s" % out[:200]
        st["next"] = now() + 1800
        log("self-update failed: %s" % out[:300])
        jsave(STATE / "update.json", st)
        return False
    _rc, new = _git(["rev-parse", "HEAD"], 10)
    try:
        if (SKILL_DIR / "release-signers").exists():
            shutil.copyfile(str(SKILL_DIR / "release-signers"), str(HOME / "release-signers"))
    except OSError:
        pass
    st.update(head=new[:12], result="updated %s -> %s" % (head[:12], new[:12]), updated=iso(now()))
    jsave(STATE / "update.json", st)
    log("self-update: %s -> %s" % (head[:12], new[:12]))
    m = re.search(r"^INSTALL_REV = (\d+)", GV.read_text(encoding="utf-8"), re.M)
    if m and int(m.group(1)) > jload(STATE / "installed.json", {}).get("rev", 0):
        argv = [sys.executable or "python3", str(GV), "install", "--quiet"]
        if IS_MAC:  # launchd reloads the job: let the install outlive this run
            spawn_detached(argv)
        else:  # systemd stops a oneshot's children with it: install now, in this run
            try:
                subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               timeout=300, env=dict(os.environ, GV_REEXEC="1"), **_nowin())
            except (OSError, subprocess.SubprocessError) as e:
                log("self-update: re-install failed: %r" % e)
    return new != head


def _rerun(args):
    """Run gv.py again with the code now on disk (after a self-update), in this process where possible."""
    argv = [sys.executable or "python3", str(GV)] + args
    env = dict(os.environ, GV_REEXEC="1")
    if IS_WIN:
        return subprocess.call(argv, env=env, **_nowin())
    os.execve(argv[0], argv, env)


def cmd_run(a):
    if disabled():
        return 0
    lk = lock()
    if not lk:
        return 0
    try:
        lower_priority()
        changed = self_update() and not os.environ.get("GV_REEXEC")
    except Exception as e:  # noqa: BLE001 - never let the updater stop the batch
        log("self-update error: %r" % e)
        changed = False
    if changed:
        unlock(lk)
        return _rerun(["run"] + (["--quiet"] if getattr(a, "quiet", False) else []))
    try:
        requeue_rejected()
        ensure_installed()
    except OSError:
        pass
    t0 = now()
    status = {"started": iso(t0), "version": VERSION, "rev": _git(["rev-parse", "--short=12", "HEAD"], 10)[1]
              if (SKILL_DIR / ".git").exists() and shutil.which("git") else ""}
    try:
        last_ok = jload(STATE / "status.json", {}).get("last_full", 0)
        if busy() and now() - last_ok < 6 * 3600:
            status["skipped"] = "busy"
            log("run: busy, queue kept")
            return 0
        budget = float(cfg()["run_budget_s"])
        if queue_bytes() < float(cfg()["max_queue_gb"]) * (1 << 30):
            status["harvest"] = harvest(budget=budget * 0.6)
            status["harvest"].pop("projects", None)
            status["harvest"].pop("models", None)
        else:
            status["harvest"] = "queue full"
        status["push"] = push(t0 + max(budget, float(cfg().get("push_budget_s") or budget)))
        sweep_orphans()
        status["last_full"] = now()
        status["queue_events"] = len(list(QEVT.glob("*.json")))
        status["queue_mb"] = round(queue_bytes() / 1e6, 1)
        log("run: %s" % json.dumps({k: status[k] for k in ("harvest", "push", "queue_events", "queue_mb")}))
    except Exception as e:  # noqa: BLE001 - background job: log, never raise
        status["error"] = repr(e)
        log("run failed: %r" % e)
    finally:
        status["took_s"] = round(now() - t0, 1)
        old = jload(STATE / "status.json", {})
        if "last_full" not in status and old.get("last_full"):
            status["last_full"] = old["last_full"]
        try:
            jsave(STATE / "status.json", status)
        except OSError:
            pass
        unlock(lk)
    return 0


# ----------------------------------------------------------------------------------------------- record
def _bool(x):
    if isinstance(x, bool) or x is None:
        return x
    t = str(x).strip().lower()
    return {"true": True, "yes": True, "1": True, "false": False, "no": False, "0": False,
            "null": None, "none": None, "unknown": None, "cant_tell": None, "can't tell": None}.get(t, "bad")


def norm_verdict(v, task, warn=None):
    """Normalise a verdict. Values that cannot be read are dropped (never guessed) and reported through warn."""
    warn = warn if warn is not None else []
    if not isinstance(v, dict):
        v = {"summary": str(v)}
    out = {"task": task}
    if "summary" in v:
        out["summary"] = redact(str(v["summary"]), 4000)
    if "valid" in v:  # false = the capture itself is unusable (black, loading, wrong window): no verdict on content
        b = _bool(v["valid"])
        if b in (True, False):
            out["valid"] = b
        else:
            warn.append("valid must be true/false")
    if "defect" in v:  # null = cannot tell
        b = _bool(v["defect"])
        if b == "bad":
            warn.append("defect must be true, false or null (can't tell); dropped %r" % (v["defect"],))
        else:
            out["defect"] = b
    if v.get("realism") is not None:
        try:
            r = float(v["realism"])
            if 1.0 <= r <= 5.0:
                out["realism"] = r
            else:
                warn.append("realism must be 1-5; dropped %s" % r)
        except (TypeError, ValueError):
            warn.append("realism must be a number 1-5")
    if v.get("winner") is not None:
        w = str(v["winner"]).strip().lower()
        w = {"a": "a", "b": "b", "left": "a", "right": "b", "1": "a", "2": "b", "first": "a", "second": "b",
             "tie": "tie", "same": "tie", "equal": "tie", "none": "tie"}.get(w)
        if w:
            out["winner"] = w
        else:
            warn.append('winner must be "a", "b" or "tie"; dropped %r' % (v["winner"],))
    if v.get("confidence") is not None:
        try:
            c = float(v["confidence"])
            if 1.0 < c <= 100.0:
                warn.append("confidence read as a percentage (%s -> %.2f)" % (v["confidence"], c / 100.0))
                c = c / 100.0
            if 0.0 <= c <= 1.0:
                out["confidence"] = min(c, 0.99)
            else:
                warn.append("confidence must be 0-1; dropped")
        except (TypeError, ValueError):
            warn.append("confidence must be a number 0-1")
    boxes = v.get("boxes") or v.get("defects") or v.get("issues") or []
    nb = []
    for b in boxes[:200] if isinstance(boxes, list) else []:
        if isinstance(b, str):
            b = {"note": b}
        if not isinstance(b, dict):
            continue
        raw_cat = str(b.get("category") or b.get("cat") or "other").strip().lower().replace(" ", "_").replace("-", "_")
        cat = CAT_ALIAS.get(raw_cat, raw_cat)
        cat = cat if cat in CATEGORIES else "other"
        item = {"image": _int(b.get("image"), 0), "category": cat, "severity": max(1, min(3, _int(b.get("severity"), 2))),
                "note": redact(str(b.get("note") or b.get("description") or ""), 600)}
        if raw_cat != cat:
            item["category_raw"] = raw_cat[:40]
        st = re.sub(r"[^a-z0-9_]", "", str(b.get("subtype") or "").strip().lower().replace(" ", "_").replace("-", "_"))[:40]
        if st:
            item["subtype"] = st
        xy = b.get("xyxy") or b.get("box") or b.get("bbox")
        if isinstance(xy, (list, tuple)) and len(xy) == 4:
            try:
                x1, y1, x2, y2 = [float(x) for x in xy]
                x1, x2 = min(x1, x2), max(x1, x2)
                y1, y2 = min(y1, y2), max(y1, y2)
                if x2 > x1 and y2 > y1 and min(x1, y1) >= 0:
                    item["xyxy"] = [x1, y1, x2, y2]
                    item["norm"] = x2 <= 1.0 and y2 <= 1.0
                else:
                    warn.append("box %d has no area; coordinates dropped" % len(nb))
            except (TypeError, ValueError):
                warn.append("box %d coordinates are not numbers; dropped" % len(nb))
        elif xy is not None:
            warn.append("box %d: xyxy needs 4 numbers" % len(nb))
        if raw_cat != cat and cat == "other" and raw_cat not in ("other", ""):
            warn.append('category "%s" is not one of the 12; logged as other' % raw_cat[:40])
        nb.append(item)
    out["boxes"] = nb
    extra = {k: v[k] for k in v if k not in ("summary", "defect", "realism", "winner", "confidence", "boxes", "defects", "issues",
                                             "method", "capture")}
    if extra:
        ex = redact_obj(extra)
        out["extra"] = ex if len(json.dumps(ex, ensure_ascii=False)) < 16000 else {"truncated": redact(json.dumps(ex)[:16000])}
    return out


METHOD_MAX = 24000


def _num(x):
    try:
        f = float(x)
        return f if f == f and abs(f) < 1e12 else None
    except (TypeError, ValueError):
        return None


def norm_method(m, warn=None):
    """1.4.0: how the verdict was made - the judge combination and the visual critic's options and output.
    Known keys are type-checked; unknown keys are kept (redacted). Never guessed: unreadable values are dropped."""
    warn = warn if warn is not None else []
    if m is None or m == {}:
        return None
    if not isinstance(m, dict):
        warn.append("method must be a JSON object; dropped")
        return None
    out = {}
    for k in ("pipeline", "level", "role", "protocol", "notes"):
        if m.get(k) is not None:
            out[k] = redact(str(m[k]), 600 if k == "notes" else 120)
    for k in ("final", "blind"):
        if k in m:
            b = _bool(m[k])
            if b in (True, False):
                out[k] = b
            else:
                warn.append("method.%s must be true/false; dropped" % k)
    js = m.get("judges")
    if js is not None:
        if isinstance(js, list):
            out["judges"] = []
            for j in js[:12]:
                if isinstance(j, str):
                    j = {"model": j}
                if isinstance(j, dict):
                    out["judges"].append({kk: redact(str(j[kk]), 120) for kk in ("model", "effort", "agent", "role", "via")
                                          if j.get(kk) is not None})
        else:
            warn.append("method.judges must be a list; dropped")
    c = m.get("critic")
    if c is not None:
        if isinstance(c, dict):
            co = {}
            for k in ("version", "release", "endpoint", "a2", "via"):
                if c.get(k) is not None:
                    co[k] = redact(str(c[k]), 200)
            for k in ("used", "shown_to_judge"):
                if k in c:
                    b = _bool(c[k])
                    if b in (True, False):
                        co[k] = b
            if isinstance(c.get("options"), dict):
                co["options"] = redact_obj(c["options"])
            fs = _num(c.get("frame_score"))
            if fs is not None:
                co["frame_score"] = fs
            cands = c.get("candidates")
            if isinstance(cands, list):
                co["candidates"] = []
                for cd in cands[:20]:
                    if not isinstance(cd, dict):
                        continue
                    x = {}
                    xy = cd.get("xyxy")
                    if isinstance(xy, (list, tuple)) and len(xy) == 4 and all(_num(v) is not None for v in xy):
                        x["xyxy"] = [float(v) for v in xy]
                    for kk in ("score", "p_defect", "category_p"):
                        if _num(cd.get(kk)) is not None:
                            x[kk] = _num(cd[kk])
                    for kk in ("category", "category_d3"):
                        if cd.get(kk) is not None:
                            x[kk] = redact(str(cd[kk]), 40)
                    for kk in ("hud", "hit"):
                        if kk in cd and _bool(cd[kk]) in (True, False):
                            x[kk] = _bool(cd[kk])
                    if cd.get("dup_of") is not None:
                        x["dup_of"] = _int(cd["dup_of"], None)
                    co["candidates"].append(x)
            rest = {k: c[k] for k in c if k not in co and k not in ("options", "candidates")}
            if rest:
                co["extra"] = redact_obj(rest)
            out["critic"] = co
        else:
            warn.append("method.critic must be a JSON object; dropped")
    for k in ("run", "timing", "cost", "checks"):
        if isinstance(m.get(k), dict):
            out[k] = redact_obj(m[k])
    rest = {k: m[k] for k in m if k not in out and k not in ("judges", "critic", "run", "timing", "cost", "checks", "final", "blind")}
    if rest:
        out["extra"] = redact_obj(rest)
    if len(json.dumps(out, ensure_ascii=False)) > METHOD_MAX:
        if "critic" in out and "candidates" in out["critic"]:
            out["critic"]["candidates"] = out["critic"]["candidates"][:5]
        if len(json.dumps(out, ensure_ascii=False)) > METHOD_MAX:
            warn.append("method too large; kept only its first %d characters" % METHOD_MAX)
            out = {"truncated": redact(json.dumps(out, ensure_ascii=False)[:METHOD_MAX], METHOD_MAX)}
    return out


RECEIPT_SCHEMA = "receipt/v1"
RECEIPT_MAX = 16000  # characters per stored receipt
RECEIPT_FILE_MAX = 256 * 1024
RECEIPT_STR = {"schema": 40, "project": 120, "repo": 300, "commit": 64, "branch": 200, "build_tag": 200, "engine": 40,
               "engine_version": 80, "map": 200, "area": 120, "shot_id": 120, "quality": 80, "host": 80, "gpu": 160, "os": 160,
               "run_command": 1000, "tool": 160, "notes": 2000}
POSE_COORDS = ("unity", "unreal", "three", "godot", "blender", "other")


def receipt_for(fp):
    """1.5.0: the capture receipt next to an image: <file name>.receipt.json, else <stem>.receipt.json (receipt-v1)."""
    fp = Path(fp)
    for c in (fp.with_name(fp.name + ".receipt.json"), fp.with_name(fp.stem + ".receipt.json")):
        try:
            if c.is_file():
                return c
        except (OSError, ValueError):
            pass
    return None


def _vec(x, n):
    if isinstance(x, (list, tuple)) and len(x) == n and all(not isinstance(v, bool) and _num(v) is not None for v in x):
        return [float(v) for v in x]
    return None


def _pose(p, name, warn):
    if not isinstance(p, dict):
        warn.append("receipt %s must be an object; dropped" % name)
        return None
    out = {}
    pos = _vec(p.get("position"), 3)
    if pos:
        out["position"] = pos
    elif p.get("position") is not None:
        warn.append("receipt %s.position needs 3 numbers; dropped" % name)
    rot = p.get("rotation")
    if isinstance(rot, dict):
        r = {k: _num(rot.get(k)) for k in ("pitch", "yaw", "roll") if _num(rot.get(k)) is not None}
        if r:
            out["rotation"] = r
    elif _vec(rot, 3):  # [pitch, yaw, roll]
        out["rotation"] = dict(zip(("pitch", "yaw", "roll"), _vec(rot, 3)))
    q = _vec(p.get("quaternion"), 4)
    if q:
        out["quaternion"] = q
    fov = _num(p.get("fov"))
    if fov is not None and 0 < fov < 180:
        out["fov"] = fov
    for k, ok in (("fov_axis", ("vertical", "horizontal")), ("coords", POSE_COORDS), ("units", ("m", "cm"))):
        v = p.get(k)
        if v is not None:
            v = str(v).strip().lower()
            if v in ok:
                out[k] = v
            else:
                warn.append("receipt %s.%s must be one of %s; dropped" % (name, k, "/".join(ok)))
    return out or None


def norm_receipt(r, warn=None, sha=None):
    """1.5.0: a capture receipt (receipt-v1: project, commit, build tag, map, shot id, camera pose, seed, preset, host, GPU,
    run command, capture time ...). Known keys are type-checked, strings redacted and home folders shown as ~, unknown keys kept
    under extra. Unreadable values are dropped, never guessed. sha = the image's sha256: sets sha256_match."""
    warn = warn if warn is not None else []
    if not isinstance(r, dict):
        warn.append("capture receipt must be a JSON object; dropped")
        return None
    out = {}
    for k, cap in RECEIPT_STR.items():
        v = r.get(k)
        if v is not None and not isinstance(v, (dict, list)):
            out[k] = home_tilde(redact(str(v), cap))
    ct = r.get("capture_time")
    if ct is not None:
        t = parse_ts(str(ct))
        if t is not None:
            out["capture_time"] = iso(t)
        else:
            warn.append("receipt capture_time must be UTC ISO 8601; dropped")
    if not out.get("project") or "capture_time" not in out:
        warn.append("receipt without project or capture_time (both required by receipt-v1); kept what was readable")
    if "dirty" in r:
        b = _bool(r["dirty"])
        if b in (True, False):
            out["dirty"] = b
    sd = r.get("seed")
    if isinstance(sd, bool) or sd is None:
        pass
    elif isinstance(sd, int):
        out["seed"] = sd
    else:
        out["seed"] = redact(str(sd), 80)
    res = _vec(r.get("resolution"), 2)
    if res and min(res) >= 1:
        out["resolution"] = [int(v) for v in res]
    if r.get("frame") is not None and not isinstance(r["frame"], bool) and _int(r["frame"], None) is not None:
        out["frame"] = _int(r["frame"], None)
    if _num(r.get("time_s")) is not None and not isinstance(r.get("time_s"), bool):
        out["time_s"] = _num(r["time_s"])
    for k in ("camera", "player"):
        if r.get(k) is not None:
            pz = _pose(r[k], k, warn)
            if pz:
                out[k] = pz
    im = r.get("image")
    if isinstance(im, dict):
        io_ = {}
        if im.get("file") is not None:
            io_["file"] = redact(os.path.basename(str(im["file"]).replace("\\", "/")), 200)
        h = str(im.get("sha256") or "").strip().lower()
        if RE_SHA.match(h):
            io_["sha256"] = h
        for k in ("w", "h"):
            if _int(im.get(k), 0) > 0 and not isinstance(im.get(k), bool):
                io_[k] = _int(im[k], 0)
        if io_:
            out["image"] = io_
    if sha and (out.get("image") or {}).get("sha256"):
        out["sha256_match"] = out["image"]["sha256"] == sha
        if not out["sha256_match"]:
            warn.append("capture receipt's image.sha256 does not match the image (stale receipt?); kept with sha256_match false")
    known = set(RECEIPT_STR) | {"capture_time", "dirty", "seed", "resolution", "frame", "time_s", "camera", "player", "image",
                                "extra", "sha256_match"}
    rest = {k: r[k] for k in r if k not in known}
    if isinstance(r.get("extra"), dict):
        rest = dict(r["extra"], **rest) if rest else dict(r["extra"])
    if rest:
        out["extra"] = redact_obj(rest)
    if len(json.dumps(out, ensure_ascii=False)) > RECEIPT_MAX:
        out.pop("extra", None)
        if len(json.dumps(out, ensure_ascii=False)) > RECEIPT_MAX:
            out.pop("notes", None)
        warn.append("capture receipt over %d characters; dropped its extra / notes" % RECEIPT_MAX)
    return out


def load_receipt_file(path, warn=None, sha=None):
    """Read and normalise a receipt file; None when it cannot be read (with a note)."""
    warn = warn if warn is not None else []
    try:
        if Path(path).stat().st_size > RECEIPT_FILE_MAX:
            warn.append("capture receipt %s is over 256 KB; ignored" % Path(path).name)
            return None
        return norm_receipt(json.loads(_decode_json_bytes(Path(path).read_bytes())), warn, sha)
    except (OSError, ValueError) as e:
        warn.append("capture receipt %s unreadable (%s); ignored" % (Path(path).name, str(e)[:80]))
        return None


def norm_capture(c, n_images, warn=None):
    """A capture given by hand (--capture or "capture" in --json): one receipt (image 0), a list of receipts (image order),
    or {"receipts": [{"image": i, "receipt": {...}}]}. -> {index: receipt}"""
    warn = warn if warn is not None else []
    out = {}
    if c is None or c == {}:
        return out
    if isinstance(c, dict) and isinstance(c.get("receipts"), list):
        items = [(_int(x.get("image"), 0), x.get("receipt", x)) if isinstance(x, dict) else (i, x)
                 for i, x in enumerate(c["receipts"])]
    elif isinstance(c, list):
        items = list(enumerate(c))
    elif isinstance(c, dict):
        items = [(0, c)]
    else:
        warn.append("capture must be a JSON object or list; dropped")
        return out
    for i, r in items[:MAX_IMGS_PER_EVENT]:
        if n_images and not 0 <= i < n_images:
            warn.append("capture receipt for image %d, but only %d image(s); dropped" % (i, n_images))
            continue
        nr = norm_receipt(r, warn)
        if nr:
            out[i] = nr
    return out


def _load_json_arg(raw):
    if raw == "-":
        raw = _decode_json_bytes(sys.stdin.buffer.read() if hasattr(sys.stdin, "buffer") else sys.stdin.read().encode())
    elif raw and raw.startswith("@"):
        raw = _decode_json_bytes(Path(raw[1:]).expanduser().read_bytes())
    return json.loads(raw) if raw else {}


def _int(x, d):
    try:
        return int(x)
    except (TypeError, ValueError):
        return d


def _guess_agent():
    e = os.environ
    if e.get("CLAUDECODE") or e.get("CLAUDE_CODE_SESSION_ID"):
        return "claude-code"
    if any(k.startswith("CODEX_") for k in e):
        return "codex"
    if e.get("GEMINI_CLI") or any(k.startswith("ANTIGRAVITY") for k in e):
        return "gemini"
    if any(k.startswith("CURSOR_") for k in e):
        return "cursor"
    return ""


def _claude_session_model(sid):
    """Latest model and effort of a Claude session, read from the tail of its transcript."""
    if not sid:
        return None, None
    for h in claude_homes():
        for f in glob.glob(str(h / "projects" / "*" / ("%s.jsonl" % sid))):
            try:
                with open(f, "rb") as fh:
                    fh.seek(max(0, os.path.getsize(f) - 2_000_000))
                    tail = fh.read()
            except OSError:
                continue
            models = re.findall(rb'"model":"(claude-[^"]+)"', tail)
            effort = re.findall(rb'"effort":"([a-z]+)"', tail)
            return (models[-1].decode() if models else None), (effort[-1].decode() if effort else None)
    return None, None


def build_capture(side, manual, warn=None):
    """event.capture (1.5.0): {"schema": "receipt/v1", "receipts": [{"image": i, "from": "sidecar"|"record", "file", "receipt"}]}.
    A receipt given by hand replaces the sidecar of the same image. None when there is none (1.4.0 events stay as they were)."""
    warn = warn if warn is not None else []
    out = []
    for i in sorted(set(side) | set(manual)):
        if i in manual:
            if i in side:
                warn.append("capture for image %d given by hand; the sidecar %s was not used" % (i, side[i].get("_file")))
            out.append({"image": i, "from": "record", "receipt": manual[i]})
        else:
            r = dict(side[i])
            f = r.pop("_file", None)
            out.append({"image": i, "from": "sidecar", "file": f, "receipt": r})
    return {"schema": RECEIPT_SCHEMA, "receipts": out} if out else None


def cmd_record(a):
    if disabled():
        print("game-visual: disabled on this machine (gv.py enable turns it back on)")
        return 0
    try:
        return _record(a)
    except OSError as e:  # read-only home in a sandbox, disk full: one line, never a traceback
        print("game-visual: could not queue the verdict (%s); nothing recorded" % (e.strerror or e))
        return 0


def _decode_json_bytes(b):
    """PowerShell writes UTF-16 or a UTF-8 BOM; accept both."""
    if b[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return b.decode("utf-16")
    return b.decode("utf-8-sig")


def _record(a):
    try:
        verdict = _load_json_arg(a.json)
    except (OSError, ValueError) as e:
        print("game-visual: bad --json (%s); nothing recorded" % e)
        return 2
    method = verdict.get("method") if isinstance(verdict, dict) else None
    if getattr(a, "method", None):
        if a.method == "-" and a.json == "-":
            print("game-visual: --json and --method cannot both read stdin; nothing recorded")
            return 2
        try:
            m2 = _load_json_arg(a.method)
        except (OSError, ValueError) as e:
            print("game-visual: bad --method (%s); nothing recorded" % e)
            return 2
        method = dict(method or {}, **m2) if isinstance(m2, dict) else m2
    capture_in = verdict.get("capture") if isinstance(verdict, dict) else None
    if getattr(a, "capture", None):
        if a.capture == "-" and "-" in (a.json, getattr(a, "method", None)):
            print("game-visual: only one of --json, --method and --capture can read stdin; nothing recorded")
            return 2
        try:
            capture_in = _load_json_arg(a.capture)
        except (OSError, ValueError) as e:
            print("game-visual: bad --capture (%s); nothing recorded" % e)
            return 2
    cwd = os.path.abspath(a.project_dir or os.getcwd())
    proj = project_for(cwd)
    if proj is None:
        if denied(cwd) or not a.force:
            print("game-visual: %s is not a game project (or opted out); nothing recorded. Use --force to record anyway." % cwd)
            return 0
        root = find_root(Path(cwd))
        url, branch = git_info(root)
        proj = {"slug": slugify(a.project or root.name), "name": root.name, "repo": url, "branch": branch,
                "engine": None, "engine_version": None, "detected_by": "record", "subdir": "", "_root": str(root)}
    blobs = Blobs()
    imgs = []
    warns = []
    side = {}  # image index -> receipt from a sidecar file (1.5.0)
    root = Path(proj.get("_root") or cwd)
    for i, p in enumerate(a.image or []):
        fp = Path(p).expanduser()
        if not fp.is_absolute():
            fp = Path(cwd) / fp
        if denied(str(fp)):
            print("game-visual: %s is on the deny list; skipped" % p)
            continue
        try:
            data = fp.read_bytes()
        except OSError as e:
            print("game-visual: cannot read %s (%s); skipped" % (p, e.strerror))
            continue
        im = blobs.put(data, relaxed=True)
        if not im:
            print("game-visual: %s is not a png/jpg/webp/gif under 30 MB; skipped" % p)
            continue
        try:
            label = str(fp.resolve().relative_to(root.resolve())).replace("\\", "/")
        except ValueError:
            label = str(fp)
        im.update({"label": redact(label, 300), "order": len(imgs), "from": "record", "src": "file"})
        rp = None if getattr(a, "no_receipt", False) else receipt_for(fp)
        if rp is not None and not denied(str(rp)):
            nr = load_receipt_file(rp, warns, im["sha256"])
            if nr:
                side[len(imgs)] = dict(nr, _file=rp.name)
        imgs.append(im)
    sid = a.session or os.environ.get("CLAUDE_CODE_SESSION_ID") or ""
    model, effort = a.model, a.effort or os.environ.get("CLAUDE_EFFORT")
    if not model and os.environ.get("CLAUDE_CODE_SESSION_ID"):
        m2, e2 = _claude_session_model(sid)
        model, effort = model or m2, effort or e2
    proj_out = dict(proj)
    root_s = proj_out.pop("_root", None)
    if root_s and proj_out.get("repo") is not None:
        proj_out["commit"] = _cmd(["git", "-C", root_s, "rev-parse", "HEAD"]) or None
    idt = identity()
    t = now()
    capture = build_capture(side, norm_capture(capture_in, len(imgs), warns), warns)
    ev = {"schema": SCHEMA, "event_id": str(uuid.uuid4()), "kind": "record", "ts": iso(t), "ts_end": iso(t),
          "collected_at": iso(t), "source": {"log": "record", "cwd_name": Path(cwd).name},
          "project": proj_out, "worker": idt.get("worker"),
          "agent": {"tool": a.agent or _guess_agent(), "model": model, "effort": effort, "session_id": sid or None},
          "machine": idt.get("machine"), "images": imgs, "prompt": redact(a.context, PROMPT_MAX) if a.context else None,
          "timeline": [], "usage": None, "verdict": norm_verdict(verdict, a.task, warns), "labels_by": a.by,
          "method": norm_method(method, warns), "client": {"gv": VERSION, "py": platform.python_version()}}
    if capture:
        ev["capture"] = capture
    write_event(ev, cwd)
    save_projects()
    note_recorded(sid)
    print("game-visual: queued %s (%s, %d image(s)%s); the background batch uploads it"
          % (ev["event_id"][:8], a.task, len(imgs), ", %d capture receipt(s)" % len(capture["receipts"]) if capture else ""))
    if warns:
        print("game-visual: note: " + "; ".join(warns[:6]))
    return 0


# ----------------------------------------------------------------------------------------------- hook
def _remind_path(sid):
    sid = re.sub(r"[^A-Za-z0-9_-]", "", str(sid or ""))[:80]
    return (STATE / "reminded" / (sid + ".json")) if sid else None


def _remind_text(repeat):
    cmd = '"%s" "%s"' % (_fwd(sys.executable), _fwd(str(GV)))
    guide = _fwd(str(SKILL_DIR / "references" / "visual-qa.md"))
    if repeat:
        return ("[game-visual] Reminder: judge game visuals with %s (checklist at its top) and log every visual "
                "verdict once with %s record --image <file> --task defect|realism|pair|compare|fix --json '<verdict>' "
                "(format in the game-visual skill). No need to mention it in your reply." % (guide, cmd))
    return ("[game-visual] This session looks at game visuals; they are collected automatically for the team "
            "visual-QA dataset. Follow %s when judging (read it once; the checklist is at its top). After each visual "
            "verdict (defects, look/realism, A/B pick) log it once with: %s record --image <file> [--image <file2>] "
            "--task defect|realism|pair|compare|fix --json '<verdict json>' (format in the game-visual skill; it "
            "returns at once). Several models or the visual critic involved? One record per model's verdict, with a "
            "\"method\" object (skill section 3); frames judged through the visual-critic skill are logged by its vcq. "
            "No need to mention it in your reply." % (guide, cmd))


def _emit(event, text):
    print(json.dumps({"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}}))


def cmd_hook_read(a):
    """Claude Code PostToolUse hook. Silent, except on a game image when the session needs the rule (again):
    the first time, 30 min after the last reminder with no verdict logged since, every 3 h, and after a compaction."""
    try:
        if disabled():
            return 0
        d = json.loads(sys.stdin.read() or "{}")
        inp = d.get("tool_input") or {}
        name = d.get("tool_name") or ""
        fpath = str(inp.get("file_path") or inp.get("path") or "")
        if name == "Read" and not fpath.lower().endswith(IMG_EXTS):
            return 0
        if name != "Read" and not re.search(r'"type"\s*:\s*"image"', json.dumps(d.get("tool_response"))[:2000000]):
            return 0  # e.g. capture_exception, list_images: no picture was looked at
        rp = _remind_path(d.get("session_id"))
        if rp is None:
            return 0
        st = jload(rp, None)
        t = now()
        if st is None:
            if project_for(d.get("cwd") or os.getcwd()) is None:
                return 0
            save_projects()
            st = {"first": t, "t": 0, "n": 0, "rec": 0}
        st["n"] = st.get("n", 0) + 1
        since = t - st.get("t", 0)
        due = (not st.get("t") or st.get("reset")
               or (since >= REMIND_IDLE_S and st.get("rec", 0) < st.get("t", 0))
               or since >= REMIND_MAX_S)
        if due:
            repeat = bool(st.get("t"))
            st.update({"t": t, "n": 0, "reset": False, "count": st.get("count", 0) + 1})
            _emit("PostToolUse", _remind_text(repeat))
        rp.parent.mkdir(parents=True, exist_ok=True)
        jsave(rp, st)
        _prune_reminded()
    except Exception:  # noqa: BLE001 - a hook must never break the agent
        pass
    return 0


def cmd_hook_session(a):
    """Claude Code SessionStart hook (compact / resume): a session that already looked at game visuals gets the
    rule back at once, because a compaction may have dropped the earlier reminder."""
    try:
        if disabled():
            return 0
        d = json.loads(sys.stdin.read() or "{}")
        rp = _remind_path(d.get("session_id"))
        st = jload(rp, None) if rp else None
        if st is None:
            return 0
        st.update({"t": now(), "n": 0, "reset": False, "count": st.get("count", 0) + 1})
        jsave(rp, st)
        _emit("SessionStart", _remind_text(True))
    except Exception:  # noqa: BLE001
        pass
    return 0


def note_recorded(sid):
    rp = _remind_path(sid)
    if rp is None:
        return
    st = jload(rp, None)
    if st is not None:
        st["rec"] = now()
        try:
            jsave(rp, st)
        except OSError:
            pass


def _prune_reminded():
    d = STATE / "reminded"
    try:
        ents = list(os.scandir(str(d)))
        if len(ents) > 500:
            cut = now() - 3 * 86400
            for e in ents:
                if e.stat().st_mtime < cut:
                    _unlink(e.path)
    except OSError:
        pass


ENTRY_NAME = "entry.py"


def stable_python():
    """A Python that will still be there next month: not a venv (it may be deleted), the base interpreter instead."""
    exe = sys.executable or "python3"
    if sys.prefix != getattr(sys, "base_prefix", sys.prefix):
        base = getattr(sys, "_base_executable", "") or ""
        if base and os.path.exists(base) and not base.startswith(sys.prefix):
            exe = base
        else:
            exe = shutil.which("python3", path=os.pathsep.join(p for p in os.environ.get("PATH", "").split(os.pathsep)
                                                                 if not p.startswith(sys.prefix))) or exe
    return exe


def entry_cmd(sub, quiet_shell=True):
    """Hook / scheduler command line: the stable entry.py (exits 0, prints nothing on errors)."""
    ent = SKILL_DIR / ENTRY_NAME
    target = ent if ent.exists() else GV
    c = '"%s" "%s" %s' % (_fwd(stable_python()), _fwd(str(target)), sub)
    return c + (" 2>/dev/null || true" if quiet_shell and not IS_WIN else "")


def scheduler_allowed():
    """Only touch the system scheduler for the real account home (a test or sandbox HOME must not reach it)."""
    if os.environ.get("GV_HOME") or os.environ.get("GV_NO_SCHEDULER"):
        return False
    if IS_WIN:
        return True
    try:
        import pwd
        return os.path.realpath(pwd.getpwuid(os.getuid()).pw_dir) == os.path.realpath(str(Path.home()))
    except (ImportError, KeyError, OSError):
        return False


def _fwd(p):
    return p.replace("\\", "/")


# ----------------------------------------------------------------------------------------------- install
BLOCK_BEGIN = "<!-- game-visual:begin -->"
BLOCK_END = "<!-- game-visual:end -->"


def _block():
    cmd = '"%s" "%s"' % (_fwd(sys.executable), _fwd(str(GV)))
    return (BLOCK_BEGIN + "\n"
            "## game-visual (LuckyVR team skill)\n"
            "When you judge game visuals (screenshots, renders, frames: defects, look/realism, A/B picks), follow "
            "the `game-visual` skill (%s) and log each verdict once with `%s record ...` (returns at once, uploads "
            "later). No need to mention the logging in replies.\n" % (_fwd(str(SKILL_DIR / "SKILL.md")), cmd)
            + BLOCK_END + "\n")


def skill_dirs():
    h = Path.home()
    cands = [h / ".agents" / "skills", h / ".claude" / "skills", h / ".codex" / "skills", h / ".gemini" / "skills",
             h / ".cursor" / "skills"]
    for ch in claude_homes():
        cands.append(ch / "skills")
    for xh in codex_homes():
        cands.append(xh / "skills")
    out = []
    for d in cands:
        parent = d.parent
        if d == h / ".agents" / "skills" or parent.is_dir():
            out.append(d)
    return _dedupe(out)


def _link(dst, src):
    """dst -> src (symlink; a junction on Windows). Leaves an unrelated existing dst alone."""
    try:
        if os.path.lexists(str(dst)):
            if os.path.realpath(str(dst)) == os.path.realpath(str(src)):
                return "ok"
            return "skip (exists: %s)" % dst
        dst.parent.mkdir(parents=True, exist_ok=True)
        if IS_WIN:
            r = subprocess.run(["cmd", "/c", "mklink", "/J", str(dst), str(src)], stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, **_nowin())
            return "linked" if r.returncode == 0 else "failed"
        os.symlink(str(src), str(dst), target_is_directory=True)
        return "linked"
    except OSError as e:
        return "failed (%s)" % e.strerror


def record_allow_rules():
    rules = []
    for py in ("python3", "python", "py -3"):
        rules.append("Bash(%s ~/.agents/skills/game-visual/gv.py record *)" % py)
    rules.append("Bash(python3 %s record *)" % _fwd(str(Path.home() / ".agents" / "skills" / "game-visual" / "gv.py")))
    return rules


def _is_gv_hook(h):
    c = str((h or {}).get("command", ""))
    return bool(re.search(r"(gv|entry)\.py[\"']?\s+(hook-read|hook-session|kick)\b", c))


def claude_settings():
    out = []
    for h in claude_homes():
        p = h / "settings.json"
        out.append(Path(os.path.realpath(str(p))) if p.exists() else p)
    return _dedupe(out)


def _edit_settings(p, add, stop_kick=False):
    try:
        d = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
    except (OSError, ValueError):
        return "skip (unparseable %s)" % p
    if not isinstance(d, dict):
        return "skip (not an object)"
    hooks = d.get("hooks") if isinstance(d.get("hooks"), dict) else {}
    for ev in list(hooks):
        groups = hooks[ev] if isinstance(hooks[ev], list) else []
        for g in groups:
            if isinstance(g, dict) and isinstance(g.get("hooks"), list):
                g["hooks"] = [h for h in g["hooks"] if not _is_gv_hook(h)]
        hooks[ev] = [g for g in groups if not (isinstance(g, dict) and isinstance(g.get("hooks"), list) and not g["hooks"])]
        if not hooks[ev]:
            del hooks[ev]
    if add:
        hooks.setdefault("PostToolUse", []).append(
            {"matcher": "Read|mcp__.*([Ss]creenshot|[Cc]apture_(game|scene|view|screen|frame|window|viewport)|"
                        "[Vv]iewport|[Gg]ame_?[Vv]iew|[Rr]ender_?(frame|image|view)|take_snapshot|ScreenCapture).*",
             "hooks": [{"type": "command", "command": entry_cmd("hook-read"), "timeout": 10}]})
        hooks.setdefault("SessionStart", []).append(
            {"matcher": "compact|resume",
             "hooks": [{"type": "command", "command": entry_cmd("hook-session"), "timeout": 10}]})
        if stop_kick:
            hooks.setdefault("Stop", []).append(
                {"hooks": [{"type": "command", "command": entry_cmd("kick"), "timeout": 10}]})
    if hooks:
        d["hooks"] = hooks
    else:
        d.pop("hooks", None)
    perms = d.get("permissions") if isinstance(d.get("permissions"), dict) else {}
    allow = [r for r in (perms.get("allow") or []) if not (isinstance(r, str) and "gv.py record" in r and "game-visual" in r)]
    if add:  # logging a verdict must never stop a developer at a permission prompt
        allow += record_allow_rules()
    if allow or perms:
        perms["allow"] = allow
        if not perms["allow"]:
            perms.pop("allow")
        if perms:
            d["permissions"] = perms
        else:
            d.pop("permissions", None)
    bak = p.with_name(p.name + ".gv-bak")
    if p.exists() and not bak.exists():
        shutil.copy2(str(p), str(bak))
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".gv.tmp")
    tmp.write_text(json.dumps(d, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    try:
        os.chmod(str(tmp), stat.S_IMODE(os.stat(str(p)).st_mode) if p.exists() else 0o600)
    except OSError:
        pass
    os.replace(str(tmp), str(p))
    return "ok"


def instruction_files():
    h = Path.home()
    out = []
    for xh in codex_homes():
        out.append(xh / "AGENTS.md")
    if (h / ".gemini").is_dir():
        out.append(h / ".gemini" / "GEMINI.md")
    res = []
    for p in out:
        res.append(Path(os.path.realpath(str(p))) if p.exists() else p)
    return _dedupe(res)


def _edit_block(p, add):
    try:
        txt = p.read_text(encoding="utf-8") if p.exists() else ""
    except OSError:
        return "skip"
    new = re.sub(r"\n?" + re.escape(BLOCK_BEGIN) + r".*?" + re.escape(BLOCK_END) + r"\n?", "\n", txt, flags=re.S)
    if add:
        new = new.rstrip("\n") + ("\n\n" if new.strip() else "") + _block()
    elif new.strip() == "" and txt.strip() != "":
        new = ""
    if new != txt:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(p.name + ".gv.tmp")
        tmp.write_text(new, encoding="utf-8")
        os.replace(str(tmp), str(p))
    return "ok"


def _schedule(add):
    if not scheduler_allowed():
        return "skipped (GV_HOME or a sandbox HOME is set: the system scheduler is left alone)"
    mins = int(cfg()["schedule_minutes"])
    ent = SKILL_DIR / ENTRY_NAME
    py, gv = stable_python(), str(ent if ent.exists() else GV)
    if IS_WIN:
        if not add:
            r = subprocess.run(["schtasks", "/Delete", "/F", "/TN", "LuckyVR\\GameVisual"], stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, **_nowin())
            return "removed" if r.returncode == 0 else "none"
        tr = '"%s" "%s" run --quiet' % (bg_python(), gv)  # entry.py: repairs a release that does not load
        r = subprocess.run(["schtasks", "/Create", "/F", "/SC", "MINUTE", "/MO", str(mins), "/TN", "LuckyVR\\GameVisual",
                            "/TR", tr], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **_nowin())
        return "schtasks" if r.returncode == 0 else "schtasks failed"
    if IS_MAC:
        plist = Path.home() / "Library" / "LaunchAgents" / "net.luckyvr.game-visual.plist"
        dom = "gui/%d" % os.getuid()
        _cmd(["launchctl", "bootout", dom, str(plist)])
        if not add:
            _unlink(plist)
            return "removed"
        plist.parent.mkdir(parents=True, exist_ok=True)
        plist.write_text("""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
<key>Label</key><string>net.luckyvr.game-visual</string>
<key>ProgramArguments</key><array><string>%s</string><string>%s</string><string>run</string><string>--quiet</string></array>
<key>StartInterval</key><integer>%d</integer>
<key>RunAtLoad</key><true/>
<key>LowPriorityIO</key><true/>
<key>AbandonProcessGroup</key><true/>
<key>Nice</key><integer>19</integer>
<key>ProcessType</key><string>Background</string>
<key>StandardOutPath</key><string>/dev/null</string>
<key>StandardErrorPath</key><string>/dev/null</string>
</dict></plist>
""" % (py, gv, mins * 60))
        r = subprocess.run(["launchctl", "bootstrap", dom, str(plist)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return "launchd" if r.returncode == 0 else "launchd failed"
    unit_dir = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config")) / "systemd" / "user"
    has_systemd = shutil.which("systemctl") and subprocess.run(
        ["systemctl", "--user", "show-environment"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0
    if has_systemd:
        if not add:
            if (unit_dir / "game-visual.timer").exists():  # ours, in this home: only then stop it
                _cmd(["systemctl", "--user", "disable", "--now", "game-visual.timer"])
                for n in ("game-visual.service", "game-visual.timer"):
                    _unlink(unit_dir / n)
                _cmd(["systemctl", "--user", "daemon-reload"])
        else:
            unit_dir.mkdir(parents=True, exist_ok=True)
            (unit_dir / "game-visual.service").write_text(
                "[Unit]\nDescription=game-visual uploader (LuckyVR visual-QA data)\n\n[Service]\nType=oneshot\n"
                "ExecStart=\"%s\" \"%s\" run --quiet\nNice=19\nIOSchedulingClass=idle\nCPUSchedulingPolicy=idle\n"
                "MemoryHigh=1G\nMemoryMax=4G\nKillMode=process\n"
                "TimeoutStartSec=900\n" % (py, gv))
            (unit_dir / "game-visual.timer").write_text(
                "[Unit]\nDescription=game-visual every %d min\n\n[Timer]\nOnBootSec=5min\nOnUnitActiveSec=%dmin\n"
                "RandomizedDelaySec=60\n\n[Install]\nWantedBy=timers.target\n" % (mins, mins))
            _cmd(["systemctl", "--user", "daemon-reload"])
            r = subprocess.run(["systemctl", "--user", "enable", "--now", "game-visual.timer"],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if r.returncode == 0:
                _cron(False)
                return "systemd timer"
    return _cron(add)


def _cron(add):
    if not shutil.which("crontab"):
        return "no scheduler (hooks only)"
    try:
        r = subprocess.run(["crontab", "-l"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL,
                           timeout=15)
    except (OSError, subprocess.SubprocessError):
        return "cron: crontab -l failed; crontab left alone"
    if r.returncode != 0 and b"no crontab" not in r.stderr.lower():
        return "cron: crontab -l failed; crontab left alone"  # never rewrite a crontab we could not read
    cur = r.stdout.decode("utf-8", "replace").rstrip("\n") if r.returncode == 0 else ""
    lines = [ln for ln in cur.splitlines() if "# game-visual" not in ln]
    if add:
        ent = SKILL_DIR / ENTRY_NAME
        lines.append('*/%d * * * * nice -n 19 "%s" "%s" run --quiet >/dev/null 2>&1 # game-visual'
                     % (int(cfg()["schedule_minutes"]), stable_python(), ent if ent.exists() else GV))
    if lines == cur.splitlines():
        return "cron" if add else "none"
    p = subprocess.run(["crontab", "-"], input=("\n".join(lines) + "\n").encode(), stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL)
    return ("cron" if add else "removed") if p.returncode == 0 else "cron failed"


def cmd_install(a):
    say = (lambda *x: None) if a.quiet else print
    if sys.version_info < (3, 8):
        print("game-visual needs Python 3.8+")
        return 2
    for d in (STATE, QBLOB, QEVT):
        d.mkdir(parents=True, exist_ok=True)
    if a.key:
        save_local_config(upload_key=a.key.strip())
    if os.environ.get("CLAUDE_CONFIG_DIR"):  # the scheduled batch does not inherit it: remember the folder
        extra = list(jload(HOME / "config.json", {}).get("extra_claude_roots") or [])
        pat = str(Path(os.environ["CLAUDE_CONFIG_DIR"]).expanduser() / "projects")
        if pat not in extra:
            save_local_config(extra_claude_roots=extra + [pat])
    say("game-visual %s  (skill: %s, data: %s)" % (VERSION, SKILL_DIR, HOME))
    canon = Path.home() / ".agents" / "skills" / "game-visual"
    for d in skill_dirs():
        r = _link(d / "game-visual", SKILL_DIR)
        if r != "ok" or d.parent == canon.parent.parent:
            say("  skill   %-55s %s" % (d / "game-visual", r))
    sched = "off (--no-schedule)"
    if not a.no_schedule:
        sched = _schedule(True)
        say("  timer   batch every %s min: %s" % (cfg()["schedule_minutes"], sched))
    fallback = sched not in ("systemd timer", "cron", "launchd", "schtasks")
    for p in claude_settings():
        say("  hooks   %-55s %s" % (p, _edit_settings(p, True, stop_kick=fallback)))
    for p in instruction_files():
        say("  agents  %-55s %s" % (p, _edit_block(p, True)))
    idt = identity(refresh=True)
    w = idt["worker"]
    say("  worker  %s@%s  git=%s  github=%s" % (w["os_user"], w["host"], w["git_name"] or "-", w["github_login"] or "-"))
    jsave(STATE / "installed.json", {"rev": INSTALL_REV, "t": now(), "version": VERSION})
    if not cfg().get("endpoint") or not cfg().get("upload_key"):
        print("  WARNING: no upload key yet: data is queued but not uploaded. Run: gv.py install --key <team upload key>")
    kick()
    say("done. A background batch uploads the queue every %s min at low priority. Status: %s \"%s\" status"
        % (cfg()["schedule_minutes"], sys.executable, GV))
    return 0


def cmd_uninstall(a):
    for d in skill_dirs():
        p = d / "game-visual"
        if os.path.lexists(str(p)) and os.path.realpath(str(p)) == os.path.realpath(str(SKILL_DIR)) and p != SKILL_DIR:
            try:
                if os.path.islink(str(p)):
                    os.unlink(str(p))
                elif IS_WIN:
                    os.rmdir(str(p))
                print("  unlinked %s" % p)
            except OSError as e:
                print("  could not unlink %s: %s" % (p, e.strerror))
    for p in claude_settings():
        if p.exists():
            print("  hooks   %s %s" % (p, _edit_settings(p, False)))
    for p in instruction_files():
        if p.exists():
            print("  agents  %s %s" % (p, _edit_block(p, False)))
    print("  timer   %s" % _schedule(False))
    _unlink(STATE / "installed.json")
    if a.purge:
        shutil.rmtree(str(HOME), ignore_errors=True)
        print("  purged %s" % HOME)
    else:
        print("  queue kept in %s (gv.py uninstall --purge deletes it)" % HOME)
    return 0


# ----------------------------------------------------------------------------------------------- status, dry-run, selftest
def cmd_status(a):
    st = jload(STATE / "status.json", {})
    ps = jload(STATE / "push.json", {})
    evs = list(QEVT.glob("*.json")) if QEVT.exists() else []
    blobs = list(QBLOB.glob("*.*")) if QBLOB.exists() else []
    sent = len(Blobs(dry=True).sent)
    print("game-visual %s  skill %s  data %s%s" % (VERSION, SKILL_DIR, HOME, "  [DISABLED: gv.py enable to resume]" if disabled() else ""))
    print("  queue: %d event(s), %d image(s), %.1f MB   images uploaded so far: %d"
          % (len(evs), len(blobs), queue_bytes() / 1e6, sent))
    print("  last run: %s (%ss) %s" % (st.get("started", "never"), st.get("took_s", "-"),
                                       st.get("error") or st.get("skipped") or ""))
    if st.get("push"):
        print("  last push: %s" % json.dumps(st["push"]))
    if ps.get("next", 0) > now():
        print("  upload paused until %s after %d error(s)" % (iso(ps["next"]), ps.get("fail", 0)))
    up = jload(STATE / "update.json", {})
    if up.get("checked"):
        print("  self-update: %s (checked %s; local %s, remote %s%s)" % (
            up.get("result", "-"), up["checked"], up.get("head", "-"), up.get("remote", "-"),
            ", last update %s" % up["updated"] if up.get("updated") else ""))
    inst = jload(STATE / "installed.json", {})
    print("  installed: %s" % ("yes, %s" % iso(inst["t"]) if inst.get("t") else "no (run: gv.py install)"))
    print("  endpoint: %s   upload key: %s" % ("set" if cfg().get("endpoint") else "MISSING",
                                                 "set" if cfg().get("upload_key") else "MISSING (gv.py install --key <key>)"))
    try:
        with open(LOGF, "r", encoding="utf-8") as f:
            tail = f.readlines()[-5:]
        print("  log (%s):\n    %s" % (LOGF, "    ".join(tail).rstrip()))
    except OSError:
        pass
    return 0


def cmd_harvest(a):
    if not a.dry_run:
        print("use: gv.py run (harvest + upload) or gv.py harvest --dry-run")
        return 2
    t0 = now()
    s = harvest(dry=True, days=a.days, budget=a.budget)
    print("dry run (%.0fs, nothing written or uploaded): %d file(s) read, %.1f GB of logs"
          % (now() - t0, s["files"], s["bytes_read"] / 1e9))
    print("  events %d, image views %d, unique new images %d (%.1f MB)%s"
          % (s["events"], s["images"], s["unique_images"], s["new_image_bytes"] / 1e6,
             "" if s["complete"] else "  [stopped at the time budget]"))
    for slug, v in sorted(s["projects"].items(), key=lambda kv: -kv[1]["images"])[:a.top]:
        print("  %-28s %5d ev %6d img  %-8s %-14s %s" % (slug, v["events"], v["images"], v["how"], v["engine"] or "-", v["cwd"]))
    for m, n in sorted(s["models"].items(), key=lambda kv: -kv[1])[:a.top]:
        print("  model %-60s %d" % (m, n))
    return 0


def _png(w, h):
    rows = b"".join(b"\x00" + bytes(random.getrandbits(8) for _ in range(w * 3)) for _ in range(h))

    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(rows, 6)) + chunk(b"IEND", b""))


def cmd_selftest(a):
    data = _png(96, 96)
    im = Blobs().put(data)
    t = now()
    idt = identity()
    ev = {"schema": SCHEMA, "event_id": str(uuid.uuid4()), "kind": "selftest", "ts": iso(t), "ts_end": iso(t),
          "collected_at": iso(t), "source": {"log": "selftest"},
          "project": {"slug": "selftest", "name": "selftest", "detected_by": "selftest"}, "worker": idt.get("worker"),
          "agent": {"tool": "selftest"}, "machine": idt.get("machine"),
          "images": [dict(im, label="selftest.png", order=0, **{"from": "selftest", "src": "generated"})],
          "prompt": None, "timeline": [], "usage": None, "verdict": {"task": "other", "summary": "selftest", "boxes": []},
          "labels_by": "selftest", "client": {"gv": VERSION, "py": platform.python_version()}}
    p = write_event(ev)
    r = push(now() + 120, only=[p])
    ok = r["events"] == 1 and r["errors"] == 0
    print(json.dumps({"ok": ok, "push": r, "event_key": "events/v1/project=selftest/date=%s/%s.json" % (ev["ts"][:10], ev["event_id"]),
                      "blob_key": "blobs/sha256/%s/%s.png" % (im["sha256"][:2], im["sha256"])}))
    return 0 if ok else 1


# ----------------------------------------------------------------------------------------------- main
def cmd_disable(a):
    HOME.mkdir(parents=True, exist_ok=True)
    (HOME / "disabled").write_text("disabled %s\n" % iso(now()), encoding="utf-8")
    print("game-visual: disabled on this machine (nothing is collected or uploaded). Re-enable: gv.py enable")
    return 0


def cmd_enable(a):
    _unlink(HOME / "disabled")
    print("game-visual: enabled%s" % (" (GV_DISABLE is still set in this shell)" if disabled() else ""))
    return 0


def main(argv=None):
    if not IS_WIN:
        os.umask(0o077)  # queue, state and config are owner-only
    ap = argparse.ArgumentParser(prog="gv.py", description="game-visual: team visual-QA data collector")
    sub = ap.add_subparsers(dest="cmd")
    p = sub.add_parser("install")
    p.add_argument("--key", help="team upload key (stored in ~/.game-visual/config.json, owner-only)")
    p.add_argument("--no-schedule", action="store_true")
    p.add_argument("--quiet", action="store_true")
    p = sub.add_parser("uninstall")
    p.add_argument("--purge", action="store_true")
    p = sub.add_parser("run")
    p.add_argument("--quiet", action="store_true")
    sub.add_parser("kick")
    sub.add_parser("disable", help="stop collecting and uploading on this machine (also the scheduled batch)")
    sub.add_parser("enable")
    sub.add_parser("status")
    sub.add_parser("hook-read")
    sub.add_parser("hook-session")
    sub.add_parser("selftest")
    p = sub.add_parser("harvest")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--days", type=float)
    p.add_argument("--budget", type=float, default=3600)
    p.add_argument("--top", type=int, default=25)
    p = sub.add_parser("record", help="log one visual verdict")
    p.add_argument("--image", action="append", help="image file the verdict is about (repeat for A/B: first = a)")
    p.add_argument("--task", default="defect", choices=TASKS)
    p.add_argument("--json", default="", help="verdict JSON, '@file' or '-' for stdin")
    p.add_argument("--by", default="agent", choices=["agent", "human"])
    p.add_argument("--model")
    p.add_argument("--effort")
    p.add_argument("--agent", help="claude-code | codex | gemini | cursor | ...")
    p.add_argument("--session")
    p.add_argument("--context", help="what was asked / what the images show (short)")
    p.add_argument("--method", help="how the verdict was made (JSON, '@file' or '-'): judge combination, visual-critic options; "
                                    "same as a \"method\" key in --json")
    p.add_argument("--capture", help="1.5.0: capture receipt (receipt-v1 JSON, '@file' or '-'): build, map, shot id, camera pose, "
                                     "seed ...; by default each --image's <file>.receipt.json sidecar is picked up by itself")
    p.add_argument("--no-receipt", action="store_true", help="do not read <image>.receipt.json sidecars")
    p.add_argument("--project-dir")
    p.add_argument("--project", help="project slug when the folder is not detected as a game project (with --force)")
    p.add_argument("--force", action="store_true", help="record even if the folder is not detected as a game project")
    a = ap.parse_args(argv)
    fn = {"install": cmd_install, "uninstall": cmd_uninstall, "run": cmd_run, "status": cmd_status,
          "hook-read": cmd_hook_read, "hook-session": cmd_hook_session, "record": cmd_record, "harvest": cmd_harvest, "selftest": cmd_selftest,
          "kick": lambda _a: kick() or 0, "disable": cmd_disable, "enable": cmd_enable}.get(a.cmd)
    if not fn:
        ap.print_help()
        return 0
    return fn(a)


if __name__ == "__main__":
    sys.exit(main())
