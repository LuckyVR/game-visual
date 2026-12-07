"""Stable entry point for game-visual hooks and the scheduled batch. Keep it tiny and unchanged.

- Hooks: exits at once unless the tool call involved an image, so most Read calls cost one Python start.
- Never prints an error or exits non-zero: a broken release must not disturb a developer's agent session.
- If gv.py cannot be loaded (a bad release), the scheduled batch repairs itself with a signed update.
"""
import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
IMG = re.compile(r'\.(png|jpe?g|webp|gif)\\?"|"type"\s*:\s*"image"', re.I)


def recover():
    """Fast-forward the skill to a release signed by a trusted key (the same rule gv.py applies)."""
    try:
        home = os.environ.get("GV_HOME") or os.path.join(os.path.expanduser("~"), ".game-visual")
        signers = os.path.join(home, "release-signers")
        if not os.path.exists(signers) or not os.path.isdir(os.path.join(HERE, ".git")):
            return
        env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never")
        kw = {"env": env, "stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL,
              "timeout": 180}
        if os.name == "nt":
            kw["creationflags"] = 0x08000000

        def git(*a):
            return subprocess.run(["git", "-C", HERE] + list(a), **kw).returncode

        if (git("fetch", "-q", "origin", "main") == 0
                and git("-c", "gpg.ssh.allowedSignersFile=" + signers, "verify-commit", "FETCH_HEAD") == 0):
            if git("merge", "--ff-only", "-q", "FETCH_HEAD") != 0:
                git("reset", "-q", "--keep", "FETCH_HEAD")
    except Exception:  # noqa: BLE001
        pass


def main():
    cmd = sys.argv[1:] or ["run", "--quiet"]
    raw = None
    if cmd[0].startswith("hook-") or cmd[0] == "kick":
        try:
            raw = sys.stdin.read()
        except Exception:  # noqa: BLE001
            raw = ""
        if cmd[0] == "hook-read" and not IMG.search(raw or ""):
            return
    try:
        sys.path.insert(0, HERE)
        import gv
    except Exception:  # noqa: BLE001 - a release that does not load: repair from the batch, stay silent in hooks
        if cmd[0] == "run":
            recover()
        return
    try:
        if raw is not None:
            import io
            sys.stdin = io.StringIO(raw)
        gv.main(cmd)
    except BaseException:  # noqa: BLE001
        pass


if __name__ == "__main__":
    main()
    sys.exit(0)
