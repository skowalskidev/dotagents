#!/usr/bin/env python3
"""PR evidence template: one look for every before/after screenshot and video posted to a PR.

  pr-evidence.py shots --before B.png --after A.png --before-sha <merge-base> --before-caption TEXT --after-caption TEXT
                       --pr N [--base main] [--context TEXT] [--before-callout x0,y0,x1,y1 ...]
                       [--after-callout x0,y0,x1,y1 ...] [--layout auto|side|stack] --out OUT.png
  pr-evidence.py visible --before B.png --after A.png [--width 780] [--min-px 24] [--min-share 0.001]
                       before recording: is the change visible at the composed size? exit 1 when not
  pr-evidence.py video --before B.mp4 --after A.mp4 --before-caption TEXT --after-caption TEXT
                       --pr N [--base main] [--context TEXT] [--target 12] [--hold 4.5]
                       [--layout auto|side|stack] [--fps 30] --out OUT.mp4
  pr-evidence.py run --clip RUN.webm --title SCENARIO --caption TEXT [--still 2] [--fps 30]
                       --out OUT.mp4
  pr-evidence.py compare --manifest scenarios.json --before-sha BASE --repo CHECKOUT --out review.mp4
  pr-evidence.py size-images BODY.md [--width 300|600|800] [--desktop-width 800]
  pr-evidence.py one-set (BODY.md [--out OUT.md] | --repo OWNER/NAME --pr N [--apply]) [--new SET.md] [--head SHA]
  pr-evidence.py evidence-base (BODY.md | --repo OWNER/NAME --pr N [--apply]) [--repin SHA]

`one-set` keeps ONE current evidence set in a PR body: with --new it replaces every Screenshots and
Verification runs section with the fresh set, in place; without it, it keeps the last section of each
kind and drops the older ones. Every other byte stays. With --repo/--pr --apply it patches the live
body (refusing if the body changed mid-run) and DELETES every evidence comment our agents posted (the
authenticated gh login), live or minimized: evidence lives only in the body. When the body posts no
evidence media yet, the newest such comment is first folded into the body as its set and sized for a
phone. Older sets stay reachable through the body's edit history. Rule: references/screenshot-review.md
§ One current evidence set.

`evidence-base` records the PR's ORIGINAL base once, as `<!-- evidence-base: <sha> -->` in the body: the
parent of the PR's first commit (the base it was opened on). Every BEFORE capture is that commit, shot once
and reused across iterations and merges of main; `shots`/`video`/`compare --evidence-base SHA` refuse any
other. An existing marker is never moved except by `--repin SHA`, for a main change that altered a captured
surface. Rule: references/screenshot-review.md § BEFORE is the PR's original base.

Every caption sits in a coloured band STACKED ABOVE its frame (never overlaid on the UI): red
BEFORE band titled with the base, green AFTER band titled with the PR number. Portrait (phone)
frames sit side by side with a 40 px gap; landscape (desktop) frames stack with a 30 px gap.
Callouts are outline-only rounded rectangles drawn around the change. Text is rendered with Pillow,
so ffmpeg needs no drawtext filter. Method and posting rules: references/screenshot-review.md
§ PR evidence template.

`run` composes one verification run video: a neutral band naming the scenario sits above the frame
for the whole video, and the raw recording plays in real time, uncut, with no speed change and no
added hold. It prints every still stretch of at least --still seconds (ffmpeg freezedetect) so each
app-caused wait is reported as a finding, never edited out. Method: references/screenshot-review.md
§ Verification run videos.

`compare` is the default visible-PR deliverable: one title card and paired, step-aligned scenarios,
CHANGED then AFFECTED then UNCHANGED. Both sides stay real time; the faster side freezes at each
step boundary. It emits MP4 chapters, a timestamp/verdict Markdown table and a provenance receipt.
The held side's band prints its own real time and the length of the hold.
A take in which nothing moves for more than 2 s is refused, unless its step has an `app_wait` reason (at the end of a
take only on the BEFORE side): the script paused there, and the video would show it as slowness of the app.
Raw `run` and `video` remain capture diagnostics, never extra PR embeds.
Every encode uses at most 2 decoder/filter/encoder threads, stops after 120 seconds without output
growth, and has a wall deadline of max(120 seconds, 5 times its output duration); failures kill/reap
only that owned ffmpeg process and never publish a completed result.

Every input is gated for blank frames of ANY colour before anything is composed: a screenshot, a
stretch of at least 0.5 s or a clip's last frame whose ink share is below 0.05% (the visual hand-off
threshold) fails the command. ffmpeg blackdetect finds only near-black frames, so a white or grey
blank screen passed it (the fix for an AFTER clip that ended on 5.5 s of light grey after the page
left for a hosted checkout the recorder could not capture). `video --before-blank REASON` is the one
exception: when the change under review removes a blank screen, the BEFORE clip may show it; the gate
still reports each stretch and prints the reason, and the AFTER clip stays fully gated.

`size-images` rewrites a saved PR body in place after upload: every uploaded Markdown image with alt text
becomes `<img src="URL" width="N" alt="ALT">`, N being --desktop-width when the alt names Desktop and
--width otherwise, with the URL and alt HTML-escaped. A raw double quote in an alt ("Add your cards")
ends the attribute and GitHub shows the whole tag as text (the fix for 2 of 17 PR images that never
rendered). It also escapes the alt of an `<img>` this conversion already wrote with a raw quote. Code,
an empty-alt `![](url)` (the video form) and a local path awaiting upload are left as they are. Which
text counts as a posted image is bin/pr-landing-gate.py's MD_IMAGE and prose_mask, the one home both
read; that gate fails a body whose body_html renders fewer <img> than it posts.
"""
from __future__ import annotations

import argparse
import html
import hashlib
import importlib.util
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

try:
    from PIL import Image, ImageChops, ImageDraw, ImageFont
except ImportError:  # fail fast, before any work
    sys.exit("pr-evidence: Pillow is required. Install it: brew install pillow "
             "(or python3 -m pip install Pillow), then re-run.")

BG = (0x12, 0x12, 0x12)
BEFORE_RGB = (205, 45, 45)
AFTER_RGB = (25, 140, 70)
# Simon's chosen verification-run band colour (navy #243450, chosen 6 Nov 2026), kept as the template look.
# The band text is white (TEXT_RGB). pr-evidence.test.py pins both; never recolour without his ask.
RUN_RGB = (36, 52, 80)
TEXT_RGB = (255, 255, 255)
PHONE_W = 780          # each portrait frame is scaled to this width
DESKTOP_W = 1280       # each landscape frame is scaled to this width
SIDE_GAP = 40          # px between side-by-side portrait frames
STACK_GAP = 30         # px between stacked landscape pairs
BAND_SIDE_H = 150      # band height above a portrait frame
BAND_STACK_H = 130     # band height above a landscape frame
HELD_Y = 116           # third band line of `compare`, only on the side that is held
HELD_SHOWN_S = 0.1     # a shorter hold is frame rounding
TITLE_PX = 44
SUB_PX = 30
PAD_X = 28
CALLOUT_RADIUS = 28
CALLOUT_WIDTH = 8
# Blank = ink share below 0.05%, where ink is the share of pixels differing from the frame's most common
# colour by more than 8 on any channel: the same rule and numbers as visual-check.py --min-ink
# (references/screenshot-review.md § Hand-off check). pr-evidence.test.py pins them equal.
MIN_INK = 0.0005
INK_DELTA = 8
BLANK_FPS = 10         # clip samples per second for the blank gate
BLANK_W = 240          # sample width in px; the ink share is scale-independent
MAX_BLANK_S = 0.5      # a blank stretch this long or longer fails (shorter is a screen transition)
MAX_STILL_S = 2.0      # `compare`: a script pauses 1 s at most; a longer still is refused unless the app was waiting
SMALL_CHANGE = 64      # 0-255: sharpest pixel change that ends a still; codec noise measured at 41 at most, small real changes above 200
FONT_CANDIDATES = (
    ("/System/Library/Fonts/Supplemental/Arial Bold.ttf", 0),
    ("/Library/Fonts/Arial Bold.ttf", 0),
    ("/System/Library/Fonts/Helvetica.ttc", 1),
    ("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 0),
    ("/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf", 0),
)


def die(msg: str) -> None:
    sys.exit(f"pr-evidence: {msg}")


def font(size: int):
    for path, index in FONT_CANDIDATES:
        if Path(path).is_file():
            try:
                return ImageFont.truetype(path, size, index=index)
            except OSError:
                continue
    return ImageFont.load_default(size)


def fitted(draw, text: str, size: int, max_w: int):
    """Largest font at most `size` px whose rendering of `text` fits `max_w`."""
    while size > 16:
        f = font(size)
        if draw.textlength(text, font=f) <= max_w:
            return f
        size -= 2
    return font(16)


def band(width: int, height: int, colour, title: str, subtitle: str) -> Image.Image:
    img = Image.new("RGB", (width, height), colour)
    d = ImageDraw.Draw(img)
    max_w = width - 2 * PAD_X
    tf = fitted(d, title, TITLE_PX, max_w)
    sf = fitted(d, subtitle, SUB_PX, max_w)
    title_y = 16
    d.text((PAD_X, title_y), title, font=tf, fill=TEXT_RGB)
    sub_y = title_y + TITLE_PX + 22
    d.text((PAD_X, sub_y), subtitle, font=sf, fill=TEXT_RGB)
    return img


def titles(args) -> tuple[str, str]:
    suffix = f"  -  {args.context}" if args.context else ""
    return f"BEFORE  {args.base}{suffix}", f"AFTER  #{args.pr}{suffix}"


def portrait(sizes) -> bool:
    return all(h > w for w, h in sizes)


def resolve_layout(choice: str, sizes) -> str:
    if choice != "auto":
        return choice
    return "side" if portrait(sizes) else "stack"


def parse_box(text: str) -> tuple[int, int, int, int]:
    try:
        x0, y0, x1, y1 = (int(round(float(v))) for v in text.split(","))
    except ValueError:
        die(f"callout must be x0,y0,x1,y1 in source pixels, got {text!r}")
    if x1 <= x0 or y1 <= y0:
        die(f"callout {text!r} has no area (need x1>x0 and y1>y0)")
    return x0, y0, x1, y1


def callouts(img: Image.Image, boxes, scale: float, colour) -> None:
    d = ImageDraw.Draw(img)
    inset = CALLOUT_WIDTH // 2
    for x0, y0, x1, y1 in boxes:
        box = (max(inset, round(x0 * scale)), max(inset, round(y0 * scale)),
               min(img.width - 1 - inset, round(x1 * scale)), min(img.height - 1 - inset, round(y1 * scale)))
        d.rounded_rectangle(box, radius=CALLOUT_RADIUS, outline=colour, width=CALLOUT_WIDTH)


def ink_share(img: Image.Image) -> float:
    """Share of pixels differing from the most common colour by more than INK_DELTA on any channel."""
    img = img.convert("RGB")
    _, common = max(img.getcolors(img.width * img.height))
    r, g, b = ImageChops.difference(img, Image.new("RGB", img.size, common)).split()
    peak = ImageChops.lighter(ImageChops.lighter(r, g), b)
    return peak.point(lambda v: 255 if v > INK_DELTA else 0).histogram()[255] / (img.width * img.height)


# A change is visible in the composed evidence when the box around its changed pixels is at least MIN_VISIBLE_PX on
# each side once the frame is scaled to the side width `compare` draws (its --width, default 780), and the changed pixels cover MIN_VISIBLE_SHARE of the
# frame. Below either, a viewer of the video cannot find it (2026-12-11: several evidence videos were recorded at a
# size where the change could not be seen, and were re-recorded).
MIN_VISIBLE_PX = 24
MIN_VISIBLE_SHARE = 0.001


def change_box(before: Image.Image, after: Image.Image):
    """(box, changed share): the bounding box of pixels differing by more than INK_DELTA on any channel, in source
    pixels, or None when nothing differs."""
    a, b = before.convert("RGB"), after.convert("RGB")
    if a.size != b.size:
        die(f"visible: BEFORE {a.size} and AFTER {b.size} differ; capture both at the same viewport")
    r, g, bl = ImageChops.difference(a, b).split()
    mask = ImageChops.lighter(ImageChops.lighter(r, g), bl).point(lambda v: 255 if v > INK_DELTA else 0)
    return mask.getbbox(), mask.histogram()[255] / (a.width * a.height)


def visibility(before: Image.Image, after: Image.Image, min_px=MIN_VISIBLE_PX, min_share=MIN_VISIBLE_SHARE,
               width=780):
    """(visible, message). Scales to `width`, the side width the comparison video draws each frame at."""
    box, share = change_box(before, after)
    if not box:
        return False, "no pixel differs between BEFORE and AFTER: this view does not show the change"
    scale = width / after.width
    w, h = (box[2] - box[0]) * scale, (box[3] - box[1]) * scale
    where = f"changed box {box} (source px), {w:.0f}x{h:.0f} px composed, {share * 100:.3f}% of the frame"
    if min(w, h) < min_px or share < min_share:
        return False, (f"too small to see: {where}; need at least {min_px} px a side and {min_share * 100:.1f}%. "
                       "Record at a narrower viewport or larger zoom, switch to the theme where it contrasts, or "
                       "crop to the region; then check again before recording.")
    return True, f"visible: {where}; callout {box[0]},{box[1]},{box[2]},{box[3]}"


def cmd_visible(args) -> int:
    for p in (args.before, args.after):
        if not Path(p).is_file():
            die(f"missing input image: {p}")
    ok, msg = visibility(Image.open(args.before), Image.open(args.after), args.min_px, args.min_share, args.width)
    print(msg)
    return 0 if ok else 1


HANDOFF_FIX = ("If the journey left for a page the recorder cannot capture (a hosted checkout, an OS sheet, "
               "a new tab), end the clip on the last in-app state and say so in the caption, or record the "
               "external page. Otherwise fix the screen and re-record. See references/screenshot-review.md "
               "§ Record useful walkthroughs.")


def cmd_shots(args) -> int:
    srcs = []
    for p in (args.before, args.after):
        if not Path(p).is_file():
            die(f"missing input image: {p}")
        srcs.append(Image.open(p).convert("RGB"))
        share = ink_share(srcs[-1])
        if share < MIN_INK:
            die(f"{p} is blank (ink {share * 100:.3f}%, need {MIN_INK * 100:.2f}%): capture the screen with its content.")
    layout = resolve_layout(args.layout, [s.size for s in srcs])
    width = PHONE_W if layout == "side" else DESKTOP_W
    band_h = BAND_SIDE_H if layout == "side" else BAND_STACK_H
    frames = []
    for src, boxes, colour in ((srcs[0], args.before_callout, BEFORE_RGB),
                               (srcs[1], args.after_callout, AFTER_RGB)):
        scale = width / src.width
        frame = src.resize((width, round(src.height * scale)), Image.LANCZOS)
        callouts(frame, [parse_box(b) for b in boxes], scale, colour)
        frames.append(frame)
    t_before, t_after = titles(args)
    bands = [band(width, band_h, BEFORE_RGB, t_before, args.before_caption),
             band(width, band_h, AFTER_RGB, t_after, args.after_caption)]
    if layout == "side":
        frame_h = max(f.height for f in frames)
        out = Image.new("RGB", (2 * width + SIDE_GAP, band_h + frame_h), BG)
        for i, (b, f) in enumerate(zip(bands, frames)):
            x = i * (width + SIDE_GAP)
            out.paste(b, (x, 0))
            out.paste(f, (x, band_h))
    else:
        total = sum(band_h + f.height for f in frames) + STACK_GAP
        out = Image.new("RGB", (width, total), BG)
        y = 0
        for b, f in zip(bands, frames):
            out.paste(b, (0, y))
            out.paste(f, (0, y + band_h))
            y += band_h + f.height + STACK_GAP
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    out.save(args.out, optimize=True)
    print(f"{args.out} {out.width}x{out.height} layout={layout}")
    return 0


def need(tool: str) -> str:
    path = shutil.which(tool)
    if not path:
        die(f"{tool} is required for video. Install it: brew install ffmpeg, then re-run.")
    return path


def probe(ffprobe: str, path: str) -> tuple[int, int, float]:
    if not Path(path).is_file():
        die(f"missing input video: {path}")
    r = subprocess.run([ffprobe, "-v", "error", "-select_streams", "v:0", "-show_entries",
                        "stream=width,height:stream_side_data=rotation:format=duration",
                        "-of", "json", path], capture_output=True, text=True)
    if r.returncode != 0:
        die(f"ffprobe could not read {path}: {r.stderr.strip()}")
    data = json.loads(r.stdout)
    stream = data["streams"][0]
    w, h = int(stream["width"]), int(stream["height"])
    for side in stream.get("side_data_list", []):
        if abs(int(side.get("rotation", 0))) % 180 == 90:
            w, h = h, w
    duration = float(data["format"]["duration"])
    if duration <= 0:
        die(f"{path} has no duration")
    return w, h, duration


ENCODE_THREADS = 2
ENCODE_STALL_S = 120.0
ENCODE_MIN_S = 120.0
ENCODE_DURATION_FACTOR = 5.0
ENCODE_POLL_S = 5.0


def encode_media(command: list[str], duration: float, label: str) -> None:
    """Bound one owned ffmpeg encode by output progress and wall time; reap it on every failure."""
    target = Path(command[-1])
    bounded = [command[0], "-filter_threads", str(ENCODE_THREADS),
               "-filter_complex_threads", str(ENCODE_THREADS)]
    for argument in command[1:-1]:
        if argument == "-i":
            bounded += ["-threads", str(ENCODE_THREADS)]
        bounded.append(argument)
    bounded += ["-threads", str(ENCODE_THREADS), command[-1]]
    budget = max(ENCODE_MIN_S, duration * ENCODE_DURATION_FACTOR)
    with tempfile.TemporaryFile() as errors:
        child = subprocess.Popen(bounded, stdout=subprocess.DEVNULL, stderr=errors)
        started = last_growth = time.monotonic()
        size = target.stat().st_size if target.exists() else 0
        try:
            while True:
                now = time.monotonic()
                remaining = budget - (now - started)
                stalled = ENCODE_STALL_S - (now - last_growth)
                if remaining <= 0 or stalled <= 0:
                    cause = "no output growth" if stalled <= 0 else "wall-time budget exceeded"
                    die(f"{label}: {cause} (limit {budget:g}s, progress timeout {ENCODE_STALL_S:g}s)")
                try:
                    code = child.wait(timeout=min(ENCODE_POLL_S, remaining, stalled))
                    break
                except subprocess.TimeoutExpired:
                    current = target.stat().st_size if target.exists() else 0
                    if current > size:
                        last_growth = time.monotonic()
                    size = current  # -y may truncate an existing output before growing it again
            if code:
                errors.seek(0, os.SEEK_END)
                errors.seek(max(0, errors.tell() - 2000))
                die(f"{label}: ffmpeg exited {code}: {errors.read().decode(errors='replace')}")
        finally:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=5)


def even(v: float) -> int:
    return max(2, int(round(v / 2)) * 2)


def cmd_video(args) -> int:
    ffmpeg, ffprobe = need("ffmpeg"), need("ffprobe")
    clips = [probe(ffprobe, args.before), probe(ffprobe, args.after)]
    reason = " ".join((args.before_blank or "").split())
    if args.before_blank is not None and len(reason.split()) < 3:
        die("--before-blank needs a reason of 3 or more words: the blank screen the change removes")
    for path, (w, h, d), expected in zip((args.before, args.after), clips, (reason, "")):
        blank_gate(ffmpeg, path, w, h, d, expected)
    if not (args.before_taps and args.after_taps) and not args.no_taps:
        die("pass --before-taps and --after-taps <taps.json> (each touch the driver made: t, x, y in that raw clip) "
            "so both sides show where every touch lands, or --no-taps \"<why>\" for clips with no touch")
    side_taps = [load_taps(p, d) if p else [] for p, (_, _, d) in zip((args.before_taps, args.after_taps), clips)]
    layout = resolve_layout(args.layout, [(w, h) for w, h, _ in clips])
    width = PHONE_W if layout == "side" else DESKTOP_W
    band_h = BAND_SIDE_H if layout == "side" else BAND_STACK_H
    speeds = [max(1.0, d / args.target) for _, _, d in clips]
    played = [d / s for (_, _, d), s in zip(clips, speeds)]
    total = max(played) + args.hold
    heights = [even(h * width / w) for w, h, _ in clips]
    frame_h = max(heights) if layout == "side" else None
    t_before, t_after = titles(args)
    with tempfile.TemporaryDirectory(prefix="pr-evidence-") as tmp:
        bands = [Path(tmp, "band-before.png"), Path(tmp, "band-after.png")]
        band(width, band_h, BEFORE_RGB, t_before, args.before_caption).save(bands[0])
        band(width, band_h, AFTER_RGB, t_after, args.after_caption).save(bands[1])
        inputs = ["-i", args.before, "-i", args.after]
        for b in bands:
            inputs += ["-loop", "1", "-framerate", str(args.fps), "-t", f"{total:.3f}", "-i", str(b)]
        diameter = even(width * 0.11)
        ring_png, ring_at = Path(tmp, "tap-ring.png"), {}
        tap_ring(diameter).save(ring_png)
        for i in (0, 1):  # one ring input per side that has taps: an input stream feeds one filter
            if side_taps[i]:
                ring_at[i] = 4 + len(ring_at)
                inputs += ["-loop", "1", "-framerate", str(args.fps), "-t", f"{total:.3f}", "-i", str(ring_png)]
        parts = []
        for i in range(2):
            pad_h = frame_h if layout == "side" else heights[i]
            tail = total - played[i]  # final-state hold plus the wait for the longer side
            parts.append(
                f"[{i}:v]setpts=(PTS-STARTPTS)/{speeds[i]:.6f},fps={args.fps},"
                f"scale={width}:{heights[i]}:flags=lanczos,setsar=1,"
                f"pad={width}:{pad_h}:0:0:color=0x121212,"
                f"tpad=stop_mode=clone:stop_duration={tail:.3f},"
                f"trim=duration={total:.3f},setpts=PTS-STARTPTS[c{i}]")
            clip = f"c{i}"
            if side_taps[i]:
                timed = [dict(tap, t=tap["t"] / speeds[i]) for tap in side_taps[i]]  # the side plays sped up
                marks, clip = tap_overlays(timed, width / clips[i][0], diameter, f"c{i}", ring_at[i])
                parts.append(marks)
            parts.append(f"[{i + 2}:v]format=rgb24,setsar=1[b{i}]")
            parts.append(f"[b{i}][{clip}]vstack=inputs=2[s{i}]")
        if layout == "side":
            parts.append(f"[s0]pad=iw+{SIDE_GAP}:ih:0:0:color=0x121212[s0g]")
            parts.append("[s0g][s1]hstack=inputs=2,scale=out_range=tv,format=yuv420p[out]")
        else:
            parts.append(f"[s0]pad=iw:ih+{STACK_GAP}:0:0:color=0x121212[s0g]")
            parts.append("[s0g][s1]vstack=inputs=2,scale=out_range=tv,format=yuv420p[out]")
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        cmd = [ffmpeg, "-y", "-v", "error", *inputs, "-filter_complex", ";".join(parts),
               "-map", "[out]", "-an", "-c:v", "libx264", "-preset", args.preset, "-crf", "23",
               "-pix_fmt", "yuv420p", "-color_range", "tv", "-movflags", "+faststart", "-t", f"{total:.3f}", args.out]
        encode_media(cmd, total, "before/after video")
    print(f"{args.out} layout={layout} duration={total:.2f}s "
          f"speed before={speeds[0]:.2f}x after={speeds[1]:.2f}x hold={args.hold}s")
    return 0


def blanks(ffmpeg: str, path: str, w: int, h: int, duration: float) -> tuple[list[tuple[float, float]], bool]:
    """(start, length) of every blank stretch, and whether the last frame is blank, sampled at BLANK_FPS."""
    sh = even(h * BLANK_W / w)
    size = BLANK_W * sh * 3
    proc = subprocess.Popen([ffmpeg, "-v", "error", "-i", path, "-vf", f"fps={BLANK_FPS},scale={BLANK_W}:{sh}",
                             "-an", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    flags = []
    while True:
        buf = proc.stdout.read(size)
        if len(buf) < size:
            break
        flags.append(ink_share(Image.frombytes("RGB", (BLANK_W, sh), buf)) < MIN_INK)
    err = proc.stderr.read().decode(errors="replace")
    if proc.wait() != 0 or not flags:
        die(f"could not sample frames of {path}: {err.strip()[-300:]}")
    out, start = [], None
    for i, blank in enumerate(flags + [False]):
        if blank and start is None:
            start = i
        elif not blank and start is not None:
            out.append((start / BLANK_FPS, min(duration, i / BLANK_FPS) - start / BLANK_FPS))
            start = None
    return out, flags[-1]


def blank_gate(ffmpeg: str, path: str, w: int, h: int, duration: float, expected: str = "") -> None:
    """Fail before composing when a clip has a blank stretch of MAX_BLANK_S or more, or ends blank.
    `expected` (the BEFORE clip of a change that removes a blank screen) reports the stretches instead."""
    stretches, last_blank = blanks(ffmpeg, path, w, h, duration)
    long = [(s, n) for s, n in stretches if n >= MAX_BLANK_S - 1e-6]
    if not long and not last_blank:
        return
    lines = [f"blank {s:.2f}s-{s + n:.2f}s ({n:.2f}s)" for s, n in long]
    if last_blank:
        lines.append("the last frame is blank")
    if expected:
        print(f"pr-evidence: {path} blank as expected ({expected}):\n  " + "\n  ".join(lines), file=sys.stderr)
        return
    die(f"{path} shows a blank screen (ink below {MIN_INK * 100:.2f}%, any colour):\n  "
        + "\n  ".join(lines) + "\n" + HANDOFF_FIX)


def stills(ffmpeg: str, path: str, seconds: float, duration: float) -> list[tuple[float, float]]:
    """(start, length) of every frozen stretch of at least `seconds`, from ffmpeg freezedetect."""
    r = subprocess.run([ffmpeg, "-v", "info", "-i", path, "-vf", f"freezedetect=n=-60dB:d={seconds}",
                        "-an", "-f", "null", "-"], capture_output=True, text=True)
    if r.returncode != 0:
        die(f"freezedetect failed on {path}: {r.stderr.strip()[-300:]}")
    out, start = [], None
    for line in r.stderr.splitlines():
        if "freeze_start:" in line:
            start = float(line.rsplit(":", 1)[1])
        elif "freeze_end:" in line and start is not None:
            out.append((start, float(line.rsplit(":", 1)[1]) - start))
            start = None
    if start is not None:  # frozen through the last frame
        out.append((start, duration - start))
    return out


TAP_SHOW_S = 0.45  # how long a tap ring stays on screen, the length of a platform tap indicator's fade


def tap_ring(diameter: int) -> Image.Image:
    """A touch marker: a translucent filled circle with a white ring, like the platforms' own tap indicators."""
    img = Image.new("RGBA", (diameter, diameter), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    edge = max(3, diameter // 12)
    d.ellipse([0, 0, diameter - 1, diameter - 1], fill=(255, 255, 255, 70), outline=(255, 255, 255, 235), width=edge)
    d.ellipse([edge, edge, diameter - 1 - edge, diameter - 1 - edge], outline=(20, 20, 20, 160), width=max(1, edge // 2))
    return img


def load_taps(path: str, duration: float) -> list[dict]:
    """[{t, x, y[, x2, y2]}] in the raw clip's pixels and seconds, from the driver's own step log."""
    try:
        taps = json.loads(Path(path).read_text())
    except (OSError, ValueError) as e:
        die(f"--taps {path}: {e}")
    if not isinstance(taps, list) or not taps:
        die(f"--taps {path} holds no taps; a run with no touch passes --no-taps \"<why>\"")
    for tap in taps:
        if not all(isinstance(tap.get(k), (int, float)) for k in ("t", "x", "y")) or not 0 <= tap["t"] <= duration:
            die(f"--taps entry {tap!r} needs numeric t (within the clip's {duration:.2f}s), x and y")
    return taps


def tap_overlays(taps: list[dict], scale: float, diameter: int, src: str, ring_input: int) -> tuple[str, str]:
    """ffmpeg filter lines that draw the ring at every tap (and at a swipe's end), and the final label."""
    points = []
    for tap in taps:
        points.append((tap["t"], tap["x"], tap["y"]))
        if isinstance(tap.get("x2"), (int, float)) and isinstance(tap.get("y2"), (int, float)):
            points.append((tap["t"] + TAP_SHOW_S, tap["x2"], tap["y2"]))
    rings = "".join(f"[{src}ring{i}]" for i in range(len(points)))
    lines, last = [f"[{ring_input}:v]split={len(points)}{rings}"], src  # one copy per overlay
    for i, (t, x, y) in enumerate(points):
        out = f"{src}tap{i}"
        lines.append(f"[{last}][{src}ring{i}]overlay=x={x * scale - diameter / 2:.0f}:y={y * scale - diameter / 2:.0f}"
                     f":enable='between(t,{t:.3f},{t + TAP_SHOW_S:.3f})'[{out}]")
        last = out
    return ";".join(lines), last


def cmd_run(args) -> int:
    ffmpeg, ffprobe = need("ffmpeg"), need("ffprobe")
    w, h, duration = probe(ffprobe, args.clip)
    if not args.taps and not args.no_taps:
        die("pass --taps <taps.json> (each touch or click the driver made: t, x, y in the raw clip) so the video "
            "shows where every touch lands, or --no-taps \"<why>\" for a run with no touch")
    taps = load_taps(args.taps, duration) if args.taps else []
    blank_gate(ffmpeg, args.clip, w, h, duration)
    layout = "side" if h > w else "stack"
    width = PHONE_W if layout == "side" else DESKTOP_W
    band_h = BAND_SIDE_H if layout == "side" else BAND_STACK_H
    height = even(h * width / w)
    with tempfile.TemporaryDirectory(prefix="pr-evidence-") as tmp:
        band_png = Path(tmp, "band-run.png")
        band(width, band_h, RUN_RGB, args.title, args.caption).save(band_png)
        clip_label, inputs, marks = "c", [], ""
        if taps:
            diameter = even(width * 0.11)
            ring_png = Path(tmp, "tap-ring.png")
            tap_ring(diameter).save(ring_png)
            inputs = ["-loop", "1", "-framerate", str(args.fps), "-t", f"{duration:.3f}", "-i", str(ring_png)]
            marks, clip_label = tap_overlays(taps, width / w, diameter, "c", 2)
            marks += ";"
        graph = (f"[0:v]setpts=PTS-STARTPTS,fps={args.fps},scale={width}:{height}:flags=lanczos,setsar=1[c];"
                 f"{marks}[1:v]format=rgb24,setsar=1[b];"
                 f"[b][{clip_label}]vstack=inputs=2,scale=out_range=tv,format=yuv420p[out]")
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        cmd = [ffmpeg, "-y", "-v", "error", "-i", args.clip, "-loop", "1", "-framerate", str(args.fps),
               "-t", f"{duration:.3f}", "-i", str(band_png), *inputs, "-filter_complex", graph, "-map", "[out]",
               "-an", "-c:v", "libx264", "-preset", args.preset, "-crf", "23", "-pix_fmt", "yuv420p",
               "-color_range", "tv", "-movflags", "+faststart", "-t", f"{duration:.3f}", args.out]
        encode_media(cmd, duration, "verification run")
    waits = stills(ffmpeg, args.clip, args.still, duration)
    print(f"{args.out} layout={layout} duration={duration:.2f}s real-time, uncut, "
          + (f"{len(taps)} touch markers" if taps else f"no touches ({args.no_taps})"))
    for start, length in waits:
        print(f"still {start:.2f}s-{start + length:.2f}s ({length:.2f}s): name the screen and report it")
    print(f"stills>={args.still:g}s: {len(waits)}")
    return 0


# An <img> tag the size-images conversion writes, with everything to the line's last `">` as its alt, so
# a raw quote inside the alt is found and escaped.
WRITTEN_IMG = re.compile(r'<img src="([^"\s]+)" width="(\d+)" alt="([^\n]*)">')


def landing_gate():
    spec = importlib.util.spec_from_file_location("pr_landing_gate", Path(__file__).resolve().parent / "pr-landing-gate.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def cmd_size_images(args) -> int:
    path = Path(args.body)
    if not path.is_file():
        die(f"size-images: no body file at {path}")
    text, sized, desktop, repaired, local = size_images(path.read_text(), args.width, args.desktop_width)
    path.write_text(text)
    print(f"size-images: {sized} sized ({desktop} desktop at {args.desktop_width}, the rest at {args.width}), "
          f"{repaired} alt repaired, {local} local left for upload: {path}")
    return 0


def size_images(text: str, default_width: int = 600, desktop_width: int = 800) -> tuple[str, int, int, int, int]:
    """(text, sized, desktop, repaired, local): every uploaded Markdown image with alt -> a width-capped <img>."""
    gate = landing_gate()
    mask = gate.prose_mask(text)
    edits, sized, desktop, local, repaired = [], 0, 0, 0, 0
    for m in gate.MD_IMAGE.finditer(mask):
        alt = re.sub(r"\\(.)", r"\1", text[m.start(1):m.end(1)])
        url = text[m.start(2):m.end(2)]
        if not alt.strip():
            continue  # `![](url)` is the video form
        if not re.match(r"https?://", url):
            local += 1  # a local path still awaiting upload; --attach rewrites only the Markdown form
            continue
        wide = bool(re.search(r"\bdesktop\b", alt, re.I))
        phone = gate.PHONE.search(alt) is not None and not wide
        desktop += wide
        sized += 1
        width = (desktop_width if wide else
                 gate.PHONE_PAIR_W if phone and gate.PAIR.search(alt) else gate.PHONE_W if phone else default_width)
        edits.append((m.start(), m.end(), f'<img src="{html.escape(url, quote=True)}" '
                      f'width="{width}" alt="{html.escape(alt, quote=True)}">'))
    for m in WRITTEN_IMG.finditer(mask):
        alt = text[m.start(3):m.end(3)]
        if '"' in alt and "<img" not in alt:  # one tag on its line; two would read as one alt
            repaired += 1
            edits.append((m.start(3), m.end(3), html.escape(html.unescape(alt), quote=True)))
    for a, b, new in sorted(edits, reverse=True):
        text = text[:a] + new + text[b:]
    if gate.EVIDENCE_MARK not in text and (sized or gate.posted_images(text)):
        text = text.rstrip("\n") + "\n\n" + gate.EVIDENCE_MARK + "\n"  # the landing gate's proof this tool sized it
    return text, sized, desktop, repaired, local


OPEN_MARK = re.compile(r"^\s*<!--\s*(?:sk:screenshot-changes|evidence-refresh:[^>]*)\s*-->\s*$")
CLOSE_MARK = re.compile(r"^\s*<!--\s*/sk:screenshot-changes\s*-->\s*$")


def one_set(body: str, new: str | None = None, head: str = "") -> tuple[str, int]:
    """(body holding ONE evidence set, sections dropped). Every level-1/2 Screenshots or Verification runs section
    (bin/pr-landing-gate.py evidence_blocks) is a candidate. With `new`, all are dropped and `new` goes where the
    first one stood; without it, the last section of each kind is kept (the last naming `head`, when given). Every
    other byte of the body is kept as it was."""
    gate = landing_gate()
    order, lines = gate.headings(body)
    blocks = []
    for n, (level, text, start) in enumerate(order):
        if (level, text, start) not in gate.evidence_blocks(order):
            continue
        end = next((s for lv, _, s in order[n + 1:] if lv <= level), len(lines))
        end = next((i for i in range(start + 1, end) if CLOSE_MARK.match(lines[i])), end)
        while start > 0 and (OPEN_MARK.match(lines[start - 1]) or not lines[start - 1].strip()):
            start -= 1
        kind = "shots" if gate.matches(text, "screenshots") else "runs"
        blocks.append((kind, start, end))
    keep = set()
    if new is None:
        for kind in ("shots", "runs"):
            mine = [b for b in blocks if b[0] == kind]
            named = [b for b in mine if head and head[:7] in "\n".join(lines[b[1]:b[2]])]
            if named or mine:
                keep.add((named or mine)[-1])
    drop = [b for b in blocks if b not in keep]
    if not drop and new is not None and new.strip():
        return body.rstrip("\n") + "\n\n" + new.strip("\n") + "\n", 0  # no set yet: the new set goes at the end
    if not drop:
        return body, 0
    out, at, cut = [], 0, set()
    for _, a, b in sorted(drop, key=lambda b: b[1]):
        if a < at:
            a = at
        out += lines[at:a]
        if new is not None and not cut:
            out += ([""] if out and out[-1].strip() else []) + new.strip("\n").splitlines() + [""]
        cut.add(a)
        at = max(at, b)
    out += lines[at:]
    # A dropped set leaves its closing marker behind: keep only as many closing markers as opening ones.
    opens = sum(1 for ln in out if re.match(r"^\s*<!--\s*sk:screenshot-changes\s*-->\s*$", ln))
    extra = sum(1 for ln in out if CLOSE_MARK.match(ln)) - opens
    final = []
    for ln in out:
        if extra > 0 and CLOSE_MARK.match(ln):
            extra -= 1
            continue
        if not ln.strip() and final and not final[-1].strip():
            continue  # one blank line at each seam
        final.append(ln)
    return "\n".join(final) + ("\n" if body.endswith("\n") else ""), len(drop)


def read_live_body(repo: str, pr: str) -> tuple[dict, str]:
    """An incomplete or empty fetch never becomes the source of a live body replacement."""
    pull = json.loads(subprocess.run(["gh", "api", f"repos/{repo}/pulls/{pr}"], capture_output=True,
                                     text=True, check=True).stdout)
    body = pull.get("body") if isinstance(pull, dict) else None
    if not isinstance(body, str) or not body.strip():
        die("PR body fetch is missing or empty; no body or comment was changed")
    return pull, body.replace("\r\n", "\n")


def patch_live_body(repo: str, pr: str, before: str, after: str) -> None:
    """Check the same repository's current body immediately before its single replacement."""
    if not after.strip():
        die("PR body replacement is empty; nothing was changed")
    _, current = read_live_body(repo, pr)
    if current != before:
        die("PR body changed while this ran; no body or comment was changed")
    with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False) as f:
        f.write(after)
    try:
        subprocess.run(["gh", "api", "-X", "PATCH", f"repos/{repo}/pulls/{pr}", "-F", f"body=@{f.name}"],
                       check=True, capture_output=True)
    finally:
        os.unlink(f.name)


def cmd_one_set(args) -> int:
    gate = landing_gate()
    new = Path(args.new).read_text() if args.new else None
    if args.body:
        path = Path(args.body)
        if not path.is_file():
            die(f"one-set: no body file at {path}")
        text, dropped = one_set(path.read_text(), new, args.head or "")
        Path(args.out or path).write_text(text)
        print(f"one-set: {dropped} evidence sections replaced: {args.out or path}")
        return 0
    if not (args.repo and args.pr):
        die("one-set: give BODY.md, or --repo owner/name --pr N")
    pull, body = read_live_body(args.repo, args.pr)
    text, dropped = one_set(body, new, args.head or pull["head"]["sha"])
    author, comments = gate.fetch_comments(args.repo, args.pr)
    stale = gate.evidence_comments(comments, gate.viewer() or author)
    found = gate.sections(text)[0]
    folded = 0
    if stale and not any(gate.MEDIA.search(gate.prose_mask(found.get(r) or "")) for r in ("Screenshots", "Verification runs")):
        text, _ = one_set(text, fold_comment(stale[-1]["body"]))  # the body posts no evidence: fold the newest in
        text = size_images(text, gate.PHONE_W)[0]
        folded = 1
    print(f"one-set {args.repo}#{args.pr}: {dropped} body evidence sections to drop, {folded} comment folded into "
          f"the body, {len(stale)} evidence comments to delete: {[c['databaseId'] for c in stale]}")
    if not args.apply:
        return 0
    if dropped or folded:
        patch_live_body(args.repo, args.pr, body, text)
    for c in stale:  # the body holds the evidence now; a comment copy only goes stale
        subprocess.run(["gh", "api", "-X", "DELETE", f"repos/{args.repo}/issues/comments/{c['databaseId']}"],
                       check=True, capture_output=True)
    print(f"one-set {args.repo}#{args.pr}: applied")
    return 0


def fold_comment(comment: str) -> str:
    """An evidence comment's body as a PR-body evidence set: workflow markers dropped, under ## Screenshots unless it
    already carries a level-1/2 Screenshots or Verification runs heading."""
    gate = landing_gate()
    lines = [ln for ln in comment.replace("\r\n", "\n").splitlines() if not (OPEN_MARK.match(ln) or CLOSE_MARK.match(ln))]
    text = "\n".join(lines).strip("\n")
    if not gate.evidence_blocks(gate.headings(text)[0]):
        text = "## Screenshots\n\n" + text
    return text + "\n"


def first_parent_base(repo: str, pr: str) -> str:
    """The base the PR was opened on: the first parent of its oldest commit (GitHub lists PR commits oldest first)."""
    commits = json.loads(subprocess.run(["gh", "api", f"repos/{repo}/pulls/{pr}/commits?per_page=1"],
                                        capture_output=True, text=True, check=True).stdout)
    parents = (commits[0].get("parents") or []) if commits else []
    if not parents:
        die(f"evidence-base: cannot read the first commit's parent of {repo}#{pr}")
    return parents[0]["sha"]


def pin_base(body: str, sha: str, repin: bool = False) -> tuple[str, str]:
    """(body, recorded sha): the evidence-base marker added once; an existing one moves only with repin."""
    gate = landing_gate()
    have = gate.EVIDENCE_BASE.search(body)
    if have and not repin:
        return body, have.group(1)
    mark = f"<!-- evidence-base: {sha} -->"
    if have:
        return body[:have.start()] + mark + body[have.end():], sha
    return body.rstrip("\n") + "\n\n" + mark + "\n", sha


def cmd_evidence_base(args) -> int:
    if args.body:
        path = Path(args.body)
        if not path.is_file():
            die(f"evidence-base: no body file at {path}")
        body = path.read_text()
        have = landing_gate().EVIDENCE_BASE.search(body)
        if not (have or args.repin):
            die("evidence-base: the body has no marker; give --repin SHA, or use --repo/--pr to read the PR's base")
        text, sha = pin_base(body, args.repin or have.group(1), bool(args.repin))
        path.write_text(text)
        print(sha)
        return 0
    if not (args.repo and args.pr):
        die("evidence-base: give BODY.md, or --repo owner/name --pr N")
    pull, body = read_live_body(args.repo, args.pr)
    have = landing_gate().EVIDENCE_BASE.search(body)
    sha = args.repin or (have.group(1) if have else first_parent_base(args.repo, args.pr))
    text, sha = pin_base(body, sha, bool(args.repin))
    print(sha)
    if args.apply and text != body:
        patch_live_body(args.repo, args.pr, body, text)
    return 0


def _git(repo: str, *args: str) -> str:
    r = subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, timeout=30)
    return r.stdout.strip() if r.returncode == 0 else ""


COMPARISON_ORDER = landing_gate().COMPARISON_ORDER


def comparison_plan(manifest: Path, ffprobe: str, fps: int) -> list[dict]:
    """Validate paired, contiguous step intervals before rendering anything; stable category order."""
    data = json.loads(manifest.read_text())
    scenarios = data["scenarios"]
    if not scenarios:
        die("comparison needs at least one scenario")
    names = set()
    for scene in scenarios:
        if scene["kind"] not in COMPARISON_ORDER or scene["name"] in names:
            die("comparison categories are CHANGED, AFFECTED, UNCHANGED; scenario names must be unique")
        names.add(scene["name"])
        for key in ("name", "expected", "observed"):
            if not isinstance(scene[key], str) or not scene[key].strip() or "\n" in scene[key]:
                die(f"comparison {key} needs one nonempty line")
        if scene["verdict"] not in ("PASS", "BLOCKED"):
            die("comparison verdict must be PASS or BLOCKED, never an inferred success")
        sizes = []
        for side in ("before", "after"):
            path = (manifest.parent / scene[side]).resolve()
            scene[side] = str(path)
            sizes.append(probe(ffprobe, str(path)))
        if sizes[0][:2] != sizes[1][:2]:
            die(f"{scene['name']}: before/after viewport dimensions differ")
        if scene.get("before_blank") and len(str(scene["before_blank"]).split()) < 3:
            die("before_blank needs the three-word-or-longer reason for the blank-screen fix")
        scene["sizes"] = sizes
        scene["runtime_paths"] = scene.get("runtime_paths", data.get("runtime_paths", ["."]))
        if not scene.get("steps"):
            die("comparison needs paired step intervals, including arrival and final outcome")
        ends = [0.0, 0.0]
        for step in scene["steps"]:
            if not isinstance(step["caption"], str) or not step["caption"].strip() or "\n" in step["caption"]:
                die("each comparison step needs a one-line caption")
            if step.get("app_wait") and len(str(step["app_wait"]).split()) < 3:
                die("app_wait needs three words or more: what the app was doing")
            for i, side in enumerate(("before", "after")):
                start, end = step[side]
                if not all(math.isfinite(v) for v in (start, end)) or abs(start - ends[i]) > .001 or end <= start:
                    die("comparison step intervals must be finite, positive and contiguous from zero; no hidden cuts")
                if end > sizes[i][2] + 1 / fps:
                    die("comparison step interval exceeds its raw clip")
                ends[i] = end
            step["duration"] = math.ceil(max(step[s][1] - step[s][0] for s in ("before", "after")) * fps) / fps
        if any(abs(end - size[2]) > 1 / fps for end, size in zip(ends, sizes)):
            die("comparison steps must cover each whole raw clip through its outcome")
        scene["duration"] = sum(s["duration"] for s in scene["steps"])
    return sorted(scenarios, key=lambda s: COMPARISON_ORDER.index(s["kind"]))


def comparison_text(draw, text: str, y: int, width: int, size: int = TITLE_PX) -> None:
    f = fitted(draw, text, size, width - 2 * PAD_X)
    if draw.textlength(text, font=f) > width - 2 * PAD_X:
        die("comparison label is too long to remain readable; shorten it")
    draw.text((PAD_X, y), text, font=f, fill=TEXT_RGB)


def script_stills(ffmpeg: str, path: str, duration: float) -> list[tuple[float, float]]:
    """Stills over MAX_STILL_S in which nothing moves at all. freezedetect averages the whole frame, so it calls a small
    spinner or a small outcome still; the sharpest pixel change of each fifth of a second splits its stretches there."""
    waits = stills(ffmpeg, path, MAX_STILL_S, duration)
    if not waits:
        return []
    r = subprocess.run([ffmpeg, "-v", "error", "-threads", "2", "-i", path, "-vf", "fps=5,tblend=all_mode=difference,"
                        "signalstats,metadata=print:key=lavfi.signalstats.YMAX:file=-", "-an", "-f", "null", "-"],
                       capture_output=True, text=True)
    if r.returncode != 0:
        die(f"reading small changes failed on {path}: {r.stderr.strip()[-300:]}")
    moves = [float(t) for t, peak in re.findall(r"pts_time:([\d.]+)\s+lavfi\.signalstats\.YMAX=([\d.]+)", r.stdout)
             if float(peak) > SMALL_CHANGE]
    found = []
    for start, length in waits:
        cuts = [start, *(t for t in moves if start < t < start + length), start + length]
        found += [(a, b - a) for a, b in zip(cuts, cuts[1:]) if b - a > MAX_STILL_S]
    return found


def still_gate(scene: dict, side: str, waits: list[tuple[float, float]], duration: float) -> None:
    """Refuse a pause the script made. The step's app_wait names a wait of the app; at the end only BEFORE may have one."""
    for start, length in waits:
        end = start + length
        step = max(scene["steps"], key=lambda s: min(end, s[side][1]) - max(start, s[side][0]))
        at_end = end >= duration - 0.15
        if step.get("app_wait") and not (at_end and side == "after"):
            continue
        if at_end:
            die(f"{scene['name']}: {side} ends on a still of {length:.1f} s, more than {MAX_STILL_S:g}: stop the recording 1 s "
                "after the outcome and take it again")
        die(f"{scene['name']}: {side} stands still for {length:.1f} s in step '{step['caption']}': take it again without the "
            "script's pause, or give that step an app_wait reason when the app itself is waiting")


def held_note(step: dict, side: str) -> str:
    """The held side's own time, so a faster side never looks as slow as the other one; '' when it is not held."""
    real = step[side][1] - step[side][0]
    held = step["duration"] - real
    return f"{real:.1f} s real, then held {held:.1f} s" if held >= HELD_SHOWN_S else ""


def capture_provenance(repo: str, capture: str, target: str, paths: list[str]) -> dict:
    """Keep the actual capture revision; prove reuse with Git, never substitute the review head label."""
    source = _git(repo, "rev-parse", "--verify", "--quiet", str(capture) + "^{commit}")
    if not source:
        die("each scenario needs actual before_sha and after_sha capture commits")
    if not isinstance(paths, list) or not paths or any(
        not isinstance(p, str) or not p or p.startswith(("/", ":", "-")) or ".." in Path(p).parts for p in paths
    ):
        die("runtime_paths must be nonempty repository-relative paths without Git pathspec magic")
    for path in paths:
        if not _git(repo, "ls-files", "--", path):
            die(f"runtime path has no tracked files: {path}")
    result = subprocess.run(["git", "-C", repo, "diff", "--no-renames", "--name-only", source, target, "--", *paths],
                            capture_output=True, text=True, timeout=30)
    if result.returncode:
        die("cannot prove runtime equivalence: git diff failed")
    changed = result.stdout.splitlines()
    tests = re.compile(r"(?:^|/)(?:__tests__|tests?)/|(?:^|/)[^/]+\.(?:test|spec)\.[^/]+$")
    if source != target and any(not tests.search(p) for p in changed):
        die("runtime changed since capture; re-record only the affected takes, preserving the others")
    return dict(capture_sha=source, target_sha=target, runtime_paths=paths, changed_files=changed,
                reuse="fresh" if source == target else "test files only" if changed else "runtime tree identical")


def cmd_compare(args) -> int:
    """One PR review: align every step, stack bands above UI, then concatenate in review order."""
    ffmpeg, ffprobe = need("ffmpeg"), need("ffprobe")
    problem, record = before_source(args.repo, args.base, args.remote, args.before_sha, args.evidence_base)
    if problem:
        die(problem)
    if _git(args.repo, "status", "--porcelain", "--untracked-files=no"):
        die("comparison needs a clean tracked head; commit capture-source changes first")
    scenes = comparison_plan(Path(args.manifest).resolve(), ffprobe, args.fps)
    for scene in scenes:
        for side, target in (("before", record["before_sha"]), ("after", record["after_head"])):
            proof = capture_provenance(args.repo, scene[side + "_sha"], target, scene["runtime_paths"])
            if side == "before" and not _ancestor(args.repo, proof["capture_sha"], record["base"]):
                die("BEFORE capture must come from the base branch, never a PR commit")
            scene[side + "_source"] = proof
            length = scene["sizes"][side == "after"][2]
            still_gate(scene, side, script_stills(ffmpeg, scene[side], length), length)
    total = args.title_seconds + sum(s["duration"] for s in scenes)
    if total > args.max_seconds:
        die(f"comparison is {total:.1f}s, exceeds --max-seconds {args.max_seconds}; keep coverage and declare a larger budget")
    width, band_h = even(args.width), BAND_SIDE_H
    height = max(even(s["sizes"][0][1] * width / s["sizes"][0][0]) for s in scenes)
    canvas = (2 * width + SIDE_GAP, height + band_h)
    if 150 + 48 * len(scenes) > canvas[1]:
        die("title-card scenario list would clip; increase --width")
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    def encode(inputs, filters, target, duration):
        encode_media([ffmpeg, "-y", "-v", "error", *inputs,
                      "-filter_complex", filters, "-map", "[out]", "-an", "-t", f"{duration:.6f}",
                      "-c:v", "libx264", "-preset", args.preset, "-crf", "23", "-pix_fmt", "yuv420p",
                      "-movflags", "+faststart", str(target)], duration, "comparison segment")
    chapters, cursor = [], args.title_seconds
    with tempfile.TemporaryDirectory(prefix="pr-comparison-") as tmpdir:
        tmp = Path(tmpdir)
        title = Image.new("RGB", canvas, RUN_RGB)
        d = ImageDraw.Draw(title)
        comparison_text(d, "Before / After review", 20, canvas[0])
        comparison_text(d, f"BASE {record['before_sha'][:12]}   |   HEAD {record['after_head'][:12]}", 82, canvas[0], SUB_PX)
        for n, scene in enumerate(scenes):
            comparison_text(d, f"{scene['kind']}  {scene['name']}", 150 + n * 48, canvas[0], SUB_PX)
        title.save(tmp / "title.png")
        segments = [tmp / "title.mp4"]
        encode(["-loop", "1", "-framerate", str(args.fps), "-i", str(tmp / "title.png")],
               f"[0:v]fps={args.fps},setsar=1,format=yuv420p[out]", segments[0], args.title_seconds)
        for scene in scenes:
            taps = []
            for i, side in enumerate(("before", "after")):
                w, h, duration = scene["sizes"][i]
                blank_gate(ffmpeg, scene[side], w, h, duration,
                           scene.get("before_blank", "") if i == 0 else "")
                tapfile = scene.get(side + "_taps")
                if not tapfile and not scene.get("no_taps", "").strip():
                    die("comparison needs before_taps/after_taps files or a no_taps reason")
                taps.append(load_taps(str(Path(args.manifest).resolve().parent / tapfile), duration) if tapfile else [])
            chapters.append(dict(name=scene["name"], kind=scene["kind"], start=cursor,
                                 end=cursor + scene["duration"], expected=scene["expected"],
                                 observed=scene["observed"], verdict=scene["verdict"],
                                 before_source=scene["before_source"], after_source=scene["after_source"],
                                 steps=[s["caption"] for s in scene["steps"]]))
            cursor += scene["duration"]
            for step in scene["steps"]:
                duration = step["duration"]
                inputs = ["-i", scene["before"], "-i", scene["after"]]
                for i, (side, colour) in enumerate((("before", BEFORE_RGB), ("after", AFTER_RGB))):
                    label = Image.new("RGB", (width, band_h), colour)
                    d = ImageDraw.Draw(label)
                    comparison_text(d, f"{scene['kind']}  {scene['name']}", 16, width)
                    sha = scene[side + "_source"]["capture_sha"][:12]
                    comparison_text(d, f"{side.upper()} {sha} | {step['caption']}", 82, width, SUB_PX)
                    comparison_text(d, held_note(step, side), HELD_Y, width, SUB_PX)
                    path = tmp / f"band-{i}.png"
                    label.save(path)
                    inputs += ["-loop", "1", "-framerate", str(args.fps), "-i", str(path)]
                parts = []
                ring_count = 0
                ring = tmp / "ring.png"
                diameter = even(width * .11)
                tap_ring(diameter).save(ring)
                for i, side in enumerate(("before", "after")):
                    start, end = step[side]
                    w, h, _ = scene["sizes"][i]
                    parts.append(f"[{i}:v]trim=start={start}:end={end},setpts=PTS-STARTPTS,fps={args.fps},"
                                 f"scale={width}:{even(h * width / w)},setsar=1,"
                                 f"pad={width}:{height}:0:0:color=0x121212,"
                                 f"tpad=stop_mode=clone:stop_duration={duration},trim=duration={duration}[c{i}]")
                    local = [dict(t, t=t["t"] - start) for t in taps[i] if start <= t["t"] < end]
                    clip = f"c{i}"
                    if local:
                        ring_at = 4 + ring_count
                        ring_count += 1
                        inputs += ["-loop", "1", "-framerate", str(args.fps), "-i", str(ring)]
                        marks, clip = tap_overlays(local, width / w, diameter, clip, ring_at)
                        parts.append(marks)
                    parts.append(f"[{i+2}:v]setsar=1[b{i}]")
                    parts.append(f"[b{i}][{clip}]vstack=inputs=2[s{i}]")
                parts.extend([f"[s0]pad=iw+{SIDE_GAP}:ih:0:0:color=0x121212[left]",
                              "[left][s1]hstack=inputs=2,format=yuv420p[out]"])
                target = tmp / f"segment-{len(segments)}.mp4"
                encode(inputs, ";".join(parts), target, duration)
                segments.append(target)
        listing = tmp / "concat.txt"
        listing.write_text("".join(f"file '{p.name}'\n" for p in segments))
        meta = tmp / "chapters.txt"
        def escape(value):
            return re.sub(r"([\\=;#])", r"\\\1", value)
        metadata = ";FFMETADATA1\n"
        for c in [dict(start=0, end=args.title_seconds, kind="TITLE", name="Scenario index"), *chapters]:
            metadata += (f"[CHAPTER]\nTIMEBASE=1/1000\nSTART={round(c['start']*1000)}\n"
                         f"END={round(c['end']*1000)}\ntitle={escape(c['kind'] + ' ' + c['name'])}\n")
        meta.write_text(metadata)
        result = tmp / "comparison.mp4"
        encode_media([ffmpeg, "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", str(listing),
                      "-i", str(meta), "-map", "0:v:0", "-map_metadata", "1", "-map_chapters", "1",
                      "-c", "copy", "-movflags", "+faststart", str(result)], total, "comparison concat")
        if result.stat().st_size > args.max_mb * 1_000_000:
            die("comparison exceeds --max-mb; keep coverage and lower --width or use the verified repository upload limit")
        shutil.copyfile(result, out)
    record.update(sha256=hashlib.sha256(out.read_bytes()).hexdigest(), duration=total, chapters=chapters,
                  raw=[dict(name=s["name"], steps=s["steps"],
                            before_sha256=hashlib.sha256(Path(s["before"]).read_bytes()).hexdigest(),
                            after_sha256=hashlib.sha256(Path(s["after"]).read_bytes()).hexdigest()) for s in scenes],
                  playback="NOT VERIFIED: open the final uploaded player and record advancing currentTime")
    Path(str(out) + ".json").write_text(json.dumps(record, indent=2) + "\n")
    def cell(value):
        return str(value).replace("|", "\\|").replace("\n", " ")
    def timestamp(seconds):
        millis = round(seconds * 1000)
        return f"{millis // 60000:02}:{(millis % 60000) / 1000:06.3f}"
    md = [f"## Verification runs (head {record['after_head'][:12]})", "",
          "| Scenario | Kind | Steps | Expected | Observed | Verdict | Time | Before capture | After capture | Reuse |",
          "|---|---|---|---|---|---|---|---|---|---|"]
    for c in chapters:
        md.append("| " + " | ".join(map(cell, (c["name"], c["kind"], "; ".join(c["steps"]), c["expected"],
                                              c["observed"], c["verdict"], timestamp(c["start"]),
                                              c["before_source"]["capture_sha"][:12], c["after_source"]["capture_sha"][:12],
                                              c["before_source"]["reuse"] + "; " + c["after_source"]["reuse"]))) + " |")
    md += ["", "Playback: NOT VERIFIED", "", "Findings: fill from review", "Fixed during review: fill from review",
           "Not covered: fill from plan", "Sources: https://playwright.dev/docs/videos", "",
           "Optional comparison proof. Captions are in the label bars; verdicts above carry the decision.", "",
           "Viewports: " + ", ".join(dict.fromkeys(f"{s['sizes'][0][0]}x{s['sizes'][0][1]}" for s in scenes)), "",
           f"![]({out.name})", ""]
    out.with_suffix(".md").write_text("\n".join(md))
    print(f"{out} comparison duration={total:.2f}s; chapters/provenance: {out}.json; PR table: {out.with_suffix('.md')}")
    return 0


def _ancestor(repo: str, a: str, b: str) -> bool:
    return subprocess.run(["git", "-C", repo, "merge-base", "--is-ancestor", a, b], capture_output=True).returncode == 0


def before_source(repo: str, base: str, remote: str, sha: str, evidence_base: str = "") -> tuple:
    """(problem or "", provenance). The PR body's BEFORE shows the base, never an earlier head of this PR: the
    capture's source must be a commit on the base branch (the PR's original base, its merge-base, or a later base
    commit for production ahead). With evidence_base (the body's recorded marker) it must be exactly that commit,
    so BEFORE is shot once and reused (references/screenshot-review.md § BEFORE is the PR's original base)."""
    full = _git(repo, "rev-parse", "--verify", "--quiet", sha + "^{commit}")
    base_ref = next((r for r in (f"{remote}/{base}", base) if _git(repo, "rev-parse", "--verify", "--quiet", r)), "")
    head = _git(repo, "rev-parse", "HEAD")
    if not full:
        return f"--before-sha {sha} is not a commit in {repo}", {}
    if not base_ref or not head:
        return f"cannot read the base branch {base} or HEAD in {repo}", {}
    mb = _git(repo, "merge-base", base_ref, "HEAD")
    record = {"before_sha": full, "merge_base": mb, "base": base_ref, "after_head": head}
    if evidence_base:
        pinned = _git(repo, "rev-parse", "--verify", "--quiet", evidence_base + "^{commit}")
        record["evidence_base"] = pinned or evidence_base
        if full != pinned:
            return (f"BEFORE {full[:12]} is not the recorded evidence-base {evidence_base[:12]}; reuse the BEFORE shot "
                    "from the PR's original base, re-pin only when main changed the captured surface "
                    "(references/screenshot-review.md § BEFORE is the PR's original base)"), record
    if full == mb or _ancestor(repo, full, base_ref):
        return "", record
    if _ancestor(repo, full, "HEAD") and not _ancestor(repo, full, base_ref):
        return (f"BEFORE was captured from {full[:12]}, a PR commit; capture BEFORE from the base "
                f"({base_ref} at the merge-base {mb[:12]}), never an earlier head of this PR "
                "(references/screenshot-review.md § Refresh after the follow-up batch)"), record
    return f"BEFORE source {full[:12]} is not a commit on {base_ref}", record


def common(p) -> None:
    p.add_argument("--before", required=True)
    p.add_argument("--before-sha", required=True,
                   help="the commit the BEFORE capture was built from: the PR's merge-base with --base")
    p.add_argument("--evidence-base", default="",
                   help="the body's recorded evidence-base sha; --before-sha must equal it (pr-evidence.py evidence-base)")
    p.add_argument("--repo", default=".", help="the PR's checkout, where the merge-base is read")
    p.add_argument("--remote", default="origin")
    p.add_argument("--after", required=True)
    p.add_argument("--before-caption", required=True, help="one line: what happens on the base")
    p.add_argument("--after-caption", required=True, help="one line: the result on this PR")
    p.add_argument("--pr", required=True, help="PR number, without #")
    p.add_argument("--base", default="main", help="base branch named in the BEFORE band")
    p.add_argument("--context", default="", help="optional shared action, appended to both titles")
    p.add_argument("--layout", choices=("auto", "side", "stack"), default="auto")
    p.add_argument("--out", required=True)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="pr-evidence.py", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("shots", help="before/after screenshot pair -> one PNG")
    common(s)
    s.add_argument("--before-callout", action="append", default=[], metavar="x0,y0,x1,y1")
    s.add_argument("--after-callout", action="append", default=[], metavar="x0,y0,x1,y1")
    q = sub.add_parser("visible", help="before recording: is the change visible at the composed size? exit 1 if not")
    q.add_argument("--before", required=True)
    q.add_argument("--after", required=True)
    q.add_argument("--min-px", type=int, default=MIN_VISIBLE_PX)
    q.add_argument("--min-share", type=float, default=MIN_VISIBLE_SHARE)
    q.add_argument("--width", type=int, default=780, help="the side width the comparison video will use (compare --width)")
    q.set_defaults(fn=cmd_visible)
    v = sub.add_parser("video", help="before/after clips -> one side-by-side MP4")
    common(v)
    v.add_argument("--target", type=float, default=12.0, help="seconds each side plays before the hold (10-15)")
    v.add_argument("--hold", type=float, default=4.5, help="seconds the final state is held (4-5)")
    v.add_argument("--fps", type=int, default=30)
    v.add_argument("--preset", default="medium", help="libx264 preset")
    v.add_argument("--before-taps", help="JSON list of the BEFORE clip's touches: {t, x, y[, x2, y2]} in its raw seconds and pixels")
    v.add_argument("--after-taps", help="the same for the AFTER clip")
    v.add_argument("--no-taps", help="why these clips have no touch at all (the only way to omit the tap files)")
    v.add_argument("--before-blank", metavar="REASON",
                   help="the change removes a blank screen the BEFORE clip shows: report it, do not fail (3+ words)")
    w = sub.add_parser("run", help="one raw verification run -> MP4 with its scenario band above")
    w.add_argument("--clip", required=True, help="the raw continuous recording of the run")
    w.add_argument("--title", required=True, help="the scenario name")
    w.add_argument("--caption", required=True, help="one line: what the run shows, same text as in the PR")
    w.add_argument("--taps", help="JSON list of the driver's touches: {t, x, y[, x2, y2]} in the raw clip's seconds "
                   "and pixels; each draws a tap marker (a swipe also at its end)")
    w.add_argument("--no-taps", help="why this run has no touch at all (the only way to omit --taps)")
    w.add_argument("--still", type=float, default=2.0, help="report still stretches of at least this many seconds")
    w.add_argument("--fps", type=int, default=30)
    w.add_argument("--preset", default="medium", help="libx264 preset")
    w.add_argument("--out", required=True)
    z = sub.add_parser("size-images", help="uploaded Markdown images in a PR body -> sized <img> with escaped alt")
    z.add_argument("body", help="the saved PR body markdown, rewritten in place")
    z.add_argument("--width", type=int, choices=(300, 600, 800), default=600,
                   help="300 a single phone frame, 600 a phone pair (default), 800 desktop")
    z.add_argument("--desktop-width", type=int, choices=(300, 600, 800), default=800,
                   help="width for an image whose alt names Desktop")
    o = sub.add_parser("one-set", help="a PR body -> ONE current evidence set; our evidence comments folded in and deleted")
    o.add_argument("body", nargs="?", help="a saved PR body, rewritten in place (or --out)")
    o.add_argument("--new", help="the fresh evidence set (markdown): replaces every Screenshots/Verification runs section")
    o.add_argument("--head", help="keep the last section naming this sha (default: the last of each kind)")
    o.add_argument("--out", help="write here instead of rewriting BODY.md")
    o.add_argument("--repo", help="owner/name: fetch the live PR instead of a file")
    o.add_argument("--pr", help="PR number, with --repo")
    o.add_argument("--apply", action="store_true", help="with --repo: patch the body and delete our evidence comments")
    e = sub.add_parser("evidence-base", help="record the PR's original base once as the BEFORE pin (<!-- evidence-base -->)")
    e.add_argument("body", nargs="?", help="a saved PR body holding (or, with --repin, given) the marker")
    e.add_argument("--repo", help="owner/name: read the live PR and its first commit's parent")
    e.add_argument("--pr", help="PR number, with --repo")
    e.add_argument("--repin", help="move the marker to this base sha: only when main changed a captured surface")
    e.add_argument("--apply", action="store_true", help="with --repo: write the marker into the live body")
    c = sub.add_parser("compare", help="ordered step-aligned base/head clips -> ONE review MP4, chapters and verdict table")
    c.add_argument("--manifest", required=True)
    c.add_argument("--before-sha", required=True)
    c.add_argument("--evidence-base", default="", help="the body's recorded evidence-base; --before-sha must equal it")
    c.add_argument("--repo", default=".")
    c.add_argument("--base", default="main")
    c.add_argument("--remote", default="origin")
    c.add_argument("--width", type=int, default=780, help="each side's width; always left base / right head")
    c.add_argument("--fps", type=int, default=30)
    c.add_argument("--title-seconds", type=int, default=3)
    c.add_argument("--max-seconds", type=float, default=300, help="local review budget, not a GitHub duration limit")
    c.add_argument("--max-mb", type=float, default=9.5, help="decimal MB, below GitHub's free-plan 10 MB limit")
    c.add_argument("--preset", default="medium")
    c.add_argument("--out", required=True)
    args = ap.parse_args(argv)
    if args.cmd == "compare":
        if not (240 <= args.width <= 1920 and 1 <= args.fps <= 60 and 1 <= args.title_seconds <= 10
                and math.isfinite(args.max_seconds) and args.max_seconds > 0
                and math.isfinite(args.max_mb) and 0 < args.max_mb <= 100):
            die("comparison needs width 240-1920, fps 1-60, title 1-10s and positive finite duration/size budgets (max 100 MB)")
        try:
            return cmd_compare(args)
        except (KeyError, TypeError, ValueError, OSError) as exc:
            die(f"invalid comparison manifest or file: {exc}")
    if args.cmd == "size-images":
        return cmd_size_images(args)
    if args.cmd == "one-set":
        return cmd_one_set(args)
    if args.cmd == "evidence-base":
        return cmd_evidence_base(args)
    if args.cmd == "visible":
        return cmd_visible(args)
    if args.cmd == "video" and not (10 <= args.target <= 15 and 4 <= args.hold <= 5):
        die("--target must be 10-15 s and --hold 4-5 s")
    if args.cmd in ("shots", "video"):
        before, after = args.before_caption.strip(), args.after_caption.strip()
        if not before or not after:
            die("--before-caption and --after-caption each need one line: what happens on the base, "
                "then the result on this PR (references/tldr-report-formats.md § Before/after unit)")
        if before.casefold() == after.casefold():
            die("--before-caption and --after-caption are identical, so the pair shows no change; "
                "state what differs (references/tldr-report-formats.md § Before/after unit)")
        problem, record = before_source(args.repo, args.base, args.remote, args.before_sha, args.evidence_base)
        if problem:
            die(problem)
        code = cmd_shots(args) if args.cmd == "shots" else cmd_video(args)
        Path(str(args.out) + ".json").write_text(json.dumps(record, indent=2) + "\n")  # provenance of the pair
        return code
    if args.cmd == "run":
        if args.still <= 0:
            die("--still must be above 0 s")
        return cmd_run(args)
    return cmd_shots(args) if args.cmd == "shots" else cmd_video(args)


if __name__ == "__main__":
    sys.exit(main())
