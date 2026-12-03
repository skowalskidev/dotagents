#!/usr/bin/env python3
"""PR evidence template: one look for every before/after screenshot and video posted to a PR.

  pr-evidence.py shots --before B.png --after A.png --before-sha <merge-base> --before-caption TEXT --after-caption TEXT
                       --pr N [--base main] [--context TEXT] [--before-callout x0,y0,x1,y1 ...]
                       [--after-callout x0,y0,x1,y1 ...] [--layout auto|side|stack] --out OUT.png
  pr-evidence.py video --before B.mp4 --after A.mp4 --before-caption TEXT --after-caption TEXT
                       --pr N [--base main] [--context TEXT] [--target 12] [--hold 4.5]
                       [--layout auto|side|stack] [--fps 30] --out OUT.mp4
  pr-evidence.py run --clip RUN.webm --title SCENARIO --caption TEXT [--still 2] [--fps 30]
                       --out OUT.mp4
  pr-evidence.py size-images BODY.md [--width 300|600|800] [--desktop-width 800]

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
import importlib.util
import json
import re
import shutil
import subprocess
import sys
import tempfile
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
        r = subprocess.run(cmd, capture_output=True, text=True)
        if r.returncode != 0:
            die(f"ffmpeg failed:\n{r.stderr.strip()}")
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
        r = subprocess.run(cmd, capture_output=True, text=True)
        if r.returncode != 0:
            die(f"ffmpeg failed:\n{r.stderr.strip()}")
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
    gate = landing_gate()
    text = path.read_text()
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
        width = (args.desktop_width if wide else
                 gate.PHONE_PAIR_W if phone and gate.PAIR.search(alt) else gate.PHONE_W if phone else args.width)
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
    path.write_text(text)
    print(f"size-images: {sized} sized ({desktop} desktop at {args.desktop_width}, the rest at {args.width}), "
          f"{repaired} alt repaired, {local} local left for upload: {path}")
    return 0


def _git(repo: str, *args: str) -> str:
    r = subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True, timeout=30)
    return r.stdout.strip() if r.returncode == 0 else ""


def _ancestor(repo: str, a: str, b: str) -> bool:
    return subprocess.run(["git", "-C", repo, "merge-base", "--is-ancestor", a, b], capture_output=True).returncode == 0


def before_source(repo: str, base: str, remote: str, sha: str) -> tuple:
    """(problem or "", provenance). The PR body's BEFORE shows the base, never an earlier head of this PR: the
    capture's source must be the PR's merge-base with its base branch, or a later base commit (production ahead)."""
    full = _git(repo, "rev-parse", "--verify", "--quiet", sha + "^{commit}")
    base_ref = next((r for r in (f"{remote}/{base}", base) if _git(repo, "rev-parse", "--verify", "--quiet", r)), "")
    head = _git(repo, "rev-parse", "HEAD")
    if not full:
        return f"--before-sha {sha} is not a commit in {repo}", {}
    if not base_ref or not head:
        return f"cannot read the base branch {base} or HEAD in {repo}", {}
    mb = _git(repo, "merge-base", base_ref, "HEAD")
    record = {"before_sha": full, "merge_base": mb, "base": base_ref, "after_head": head}
    if full == mb or (_ancestor(repo, mb, full) and _ancestor(repo, full, base_ref)):
        return "", record
    if _ancestor(repo, full, "HEAD") and not _ancestor(repo, full, base_ref):
        return (f"BEFORE was captured from {full[:12]}, a PR commit; capture BEFORE from the base "
                f"({base_ref} at the merge-base {mb[:12]}), never an earlier head of this PR "
                "(references/screenshot-review.md § Refresh after the follow-up batch)"), record
    return f"BEFORE source {full[:12]} is not on {base_ref} at or after the merge-base {mb[:12]}", record


def common(p) -> None:
    p.add_argument("--before", required=True)
    p.add_argument("--before-sha", required=True,
                   help="the commit the BEFORE capture was built from: the PR's merge-base with --base")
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
    args = ap.parse_args(argv)
    if args.cmd == "size-images":
        return cmd_size_images(args)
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
        problem, record = before_source(args.repo, args.base, args.remote, args.before_sha)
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
