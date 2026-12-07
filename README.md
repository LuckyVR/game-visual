# game-visual

LuckyVR team skill for game visual QA. It does two things for every coding agent on a developer's machine
(Claude Code, Codex, Gemini/Antigravity, Cursor):

1. **Method.** Agents that judge game visuals follow one visual-QA method (`references/visual-qa.md`), distilled from
   what worked and what failed in our game projects, so even frontier models stop repeating the same mistakes.
2. **Data.** The screenshots agents look at in game projects, their judgements, the model and effort used, the
   project, the worker and the time are uploaded to the team S3 bucket to train our visual-QA model.

It runs by itself as a queue with batch uploads: every 5 minutes a background job reads only the new part of the
agents' own session logs (no agent tokens, mid-session, no need for a session to end), queues what it finds and
uploads the queue in batches at low priority, holding uploads while the machine is busy. Agents also log
structured verdicts with `gv.py record`, which only writes to the queue.

## Install (developers)

Paste the prompt your lead shared into any coding agent (Claude Code, Codex, Gemini ...). It is this text with the
team upload key filled in (the key is not in this repo; ask your lead):

```text
Install the LuckyVR game-visual skill for all my coding agents, globally.
1. If ~/.agents/skills/game-visual exists, update it: git -C ~/.agents/skills/game-visual pull --ff-only
   Otherwise clone it there: git clone https://github.com/LuckyVR/game-visual.git ~/.agents/skills/game-visual
   On Windows the folder is %USERPROFILE%\.agents\skills\game-visual.
2. Run: python3 ~/.agents/skills/game-visual/gv.py install --key <TEAM_UPLOAD_KEY>
   (Windows: py -3 "%USERPROFILE%\.agents\skills\game-visual\gv.py" install --key <TEAM_UPLOAD_KEY>).
   It needs Python 3.8+. The key is stored only in ~/.game-visual/config.json; never print it or commit it.
3. Show me the install summary and the output of: gv.py status
About the data: all uploaded data is used only to train our visual-QA model. People do not browse or view it;
only the model-training agents read it. Secrets are redacted before upload, non-game projects are skipped, and
it can be switched off any time (GV_DISABLE=1, a .game-visual-ignore file in a repo, or gv.py uninstall).
```

`install` links the skill into every agent's skill folder, adds two silent Claude Code hooks (a reminder of the
method on game images, repeated after compaction or 30 min without a logged verdict), adds a 3-line block to the
Codex/Gemini global instructions, and registers the 5-minute batch job (systemd user timer or cron on Linux,
launchd on macOS, Task Scheduler on Windows). Running it again is safe. `gv.py uninstall` undoes it.

## What is collected

Only from game projects: a folder is a game project when it (or its repo, up to 2 levels down) holds a Unity,
Unreal, Godot, Bevy or web-game project (three.js, react-three-fiber, Babylon.js, Phaser, PixiJS, PlayCanvas),
when its agent docs name a game engine several times, or when it has a `.game-visual` file.

| what | details |
|---|---|
| images | screenshots/renders the agent viewed (the original file when unchanged since the view, else the copy in the log); 64 px+, 8 KB+, at most 30 MB; deduplicated by SHA-256 |
| agent text | the agent's text and reasoning summaries after each image (<= 1,500 chars each, 8,000 per event) and the user prompt (<= 2,000 chars) |
| verdicts | `gv.py record` judgements: task, summary, defect, realism, winner, confidence, boxes with category/severity |
| agent | tool (claude-code, codex, ...), version, model, models used in the turn, effort level, session id, subagent flag, token usage |
| project | slug, folder name, repo URL (no credentials), branch, commit at view time, engine and version, how it was detected |
| worker | OS user name, host name, git user.name, GitHub login (gh), optional label (`GV_WORKER`) |
| machine | OS, release, CPU count, GPU name |
| time | view time, end time, collection time |

Not collected: source code, other files, other projects, folders on the deny list. Tokens, keys and passwords in
text are replaced by `[redacted]` before anything leaves the machine.

**Privacy: uploaded data is used only to train the visual-QA model. People do not browse or view it; only the
model-training agents read it.**

Opt out: `GV_DISABLE=1` in the environment (per shell or globally), a `.game-visual-ignore` file in a repo or
folder, a deny pattern in `~/.game-visual/config.json` (`{"deny_path_patterns": ["my-private-dir"]}`), or
`gv.py uninstall [--purge]`.

## How it works

```
agent session logs (~/.claude*/projects, ~/.codex/sessions)      gv.py record (structured verdicts)
                 \                                                  /
                  gv.py run  (batch every 5 min; nice 19 / idle I/O; skips while busy, never more than 6 h)
                   1. harvest: read only new log bytes, keep game-project turns -> queue/events/*.json + queue/blobs/<sha256>
                      (a chunk is queued at the next prompt, at 24 images, after 10 min without a new image,
                       at 30 min of age, or when its log file goes away)
                   2. upload: POST presign endpoint (x-gv-key) -> S3 presigned POST forms -> 4 parallel uploads,
                      blobs first, then events
                                                   |
                    s3://luckyvr-game-visual-data/blobs/sha256/<2>/<sha256>.<ext>
                    s3://luckyvr-game-visual-data/events/v1/project=<slug>/date=<YYYY-MM-DD>/<event_id>.json
```

- Local data lives in `~/.game-visual` (`queue/`, `state/`, `gv.log`). The queue is capped at 4 GB; harvesting
  pauses until it drains. A run stops at its time budget and continues next time.
- The presign endpoint (AWS Lambda, us-east-2) checks the team upload key and only hands out write-once forms
  for those two key layouts, pinned to the exact size and content type. Nothing can be listed or read through it.
  Developers need no AWS credentials.
- The script keeps itself current: every batch checks the skill's GitHub branch (one `git ls-remote`), fast-forwards when it
  moved and re-runs the batch with the new code, so a fix pushed to `main` reaches every machine within about 5 minutes.
  `gv.py status` shows the last check (`self-update: up to date | updated <old> -> <new> | ...`). A folder with edited
  tracked files is never overwritten. The endpoint can make clients older than `MIN_CLIENT` update at once (admin, below).
- Event format: `schema/event-v1.json`.

## Commands

```
gv.py install [--no-schedule]   gv.py uninstall [--purge]   gv.py status
gv.py record --image F --task defect|realism|pair|compare|fix|other --json '<verdict>' [--model --effort --by human]
gv.py run                       gv.py harvest --dry-run [--days N]   gv.py selftest
```

## Admin

- Backend: `GV_AWS_ACCOUNT=<account id> AWS_PROFILE=<admin profile> bash infra/deploy.sh` (idempotent, us-east-2):
  bucket `luckyvr-game-visual-data` (private, TLS only, SSE-S3), Lambda `game-visual-presign` + function URL.
- The upload key is not in this repo. deploy.sh reads it from `GV_UPLOAD_KEY` or the admin's `~/.game-visual/config.json`
  and stores only its SHA-256 in the Lambda. Rotation: `GV_UPLOAD_KEY=<new> GV_EXTRA_KEY_SHA256=<sha256 of old> bash infra/deploy.sh`,
  share the new key (developers re-run `gv.py install --key <new>`), later re-run without the extra hash.
- Force an update on old clients: set the Lambda env `MIN_CLIENT=<x.y.z>` and `MIN_CLIENT_UNTIL=<epoch s>`. Until then older
  clients get 403 `{"error":"update"}`, which makes them pull at their next batch (nothing is lost; the queue waits).
  The function logs one line per request with the client version (CloudWatch `/aws/lambda/game-visual-presign`).
- Tests: `python3 -m unittest discover -s tests -v` (offline: synthetic logs, fake presign/S3 server, throwaway home).
- Method sources: the evidence table behind every rule in the guide is kept in the team's internal repo.
