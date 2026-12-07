# Visual QA guide for game visuals

Read this before you judge a screenshot, render, video frame or A/B look comparison. It applies to every model. Each `[id]` points to the lane note, brief or measurement it came from (evidence table kept in the team's internal repo).

## Pre-verdict checklist (read this first)
1. Comparable? Build, map, seed, camera, time of day and settings must match on both sides. If not, say "not comparable". [C1]
2. Valid capture? Not black, blank or another window. Content loaded, shaders compiled, fonts cached, nothing mid-animation, capture copy complete. [C5-C11]
3. Look yourself: full resolution, then crops of suspects. Read every figure in the picture. Never caption from a log or a file name. [L1][L9]
4. Video: a strip of ~5 frames per shot, the first ~10 frames after every cut, a frame-difference trace for stutter. [L3-L5]
5. A/B: blind, both side orders, at least 2 captures per side, a same-build A/A control in the same round, n >= 18. A pair within 20 points of 50 % is noise. [A1-A5]
6. A metric or a log is evidence, not a verdict. State its window, reproduce before you name a cause, label hypotheses. [M4][M6]
7. Report only what you can point at: one tight box per defect, category and severity from sections 5-6. Zero defects is a valid answer. [T3][S4]
8. Before you report a surprising number, blank text, camera kick, grey surface or black frame, read section 7. [F1-F21]
9. Calibrate confidence. "tie" and "can't tell" are valid answers. Log the verdict with `gv record` (SKILL.md has the call). [S2]

## 1. Capture protocol
Same conditions
- Use the same build, package, map, seed, camera, time of day, quality settings, GPU and machine on both sides. Shoot both sides in one batch. [C1]
- Freeze every data folder that feeds the look (look, camera, graphics data) into one snapshot per round. A live folder changed between the two halves of a pair; an A/A read 5.6 % instead of ~50 %. [C2]
- Before a re-shoot, diff the new package's data files against the locked capture package. A newer build is not a superset of an old shoot tree. Check that a data variant shipped with its map files; a missing terrain file made the game fall back silently. [C2]
- Make stills deterministic: no bots, no player input, no AI-driven path, fixed camera and seed. Shoot each view twice and compare. Fixed repeats had a mean absolute pixel difference of 0.4-3.7; a key press or AI-flown path gave 35-58. [C3]
- Check the subject is in frame: no empty shot, no pole in front of the lens, no NPC sitting in the seat the first-person view looks from. [C4]

Ready state
- Wait until streaming and async loading are idle and shaders are compiled. A first launch of an exe stayed black while the driver compiled shaders (49 s to gameplay; 7 s on the second launch). [C5]
- UI stills: read numbers at least 1.5 s after load (count-up tweens). Shoot after one full match or a forced font-cache flush: fresh-launch stills hid blank text. [C6]
- Do not shoot during a tween, fade, camera ease, exposure adaptation or temporal-AA settle. A bright frame one second after a dark wall appeared was auto-exposure, not a new object. [C7]

The capture is real
- Prove the window was in the foreground and nothing else was on screen. A desktop grab recorded an unrelated private app. A session with no active display gives black frames. Overlay toasts show over games, and scheduled console windows flash over them for 0.5-0.9 s. [C8]
- Check the real output size and renderer, not the requested one. A window on a small virtual monitor rendered at 1728x1084 while the API still said 2560x1440. A DPI-unaware window came out stretched 2x. [C9]
- Test each capture numerically for black, blank and duplicate: mean luma, bright-pixel count, byte size. Two "different" canvases with identical byte size are the same blank. [C10]
- Check the capture copy is complete before you trust "clean". A trimmed copy lacked 16,021 of 151,951 files. It booted and looked right close up but had no crowd and no traffic. Grep the log for skipped packages and spawner errors. Diff the file list against the live tree and follow junctions. [C11]
- If the take has sound, check its level. A silent master looks normal in thumbnails. [C12]

Build proof
- A null-RHI or commandlet build never compiles shaders. "0 warnings" says nothing about how a material renders. Run one real GPU pass and grep for failed compiles, missing functions and "not in this cook". Check expected instance counts. [C13]
- After any scripted asset or material write, read the data back (poses, parameters) and fail on mismatch. A bake that skipped one call played the reference pose with no error. [C17]
- Judge looks on packaged captures on the target GPU, not in an editor on another machine. Never pair across render paths (web build against desktop build). [C14]
- After an engine upgrade, diff the default quality config between engine versions and compare one still of every preset. One new default switched volumetric clouds off on low presets only. [C15]
- Prove an effect is drawn and a knob is live before you tune or judge it. A whole tuning round changed nothing because the effect was never emitted. [C16]

## 2. Looking
- View the whole frame at full resolution first, then crop suspect regions at native or integer zoom. Do not judge sharpness on an upscaled crop. Do not judge pairs from small contact sheets (460-700 px sheets gave our weakest pair labels). [L1]
- After you find one defect, look at the whole frame again. The same frame can hold another real fault. [L2]
- Per shot, look at the first, 1/4, middle, 3/4 and last frames against the shot's intent before you read any detector flag. Detectors flag change. They miss a shot that is wrong but steady: empty, frozen, wrong subject. [L3]
- Video cuts: extract the first ~10 frames after every cut at the clip frame rate. Sampling every 0.4 s missed a one-frame reference pose at a cut. [L4]
- Stutter: compute the mean difference between consecutive frames over a second of fast motion. Values near zero in motion are repeated frames: the recorder is not frame-locked. Fix the record path before you blame simulation or LOD. [L5]
- For a lone flicker flag, measure the global shift (dx, dy) per frame against a reference. If the whole frame changes, it is a camera jolt, not an object. [L6]
- For judder, use a 12-frame sheet and a slit-scan time strip. A lateral-only camera metric passed a saw-tooth shake that two blind viewers saw. Also measure camera-to-subject distance along the view axis. [L7]
- Split motion before you blame the camera: camera path, rigid frame (canopy, vehicle body), background, subject (pilot, rider). A pilot's buffet read as a camera kick. [L8]
- Caption from the picture. Read each figure in a crop. Anything timed needs video; the log clock and the video clock differed by 12-14.5 s. Screenshots on software renderers queue, so still N is not taken at log line N. [L9]
- To find which surface carries a gap, use a per-part pass (flat colour per material id) or a difference image (x4). Control crops that should not change must come out near zero. [L10]
- Judge blind. Do not name or guess the game, place or build. Use neutral file names with no before/after, ours/reference or version words. [L11]
- Form your verdict before you read another judge's or a detector's. A wrong outside verdict flipped about 20 % of correct answers in a study our notes cite. [L12]

## 3. Comparisons (A/B)
- Randomize sides and judge both orders. Judges favour side "A": 57-60 % in calibration, 95 % when both images were identical. Only balanced orders cancel it. [A1]
- Every round: a new seed recorded with the pair, at least 2 captures per side, and a same-build A/A control in the same round. With one still per side, cloud shadow or terrain position decided the verdict: identical gorge frames drew 42 % and 92 % in two rounds. [A2]
- Take one snapshot of the look data per round. Shoot both sides in one batch. Never pair across machines or sessions. [A3]
- Know the noise. Identical files give 50 %. The same look rendered in two sessions gave 45-75 % at n = 20. Near pixel-identical sets (MAD 1.5-1.7) split 36/64. Read a single pair within 20 points of 50 % as noise and a rubric change of 0.3 or less (1-10 scale) as noise. [A4]
- Our ship line for a look change: >= 70 % pooled over the agreed cut and light set, n >= 18 judgements, no single light or time condition below 50 %. For a call that gates a merge, use n >= 40 on the changed views. [A5]
- Adopt a change only after the broad shot set. Heat shimmer won 83 % and 58 % on two close cameras and lost 40 % on the full sets. [A6]
- Make the pair differ only in the change: same package and data, deterministic frames, a cut that shows the feature, hero objects on their marks. Check first that the change is plainly visible at player size in an 8-frame before/after strip. [A7]
- Throw out an unfair pair and name the confounds that remain (a menu open on one side only; an item installed only in the "after" shots). [A8]
- Use at least 6 stills per shot type, picked by a rule written beforehand (fixed camera, fixed moment), never the prettiest. Per-still rates swing 4-92 %. [A9]
- A floor test cannot rank: when everything reads 0 %, compare variants in pairs. Report head-to-head and "passes as real" (against real footage) as two numbers. [A10]
- UI pairs: judge two axes, "clearer" and "more polished". Ship only a change that wins both. [A11]
- Ask for the three biggest concrete reasons the loser looks worse, each with a box. The reasons are the punch list. A pass rate only says how far. [A12]
- Before you announce a "fill" or "lift" (shade, exposure), run a preliminary pair. Four lift attempts lost their pairs; only a global exposure step won. A luma bar and the pair pulled in opposite directions. [A13]
- Pairwise ranking beats absolute scores. Absolute scores drifted 0.2-0.3 on the same frames, so re-judge the baseline in the same session before you claim a gain. Within 0.3 of an anchor is "same level", not "above". [A14]
- Use a reference set of the same shot type, and state the set's limits next to each number. [A15]

## 4. Metrics vs eyes
- Image-quality scores measure sharpness, not realism. They scored an obvious fix and no change alike. Use them only to flag blurry or low-res captures. [M1]
- "Inside the band" measures are a floor: 36 of 44 picture measures passed while the judge still read the frames as CG. [M2]
- A metric that stays flat under switches that must move it (even 2x supersampling) is contaminated. Map its residual, |f(t) - (f(t-1)+f(t+1))/2|, and look where it lives. It may be measuring scene motion inside its mask. [M3]
- Write the metric's window next to the number: seconds, from which event. Check frames / refresh rate = the span you claim. A "match" figure covered only 30 s after live; later frames were worse. [M4]
- Measure the complaint against an independent reference (simulation pose, depth), never the picture against itself. [M5]
- Reproduce before you name a root cause. A 5-minute offline replay overturned a cause posted as "high confidence". If you must post first, write "hypothesis" and name the experiment that decides it. [M6]
- Compare the fault's colour and falloff with the suspected light before you name it. A warm white floor was blamed on blue sky fill. Decide near-plane and clip questions with a test run, not by reading stills. [M7]
- Calibrate a detector on known-bad and known-good clips. False positives cost reshoots. [M8]
- When you review someone else's finding, re-derive it from the raw logs and stills. Verdict per claim: CONFIRMED, NOT CONFIRMED, PARTLY, CAN'T TELL. Do not refile known issues. List what you checked and found fine. [M9]
- Look at every still you cite. False findings waste a team's night. [M10]

## 5. Defect taxonomy
Use exactly these ids. Pick the one that names what the player sees broken. [T1]

| id | what it is | typical examples |
|---|---|---|
| texture | image detail wrong for distance or role | stretched or blurry patch, far lower resolution than neighbours, flat untextured block, black mips on leaves |
| lighting | light level, direction or colour wrong | blown-out region, flat ambient with no sun or contact shading, emitter far too bright for the exposure |
| shadow | cast shadow missing, misplaced or wrong | no contact shadow so the object floats, wrong direction, detached from caster, a spurious second shadow |
| material | a working material has wrong values | wrong hue or oversaturated albedo, plastic or wet-glossy or flat-matte roughness, opaque painted water, foliage without translucency |
| geometry | shape or structure wrong | bent or melted mesh, faceted silhouette, primitive-box props, placeholder block, missing or doubled parts |
| clipping_floating | objects intersect or hang in air | mesh through a wall or another mesh, shoes hovering over a slab, object sunk into ground, camera inside a mesh |
| scale | size wrong against neighbours or world | prop at 0.5x or 2x, duplicate copy at another size, lamp the size of a door |
| aliasing_noise | sampling or denoising artefacts | stair-stepped edges, shimmer or crawl, upscaler or TAA ghost trails, denoiser blotches, dither noise, moire |
| rendering_bug | pipeline failure, not taste | magenta/black checker, black or NaN tiles, z-fighting, shadow acne, light leak, seam or crack, blocky low mip, UV stretch, obvious tiling repeat |
| ui | the UI itself is broken | clipped, overlapping or unreadable text, text outside its box, misaligned or stretched HUD panel, missing element, blank labels |
| post_lens | camera and post-process wrong | excessive bloom or veiling haze, strong colour fringing, banding, broken depth of field or motion blur, sharpening halos |
| other | a real fault that fits none above | shot shows the wrong or no subject, object frozen or vanished across frames, one-frame pop or camera jolt in video (write "temporal" in the note) |

- When two ids fit: a pipeline failure (missing, stretched, z-fighting, black, grey default material) is rendering_bug. Correct pipeline with wrong values goes to the specific id. [T2]
- Draw one tight box around the defect itself, not the whole object, building or sky. Two glitches, two boxes. A box over half the frame only for a truly global problem; start its note with "global:". [T3]

Not defects [T4]
- Intended stylization and camera treatment: vignette, grain, fringing, a body-cam look, motion blur the shot asks for, a strong grade.
- Ordinary darkness of a night scene, empty sky, a style choice.
- Loading screens, black fades, title and splash cards, unless the task is about them.
- A HUD, menu, crosshair, minimap, ping ring or debug overlay the task says to ignore. A HUD being present is not a ui defect. [T5]
- "Looks flat / too clean / not photoreal" with no specific surface to point at. Score it in realism, not as a box. [T6]
- Issues the task lists as known.
- A value caught mid-animation (section 7).

## 6. Severity, confidence, realism
- Severity 1, minor/polish: seen only on a close look at full resolution. Most players will not notice. [S1]
- Severity 2, noticeable: a player sees it in normal play. It hurts believability or readability, but the scene still works. [S1]
- Severity 3, breaks the scene or blocks play: obvious at first glance, or it gives the frame away on its own (black or missing ground, unreadable HUD, wrong subject). [S1]
- Confidence is 0-1: your probability that the call (defect yes/no, winner) is right. 0.9+ means you can point at pixels and ruled out the section 7 causes. 0.7 is likely with one check left. 0.5 is a coin flip: answer "tie" or say you can't tell. Never use 1.0. Judge models are often overconfident; lower it when you did not crop and check. [S2]
- If the capture is invalid (black, incomplete, wrong window, not comparable), say so in the summary and log `"valid": false` with no defect call. Do not call it clean, and do not encode "invalid" as a low confidence: confidence is about your call, not the capture. Can't tell from a valid capture: `"defect": null`. [S2]
- Realism is an integer 1-5 for the frame: 5 indistinguishable from a real photo or footage; 4 top film or AAA CG, flaws only on a close look; 3 good modern game; 2 dated or plainly CG; 1 prototype, blockout or broken. [S3]
- Do not fill a quota. A judge told to list 4-6 defects invented them on clean frames. Report what you can see; an empty list is fine. [S4]

## 7. False positives and false negatives we paid for
| Symptom | Real cause | Check |
|---|---|---|
| UI number looks wrong | count-up tween mid-run; three "wrong value" reports were animation frames [F1] | list every still and text dump of the run; read after 1.5 s |
| All UI text blank, or never noticed | glyph cache flushed after the first match; fresh launches hid it [F2] | stills after one match or a forced flush; compare bright-pixel count |
| Camera kick on a cockpit or rider shot | the pilot or rider moves; camera path is smooth [F3] | split flow: frame and background vs subject |
| Choppy pan | recorder not frame-locked, repeated frames [F4] | frame-difference trace |
| One-frame reference pose at a cut | mesh not ticked until rendered [F5] | first 10 frames after the cut |
| Black frame or screen | no active display, not painted, first-run shader compile, culled single-sided mesh [F6] | numeric black test, log, wait and retake |
| Another app in the take | foreground not owned; overlay toast or console flash [F7] | step frames; check the foreground window |
| White or flat surface at dusk or night | emitters tuned for daylight not dimmed, or spawned after the override [F8] | list emitters added since the last take; match fault colour and cone to the light |
| Plants render as black sprites far away | black background in a no-alpha leaf texture, averaged by mips [F9] | look at the far mip; dilate the edge colour |
| Opaque painted water | single-layer-water opacity unconnected (default 1); coefficients in wrong units [F10] | read the material outputs |
| Leaves lack translucency | shading-model enum failed inside a try/except, default lit shipped [F11] | read the build report for "failed" |
| Grey or default-looking ground, cars, props | shader compile failure, missing plugin function, content not cooked, missing usage flags [F12] | grep logs; expected instance counts |
| Scene looks "clean" but has no crowd or traffic | incomplete capture copy [F13] | file-list diff, spawner errors |
| Empty, frozen or vanished subject, no flag | detectors flag change only [F14] | per-shot strips first |
| Metric flat under every switch | residual is scene motion inside the mask [F15] | residual map |
| Stills differ between builds | input or AI-driven capture moved the framing; data overlays differed [F16] | MAD between repeats; diff data files |
| Stills do not match their log lines | software-renderer screenshots queue [F17] | video, cut every 0.5 s, match by order and figure |
| Dark nozzle interior, hard sun shadows, smoke trail flagged | doubtful calls in a labelled set: taste, not bugs [F18] | ask what is physically wrong |
| HUD flagged as a ui defect | HUD present is not a bug (30 of 37 ui boxes in one set) [F19] | see section 5 |
| Tuned effect shows no change | effect never drawn or knob dead [F20] | prove it is drawn first |
| Duplicate fog, sun or sky light | lighting actors from several loaded levels fight [F21] | dump actors; switch off level lights |
| Blocks, colour fringes or banding | JPEG / H.264 compression or an 8-bit capture, not the renderer [F22] | judge the lossless PNG or raw frame; banding only if it shows there too |
| Soft image, unreadable small text, shimmer | a downscaled preview (MCP tools and agent harnesses shrink frames) [F23] | open the full-resolution file, crop, then judge sharpness, text and aliasing |
| Gizmos, wireframes, stat or debug text | editor or debug overlay, not the game [F24] | a defect only if it ships in a player build |
| Text ends in "..." | truncation by design in a fixed-width field [F25] | a bug only if the full text is needed or other languages overflow the box |
| Whole frame washed out or too dark | linear/sRGB mix-up in the capture or readback, not the scene [F26] | compare with an in-game screenshot of the same frame |
| Stylised art scored low on realism | realism is "how real", not quality [F27] | judge stylised work against its art direction; say so in the summary |

## 8. Engine notes
Unreal
- `-nullrhi` builds skip shader compile. Grep `Failed to compile Material`, `Missing Material Function`, `not in this cook`. A Custom node whose input and output share a name fails only at compile. [C13]
- A grey default material means a failed compile, a missing plugin function, uncooked content, or missing usage flags (Nanite, instanced meshes) on the base material. [F12]
- Single Layer Water: an unconnected Opacity is 1 (opaque); coefficients are per cm. UI: a Slate font-cache flush blanks shaped labels. [F10][F2]
- Enum names change between versions; a failing name inside try/except silently ships the default. Use getattr with both spellings and read the report. [F11]
- A development build silently ignores a missing Optional plugin (an upscaler). Check the log shows it active and the render resolution. Fixed-step capture needs a development build. [E1]
- A leader-pose follower with its tick off keeps its first-frame pose (heads move apart from bodies). [E2]
- Flicker hunt: per-frame region brightness-change map, then classify (decal z-fighting, TSR/DLSS on thin lines and lights, shadow cascade pops, LOD or Nanite pops, light update rate, mip sparkle). Count jumps on the same path at day, dusk and night, old vs new. [E3]

Unity (thin evidence; use the generic sections)
- Frames are black when the machine has no active interactive display session. Check non-black and the renderer line in the player log. [E4]
- Capture from a copy of a build snapshot with test-only input guards and a fixed world, so stills repeat. [E4]
- Persisted prefs (registry or PlayerPrefs) change what is drawn, for example a stored character choice. Pin or record them per capture. [E4]

three.js / WebGL
- Headless Chromium uses a software renderer (about 2 fps; the world may never load) and draws differently. Judge looks in a headed browser on a real GPU, and name the GPU. Hybrid laptops may pick the integrated one. [E5]
- Shoot after load and first paint, never right after the window opens. Read canvas pixels, not element rectangles. Prove paint by silhouette occupancy, not "not black". [E5]
- Single-sided surfaces with back-face culling show black bands where a DCC tool showed both sides. Prove face orientation with a ray cast or a back-face debug colour. [E6]
- The web build uses a different render path from desktop (its shade ran 1.2-2.8x brighter from unoccluded sky light). Judge web against web. [E7]
- Procedural detail can overshoot the reference as easily as fall short. Check a per-part detail ratio, not only mean colour error. [E8]

## 9. Output
After each verdict, log it with `gv record` (SKILL.md has the call). When the task asks for JSON, reply with one object and nothing else.
```json
{"summary": "Right wall: contact shadows missing, props float (a). B shows grounded shadows.",
 "defect": true, "realism": 3, "winner": "b", "confidence": 0.8,
 "boxes": [{"image": 0, "xyxy": [0.32, 0.09, 0.50, 0.19], "category": "shadow", "severity": 2,
            "note": "no contact shadow under crates; B shows dark contact lines"}]}
```
- summary: up to 3 sentences. Lead with the decisive evidence. Name capture caveats and, in an A/B task, which image the realism score is for. [O1]
- defect: true if any image shows a real defect that is not on the not-defect list. If false, boxes is []. [O1]
- realism: integer 1-5, scale in section 6. [S3]
- winner: "a", "b" or "tie". Use "tie" when you cannot point at a difference. For a single image follow SKILL.md. [O2]
- confidence: 0-1, section 6. [S2]
- boxes, most important first. image: 0-based index in the order given (A is 0, B is 1). xyxy: [x1, y1, x2, y2] as four fractions 0-1 of width and height, origin top-left, x right, y down. Pixel numbers break when the image you saw was downscaled; never use 0-1000. Crop each box and look before you send it. [S5]
- category: one of the 12 ids. severity: 1-3. note: up to 20 words, what you see there; in a pair, what the other image shows instead. [O1][A12]
