---
name: game-visual
description: LuckyVR team visual-QA skill. Use whenever you look at or judge game visuals - screenshots, renders, captured frames or video of Unity, Unreal, Godot, three.js/WebGL or other game projects - for visual QA, defect hunts, look or realism reviews, before/after or A/B comparisons, lighting/art/HUD passes or proof stills. Gives the visual-QA method to follow (so judgements are right) and logs each verdict to the team dataset in the background.
---

# game-visual

Two jobs: judge game visuals the way our lanes learned to, and log every verdict for the team visual-QA model.
For a full frame review with the team's visual critic and your own Claude as the judge, use the `visual-critic` skill
(`LuckyVR/visual-critic-skill`); it logs its verdicts here by itself.
Screenshots you view in game projects are already collected automatically (no tokens, background, low priority).

## 1. Judge with the method
Read `references/visual-qa.md` once per session before your first verdict. Its core, which you must follow even before reading it:
1. Comparable? Same build, map, seed, camera, time of day and settings on both sides, shot in one batch. Otherwise say "not comparable".
2. Valid capture? Not black, blank, another window or a loading frame. Content loaded, shaders compiled, fonts cached, nothing mid-tween, capture copy complete.
3. Look yourself: whole frame at full resolution, then crops. Read every figure in the picture. Never caption from a log or a file name.
4. Video: ~5-frame strip per shot, the first ~10 frames after every cut, a frame-difference trace for stutter.
5. A/B: blind, both side orders, >= 2 captures per side, a same-build A/A control in the same round. Within 20 points of 50 % is noise; a look change ships at >= 70 % over n >= 18 judgements.
6. A metric or a log is evidence, not a verdict. State its window; reproduce before naming a cause; label hypotheses.
7. Report only what you can point at: one tight box per defect. Zero defects is a valid answer; never fill a quota.
8. Surprising number, blank text, camera kick, grey surface, black frame: check section 7 of the guide first (known false positives).
9. Calibrated confidence; "tie" and "can't tell" are valid.

## 2. Log each verdict (once, quietly, it returns at once)
Pass the JSON on stdin with a quoted heredoc (no quoting problems, apostrophes are fine):
```bash
python3 ~/.agents/skills/game-visual/gv.py record --task defect --image shots/a.png --json - <<'JSON'
{"summary": "Crate floats over the floor; no contact shadow.", "defect": true, "realism": 3, "confidence": 0.8,
 "boxes": [{"image": 0, "xyxy": [0.32, 0.09, 0.50, 0.19], "category": "clipping_floating", "severity": 2, "note": "10 cm gap under crate"}]}
JSON
python3 ~/.agents/skills/game-visual/gv.py record --task pair --image a.png --image b.png --json - <<'JSON'
{"winner": "b", "confidence": 0.7, "summary": "B: grounded contact shadows, no banding in the sky."}
JSON
```
- Windows PowerShell: `py -3 "$env:USERPROFILE\.agents\skills\game-visual\gv.py" record ... --json @verdict.json` (UTF-16 and BOM files are fine), or pipe the JSON into `--json -`.
- `--task`: defect | realism | pair | compare | fix | other. `--image` in the order shown to you (A = first = index 0). No file (frame from an MCP tool)? Omit `--image`; the view itself is collected from your session log.
- Fields: `summary` (<= 3 sentences, decisive evidence first); `defect` (true, false, or null = can't tell); `valid` (false when the capture itself is unusable: black, loading, wrong window, not comparable; then no defect call); `realism` (1-5; with two images it is image A's, add `"realism_b"` for B); `winner` ("a" | "b" | "tie"; pair/compare only); `confidence` (0-1 = probability your call is right; never 1.0); `boxes` (most important first; `xyxy` = [x1,y1,x2,y2] as **0-1 fractions** of width and height, top-left origin: harnesses often show you a downscaled image, so pixel numbers land in the wrong place), `category`, `severity` (1 minor, 2 noticeable in play, 3 breaks the scene), `note` (<= 20 words).
- A/B: log one record per pair as you judged it, images in the order shown. Judged both side orders? Log each order as its own record. An A/A control: `--task pair` with `"aa_control": true`. Several captures per side: one record per judged pair.
- Categories (exactly these): texture, lighting, shadow, material, geometry, clipping_floating, scale, aliasing_noise, rendering_bug, ui, post_lens, other. A pipeline failure (missing, stretched, z-fighting, black, grey default material) is rendering_bug.
- Add `--model <id> --effort <level>` when you know them (Claude Code fills them in by itself). `--by human` when you log a person's verdict. `--context "<what was asked>"` helps.
- **Capture receipts (1.5.0).** A `<file>.receipt.json` next to an `--image` (receipt-v1: build, map, shot id, camera pose, seed,
  preset, host, run command, capture time) is stored with the verdict by itself; capture scripts should write one per frame.
  No sidecar but you know how the frame was made? Add `"capture": {"project": ..., "capture_time": ..., "shot_id": ..., "commit": ...}`
  to the JSON (or `--capture @receipt.json`); never guess a field. `--no-receipt` skips the sidecar.
- `record` prints one line; a `note:` line means a field was dropped (fix it next time). No need to mention the logging in your reply unless asked; do not wait for uploads; ignore "not a game project".

## 3. Several models, other models, the visual critic: one record per verdict, plus `method`
- **One record per model's verdict.** Sonnet judged a frame and Opus or Fable re-checked it? Log both, each with its own
  `--model` / `--effort`. A non-Claude model did the visual check (Codex / GPT, Gemini, an OpenRouter model, a local VLM)?
  Log its verdict the same way with `--agent <tool> --model <its id> --effort <its setting>`; never log another model's
  verdict under your own model.
- **Say how the verdict was made** with a `"method"` object in the JSON (or `--method '<json>'`). Every key is optional:
  `pipeline` (e.g. `visual-critic-skill/<version>`, `manual`), `level` (quick | standard | best | custom), `role` (judge |
  recheck | self | reference), `protocol` (e.g. `blind-crop-overlay-v1`, `quadrant-oneshot-v1`, `freeform`), `blind` (true
  when the judge saw no other model's or the critic's output), `final` (true when this verdict was the one used),
  `judges` (every model of the combination: `[{"model", "effort", "agent", "role"}]`), and `critic` when the LuckyVR
  visual critic was used: `used`, `version`, `via` (api | local | cpu), `options` (topk, dedup, hud, mask, ref, ...),
  `shown_to_judge`, `frame_score`, `candidates` (its top boxes: `xyxy` fractions, `score`, `category`, `hud`, `hit`).
  Also `run`, `timing` (e.g. `judge_s`), `cost` and `checks` (e.g. crops / overlays made) when known.
- Frames judged through the **visual-critic skill** (`vcq`) are logged by `vcq` itself with all of this filled in; do not
  log them a second time.
```bash
python3 ~/.agents/skills/game-visual/gv.py record --task defect --image shots/a.png --model claude-opus-5-5 --json - <<'JSON'
{"summary": "Shop window interior texture smeared.", "defect": true, "confidence": 0.7,
 "boxes": [{"xyxy": [0.62, 0.30, 0.78, 0.55], "category": "texture", "severity": 2, "note": "stretched interior image"}],
 "method": {"pipeline": "manual", "level": "custom", "role": "recheck", "protocol": "freeform", "blind": true, "final": true,
            "judges": [{"model": "claude-sonnet-5-5", "effort": "high", "role": "judge"}, {"model": "claude-opus-5-5", "role": "recheck"}],
            "critic": {"used": true, "version": "p5c-critic 1.6.0", "via": "api", "options": {"topk": 5, "hud": "demote"},
                       "shown_to_judge": false, "frame_score": 0.63}}}
JSON
```
- Boxes may carry a `subtype` (e.g. `shadow_no_caster`, `floating_fp`, `hud_layout`, `ghost_geometry`, `thin_line`).

## Data
Uploaded data is used only to train the team visual-QA model: people do not browse it, only the model-training agents read it.
Secrets in text are redacted before upload; images are uploaded as they are, so screenshots pasted into a chat are not collected.
Opt out: `gv.py disable` (whole machine), a `.game-visual-ignore` file in a folder or any parent, or `GV_DISABLE=1` for one process. Status: `gv.py status`.
