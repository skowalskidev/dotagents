#!/usr/bin/env python3
"""Offline regression tests for bin/pr-evidence.py: synthetic frames and clips, no network.

Asserts the template rules: layout dimensions, bands ABOVE frames (band colour in the band rows,
none of it in the frame rows below), outline-only callouts, video duration within the target plus
hold, both sides ending together, a verification run kept real time and uncut with its still
stretches reported, and the blank gate failing a blank screenshot, a blank stretch or a blank last
frame in any colour while letting a short transition through. Needs Pillow and ffmpeg, the engine's own dependencies.
"""
import importlib.util
import json
import os
import shutil
import re
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ENGINE = HERE / "pr-evidence.py"
FAILS: list[str] = []

try:
    from PIL import Image
except ImportError:
    sys.exit("pr-evidence.test: Pillow missing for " + sys.executable + " (brew install pillow)")

RED, GREEN, BG = (205, 45, 45), (25, 140, 70), (18, 18, 18)
RUN = (36, 52, 80)
CONTENT = (200, 200, 205)
MARK = (40, 80, 200)  # the top stripe of every synthetic frame; must stay visible under the band


def check(ok, msg):
    if not ok:
        FAILS.append(msg)


def near(px, rgb, tol=40):
    return all(abs(a - b) <= tol for a, b in zip(px[:3], rgb))


FIXTURE = {}  # the PR repo every shots/video call reads its merge-base from (set in main)


def with_source(args):
    """shots and video need the BEFORE capture's source commit; give the fixture's merge-base unless a test sets one."""
    if args and args[0] in ("shots", "video") and "--before-sha" not in args:
        return (*args, "--before-sha", FIXTURE["base"], "--repo", FIXTURE["repo"], "--base", "main")
    return args


def engine(*args):
    args = with_source(args)
    r = subprocess.run([sys.executable, str(ENGINE), *args], capture_output=True, text=True, timeout=300)
    check(r.returncode == 0, f"engine {args[0]} failed: {r.stdout}{r.stderr}")
    return r


def band_holds(img, x0, x1, y0, y1, colour):
    """True when most sampled band pixels are the band colour (text is white, so not all)."""
    hits = total = 0
    for y in range(y0 + 4, y1 - 4, 6):
        for x in range(x0 + 4, x1 - 4, 9):
            total += 1
            hits += near(img.getpixel((x, y)), colour)
    return total and hits / total > 0.5


def none_of(img, x0, x1, y0, y1, colour):
    return not any(near(img.getpixel((x, y)), colour, 25)
                   for y in range(y0, y1, 3) for x in range(x0, x1, 5))


def frame_png(path: Path, w: int, h: int):
    img = Image.new("RGB", (w, h), CONTENT)
    img.paste(MARK, (0, 0, w, 30))
    img.save(path)


def test_shots(tmp: Path):
    phone_b, phone_a = tmp / "pb.png", tmp / "pa.png"
    frame_png(phone_b, 390, 844)
    frame_png(phone_a, 390, 844)
    out = tmp / "phone.png"
    engine("shots", "--before", str(phone_b), "--after", str(phone_a), "--pr", "123",
           "--before-caption", "Asks instead of searching", "--after-caption", "Shows the result",
           "--before-callout", "20,600,370,800", "--after-callout", "20,600,370,800", "--out", str(out))
    if not out.is_file():
        return check(False, "shots phone output missing")
    img = Image.open(out).convert("RGB")
    check(img.size == (780 * 2 + 40, 150 + 1688), f"phone layout size {img.size}")
    check(band_holds(img, 0, 780, 0, 150, RED), "BEFORE band is not red above the left frame")
    check(band_holds(img, 820, 1600, 0, 150, GREEN), "AFTER band is not green above the right frame")
    check(near(img.getpixel((800, 75)), BG, 3), "40 px gap between phone frames is not background")
    check(none_of(img, 0, 780, 150, 1100, RED) and none_of(img, 820, 1600, 150, 1100, GREEN),
          "band colour found in the frame rows below the band (caption overlaid on the UI)")
    check(near(img.getpixel((390, 150 + 20)), MARK, 20) and near(img.getpixel((1210, 150 + 20)), MARK, 20),
          "the frame's top rows are hidden: the band must sit above the frame, not over it")
    # Callout: outline on the frame, interior untouched (outline only, never covering the change).
    check(near(img.getpixel((400, 150 + 1200 + 2)), RED, 30), "before callout outline missing")
    check(near(img.getpixel((390, 150 + 1400)), CONTENT, 3), "before callout covers the change")
    check(near(img.getpixel((820 + 400, 150 + 1200 + 2)), GREEN, 30), "after callout outline missing")

    desk_b, desk_a = tmp / "db.png", tmp / "da.png"
    frame_png(desk_b, 1440, 900)
    frame_png(desk_a, 1440, 900)
    out = tmp / "desktop.png"
    engine("shots", "--before", str(desk_b), "--after", str(desk_a), "--pr", "123",
           "--context", "opened a saved link", "--before-caption", "Lands on the wrong item",
           "--after-caption", "Stays on the linked item", "--out", str(out))
    if not out.is_file():
        return check(False, "shots desktop output missing")
    img = Image.open(out).convert("RGB")
    check(img.size == (1280, 130 + 800 + 30 + 130 + 800), f"desktop stacked size {img.size}")
    check(band_holds(img, 0, 1280, 0, 130, RED), "BEFORE band not above the first desktop frame")
    check(band_holds(img, 0, 1280, 960, 1090, GREEN), "AFTER band not above the second desktop frame")
    check(near(img.getpixel((640, 945)), BG, 3), "30 px gap between stacked frames is not background")
    check(none_of(img, 0, 1280, 130, 930, RED) and none_of(img, 0, 1280, 1090, 1890, GREEN),
          "band colour found inside a desktop frame")
    check(near(img.getpixel((640, 130 + 10)), MARK, 20) and near(img.getpixel((640, 1090 + 10)), MARK, 20),
          "a desktop frame's top rows are hidden under its band")


def clip(path: Path, size: str, seconds: int):
    # A grey frame with a moving square, so the clip has motion; no drawtext needed.
    src = f"color=c=0xc8c8cd:s={size}:d={seconds}:r=10"
    move = ("drawbox=x=0:y=0:w=iw:h=30:color=0x2850c8:t=fill,"
            "drawbox=x='mod(t*40,200)':y=60:w=60:h=60:color=0x806040:t=fill")
    r = subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", src, "-vf", move,
                        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(path)],
                       capture_output=True, text=True)
    check(r.returncode == 0, f"could not synthesize {path.name}: {r.stderr}")


def probe(path: Path):
    r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                        "stream=width,height,codec_name,pix_fmt:format=duration", "-of", "json", str(path)],
                       capture_output=True, text=True)
    data = json.loads(r.stdout)
    s = data["streams"][0]
    return s["width"], s["height"], s["codec_name"], s["pix_fmt"], float(data["format"]["duration"])


def frame_at(video: Path, t: float, png: Path):
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-ss", f"{t:.2f}", "-i", str(video),
                    "-frames:v", "1", str(png)], capture_output=True, check=True)
    return Image.open(png).convert("RGB")


def test_video(tmp: Path):
    long_b, short_a = tmp / "vb.mp4", tmp / "va.mp4"
    clip(long_b, "390x844", 20)  # 20 s at target 10 -> 2x speed
    clip(short_a, "390x844", 6)  # shorter side holds its last frame
    out = tmp / "phone.mp4"
    engine("video", "--before", str(long_b), "--after", str(short_a), "--pr", "123", "--no-taps", "fixture",
           "--before-caption", "Waits on a spinner", "--after-caption", "Result appears",
           "--target", "10", "--hold", "4", "--fps", "10", "--preset", "ultrafast", "--out", str(out))
    if not out.is_file():
        return check(False, "video phone output missing")
    w, h, codec, pix, dur = probe(out)
    check((w, h) == (1600, 150 + 1688), f"video phone layout {w}x{h}")
    check(codec == "h264" and pix == "yuv420p", f"video codec {codec}/{pix}, want h264/yuv420p")
    check(13.5 <= dur <= 14.5, f"video duration {dur:.2f}s, want 10 s sped-up play + 4 s hold")
    data = out.read_bytes()
    check(0 <= data.find(b"moov") < data.find(b"mdat"), "moov atom not before mdat (+faststart missing)")
    last = frame_at(out, dur - 0.3, tmp / "last.png")
    check(band_holds(last, 0, 780, 0, 150, RED) and band_holds(last, 820, 1600, 0, 150, GREEN),
          "video bands missing above the clips")
    check(none_of(last, 0, 780, 150, 1000, RED) and none_of(last, 820, 1600, 150, 1000, GREEN),
          "video band colour inside a clip (caption overlaid)")
    check(near(last.getpixel((390, 150 + 20)), MARK, 30) and near(last.getpixel((1210, 150 + 20)), MARK, 30),
          "a clip's top rows are hidden: the band must be stacked above the clip")
    # Both sides end together: at the last frame each side still shows its clip, not padding.
    check(near(last.getpixel((390, 1500)), CONTENT, 20) and near(last.getpixel((1210, 1500)), CONTENT, 20),
          "a side ended early (shows background at the final frame)")

    desk_b, desk_a = tmp / "db.mp4", tmp / "da.mp4"
    clip(desk_b, "1280x720", 12)
    clip(desk_a, "1280x720", 12)
    out = tmp / "desktop.mp4"
    engine("video", "--before", str(desk_b), "--after", str(desk_a), "--pr", "123", "--no-taps", "fixture",
           "--before-caption", "Opens the wrong item", "--after-caption", "Opens the linked item",
           "--target", "10", "--hold", "4", "--fps", "10", "--preset", "ultrafast", "--out", str(out))
    if not out.is_file():
        return check(False, "video desktop output missing")
    w, h, _, _, dur = probe(out)
    check((w, h) == (1280, 130 + 720 + 30 + 130 + 720), f"video desktop layout {w}x{h}")
    check(13.5 <= dur <= 14.5, f"desktop video duration {dur:.2f}s")


def test_compare(tmp: Path):
    """Real encoded synthetic pairs catch missing title/bars, left/right swaps, order and time drift."""
    repo = Path(FIXTURE["repo"])
    (repo / "tests").mkdir()
    (repo / "tests" / "capture.test.py").write_text("# test-only follow-up\n")
    subprocess.run(["git", "-C", str(repo), "add", "--", "tests/capture.test.py"], check=True, capture_output=True)
    msg = tmp / "test-followup-message.txt"
    msg.write_text("test-only follow-up\n")
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-F", str(msg)],
                   check=True, capture_output=True)
    target_head = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
    before, after = tmp / "compare-b.mp4", tmp / "compare-a.mp4"
    clip(before, "240x360", 1)
    blanking_clip(after, "240x360", 1.5, "0xd0ead0", 10, 11)
    manifest, out = tmp / "scenarios.json", tmp / "review.mp4"
    scenes = [dict(name=kind.title(), kind=kind, before=before.name, after=after.name,
                   expected="Result visible", observed="Result visible", verdict="PASS", no_taps="static fixture",
                   steps=[dict(caption="Open", before=[0, .5], after=[0, .5]),
                          dict(caption="Result", before=[.5, 1], after=[.5, 1.5])])
              for kind in ("UNCHANGED", "CHANGED", "AFFECTED")]
    for scene in scenes:
        scene.update(before_sha=FIXTURE["base"], after_sha=FIXTURE["pr_commit"])
    taps = tmp / "compare-taps.json"
    taps.write_text(json.dumps([dict(t=.15, x=120, y=100), dict(t=.7, x=120, y=100)]))
    scenes[1].pop("no_taps")
    scenes[1].update(before_taps=taps.name, after_taps=taps.name)
    manifest.write_text(json.dumps(dict(scenarios=scenes)))
    args = ("compare", "--manifest", str(manifest), "--before-sha", FIXTURE["base"],
            "--repo", FIXTURE["repo"], "--width", "480", "--fps", "10", "--preset", "ultrafast", "--out", str(out))
    result = engine(*args)
    if result.returncode:
        return
    w, h, codec, pix, duration = probe(out)
    check((w, h) == (1000, 870) and codec == "h264" and pix == "yuv420p", "comparison canvas/codec changed")
    check(abs(duration - 7.5) < .2, f"step-aligned comparison duration {duration}, wanted 7.5")
    receipt = json.loads(Path(str(out) + ".json").read_text())
    check([c["kind"] for c in receipt["chapters"]] == ["CHANGED", "AFFECTED", "UNCHANGED"], "comparison order wrong")
    check([c["start"] for c in receipt["chapters"]] == [3, 4.5, 6], "comparison chapter starts drifted")
    check(receipt["before_sha"] == FIXTURE["base"] and receipt["after_head"] == target_head, "comparison target shas wrong")
    check(all(c["after_source"]["capture_sha"] == FIXTURE["pr_commit"] and c["after_source"]["reuse"] == "test files only"
              for c in receipt["chapters"]), "reused capture was relabelled as the new head")
    first = frame_at(out, .2, tmp / "compare-title.png")
    check(band_holds(first, 0, w, 0, h, RUN), "comparison opening title card missing")
    frame = frame_at(out, 3.2, tmp / "compare-step.png")
    check(band_holds(frame, 0, 480, 0, 150, RED) and band_holds(frame, 520, 1000, 0, 150, GREEN),
          "comparison label bars not above both clips")
    check(near(frame.getpixel((100, 160)), MARK) and near(frame.getpixel((620, 160)), MARK), "labels cover the UI")
    check(min(frame.getpixel((263, 350))[:3]) > 225 and min(frame.getpixel((783, 350))[:3]) > 225,
          "comparison tap rings missing from one or both sides")
    check(near(frame.getpixel((20, 400)), CONTENT, 8) and near(frame.getpixel((540, 400)), (208, 234, 208), 8),
          "comparison swapped or obscured base/head content")
    # "Result" lasts 0.5 s before and 1 s after: the held side prints its real time, the other side nothing.
    held = frame_at(out, 3.7, tmp / "compare-held.png")
    check(white_pixels(held, 0, 480, 120, 148) > 50, "the held side does not print its real time")
    check(white_pixels(held, 520, 1000, 120, 148) == 0 and white_pixels(frame, 0, 1000, 120, 148) == 0,
          "a side that is not held prints a hold")
    spec = importlib.util.spec_from_file_location("held_engine", ENGINE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    step = dict(before=[0, 12.7], after=[0, 7.7], duration=12.7)
    check(module.held_note(step, "after") == "7.7 s real, then held 5.0 s" and module.held_note(step, "before") == "",
          "the hold line has the wrong times or stands on the slower side")
    chapter_probe = subprocess.run(["ffprobe", "-v", "error", "-show_chapters", "-of", "json", str(out)],
                                   capture_output=True, text=True, check=True)
    chapters = json.loads(chapter_probe.stdout)["chapters"]
    check(len(chapters) == 4 and chapters[1]["tags"]["title"].startswith("CHANGED"), "MP4 chapters missing or unordered")
    text = out.with_suffix(".md").read_text()
    check("| Expected | Observed | Verdict | Time |" in text and "00:03" in text and "Playback: NOT VERIFIED" in text,
          "comparison written verdicts/index or honest playback placeholder missing")
    bad = json.loads(manifest.read_text())
    bad["scenarios"][0]["steps"][1]["before"][0] = .6
    manifest.write_text(json.dumps(bad))
    check("contiguous" in raw_engine(*args).stderr, "comparison concealed a gap between steps")
    manifest.write_text(json.dumps(dict(scenarios=scenes)))
    check("max-seconds" in raw_engine(*args, "--max-seconds", "4").stderr, "comparison duration budget did not fail")
    check("--max-mb" in raw_engine(*args, "--max-mb", ".0001").stderr, "comparison upload budget did not fail")


def test_compare_refuses_script_stills(tmp: Path):
    """A pause the script made fails the take; a wait of the app passes only when its step names it."""
    good, long_end, wait = tmp / "still-good.mp4", tmp / "still-end.mp4", tmp / "still-wait.mp4"
    outcome_clip(good, 1.5, .5)
    outcome_clip(long_end, 3.5, .5)       # 3 s hold after the outcome
    outcome_clip(wait, 4, .5, 3)          # 2.5 s still inside the take, then the outcome and 1 s
    quick = tmp / "still-quick.mp4"
    outcome_clip(quick, 3, 1.5)           # one small change halfway, which freezedetect calls one 3 s still
    ends = {good: 1.5, long_end: 3.5, wait: 4, quick: 3}

    def run(before, after, **last_step):
        scene = dict(name="Pay", kind="CHANGED", before=before.name, after=after.name, expected="Paid", observed="Paid",
                     verdict="PASS", no_taps="static fixture", before_sha=FIXTURE["base"], after_sha=FIXTURE["pr_commit"],
                     steps=[dict(caption="Open", before=[0, .4], after=[0, .4]),
                            dict(caption="Pay", before=[.4, ends[before]], after=[.4, ends[after]], **last_step)])
        manifest, out = tmp / "still.json", tmp / "still-review.mp4"
        out.unlink(missing_ok=True)
        manifest.write_text(json.dumps(dict(scenarios=[scene])))
        r = raw_engine("compare", "--manifest", str(manifest), "--before-sha", FIXTURE["base"], "--repo", FIXTURE["repo"],
                       "--width", "480", "--fps", "10", "--preset", "ultrafast", "--out", str(out))
        check(out.exists() == (r.returncode == 0), "a refused take still wrote a comparison")
        return r

    r = run(good, long_end)
    check(r.returncode and "after ends on a still" in r.stderr, f"a 3 s hold after the outcome passed: {r.stderr[-300:]}")
    r = run(good, long_end, app_wait="the payment page loads")
    check(r.returncode and "after ends on a still" in r.stderr, "app_wait excused the end of the AFTER take")
    r = run(good, wait)
    check(r.returncode and "Pay" in r.stderr and "app_wait" in r.stderr, f"an unnamed 2.5 s still passed: {r.stderr[-300:]}")
    r = run(good, wait, app_wait="loading")
    check(r.returncode and "three" in r.stderr, "a one-word app_wait was accepted")
    r = run(good, wait, app_wait="the payment page loads")
    check(r.returncode == 0, f"a named app wait was refused: {r.stderr[-300:]}")
    r = run(good, quick)
    check(r.returncode == 0, f"a small change halfway was read as one long pause: {r.stderr[-300:]}")
    r = run(long_end, good, app_wait="the old page never answers")
    check(r.returncode == 0, f"a BEFORE take that hangs at its end was refused: {r.stderr[-300:]}")


def test_capture_reuse(tmp: Path):
    """Actual Git tree proof distinguishes test-only and empty runtime drift from a changed app."""
    spec = importlib.util.spec_from_file_location("capture_engine", ENGINE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    repo, capture = FIXTURE["repo"], FIXTURE["pr_commit"]
    target = subprocess.run(["git", "-C", repo, "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
    proof = module.capture_provenance(repo, capture, target, ["app.txt"])
    check(proof["capture_sha"] == capture and proof["reuse"] == "runtime tree identical", "empty runtime proof relabelled capture")
    base_proof = module.capture_provenance(repo, FIXTURE["base"], target, ["app.txt"])
    check(base_proof["changed_files"] == [], "base drift with an unchanged app forced a retake")
    (Path(repo) / "app.txt").write_text("changed runtime\n")
    subprocess.run(["git", "-C", repo, "add", "--", "app.txt"], check=True, capture_output=True)
    msg = tmp / "runtime-message.txt"
    msg.write_text("runtime change\n")
    subprocess.run(["git", "-C", repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-F", str(msg)],
                   check=True, capture_output=True)
    target = subprocess.run(["git", "-C", repo, "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
    for source, destination, paths, label in ((capture, target, ["app.txt"], "changed runtime"),
                                             (capture, target, ["missing"], "missing footprint"),
                                             (capture, target, [":(exclude)*"], "pathspec exclusion"),
                                             (capture, "bad-target", ["app.txt"], "failed git diff")):
        try:
            module.capture_provenance(repo, source, destination, paths)
        except SystemExit:
            pass
        else:
            check(False, "capture reuse accepted " + label)
    renamed_from = target
    subprocess.run(["git", "-C", repo, "mv", "app.txt", "tests/app.txt"], check=True, capture_output=True)
    msg.write_text("move runtime into tests\n")
    subprocess.run(["git", "-C", repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-F", str(msg)],
                   check=True, capture_output=True)
    renamed_to = subprocess.run(["git", "-C", repo, "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
    renamed_paths = subprocess.run(["git", "-C", repo, "-c", "diff.renames=true", "diff", "--name-only", renamed_from, renamed_to],
                                   capture_output=True, text=True, check=True).stdout.splitlines()
    check(renamed_paths == ["tests/app.txt"], "rename-detection control did not reproduce the hidden old runtime path")
    try:
        module.capture_provenance(repo, renamed_from, renamed_to, ["."])
    except SystemExit:
        pass
    else:
        check(False, "runtime removal hidden by a rename into tests was accepted")


def still_clip(path: Path):
    # 3 s motion, 5 s frozen (an app-caused wait), 3 s motion: 11 s, portrait. overlay evaluates x per
    # frame; a drawbox expression is evaluated once, so it cannot make motion.
    r = subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "color=c=0xc8c8cd:s=390x844:d=11:r=10",
                        "-f", "lavfi", "-i", "color=c=0x806040:s=60x60:d=11:r=10", "-filter_complex",
                        "[0:v]drawbox=x=0:y=0:w=iw:h=30:color=0x2850c8:t=fill[bg];"
                        "[bg][1:v]overlay=x='if(lt(t,3),t*40,if(lt(t,8),120,120+(t-8)*40))':y=60",
                        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(path)],
                       capture_output=True, text=True)
    check(r.returncode == 0, f"could not synthesize {path.name}: {r.stderr}")


def white_pixels(img, x0, x1, y0, y1):
    return sum(near(img.getpixel((x, y)), (255, 255, 255), 10)
               for y in range(y0, y1) for x in range(x0, x1, 2))


def test_run_band_look():
    """Simon's chosen look (navy #243450, white text) is part of the template: pin the constants."""
    spec = importlib.util.spec_from_file_location("pr_evidence_engine", ENGINE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    check(mod.RUN_RGB == (36, 52, 80), f"RUN_RGB is {mod.RUN_RGB}, Simon's template colour is (36, 52, 80)")
    check(mod.TEXT_RGB == (255, 255, 255), f"TEXT_RGB is {mod.TEXT_RGB}, the band text must be white")


def test_run(tmp: Path):
    raw = tmp / "run.mp4"
    still_clip(raw)
    out = tmp / "run-out.mp4"
    taps = tmp / "taps.json"
    taps.write_text(json.dumps([{"t": 1.0, "x": 100, "y": 400}, {"t": 5.0, "x": 195, "y": 600},
                                {"t": 9.0, "x": 100, "y": 300, "x2": 300, "y2": 300}]))
    r = engine("run", "--clip", str(raw), "--title", "Buy a plan", "--caption", "Opens the app, pays, lands on home",
               "--taps", str(taps), "--fps", "10", "--preset", "ultrafast", "--out", str(out))
    if not out.is_file():
        return check(False, "run output missing")
    w, h, codec, pix, dur = probe(out)
    check((w, h) == (780, 150 + 1688), f"run portrait layout {w}x{h}")
    check(codec == "h264" and pix == "yuv420p", f"run codec {codec}/{pix}, want h264/yuv420p")
    check(10.7 <= dur <= 11.3, f"run duration {dur:.2f}s, want the raw 11 s: no trim, speed-up or hold")
    first = frame_at(out, 0.2, tmp / "run-first.png")
    check(band_holds(first, 0, 780, 0, 150, RUN), "run band missing above the frame at the start")
    check(none_of(first, 0, 780, 150, 1000, RUN), "run band colour inside the frame (caption overlaid)")
    check(near(first.getpixel((774, 2)), RUN, 6), "run band corner is not exactly Simon's navy (36, 52, 80)")
    check(white_pixels(first, 0, 780, 0, 150) > 200, "run band has no white title/subtitle text")
    check(near(first.getpixel((390, 150 + 20)), MARK, 30), "run frame's top rows hidden under the band")
    mid = frame_at(out, 5.5, tmp / "run-mid.png")
    check(near(mid.getpixel((300, 150 + 180)), (128, 96, 64), 40),
          "the frozen stretch was cut: 5.5 s should still show the square parked at x=120")
    check("stills>=2s: 1" in r.stdout and "still 3." in r.stdout,
          f"run did not report the 5 s still stretch: {r.stdout}")
    # The tap at 5.0 s, raw (195, 600) -> output (390, 150 + 1200); the ring's white edge sits ~41 px out.
    tapped = frame_at(out, 5.2, tmp / "run-tap.png")
    check(min(tapped.getpixel((390 + 41, 1350))[:3]) > 225, "no tap marker where and when the touch landed")
    after = frame_at(out, 6.2, tmp / "run-after-tap.png")
    check(min(after.getpixel((390 + 41, 1350))[:3]) < 215, "the tap marker stayed past its fade")
    vtaps = raw_engine("video", "--before", str(raw), "--after", str(raw), "--pr", "9", "--before-caption", "a", "--after-caption", "b", "--before-taps", str(taps),
                       "--after-taps", str(taps), "--fps", "10", "--preset", "ultrafast", "--out", str(tmp / "ba-taps.mp4"))
    check(vtaps.returncode == 0, f"a before/after video with taps on both sides failed: {vtaps.stderr[-600:]}")
    bare = raw_engine("run", "--clip", str(raw), "--title", "t", "--caption", "c", "--fps", "10", "--preset", "ultrafast",
                  "--out", str(tmp / "bare.mp4"))
    check(bare.returncode != 0 and "--taps" in bare.stderr, "a run without --taps or --no-taps must be refused")


def blanking_clip(path: Path, size: str, seconds: float, colour: str, blank_from: float, blank_to: float):
    # Content (a blue top bar and a brown square) everywhere except [blank_from, blank_to), where the frame
    # is one plain colour: the recorder's view of a page it lost.
    off = f"enable='not(between(t,{blank_from},{blank_to - 0.001}))'"
    r = subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", f"color=c={colour}:s={size}:d={seconds}:r=10",
                        "-vf", f"drawbox=x=0:y=0:w=iw:h=30:color=0x2850c8:t=fill:{off},"
                               f"drawbox=x=40:y=200:w=120:h=120:color=0x806040:t=fill:{off}",
                        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(path)],
                       capture_output=True, text=True)
    check(r.returncode == 0, f"could not synthesize {path.name}: {r.stderr}")


def outcome_clip(path: Path, seconds: float, *changes: float):
    """A still screen on which a small box appears at each time in `changes`: what a wait and its outcome look like."""
    boxes = "".join(f",drawbox=x={180 + 20 * n}:y=330:w=16:h=16:color=0x806040:t=fill:enable='gte(t,{at})'"
                    for n, at in enumerate(changes))
    r = subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", f"color=c=0xd0ead0:s=240x360:d={seconds}:r=10",
                        "-vf", "drawbox=x=0:y=0:w=iw:h=30:color=0x2850c8:t=fill,"
                               "drawbox=x=40:y=200:w=120:h=120:color=0x806040:t=fill" + boxes,
                        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(path)],
                       capture_output=True, text=True)
    check(r.returncode == 0, f"could not synthesize {path.name}: {r.stderr}")


def raw_engine(*args):
    return subprocess.run([sys.executable, str(ENGINE), *with_source(args)], capture_output=True, text=True, timeout=300)


def make_repo(root: Path) -> None:
    """main with one commit (the merge-base), then a PR branch with one commit checked out."""
    run = lambda *a: subprocess.run(["git", "-C", str(root), *a], check=True, capture_output=True)
    root.mkdir()
    run("init", "-q", "-b", "main")
    (root / "app.txt").write_text("stable runtime\n")
    run("add", "--", "app.txt")
    run("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "base")
    run("checkout", "-q", "-b", "pr")
    run("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "first follow-up")
    get = lambda ref: subprocess.run(["git", "-C", str(root), "rev-parse", ref], capture_output=True, text=True).stdout.strip()
    FIXTURE.update(repo=str(root), base=get("main"), pr_commit=get("pr"))


def test_before_comes_from_the_base(tmp: Path):
    """The PR body's BEFORE is the base at the merge-base, never an earlier head of this PR (the fix for a PR whose
    screenshots showed the previous follow-up as BEFORE instead of main)."""
    b, a = tmp / "src-b.png", tmp / "src-a.png"
    frame_png(b, 390, 844)
    frame_png(a, 390, 844)
    common = ("shots", "--before", str(b), "--after", str(a), "--pr", "7", "--before-caption", "the old card",
              "--after-caption", "the new card")
    out = tmp / "pair.png"
    ok = raw_engine(*common, "--out", str(out))
    check(ok.returncode == 0, f"a BEFORE from the merge-base was refused: {ok.stderr}")
    record = json.loads(Path(str(out) + ".json").read_text()) if Path(str(out) + ".json").exists() else {}
    check(record.get("before_sha") == FIXTURE["base"] == record.get("merge_base"), f"provenance {record}")
    bad = raw_engine(*common, "--before-sha", FIXTURE["pr_commit"], "--repo", FIXTURE["repo"], "--base", "main",
                     "--out", str(tmp / "bad.png"))
    check(bad.returncode != 0 and "a PR commit" in bad.stderr, f"a BEFORE from a PR commit passed: {bad.stderr}")
    check(not (tmp / "bad.png").exists(), "a refused pair was still written")


def test_blank_gate(tmp: Path):
    spec = importlib.util.spec_from_file_location("pr_evidence_engine", ENGINE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    vc = (HERE / "visual-check.py").read_text()
    min_ink, delta = getattr(mod, "MIN_INK", None), getattr(mod, "INK_DELTA", None)
    check(f'"--min-ink", type=float, default={min_ink}' in vc,
          f"pr-evidence MIN_INK {min_ink} differs from visual-check.py --min-ink: one blank threshold")
    check(delta == 8 and "by more than 8 on any channel" in vc, "ink pixel delta differs from visual-check.py")

    good = tmp / "bg-good.mp4"
    blanking_clip(good, "390x844", 9, "0xc8c8cd", 99, 100)
    # The incident: the page leaves for a hosted checkout and the AFTER clip ends on 5.5 s of light grey.
    grey_end = tmp / "bg-grey-end.mp4"
    blanking_clip(grey_end, "390x844", 9.5, "0xd0d0d4", 4, 99)
    out = tmp / "bg-grey-end-out.mp4"
    r = raw_engine("video", "--before", str(good), "--after", str(grey_end), "--pr", "1", "--no-taps", "fixture",
                   "--before-caption", "a", "--after-caption", "b", "--target", "10", "--hold", "4",
                   "--fps", "10", "--preset", "ultrafast", "--out", str(out))
    check(r.returncode != 0 and "the last frame is blank" in r.stderr and "blank 4." in r.stderr
          and "hosted checkout" in r.stderr, f"a clip ending on light grey passed the blank gate: {r.stdout}{r.stderr}")
    check(not out.exists(), "the blank gate wrote an output for a failing clip; it must fail before composing")

    # A change that removes a blank screen: the BEFORE clip shows it, with a stated reason only.
    blank_start = tmp / "bg-blank-start.mp4"
    blanking_clip(blank_start, "390x844", 9, "0xfafafa", 0, 0.6)
    video = lambda before, after, *extra: raw_engine(  # noqa: E731
        "video", "--before", str(before), "--after", str(after), "--pr", "1", "--no-taps", "fixture", "--before-caption", "a",
        "--after-caption", "b", "--target", "10", "--hold", "4", "--fps", "10", "--preset", "ultrafast",
        "--out", str(tmp / "bg-expected-out.mp4"), *extra)
    r = video(blank_start, good, "--before-blank", "the loader's bare half second this change removes")
    check(r.returncode == 0 and "blank as expected" in r.stderr and "blank 0.0" in r.stderr,
          f"a stated BEFORE blank failed the gate: {r.stderr}")
    r = video(blank_start, good)
    check(r.returncode != 0 and "blank 0.0" in r.stderr, f"an unstated BEFORE blank passed: {r.stderr}")
    r = video(blank_start, good, "--before-blank", "blank")
    check(r.returncode != 0 and "3 or more words" in r.stderr, f"a one-word reason passed: {r.stderr}")
    r = video(good, blank_start, "--before-blank", "the loader's bare half second this change removes")
    check(r.returncode != 0 and "blank 0.0" in r.stderr, f"an AFTER blank passed with --before-blank: {r.stderr}")

    for colour, name in (("0xffffff", "white"), ("0x000000", "black")):
        mid = tmp / f"bg-{name}-mid.mp4"
        blanking_clip(mid, "390x844", 9, colour, 3, 4.5)
        r = raw_engine("run", "--clip", str(mid), "--title", "t", "--caption", "c", "--no-taps", "fixture", "--fps", "10",
                       "--preset", "ultrafast", "--out", str(tmp / f"bg-{name}-out.mp4"))
        check(r.returncode != 0 and "blank 3." in r.stderr and "last frame" not in r.stderr,
              f"a 1.5 s {name} blank stretch mid-run passed the blank gate: {r.stdout}{r.stderr}")

    flash = tmp / "bg-flash.mp4"
    blanking_clip(flash, "390x844", 9, "0xffffff", 3, 3.3)
    r = raw_engine("run", "--clip", str(flash), "--title", "t", "--caption", "c", "--no-taps", "fixture", "--fps", "10",
                   "--preset", "ultrafast", "--out", str(tmp / "bg-flash-out.mp4"))
    check(r.returncode == 0, f"a 0.3 s transition flash failed the blank gate: {r.stderr}")

    blank_png, ok_png = tmp / "blank.png", tmp / "ok.png"
    Image.new("RGB", (390, 844), (240, 240, 244)).save(blank_png)
    frame_png(ok_png, 390, 844)
    r = raw_engine("shots", "--before", str(ok_png), "--after", str(blank_png), "--pr", "1",
                   "--before-caption", "a", "--after-caption", "b", "--out", str(tmp / "blank-out.png"))
    check(r.returncode != 0 and "is blank" in r.stderr, f"a blank screenshot passed: {r.stderr}")


def test_fails_fast(tmp: Path):
    r = raw_engine("shots", "--before", str(tmp / "nope.png"), "--after", str(tmp / "nope.png"), "--pr", "1",
                   "--before-caption", "a", "--after-caption", "b", "--out", str(tmp / "x.png"))
    check(r.returncode != 0 and "missing input image" in r.stderr, "missing input did not fail loudly")
    ok = tmp / "caption-ok.png"
    frame_png(ok, 390, 844)
    for before, after, needle in (("  ", "b", "each need one line"), ("Same", "same", "are identical")):
        r = raw_engine("shots", "--before", str(ok), "--after", str(ok), "--pr", "1", "--before-caption", before,
                       "--after-caption", after, "--out", str(tmp / "caption-out.png"))
        check(r.returncode != 0 and needle in r.stderr, f"caption {before!r}/{after!r} passed: {r.stderr}")
    check("drawtext" not in ENGINE.read_text().split('"""', 2)[2],
          "engine uses drawtext; it must render text with Pillow")


def test_size_images(tmp: Path):
    """size-images escapes a quote in an alt (2 of 17 PR images once rendered as text for want of it), sizes
    by frame type, and leaves videos, local paths and code alone; the landing gate then counts every image."""
    A = "https://github.com/user-attachments/assets/"
    body = tmp / "body.md"
    body.write_text(
        f'![Decline "No thanks, use the free plan" before and after]({A}aaa)\n\n'
        f"![Settings desktop before and after]({A}bbb)\n\n"
        f"![]({A}vid)\n\n"
        f'<img src="{A}ccc" width="600" alt="Step "Add your cards" before and after">\n\n'
        "![local](shots/x.png) `![code](https://h/c)`\n```\n![fenced](https://h/f)\n```\n")
    r = engine("size-images", str(body), "--width", "600")
    out = body.read_text()
    check("2 sized" in r.stdout and "1 alt repaired" in r.stdout and "1 local left" in r.stdout,
          f"size-images summary wrong: {r.stdout}")
    check(f'<img src="{A}aaa" width="600" alt="Decline &quot;No thanks, use the free plan&quot; before and after">'
          in out, f"a quote in an alt was not escaped: {out}")
    check(f'<img src="{A}bbb" width="800" alt="Settings desktop before and after">' in out,
          "a desktop image was not sized 800")
    check('alt="Step &quot;Add your cards&quot; before and after">' in out, "a written tag's raw quote was not repaired")
    check(f"![]({A}vid)" in out and "![local](shots/x.png)" in out and "`![code](https://h/c)`" in out
          and "![fenced](https://h/f)" in out, "size-images touched a video, a local path or code")
    for tag in re.findall(r"<img [^\n]*>", out):
        check(re.fullmatch(r'<img src="[^"]+" width="(300|600|800)" alt="[^"]*">', tag), f"malformed tag: {tag}")
    spec = importlib.util.spec_from_file_location("pr_landing_gate", HERE / "pr-landing-gate.py")
    gate = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gate)
    check(gate.posted_images(out) == 4, f"the gate counts {gate.posted_images(out)} posted images, want 4")
    bad = raw_engine("size-images", str(tmp / "missing.md"))
    check(bad.returncode != 0 and "no body file" in bad.stderr, "a missing body did not fail loudly")


def evidence_set(sha: str) -> str:
    return (f"<!-- sk:screenshot-changes -->\n<!-- evidence-refresh:7-{sha} -->\n## Verification runs (head {sha})\n\n"
            f"| Scenario | Verdict |\n|---|---|\n| Settings | PASS |\n\n"
            f"https://github.com/user-attachments/assets/{sha}-video\n\n"
            f"## Screenshots\n\nBEFORE is main, AFTER is head {sha}.\n\n<!-- point:settings -->\n### Settings, phone\n\n"
            f'<img src="https://github.com/user-attachments/assets/{sha}-shot" width="600" alt="Settings, phone">\n'
            f"<!-- /point:settings -->\n\n<!-- /sk:screenshot-changes -->\n")


def test_one_set(tmp: Path):
    """A body whose follow-up pushes stacked 3 evidence sets keeps only the latest; nothing outside them moves."""
    top = "## TLDR\n\n| Change | Before | After | Why |\n|---|---|---|---|\n| a | b | c | d |\n\n## Review\n\nKept text.\n\n"
    foot = "<!-- pr-evidence -->\n"
    body = tmp / "stacked.md"
    body.write_text(top + evidence_set("aaa1111") + "\n" + evidence_set("bbb2222") + "\n" + evidence_set("ccc3333") + foot)
    engine("one-set", str(body))
    out = body.read_text()
    check(out == top + evidence_set("ccc3333") + foot, f"one-set kept more than the latest set:\n{out}")
    gate = importlib.util.module_from_spec(spec := importlib.util.spec_from_file_location("g", HERE / "pr-landing-gate.py"))
    spec.loader.exec_module(gate)
    check(not [m for m in gate.check_one_evidence_set(out, gate.headings(out)[0]) if m],
          "the one-set body still fails the landing gate's one-set row")
    fresh = tmp / "fresh.md"
    fresh.write_text(evidence_set("ddd4444"))
    body.write_text(top + evidence_set("aaa1111") + "\n" + evidence_set("bbb2222") + foot)
    engine("one-set", str(body), "--new", str(fresh))
    check(body.read_text() == top + evidence_set("ddd4444") + foot, f"one-set --new did not replace in place:\n{body.read_text()}")


def test_live_body_safety():
    """A missing/empty fetch or a concurrent edit cannot be used for a live replacement."""
    from unittest import mock
    from types import SimpleNamespace
    spec = importlib.util.spec_from_file_location("pr_evidence_live_body", ENGINE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    args = SimpleNamespace(body=None, repo="example/repo", pr="7", repin="a" * 40, apply=True)
    endpoint = "repos/example/repo/pulls/7"
    initial = {"body": "## TLDR\n\nKeep the original description.\n"}
    for bad in ({}, {"body": None}, {"body": ""}, {"body": "  \n"}):
        with mock.patch.object(mod.subprocess, "run", return_value=SimpleNamespace(stdout=json.dumps(bad))) as api:
            try:
                mod.cmd_evidence_base(args)
            except SystemExit:
                pass
            else:
                check(False, "evidence-base accepted an empty or missing live body")
            check(len(api.call_args_list) == 1, "empty fetch reached a mutation or extra API call")
    replies = [SimpleNamespace(stdout=json.dumps(initial)),
               SimpleNamespace(stdout=json.dumps({"body": "A concurrent author edit."}))]
    with mock.patch.object(mod.subprocess, "run", side_effect=replies) as api:
        try:
            mod.cmd_evidence_base(args)
        except SystemExit:
            pass
        else:
            check(False, "evidence-base overwrote a concurrent body edit")
        check(all("PATCH" not in call.args[0] for call in api.call_args_list),
              "concurrent edit reached PATCH")
    with mock.patch.object(mod.subprocess, "run", return_value=SimpleNamespace(stdout=json.dumps(initial))) as api:
        mod.cmd_evidence_base(args)
        calls = [call.args[0] for call in api.call_args_list]
        check(len(calls) == 3 and "PATCH" in calls[-1], "unchanged valid body did not reach one PATCH")
        check(all(endpoint in call for call in calls), "live body operation omitted its repository")
    one_args = SimpleNamespace(body=None, repo="example/repo", pr="7", new=None, head=None, apply=True)
    fake_gate = mod.landing_gate()
    with mock.patch.object(mod.subprocess, "run", return_value=SimpleNamespace(stdout=json.dumps({"body": "", "head": {"sha": "b" * 40}}))) as api, \
         mock.patch.object(mod, "landing_gate", return_value=fake_gate), \
         mock.patch.object(fake_gate, "fetch_comments", return_value=("tester", [])), \
         mock.patch.object(fake_gate, "viewer", return_value="tester"):
        try:
            mod.cmd_one_set(one_args)
        except SystemExit:
            pass
        else:
            check(False, "one-set accepted an empty live body")
        check(len(api.call_args_list) == 1, "one-set empty fetch reached mutation/comment deletion")


def test_evidence_base(tmp: Path):
    """BEFORE is the base the PR was opened on, recorded once and reused across iterations and merges of main
    (Simon, 15 Dec 2026: "BEFORE must mean before this PR came about, not the previous iteration")."""
    spec = importlib.util.spec_from_file_location("pr_evidence_base", ENGINE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    root = tmp / "basepin"
    run = lambda *a: subprocess.run(["git", "-C", str(root), "-c", "user.email=t@t", "-c", "user.name=t", *a],  # noqa: E731
                                    check=True, capture_output=True)
    get = lambda ref: subprocess.run(["git", "-C", str(root), "rev-parse", ref], capture_output=True,  # noqa: E731
                                     text=True).stdout.strip()
    root.mkdir()
    run("init", "-q", "-b", "main")
    run("commit", "-q", "--allow-empty", "-m", "base the PR was opened on")
    opened = get("main")
    run("checkout", "-q", "-b", "pr")
    run("commit", "-q", "--allow-empty", "-m", "first iteration")
    first = get("pr")
    run("checkout", "-q", "main")
    run("commit", "-q", "--allow-empty", "-m", "main moves on")
    later = get("main")
    run("checkout", "-q", "pr")
    run("merge", "-q", "--no-edit", "main")  # main merged into the PR: the merge-base moves to `later`
    problem, record = mod.before_source(str(root), "main", "origin", opened)
    check(problem == "" and record["merge_base"] == later, f"the PR's original base was refused after a main merge: {problem}")
    problem, _ = mod.before_source(str(root), "main", "origin", opened, opened)
    check(problem == "", f"BEFORE at the recorded evidence-base failed: {problem}")
    problem, _ = mod.before_source(str(root), "main", "origin", later, opened)
    check("not the recorded evidence-base" in problem, f"a BEFORE re-shot on the moved base passed: {problem}")
    problem, _ = mod.before_source(str(root), "main", "origin", first)
    check("a PR commit" in problem, f"a BEFORE from the PR's first iteration passed: {problem}")
    body = "## TLDR\n\nText.\n"
    pinned, sha = mod.pin_base(body, opened)
    check(sha == opened and f"<!-- evidence-base: {opened} -->" in pinned, f"pin_base wrote no marker:\n{pinned}")
    again, sha = mod.pin_base(pinned, later)
    check(again == pinned and sha == opened, "pin_base moved an existing marker without --repin")
    moved, sha = mod.pin_base(pinned, later, repin=True)
    check(sha == later and moved.count("evidence-base") == 1 and later in moved, f"--repin did not move the marker:\n{moved}")
    marked = tmp / "marked.md"
    marked.write_text(pinned)
    r = subprocess.run([sys.executable, str(ENGINE), "evidence-base", str(marked)], capture_output=True, text=True, timeout=60)
    check(r.returncode == 0 and r.stdout.strip() == opened, f"evidence-base did not read the marker: {r.stdout}{r.stderr}")


def test_fold_comment():
    """Evidence posted as a PR comment is folded into the body (sized for a phone) before the comment is deleted
    (Simon, 15 Dec 2026: "there shouldn't be comments, they should be updated PR description images")."""
    spec = importlib.util.spec_from_file_location("pr_evidence_fold", ENGINE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    comment = ("<!-- sk:screenshot-changes -->\r\nHead 8e46e85. Before and after at phone width\r\n\r\n"
               "![Card before and after, phone](https://github.com/user-attachments/assets/1)\r\n<!-- /sk:screenshot-changes -->")
    folded = mod.fold_comment(comment)
    check(folded.startswith("## Screenshots\n") and "sk:screenshot-changes" not in folded, f"fold_comment:\n{folded}")
    body, dropped = mod.one_set("## TLDR\n\nText.\n", folded)
    check(dropped == 0 and body.startswith("## TLDR\n\nText.\n\n## Screenshots"), f"the folded set was not appended:\n{body}")
    sized = mod.size_images(body, 300)[0]
    check('width="600"' in sized and "![" not in sized, f"the folded phone pair was not width-capped:\n{sized}")


def test_visible(tmp: Path):
    """A change must be visible at the composed size before it is recorded (2026-12-11)."""
    base = Image.new("RGB", (1170, 2532), CONTENT)
    base.save(tmp / "vb.png")
    tiny = base.copy()
    tiny.paste(MARK, (500, 1200, 520, 1210))  # a 20x10 px tweak on a 3x phone frame: about 13x7 px composed
    tiny.save(tmp / "vt.png")
    big = base.copy()
    big.paste(MARK, (100, 1200, 1070, 1500))
    big.save(tmp / "vg.png")
    run = lambda a: subprocess.run([sys.executable, str(ENGINE), "visible", "--before", str(tmp / "vb.png"),  # noqa: E731
                                    "--after", str(tmp / a)], capture_output=True, text=True, timeout=60)
    same, small, clear = run("vb.png"), run("vt.png"), run("vg.png")
    check(same.returncode == 1 and "no pixel differs" in same.stdout, f"identical frames must fail: {same.stdout}")
    check(small.returncode == 1 and "too small to see" in small.stdout, f"a tiny change must fail: {small.stdout}")
    check(clear.returncode == 0 and "callout 100,1200,1070,1500" in clear.stdout,
          f"a clear change passes and names its callout box: {clear.stdout}{clear.stderr}")


def test_run_uses_the_bounded_encoder(tmp: Path):
    """The public run command cannot retain its former unbounded subprocess path."""
    from unittest import mock
    from types import SimpleNamespace
    spec = importlib.util.spec_from_file_location("pr_evidence_run_encode", ENGINE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    args = SimpleNamespace(clip="fixture.mp4", taps=None, no_taps="no touches in fixture", fps=30,
                           title="Fixture", caption="Bounded render", out=str(tmp / "run.mp4"),
                           preset="veryfast", still=2)
    child = mock.Mock()
    child.wait.return_value = 0
    child.poll.return_value = 0
    with mock.patch.object(mod, "need", side_effect=lambda tool: tool), \
         mock.patch.object(mod, "probe", return_value=(200, 400, 1.0)), \
         mock.patch.object(mod, "blank_gate"), mock.patch.object(mod, "stills", return_value=[]), \
         mock.patch.object(mod, "band", return_value=Image.new("RGB", (780, 150))), \
         mock.patch.object(mod.subprocess, "Popen", return_value=child) as start, \
         mock.patch.object(mod.subprocess, "run", side_effect=AssertionError("unbounded render path")):
        try:
            mod.cmd_run(args)
        except AssertionError as error:
            check(False, str(error))
        else:
            check(start.call_count == 1, "public run did not start its one owned bounded encoder")

def test_bounded_encode(tmp: Path):
    """A stalled encoder is killed/reaped, progress cannot evade its deadline, and ffmpeg threads stay capped."""
    from unittest import mock
    spec = importlib.util.spec_from_file_location("pr_evidence_encode", ENGINE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    target = tmp / "bounded.mp4"
    command = ["ffmpeg", "-i", "input.mp4", "-c:v", "libx264", str(target)]
    for mode in ("success", "stalled", "progress", "failed"):
        if target.exists():
            target.unlink()
        clock = [0.0]
        class Encoder:
            def __init__(self, argv, **kwargs):
                self.argv = argv
                self.stderr = kwargs["stderr"]
                self.returncode = None
                self.killed = False
                self.waited_after_kill = False
            def wait(self, timeout):
                if self.killed:
                    self.waited_after_kill = True
                    return self.returncode
                if mode in ("success", "failed"):
                    self.returncode = 0 if mode == "success" else 1
                    if mode == "failed":
                        self.stderr.write(b"fixture codec failed")
                    return self.returncode
                clock[0] += timeout
                if mode == "progress":
                    with target.open("ab") as out:
                        out.write(b"growth")
                raise subprocess.TimeoutExpired(self.argv, timeout)
            def poll(self):
                return self.returncode
            def kill(self):
                self.killed = True
                self.returncode = -9
        made = []
        def start(argv, **kwargs):
            child = Encoder(argv, **kwargs)
            made.append(child)
            return child
        with mock.patch.object(mod.subprocess, "Popen", side_effect=start), \
             mock.patch.object(mod.time, "monotonic", side_effect=lambda: clock[0]):
            try:
                mod.encode_media(command, 1, "fixture segment")
            except SystemExit:
                check(mode != "success", "healthy encoder was refused")
            else:
                check(mode == "success", "stalled/failed encoder was reported successful")
        check(len(made) == 1, "encode retried or never started its single child")
        if not made:
            continue
        child = made[0]
        argv = child.argv
        check("-filter_complex_threads" in argv and argv[argv.index("-filter_complex_threads") + 1] == "2",
              "complex filter thread count was uncapped")
        check(argv[-3:-1] == ["-threads", "2"], "output encoder threads were uncapped")
        check(argv[argv.index("-i") - 2:argv.index("-i")] == ["-threads", "2"], "input decoder threads were uncapped")
        if mode in ("stalled", "progress"):
            check(child.killed and child.waited_after_kill, "timed-out child was not killed and reaped")
            check(clock[0] <= 125, "output progress evaded the bounded wall time")
        else:
            check(not child.killed, "completed child was signalled unnecessarily")

def main() -> int:
    for tool in ("ffmpeg", "ffprobe"):
        if subprocess.run(["which", tool], capture_output=True).returncode != 0:
            print(f"pr-evidence.test: {tool} missing (brew install ffmpeg)", file=sys.stderr)
            return 1
    with tempfile.TemporaryDirectory(prefix="pr-evidence-test-") as d:
        tmp = Path(d)
        make_repo(tmp / "repo")
        test_before_comes_from_the_base(tmp)
        test_run_band_look()
        test_size_images(tmp)
        test_bounded_encode(tmp)
        test_run_uses_the_bounded_encoder(tmp)
        test_one_set(tmp)
        test_evidence_base(tmp)
        test_live_body_safety()
        test_fold_comment()
        test_fails_fast(tmp)
        test_visible(tmp)
        test_shots(tmp)
        test_video(tmp)
        test_compare(tmp)
        test_compare_refuses_script_stills(tmp)
        test_run(tmp)
        test_blank_gate(tmp)
        test_capture_reuse(tmp)
        if os.environ.get("PR_EVIDENCE_TEST_ARTIFACTS"):
            dest = Path(os.environ["PR_EVIDENCE_TEST_ARTIFACTS"])
            dest.mkdir(parents=True, exist_ok=True)
            for name in ("review.mp4", "review.mp4.json", "review.md", "compare-title.png", "compare-step.png"):
                if (tmp / name).exists():
                    shutil.copyfile(tmp / name, dest / name)
    for f in FAILS:
        print("FAIL", f, file=sys.stderr)
    print(f"pr-evidence: {'ok' if not FAILS else str(len(FAILS)) + ' failure(s)'}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
