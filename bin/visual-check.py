#!/usr/bin/env python3
"""Open the exact visual artifact a human will open, in headless Chromium, and prove every state is not blank.

For each viewport x state it loads the SAME file:// path or URL fresh (entry state), runs the state's
JavaScript, takes a full-page PNG, and checks: no page error or failed request, every --expect string is
in the page text, the page has ink, and every --region element has ink.
Fully visible means: non-zero size, not hidden, inside the document, not cut by any overflow-hidden, clip,
auto or scroll ancestor, and its own overflow hides none of its content. A string in the DOM or a pixel
that is not white never counts as a pass on its own (the fix for a view that cropped every phone in half). Ink is the share of pixels whose
colour differs from the area's most common colour, so a flat grey or black blank fails as surely as white.

Usage:
    visual-check.py <artifact.html | URL> --out DIR
        [--viewport WxH]...        default 1440x900
        [--state NAME=JS]...       a state the viewer can switch to; "default" (no JS) is always first
        [--region CSS]...          every element matching must be fully visible AND show ink (inset 12%)
        [--visible CSS]...         every element matching must be fully visible (no ink test)
        [--regions-in NAME]...     only check regions in these states (default: every state)
        [--expect TEXT]...         strings the page text must contain
        [--min-ink 0.0005]         minimum ink share, 0.05% by default
        [--wait-for CSS]...        wait until every matching selector is attached and visible, after load and
                                   after each state's JS; use for a page that renders its data after load
        [--wait-timeout 30000]     --wait-for timeout in ms; a timeout fails that row ("wait-for timed out: CSS")
        [--route GLOB=FILE]...     serve FILE (path relative to the cwd) for every request whose URL matches GLOB,
                                   before navigation; use to give a local page a fixture for its API route
        [--phones]                 six phone sizes in WebKit and Chromium instead of --viewport; every link, button and
                                   field takes a trial tap, and no text is cut, wrapped in its tag or on other text
        [--against URL]            with --phones: the same page before the change; a control that moved or went on a size
                                   that was fine before fails its row
        [--moved NAME=REASON]...   with --against: a shift that is meant; NAME * covers every shift, and each is still listed
        [--tap-skip CSS=REASON]... with --phones: controls and text a finger reaches another way, such as slides
    visual-check.py --phone-helper FILE.mjs    writes checkPhone(page, {state}) for a project's own Playwright test, for a screen
                                   only that test can reach; put its rows of all sizes and both engines in a JSON file, then
                                   visual-check.py rows.json --phones --against main-rows.json --out DIR
        [--split-hint TEXT]        the fix named when a full page is too large for one screenshot
                                   (default "split it into smaller pages")

A full page over node_playwright.SCREENSHOT_MAX_PIXELS (an area, about 527 Mpx), or one Chromium fails to capture
or decode, fails its row with the page size and the split hint instead of a browser error; the row's PNG is then
the viewport only, and its region checks still run. Under that area Chromium can still return a full-size PNG painted
only partway down, with no error; a flat bottom band at least a viewport (and 1024 px) tall is re-captured in clipped tiles,
and the tiled PNG replaces it when it shows content lower down, noted in the row's result. If the re-capture fails, the
row gets a warning note naming the flat band and the split hint; neither note fails a row.

Output: DIR/<viewport>-<state>.png per row, DIR/pass-table.md, the same table on stdout.
Exit code: 0 every row passes, 1 any row fails, 2 usage or browser-runtime error.

Python 3.9+, standard library only. Browser work runs in Node Playwright, found by bin/node_playwright.py
(explicit env, the current repo and its other worktrees, the global npm root, ~/.agents); when none is found it
exits 2 and lists every place it looked.
"""
import argparse
import json
import re
import mimetypes
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import node_playwright
from node_playwright import LAUNCH_JS

SETTLE_MS = 800
MAX_ROWS = 24
MAX_PHONE_STATES = 8
# The smallest phones still sold or in use up to the largest; normal text size.
PHONES = ("320x568", "360x640", "375x667", "390x844", "402x874", "430x932")

PHONE_JS = r"""
// ---- --phones: what a person on a phone can reach. A picture, or "it is in the page", missed a headline lying over a close
// button (25 Dec 2026); only a real tap finds it, so each control gets Playwright's trial click, which does every check of a
// click (in view, still, enabled, receives the pointer) without clicking.
const CONTROLS = "a[href],button,input:not([type=hidden]),select,textarea,summary,[role=button],[role=link],[role=tab],[role=switch],[role=checkbox],[role=radio],[role=menuitem],[role=option],[onclick]";
// What lies behind an open dialog is not on offer, when that dialog or its backdrop really covers the page: a banner does not.
const armPhone = () => {
  // Where is a canvas really painted? Reads its pixels under one part of the screen, once, and answers for each point in it. null for
  // one that cannot be read (other origin, WebGL without a kept buffer, no size, turned by a transform): that one counts as painted.
  window.__drawn = (c, part) => {
    try {
      if (!c.width || !c.height) return null;
      for (let a = c; a; a = a.parentElement) {
        const s = getComputedStyle(a), m = new DOMMatrix(s.transform === "none" ? "" : s.transform);
        if (!m.is2D || Math.abs(m.b) > .001 || Math.abs(m.c) > .001 || m.a <= 0 || m.d <= 0 || (s.rotate && s.rotate !== "none") || /-/.test(s.scale || "")) return null;
      }
      const s = getComputedStyle(c), r = c.getBoundingClientRect(), px = (v) => parseFloat(v) || 0;
      const left = px(s.borderLeftWidth) + px(s.paddingLeft), top = px(s.borderTopWidth) + px(s.paddingTop);
      const W = c.offsetWidth - left - px(s.borderRightWidth) - px(s.paddingRight), H = c.offsetHeight - top - px(s.borderBottomWidth) - px(s.paddingBottom);
      const u = (x) => (x - r.left) * c.offsetWidth / r.width - left, v = (y) => (y - r.top) * c.offsetHeight / r.height - top;
      let w = W, h = H;
      if (s.objectFit !== "fill") {
        const fits = Math.min(W / c.width, H / c.height), by = { contain: fits, cover: Math.max(W / c.width, H / c.height), none: 1, "scale-down": Math.min(1, fits) }[s.objectFit];
        w = c.width * by; h = c.height * by;
      }
      const at = s.objectPosition.split(" ");
      if (at.length !== 2 || !at.every((p) => /^-?[\d.]+(px|%)$/.test(p))) return null;
      const from = (p, room) => p.endsWith("%") ? room * parseFloat(p) / 100 : parseFloat(p);
      const i = (x) => Math.floor((u(x) - from(at[0], W - w)) / w * c.width), j = (y) => Math.floor((v(y) - from(at[1], H - h)) / h * c.height);
      const within = (n, most) => Math.max(0, Math.min(most - 1, n));
      const i0 = within(i(part.left), c.width), j0 = within(j(part.top), c.height), wide = within(i(part.right), c.width) - i0 + 1, high = within(j(part.bottom), c.height) - j0 + 1;
      const own = document.createElement("canvas"); own.width = wide; own.height = high;
      const g = own.getContext("2d"); g.drawImage(c, i0, j0, wide, high, 0, 0, wide, high);
      const d = g.getImageData(0, 0, wide, high).data;
      // Nothing there: clear, or WebGL that keeps nothing to read? Only the canvas itself can say. No copy of it can, a canvas without a
      // context reads just as empty; asking gives that one a 2D context, so a page that starts WebGL on it after this check would fail.
      if (!d.some((n, k) => k % 4 === 3 && n) && !c.getContext("2d") && !(c.getContext("webgl") || c.getContext("webgl2")).getContextAttributes().preserveDrawingBuffer) return null;
      return (x, y) => {
        const a = i(x), b = j(y);
        return u(x) >= 0 && v(y) >= 0 && u(x) < W && v(y) < H && a >= i0 && b >= j0 && a < i0 + wide && b < j0 + high && d[((b - j0) * wide + a - i0) * 4 + 3] > 127;
      };
    } catch { return null; }
  };
  // Does this element paint something solid at this point: a background, a picture, or what is drawn on a canvas?
  window.__solid = (e, x, y, read = (c) => window.__drawn(c, { left: x, right: x, top: y, bottom: y })) => {
    const s = getComputedStyle(e), m = s.backgroundColor.match(/^rgba?\(([^)]+)\)/), v = m ? m[1].split(",").map(Number) : [0, 0, 0, 0];
    if ((v.length < 4 ? 1 : v[3]) > .5 || /^(IMG|VIDEO)$/.test(e.tagName)) return true;
    if (e.tagName !== "CANVAS") return false;
    const painted = s.backgroundImage === "none" && read(e);
    return !painted || painted(x, y);
  };
  const covers = (n) => { const b = n.getBoundingClientRect(); return Math.min(b.right, innerWidth) - Math.max(b.left, 0) > innerWidth * .9 && Math.min(b.bottom, innerHeight) - Math.max(b.top, 0) > innerHeight * .9; };
  const modal = [...document.querySelectorAll("[aria-modal=true],dialog[open]")].filter((m) => m.getClientRects().length && getComputedStyle(m).visibility === "visible" && Number(getComputedStyle(m).opacity) > 0).pop();
  const whole = modal && (modal.matches(":modal") || covers(modal));
  const backs = new Set();
  if (modal && !whole) for (const [x, y] of [[4, 4], [innerWidth - 4, 4], [4, innerHeight - 4], [innerWidth - 4, innerHeight - 4]])
    for (let h = document.elementFromPoint(x, y); h && h !== document.body; h = h.parentElement) if (/fixed|absolute/.test(getComputedStyle(h).position) && covers(h)) backs.add(h);
  window.__behindDialog = (e) => !!modal && !modal.contains(e) && (whole || [...backs].some((h) => !h.contains(e)));
};
// A box or switch is often drawn by its label while the field itself is hidden: the label is what a finger aims at.
const aim = (e) => (/^(checkbox|radio|file)$/.test(e.type) && [...(e.labels || [])].find((l) => l.getBoundingClientRect().width > 2)) || e;
// Runs in the page: null for a control nobody is shown now, else its name, key and place at entry.
const controlInfo = (field0, skips) => {
  const label0 = /^(checkbox|radio|file)$/.test(field0.type) && [...(field0.labels || [])].find((l) => l.getBoundingClientRect().width > 2);
  const e = field0, at = label0 || e;
  for (const s of skips) if (e.closest(s)) return { skipped: s };
  const r = at.getBoundingClientRect(), cs = getComputedStyle(at), field = /^(INPUT|SELECT|TEXTAREA)$/.test(e.tagName);
  if (r.width < 2 || r.height < 2 || cs.visibility !== "visible" || e.closest("[inert],[aria-hidden=true]")) return null;
  const named = () => (e.getAttribute("aria-label") || at.innerText || at.textContent || e.value || e.name || e.tagName).replace(/\s+/g, " ").trim().slice(0, 40);
  // Can scrolling its own boxes and then the page bring it onto the screen?
  const reach = () => {
    let box = r;
    for (let a = at; a && a !== document.documentElement; a = a.parentElement) {
      const s = getComputedStyle(a);
      if (a !== at && /auto|scroll/.test(s.overflowX + s.overflowY) && (a.scrollHeight > a.clientHeight + 1 || a.scrollWidth > a.clientWidth + 1)) {
        const b = a.getBoundingClientRect(), x = box.left - b.left + a.scrollLeft, y = box.top - b.top + a.scrollTop;
        if (x + box.width <= 1 || y + box.height <= 1 || x >= a.scrollWidth || y >= a.scrollHeight) return false;
        box = b;
      }
      if (s.position === "fixed") return box.right > 1 && box.bottom > 1 && box.left < innerWidth && box.top < innerHeight;
    }
    return box.right + scrollX > 1 && box.bottom + scrollY > 1 && box.left + scrollX < innerWidth && box.top + scrollY < document.scrollingElement.scrollHeight;
  };
  // Closed: a skip link parked off the top or left, a drawer or sheet moved out by a transform, a fold of no height. Each is named in the output.
  if (!reach()) {
    let shut = r.right + scrollX <= 1 || r.bottom + scrollY <= 1;
    for (let a = at; a && a !== document.body && !shut; a = a.parentElement) { const s = getComputedStyle(a); shut = (s.transform !== "none" || (s.translate && s.translate !== "none")) && /fixed|absolute/.test(s.position); }
    if (shut) return { left: named() };
  }
  for (let a = at; a && a !== document.body; a = a.parentElement) {
    const s = getComputedStyle(a), b = a.getBoundingClientRect();
    if ((b.height < 2 && /hidden|clip/.test(s.overflowY)) || (b.width < 2 && /hidden|clip/.test(s.overflowX))) return { left: named() };
  }
  if (e.matches(":disabled,[aria-disabled=true]")) return null;
  for (let a = at; a; a = a.parentElement) if (Number(getComputedStyle(a).opacity) === 0 && !(a === e && field)) return null;
  if (window.__behindDialog(e)) return null;
  const label = field && e.labels && e.labels[0] ? e.labels[0].innerText : "";
  const name = (e.getAttribute("aria-label") || label || e.innerText || e.getAttribute("placeholder") || e.getAttribute("title") || e.getAttribute("name") || e.id || "").replace(/\s+/g, " ").trim().slice(0, 40);
  return { name: name || "<" + e.tagName.toLowerCase() + (e.getAttribute("class") ? " ." + e.getAttribute("class").trim().split(/\s+/)[0] : "") + ">",
    key: e.tagName + "|" + (e.getAttribute("role") || "") + "|" + name, x: r.left + scrollX, y: r.top + scrollY };
};
// A script can scroll a box with hidden overflow, a finger cannot: remember those boxes, and look whether the tap moved one.
const holdScroll = (e) => {
  e.__held = [];
  for (let a = e.parentElement; a; a = a.parentElement) {
    const s = getComputedStyle(a), x = /hidden|clip/.test(s.overflowX), y = /hidden|clip/.test(s.overflowY);
    if (a === document.body) { const h = getComputedStyle(document.documentElement); if (h.overflowX === "visible" && h.overflowY === "visible") { e.__held.push([document.scrollingElement, x, y, scrollX, scrollY]); continue; } }
    if (x || y) e.__held.push([a, x, y, a.scrollLeft, a.scrollTop]);
  }
};
// Answers with what hides the control, and whether that hangs on a canvas alone: then another look a moment later decides.
const afterTap = (e, last) => {
  const name = (n) => n.tagName.toLowerCase() + (n.id ? "#" + n.id : "") + (typeof n.className === "string" && n.className.trim() ? "." + n.className.trim().split(/\s+/)[0] : "");
  const floats = (n) => { for (let a = n; a; a = a.parentElement) if (/fixed|sticky/.test(getComputedStyle(a).position)) return true; return false; };
  const dots = [[.5, .5], [.2, .25], [.8, .25], [.2, .75], [.8, .75]], root = e.getRootNode();
  const spot = () => [...e.getClientRects()].sort((a, b) => b.width * b.height - a.width * a.height)[0];
  const alien = (hit) => hit && !e.contains(hit) && !hit.contains(e) && ![...(e.labels || [])].some((l) => l.contains(hit));
  const unseen = (n) => { for (; n; n = n.parentElement) if (Number(getComputedStyle(n).opacity) === 0) return true; return false; };
  // A bar that floats over a control covers it only when no scrolling frees it; one too tall for that has had its middle tapped.
  const freed = () => {
    if (e.getBoundingClientRect().height > innerHeight / 2) return true;
    const boxes = [document.scrollingElement]; for (let a = e.parentElement; a && a !== document.body; a = a.parentElement) if (/auto|scroll/.test(getComputedStyle(a).overflowY)) boxes.push(a);
    for (const box of boxes) for (const by of [-.35, .35]) {
      const was = box.scrollTop, to = (top) => box.scrollTo({ top, behavior: "instant" }); to(was + by * innerHeight);
      const r = spot(), ok = r && dots.every(([fx, fy]) => { const h = root.elementFromPoint(r.left + r.width * fx, r.top + r.height * fy); return h && !alien(h); });
      to(was);
      if (ok) return true;
    }
    return false;
  };
  let why = "", drawn = 0, part = 0, patch = "";
  for (const [a, x, y, l, t] of e.__held) if ((x && Math.abs(a.scrollLeft - l) > 1) || (y && Math.abs(a.scrollTop - t) > 1)) why = `out of reach: ${name(a)} hides it and does not scroll`;
  if (!why) {
    const r = spot(), over = new Map(), add = (hit) => over.set(name(hit), (over.get(name(hit)) || 0) + 1);
    let floating = 0;
    for (const [fx, fy] of dots) {
      const hit = r && root.elementFromPoint(r.left + r.width * fx, r.top + r.height * fy);
      if (!alien(hit)) continue;
      if (floats(hit) && !floats(e)) floating++;
      add(hit);
    }
    if (floating && freed()) over.clear();
    // Paint that lets the tap through still hides the control: words or a solid box over it. A field's own floating label does.
    const reads = new Map(), read = (c) => { if (!reads.has(c)) reads.set(c, window.__drawn(c, r)); return reads.get(c); };
    const paints = (hit, x, y) => window.__solid(hit, x, y, read)
      || [...hit.childNodes].some((n) => { if (n.nodeType !== 3 || !n.data.trim()) return false; const g = document.createRange(); g.selectNodeContents(n);
        return [...g.getClientRects()].some((b) => b.left <= x && b.right >= x && b.top <= y && b.bottom >= y); });
    if (r && !over.size && !/^(INPUT|SELECT|TEXTAREA|LABEL)$/.test(e.tagName)) {
      const all = document.createElement("style"); all.textContent = "*{pointer-events:auto!important}"; document.head.append(all);
      const cover = (x, y) => {
        const first = root.elementFromPoint(x, y), clear = [];
        // Where a canvas is clear, what lies under it and under the box that holds it is what a person sees.
        for (const hit of first && first.tagName === "CANVAS" ? root.elementsFromPoint(x, y) : [first]) {
          if (!alien(hit)) break;
          const canvas = hit.tagName === "CANVAS", solid = paints(hit, x, y);
          if (canvas ? !solid || unseen(hit) : !solid && clear.some((c) => hit.contains(c))) { if (canvas) clear.push(hit); continue; }
          return solid && !(floats(hit) && !floats(e)) && !unseen(hit) ? hit : null;
        }
        return null;
      };
      for (const [fx, fy] of dots) { const hit = cover(r.left + r.width * fx, r.top + r.height * fy); if (hit) { add(hit); if (hit.tagName === "CANVAS") drawn++; } }
      // A drawn patch can lie between the five points: from 30 percent of the control on it hides it. Dense snow is about 5, a line of words 10 to 29.
      const near = [...document.querySelectorAll("canvas"), ...root.querySelectorAll("canvas")].some((c) => { const b = c.getBoundingClientRect(); return b.left < r.right && b.right > r.left && b.top < r.bottom && b.bottom > r.top; });
      const by = new Map(), across = 24, down = 8;
      if (near) for (let k = 0; k < across * down; k++) {
        const x = r.left + r.width * (k % across + .5) / across, y = r.top + r.height * (Math.floor(k / across) + .5) / down;
        const hit = cover(x, y);   // reads only a canvas that lies in front, never one behind the control
        if (hit && hit.tagName === "CANVAS" && read(hit)) by.set(hit, (by.get(hit) || 0) + 1);
      }
      part = [...by.values()].reduce((a, b) => a + b, 0) / (across * down); patch = [...by.keys()].map(name).join(", ");
      all.remove();
    }
    const n = [...over.values()].reduce((a, b) => a + b, 0);
    if (n > 1) why = `covered at ${n} of 5 points by ${[...over.keys()].join(", ")}`;
    else if (part >= .3) why = `${Math.round(part * 100)}% of it covered by ${patch}`;
    drawn = !!why && n - drawn < 2;
  }
  for (const [a, x, y, l, t] of e.__held) { if (x) a.scrollLeft = l; if (y) a.scrollTop = t; }
  if (!drawn || last) delete e.__held;
  return [why, !!drawn];
};
// Text a person cannot read: cut by its box, on two lines inside a tag, on top of other text, or below a page that does not scroll.
const textProblems = (skips) => {
  const out = [], items = [], W = document.documentElement.clientWidth;
  const short = (s) => '"' + s.replace(/\s+/g, " ").trim().slice(0, 40) + '"';
  const skip = (n) => skips.some((s) => n.closest(s));
  const wide = document.scrollingElement.scrollWidth - W, rootX = [document.documentElement, document.body].some((n) => /hidden|clip/.test(getComputedStyle(n).overflowX));
  if (wide > 1 && !rootX) out.push(`the page scrolls ${Math.round(wide)}px sideways`);
  const walk = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  for (let n = walk.nextNode(); n; n = walk.nextNode()) {
    const p = n.parentElement;
    if (!n.data.trim() || !p || /^(SCRIPT|STYLE|NOSCRIPT|TEMPLATE|OPTION)$/.test(p.tagName) || skip(p) || window.__behindDialog(p)) continue;
    const box = p.getBoundingClientRect();
    if (box.width < 2 || box.height < 2) continue;
    let seen = getComputedStyle(p).visibility === "visible", fixed = false;
    for (let a = p; a && seen; a = a.parentElement) { const s = getComputedStyle(a), b = a.getBoundingClientRect(); if (Number(s.opacity) === 0 || (b.height < 2 && /hidden|clip/.test(s.overflowY)) || (b.width < 2 && /hidden|clip/.test(s.overflowX))) seen = false; if (/fixed|sticky/.test(s.position)) fixed = true; }
    if (!seen) continue;
    const range = document.createRange(); range.selectNodeContents(n);
    const rects = [...range.getClientRects()].filter((r) => r.width > 1 && r.height > 1);
    if (rects.length) items.push({ n, p, rects, fixed });
  }
  for (const { n, p, rects } of items) {
    let scrolls = false, held = false;
    for (let a = p; a && a !== document.body; a = a.parentElement) {
      const s = getComputedStyle(a);
      if (/hidden|clip|auto|scroll/.test(s.overflowX)) held = true;
      // Shortened words are fine in a list; on a small button they hide what the tap does.
      if (s.textOverflow === "ellipsis" && a.scrollWidth > a.clientWidth + 1) {
        const b = a.closest("button,[role=button],a[href]"), bs = b && getComputedStyle(b), all = b ? b.innerText.trim() : "";
        if (b && all === a.innerText.trim() && all.length <= 30 && b.getBoundingClientRect().height < 72 && (!/^rgba\(.*, 0\)$|^transparent$/.test(bs.backgroundColor) || parseFloat(bs.borderTopWidth) > 0)) out.push(`text cut on its button: ${short(all)}`);
      }
      if (/auto|scroll/.test(s.overflowX + s.overflowY)) { scrolls = true; break; }
      const hx = /hidden|clip/.test(s.overflowX), hy = /hidden|clip/.test(s.overflowY);
      if ((!hx && !hy) || s.textOverflow === "ellipsis" || (s.webkitLineClamp && s.webkitLineClamp !== "none")) continue;
      const b = a.getBoundingClientRect();
      const cut = rects.find((r) => r.right > b.left && r.left < b.right && r.bottom > b.top && r.top < b.bottom
        && ((hx && (r.left < b.left - 2 || r.right > b.right + 2)) || (hy && (r.top + r.height * .2 < b.top - 1 || r.bottom - r.height * .2 > b.bottom + 1))));
      if (cut) { out.push(`text cut: ${short(n.data)}`); break; }
    }
    if (rootX && !held && rects.some((r) => r.left < W && r.right > W + 2 && r.right > 0)) out.push(`text runs off the screen: ${short(n.data)}`);
    const root = [document.documentElement, document.body].some((x) => /hidden|clip/.test(getComputedStyle(x).overflowY));
    if (!scrolls && root && rects[0].top > innerHeight && scrollY === 0) out.push(`text out of reach below a page that does not scroll: ${short(n.data)}`);
  }
  const tags = new Map();
  for (const { p, rects } of items) for (let a = p, up = 0; a && up < 3; a = a.parentElement, up++) {
    const s = getComputedStyle(a), text = (a.innerText || "").trim();
    if (!text || text.length > 20 || /\n/.test(text) || a.querySelector("br")) break;
    const painted = !/^rgba\(.*, 0\)$|^transparent$/.test(s.backgroundColor) || parseFloat(s.borderTopWidth) > 0;
    if (!painted || !(parseFloat(s.borderTopLeftRadius) > 0) || a.getBoundingClientRect().height > 90) continue;
    tags.set(a, [...(tags.get(a) || []), ...rects]); break;
  }
  for (const [a, rects] of tags) {
    const lines = []; for (const r of rects) if (!lines.some((l) => Math.min(l.bottom, r.bottom) - Math.max(l.top, r.top) > Math.min(l.height, r.height) / 2)) lines.push(r);   // big and small words share a line
    if (lines.length > 1) out.push(`text on ${lines.length} lines inside its tag or button: ${short(a.innerText)}`);
  }
  // The inner 60% of each line box, near what is really inked; a fixed bar over text that scrolls away is no overlap.
  const inner = (r) => ({ l: r.left, r: r.right, t: r.top + r.height * .2, b: r.bottom - r.height * .2 });
  const meet = (a, b) => { const w = Math.min(a.r, b.r) - Math.max(a.l, b.l), h = Math.min(a.b, b.b) - Math.max(a.t, b.t);
    return w > 3 && h > 3 && w * h > .1 * Math.min((a.r - a.l) * (a.b - a.t), (b.r - b.l) * (b.b - b.t)) ? { x: Math.max(a.l, b.l) + w / 2, y: Math.max(a.t, b.t) + h / 2 } : null; };
  const [sx, sy] = [scrollX, scrollY]; let tried = 0;
  const solid = (e, x, y) => getComputedStyle(e).backgroundImage !== "none" || window.__solid(e, x, y);
  // Both words show at this point: nothing solid lies between them.
  const through = (A, B, x, y) => {
    const stack = document.elementsFromPoint(x, y), ia = stack.indexOf(A.p), ib = stack.indexOf(B.p);
    return ia >= 0 && ib >= 0 && !stack.slice(Math.min(ia, ib), Math.max(ia, ib)).some((e) => solid(e, x, y));
  };
  const lines = ({ n }) => { const g = document.createRange(); g.selectNodeContents(n); return [...g.getClientRects()].filter((r) => r.width > 1 && r.height > 1); };
  // Words in a box that scrolls by itself, under something outside that box: a finger frees them when each line that is hit has a place
  // in the box where it can be read and no words from outside show through it. Where the box starts, nothing has been scrolled yet: a
  // line that is hit there too lies under those words by design, not by a finger.
  const freed = (A, B) => {
    const hit = A.rects.map((a, i) => B.rects.some((b) => meet(inner(a), inner(b))) ? i : -1).filter((i) => i >= 0);
    for (let box = A.p; box && box !== document.body && !box.contains(B.p); box = box.parentElement) {
      const s = getComputedStyle(box), can = (way, room) => /auto|scroll/.test(way) && room > 1;
      const across = can(s.overflowX, box.scrollWidth - box.clientWidth), down = can(s.overflowY, box.scrollHeight - box.clientHeight);
      if (!across && !down) continue;
      const left = box.scrollLeft, top = box.scrollTop, others = items.filter((o) => o.fixed === A.fixed && !box.contains(o.p));
      box.scrollTo({ left: across ? (s.direction === "rtl" ? 1e9 : -1e9) : left, top: down ? -1e9 : top, behavior: "instant" });
      const now = lines(A), stuck = hit.some((i) => !now[i] || lines(B).some((b) => meet(inner(now[i]), inner(b))));
      const free = !stuck && hit.every((i) => [.5, .25, .75].some((f) => {
        const r = lines(A)[i], b = box.getBoundingClientRect();
        if (!r) return false;
        box.scrollTo({ left: across ? box.scrollLeft + r.left + r.width / 2 - b.left - b.width * f : left, top: down ? box.scrollTop + r.top + r.height / 2 - b.top - b.height * f : top, behavior: "instant" });
        if (!A.fixed) window.scrollBy({ left: 0, top: lines(A)[i].top - innerHeight / 2, behavior: "instant" });
        const q = lines(A)[i], l = { l: q.left, r: q.right, t: q.top, b: q.bottom }, x = (l.l + l.r) / 2, y = (l.t + l.b) / 2, now = box.getBoundingClientRect(), stack = document.elementsFromPoint(x, y), at = stack.indexOf(A.p);
        return l.t >= now.top && l.b <= now.bottom && at >= 0 && !stack.slice(0, at).some((e) => solid(e, x, y))
          && !others.some((o) => lines(o).some((q) => { const on = meet(l, inner(q)); return on && through(A, o, on.x, on.y); }));
      }));
      box.scrollTo({ left, top, behavior: "instant" }); window.scrollTo({ left: sx, top: sy, behavior: "instant" });
      if (free) return true;
    }
    return false;
  };
  for (let i = 0; i < items.length; i++) for (let j = i + 1; j < items.length; j++) {
    const A = items[i], B = items[j];
    if (A.p === B.p || A.fixed !== B.fixed || tried > 60) continue;
    let at = null; for (const a of A.rects) for (const b of B.rects) at = at || meet(inner(a), inner(b));
    if (!at) continue;
    tried++;
    if (!A.fixed) window.scrollTo({ left: 0, top: at.y + sy - innerHeight / 2, behavior: "instant" });
    const clash = through(A, B, at.x + sx - scrollX, at.y + sy - scrollY);
    window.scrollTo({ left: sx, top: sy, behavior: "instant" });
    if (clash && !freed(A, B) && !freed(B, A)) out.push(`text on top of text: ${short(A.n.data)} and ${short(B.n.data)}`);
  }
  return [...new Set(out)].map((x) => { const n = out.filter((y) => y === x).length; return n > 1 ? `${x} (${n} places)` : x; });
};
// What a tap costs now on a plain button of an empty page in the same browser: how slow this machine is, whatever the page does.
async function plainTap(page) {
  const start = Date.now(), context = await page.context().browser().newContext();
  try {
    const empty = await context.newPage(); await empty.setContent("<button>x</button>");
    await empty.click("button", { trial: true, timeout: 5000 });
  } finally { await context.close().catch(() => null); }
  return Date.now() - start;
}
async function phoneCheck(page, row) {
  const skips = job.tapSkip.map((s) => s.css), found = [], used = new Set();
  for (const frame of page.frames()) await frame.evaluate(armPhone).catch(() => null);
  row.controls = []; row.problems.push(...await page.evaluate(textProblems, skips));
  for (const frame of page.frames()) {
    let els = []; try { els = await frame.locator(CONTROLS).elementHandles(); } catch { continue; }
    for (const el of els) {
      const info = await el.evaluate(controlInfo, skips).catch(() => null);
      if (info && info.skipped) used.add(info.skipped); else if (info && info.left !== undefined) (row.left ||= []).push(info.left); else if (info) found.push({ el, info, main: frame === page.mainFrame() });
    }
  }
  const seen = {};
  // A busy machine answers late. A tap that only ran out of time, with nothing found in its way, gets one longer try: 2.5 s a control
  // and 5 s a page in all, so that a project's own test keeps its time.
  let spare = 5000, looking = 3000, patience = 8000, plain;
  for (const { el: own, info, main } of found) {
    row.regions++;
    const el = (await own.evaluateHandle(aim)).asElement() || own;
    await el.evaluate(holdScroll);
    const tap = (timeout) => el.click({ trial: true, timeout }).then(() => "", (e) => String(e.message) || "no answer");
    // A fixed bar "intercepts" until the tap has scrolled the control free, so on a slow machine that word is no more final than silence.
    const unsure = (m) => /Timeout [\d.]+ms exceeded/.test(m) && !/outside of the viewport|element is (not|moving)|not attached|detached/i.test(m);
    const late = (m) => unsure(m) && !/intercepts pointer events/.test(m);
    const start = Date.now();
    let m = await tap(1500), tries = 1;
    if (late(m) && spare >= 500) {
      const again = Date.now(); m = await tap(Math.min(2500, spare)); spare -= Date.now() - again; tries = 2;
      if (!m) row.notes.push(`"${info.name}" was slow: it took a tap at the second try, after ${((Date.now() - start) / 1000).toFixed(1)} s`);
    }
    // Out of time, a tap proves nothing, so the page's own look below decides, with the control brought onto the screen for it.
    if (unsure(m)) await el.evaluate((e) => e.scrollIntoView({ block: "center", inline: "center", behavior: "instant" })).catch(() => null);
    let [more, drawn] = await el.evaluate(afterTap).catch(() => ["", false]);
    // Drawn things move: a canvas covers a control when each of four looks finds it covered. At most 3 s of waiting a page. The wait
    // is here and not in the page, whose clock a project's own test may have stopped.
    for (const ms of [150, 250, 350]) {
      if (!drawn || (m && !unsure(m)) || looking < ms) break;
      looking -= ms; await new Promise((done) => setTimeout(done, ms));
      [more, drawn] = await el.evaluate(afterTap, ms === 350).catch(() => [more, false]);
    }
    // Nothing over it, and still no tap: a slow page, or a slow machine? A control is owed ten times what a plain button needs here now.
    if (unsure(m) && !more && patience >= 500) {
      plain ??= await plainTap(page).catch(() => 5000);
      const owed = Math.min(patience, plain * 10 - (Date.now() - start));
      if (owed >= 500) {
        const again = Date.now(); m = await tap(owed); patience -= Date.now() - again; tries = 3;
        if (!m) row.notes.push(`"${info.name}" was slow, and so is this machine (${plain} ms for a tap on a plain button): it took a tap after ${((Date.now() - start) / 1000).toFixed(1)} s`);
      }
    }
    const over = m.match(/(<[^>]*>)[^\n]*intercepts pointer events/g);
    let why = !m ? "" : over ? "covered by " + over.pop().replace(/ (?:from .* )?intercepts pointer events/, "").slice(0, 90)
      : /outside of the viewport/.test(m) ? "outside the screen, and scrolling does not bring it in" : /not visible/.test(m) ? "not visible" : /not stable/.test(m) ? "never stands still"
        : m.split("\n")[0].slice(0, 90) + (late(m) ? ` (tries: ${tries})` : "");
    why = more && (late(m) || more.startsWith("out of reach")) ? more : why || more;
    if (why) { row.clipped++; row.problems.push(`"${info.name}" cannot be tapped: ${why}`); }
    seen[info.key] = (seen[info.key] || 0) + 1;
    if (main) row.controls.push({ key: info.key + "|" + seen[info.key], name: info.name, x: Math.round(info.x), y: Math.round(info.y) });
  }
  for (const s of used) row.notes.push(`not tapped: ${s} (${job.tapSkip.find((t) => t.css === s).why})`);
}
"""
# The same check for a screen only the project's own Playwright test can reach (a signed-in page, a stand-in backend).
PHONE_HELPER = ("// Written by bin/visual-check.py --phone-helper; do not edit. checkPhone(page) at the size and state the test has set.\n"
                "const job = { tapSkip: [] };\n" + PHONE_JS + """
export const PHONES = @@SIZES@@;
export async function checkPhone(page, { state = "default", tapSkip = [] } = {}) {
  job.tapSkip = tapSkip;
  const { width, height } = page.viewportSize();
  const row = { viewport: width + "x" + height, engine: page.context().browser().browserType().name(), state, before: false,
    problems: [], notes: [], regions: 0, clipped: 0, minRegionInk: null, ink: 1, expectMissing: [] };
  await phoneCheck(page, row);
  return row;
}
""")
NODE_RUNNER = r"""
import { createRequire } from "node:module";
import { readFileSync, mkdirSync, writeFileSync, openSync, writeSync, closeSync, renameSync, rmSync } from "node:fs";
import { join } from "node:path";
import { createDeflate, inflateSync } from "node:zlib";
import { once } from "node:events";
const job = JSON.parse(readFileSync(process.argv[2], "utf8"));
""" + LAUNCH_JS + r"""
mkdirSync(job.outdir, { recursive: true });
const browser = await launchChromium(job.playwright);
const engines = { chromium: browser };
try {
if (job.phones) engines.webkit = await launchChromium(job.playwright, "webkit");
const probe = await browser.newPage();
// Ink share of a PNG: pixels differing from the most common colour by more than 8 on any channel, after an inset.
// flatFrom is the first row of the bottom band whose every pixel is within 8 of the bottom-right pixel (height when none).
async function inkScan(png, inset) {
  return await probe.evaluate(async ([b64, inset]) => {
    const img = new Image();
    img.src = "data:image/png;base64," + b64;
    await img.decode();
    const w = img.naturalWidth, h = img.naturalHeight;
    const x0 = Math.floor(w * inset), y0 = Math.floor(h * inset);
    const cw = Math.max(1, w - 2 * x0), ch = Math.max(1, h - 2 * y0);
    // Full-page screenshots can exceed canvas dimension/area limits even when the PNG decodes.
    // Read every pixel at 1:1 scale through bounded tiles; choose one mode for the entire inset.
    const tile = 1024;
    const c = document.createElement("canvas"); c.width = Math.min(tile, cw); c.height = Math.min(tile, ch);
    const g = c.getContext("2d");
    if (!g) throw new Error("ink canvas context unavailable");
    g.drawImage(img, x0 + cw - 1, y0 + ch - 1, 1, 1, 0, 0, 1, 1);
    const [rr, rg, rb] = g.getImageData(0, 0, 1, 1).data;
    let lastVaried = -1;
    const counts = new Map();
    for (let ty = 0; ty < ch; ty += tile) for (let tx = 0; tx < cw; tx += tile) {
      const tw = Math.min(tile, cw - tx), th = Math.min(tile, ch - ty);
      g.clearRect(0, 0, tw, th);
      g.drawImage(img, x0 + tx, y0 + ty, tw, th, 0, 0, tw, th);
      const d = g.getImageData(0, 0, tw, th).data;
      if (g.isContextLost() || d.length !== tw * th * 4) throw new Error("ink canvas read failed");
      for (let y = 0; y < th; y++) for (let x = 0; x < tw; x++) {
        const i = (y * tw + x) * 4, pos = (ty + y) * cw + tx + x;
        const k = (d[i] << 16) | (d[i + 1] << 8) | d[i + 2];
        if (ty + y > lastVaried && (Math.abs(d[i] - rr) > 8 || Math.abs(d[i + 1] - rg) > 8 || Math.abs(d[i + 2] - rb) > 8)) lastVaried = ty + y;
        const entry = counts.get(k);
        if (entry) { entry.n++; entry.first = Math.min(entry.first, pos); }
        else counts.set(k, { n: 1, first: pos });
      }
    }
    // Preserve the original row-major tie-break, independent of tile traversal order.
    let mode = 0, best = -1, first = Infinity;
    for (const [k, entry] of counts) if (entry.n > best || (entry.n === best && entry.first < first)) {
      best = entry.n; first = entry.first; mode = k;
    }
    const mr = mode >> 16, mg = (mode >> 8) & 255, mb = mode & 255;
    let diff = 0;
    for (const [k, entry] of counts) if (Math.abs((k >> 16) - mr) > 8 || Math.abs(((k >> 8) & 255) - mg) > 8 || Math.abs((k & 255) - mb) > 8) diff += entry.n;
    return { share: diff / (cw * ch), flatFrom: lastVaried + 1, height: ch };
  }, [png.toString("base64"), inset]);
}
async function ink(png, inset) { return (await inkScan(png, inset)).share; }
// PNG plumbing for a tiled capture: 8-bit, non-interlaced, as Chromium writes it.
const PNG_SIG = Buffer.from([137, 80, 78, 71, 13, 10, 26, 10]);
const CRC = new Int32Array(256).map((_, n) => { let c = n; for (let k = 0; k < 8; k++) c = c & 1 ? 0xedb88320 ^ (c >>> 1) : c >>> 1; return c; });
function pngChunk(fd, kind, data) {
  const head = Buffer.alloc(8), tail = Buffer.alloc(4);
  head.writeUInt32BE(data.length); head.write(kind, 4, "latin1");
  let c = -1;
  for (const b of [head.subarray(4), data]) for (let i = 0; i < b.length; i++) c = CRC[(c ^ b[i]) & 255] ^ (c >>> 8);
  tail.writeUInt32BE((c ^ -1) >>> 0);
  writeSync(fd, head); writeSync(fd, data); writeSync(fd, tail);
}
function pngParts(buf) {
  const idat = [];
  let head = null;
  for (let i = 8; i + 8 <= buf.length;) {
    const n = buf.readUInt32BE(i), kind = buf.toString("latin1", i + 4, i + 8);
    if (kind === "IHDR") head = buf.subarray(i + 8, i + 21);
    else if (kind === "IDAT") idat.push(buf.subarray(i + 8, i + 8 + n));
    i += 12 + n;
  }
  if (!head) throw new Error("tile is not a PNG");
  return { w: head.readUInt32BE(0), h: head.readUInt32BE(4), depth: head[8], ct: head[9], il: head[12], head, raw: inflateSync(Buffer.concat(idat)) };
}
// Capture the full page as clipped tiles of `rows` rows and join their scanlines into one PNG at `file`, without decoding
// pixels: a scanline is filtered only against the row above it inside its own tile, so each tile's first row is rewritten
// unfiltered. Returns the tile count.
async function captureTiles(page, file, w, h, rows) {
  const fd = openSync(file, "w"), deflate = createDeflate();
  let ct = null, n = 0;
  try {
    for (let y = 0; y < h; y += rows) {
      const th = Math.min(rows, h - y);
      const t = pngParts(await page.screenshot({ fullPage: true, clip: { x: 0, y, width: w, height: th } }));
      const bpp = { 0: 1, 2: 3, 4: 2, 6: 4 }[t.ct];
      if (t.w !== w || t.h !== th || t.depth !== 8 || t.il !== 0 || !bpp || (ct !== null && t.ct !== ct)) {
        throw new Error(`tile at y=${y} came back ${t.w}x${t.h}, depth ${t.depth}, colour type ${t.ct}, interlace ${t.il}`);
      }
      if (ct === null) {
        ct = t.ct;
        const ihdr = Buffer.from(t.head);
        ihdr.writeUInt32BE(h, 4);
        writeSync(fd, PNG_SIG);
        pngChunk(fd, "IHDR", ihdr);
        deflate.on("data", (c) => pngChunk(fd, "IDAT", c));
      }
      const f = t.raw[0], row = t.raw.subarray(1, 1 + w * bpp);
      // With no row above, Sub and Paeth predict from the left pixel, Average from half of it, Up from zero.
      if (f === 1 || f === 4) for (let x = bpp; x < row.length; x++) row[x] = (row[x] + row[x - bpp]) & 255;
      else if (f === 3) for (let x = bpp; x < row.length; x++) row[x] = (row[x] + (row[x - bpp] >> 1)) & 255;
      t.raw[0] = 0;
      if (!deflate.write(t.raw)) await once(deflate, "drain");
      n++;
    }
    const done = once(deflate, "end");
    deflate.end();
    await done;
    pngChunk(fd, "IEND", Buffer.alloc(0));
  } finally { closeSync(fd); }
  return n;
}
// Chromium can return a full-page PNG at the right size whose lower part is one flat colour, with no error, while the page
// has content there (a 3866x83332 page came back painted to about y=32500). A flat bottom band at least a viewport tall
// (and 1024 px) is therefore re-captured in tiles of at most TILE_PIXELS; the tiled PNG replaces the one-shot PNG only when
// it shows content lower down, so a page that really ends in empty space keeps its PNG and gets no note.
const TILE_PIXELS = 32e6;
async function fullPageShot(page, file, viewportH, splitHint, tileRows) {
  const shot = await page.screenshot({ path: file, fullPage: true });
  const scan = await inkScan(shot, 0), w = shot.readUInt32BE(16), h = shot.readUInt32BE(20);
  if (h - scan.flatFrom < Math.max(viewportH, 1024)) return { scan, note: "" };
  const tiled = file.replace(/\.png$/, "") + ".tiled.png";
  const rows = tileRows || Math.max(256, Math.min(8192, Math.floor(TILE_PIXELS / w)));
  try {
    const n = await captureTiles(page, tiled, w, h, rows);
    const again = await inkScan(readFileSync(tiled), 0);
    if (again.flatFrom <= scan.flatFrom + 64) { rmSync(tiled); return { scan, note: "" }; }
    renameSync(tiled, file);
    return { scan: again, note: `Chromium cut the full-page capture at y=${scan.flatFrom} of ${h} px; the PNG and page ink come from ${n} tiles` };
  } catch (e) {
    rmSync(tiled, { force: true });
    return { scan, note: `warning: the full-page PNG is one flat colour from y=${scan.flatFrom} to ${h} px and the tiled re-capture failed `
      + `(${String(e.message).split("\n")[0]}); if the page has content there, the PNG and page ink cover only the top (region checks still ran). Fix: ${splitHint}` };
  }
}
// Why an element is not fully visible, or "" when it is: size, hiding, document bounds, clipping ancestors, own clipped content.
// getBoundingClientRect is viewport-relative: compare it to document bounds only after adding the window scroll offset,
// so the verdict does not depend on where an earlier element screenshot left the page scrolled.
const clipped = (el) => {
  const clip = (v) => ["hidden", "clip", "auto", "scroll"].includes(v);
  const name = (n) => n.tagName.toLowerCase() + (n.id ? "#" + n.id : "") + (typeof n.className === "string" && n.className.trim() ? "." + n.className.trim().split(/\s+/)[0] : "");
  const r = el.getBoundingClientRect(), cs = getComputedStyle(el), out = [];
  if (r.width < 2 || r.height < 2) out.push("zero size");
  if (cs.display === "none" || cs.visibility === "hidden" || Number(cs.opacity) === 0) out.push("hidden");
  const d = document.documentElement, sx = window.scrollX, sy = window.scrollY;
  if (r.left + sx < -1 || r.top + sy < -1 || r.right + sx > d.scrollWidth + 1 || r.bottom + sy > d.scrollHeight + 1) out.push("outside the document");
  for (let a = el.parentElement; a; a = a.parentElement) {
    const s = getComputedStyle(a);
    if (!clip(s.overflowX) && !clip(s.overflowY)) continue;
    const b = a.getBoundingClientRect(), cut = [];
    if (clip(s.overflowX) && r.left < b.left - 1) cut.push(`left ${Math.round(b.left - r.left)}px`);
    if (clip(s.overflowX) && r.right > b.right + 1) cut.push(`right ${Math.round(r.right - b.right)}px`);
    if (clip(s.overflowY) && r.top < b.top - 1) cut.push(`top ${Math.round(b.top - r.top)}px`);
    if (clip(s.overflowY) && r.bottom > b.bottom + 1) cut.push(`bottom ${Math.round(r.bottom - b.bottom)}px`);
    if (cut.length) out.push(`cut by ${name(a)} (${cut.join(", ")})`);
  }
  if ((clip(cs.overflowX) || clip(cs.overflowY)) && (el.scrollHeight > el.clientHeight + 1 || el.scrollWidth > el.clientWidth + 1)) out.push("its own content is cut");
  return out.join("; ");
};
""" + PHONE_JS + r"""
const rows = [];
async function checkOne({ vp, st, engine, url, before }) {
  const row = { viewport: vp, engine, before, state: st.name, problems: [], notes: [], regions: 0, clipped: 0, minRegionInk: null, ink: 0, expectMissing: [] };
  const [w, h] = vp.split("x").map(Number);
  // reducedMotion: entrance animations finish at once, so a screenshot never catches a mid-fade frame.
  const page = await engines[engine].newPage({ viewport: { width: w, height: h }, deviceScaleFactor: 1, reducedMotion: "reduce", ...(job.phones ? { isMobile: true, hasTouch: true } : {}) });
  page.on("pageerror", (e) => row.problems.push("page error: " + e.message));
  // Set just before this check closes the page: a request still in flight then, such as a link prefetch, is cut off
  // by the check itself. A request the page aborted while it was open still counts.
  let closing = false;
  const abortedFetches = [];
  page.on("requestfailed", (r) => {
    const said = r.failure()?.errorText || "unknown error", why = /cancelled/i.test(said) ? "net::ERR_ABORTED" : said;   // WebKit's word for the same
    if (closing && why === "net::ERR_ABORTED") return;
    // A framework prefetches the pages a page links to and cancels those fetches freely, so an aborted fetch is judged
    // against the page's links just before closing: a fetch of anything else still counts.
    if (r.resourceType() === "fetch" && why === "net::ERR_ABORTED") { abortedFetches.push(r.url()); return; }
    // Chromium cancels a media preload and re-requests it by byte range, so an aborted media request is not a
    // failed load. A missing media file fails with its own error (net::ERR_FILE_NOT_FOUND) and still counts.
    if (r.resourceType() === "media" && why === "net::ERR_ABORTED") return;
    const url = r.url();
    row.problems.push(`request failed (${why}): ${url.length > 80 ? "…" + url.slice(-79) : url}`);
  });
  let waitFailed = false;
  const waitAll = async () => {
    for (const sel of job.waitFor) {
      try { await page.waitForSelector(sel, { state: "visible", timeout: job.waitTimeout }); }
      catch { waitFailed = true; row.problems.push(`wait-for timed out: ${sel}`); }
    }
  };
  try {
    for (const rt of job.routes) {
      const body = readFileSync(rt.file);
      await page.route(rt.glob, (route) => route.fulfill({ status: 200, contentType: rt.contentType, headers: { "access-control-allow-origin": "*" }, body }));
    }
    const came = await page.goto(url, { waitUntil: "load" });
    if (job.phones && came && came.status() >= 400) { row.problems.push(`the page answered ${came.status()}`); row.gone = true; }
    await waitAll();
    await page.waitForTimeout(job.settleMs);
    if (st.js) { await page.evaluate(st.js); await waitAll(); await page.waitForTimeout(job.settleMs); }
    const file = join(job.outdir, `${before ? "before-" : ""}${job.phones ? engine + "-" : ""}${vp}-${st.name}.png`);
    if (job.phones && !waitFailed) await phoneCheck(page, row);
    // One screenshot holds at most job.maxPixels; past it Chromium fails to capture or the PNG fails to decode,
    // so name the page size and the fix instead of passing on a browser error.
    const [pw, ph] = await page.evaluate(() => {
      const d = document.documentElement, b = document.body || d;
      return [Math.max(d.scrollWidth, b.scrollWidth), Math.max(d.scrollHeight, b.scrollHeight)];
    });
    const tooBig = (why) => `full page ${pw}x${ph} px (${Math.round(pw * ph / 1e6)} Mpx) ${why}: ${job.splitHint}`;
    row.file = file;
    if (pw * ph > job.maxPixels) {
      row.problems.push(tooBig(`is over the ${Math.round(job.maxPixels / 1e6)} Mpx one-screenshot limit`));
      row.ink = await ink(await page.screenshot({ path: file }), 0);
    } else {
      try {
        const shot = await fullPageShot(page, file, h, job.splitHint);
        row.ink = shot.scan.share;
        if (shot.note) row.notes.push(shot.note);
        if (row.ink < job.minInk) row.problems.push(`page blank (ink ${(row.ink * 100).toFixed(3)}%)`);
      } catch (e) {
        const why = String(e.message).split("\n")[0];
        if (!/Unable to capture screenshot|EncodingError|cannot be decoded/.test(why)) throw e;
        row.problems.push(tooBig(`could not be captured or decoded (${why})`));
      }
    }
    let text = "";
    for (const f of page.frames()) { try { text += "\n" + await f.evaluate(() => document.body ? document.body.innerText : ""); } catch {} }
    row.expectMissing = job.expect.filter((s) => !text.includes(s));
    if (row.expectMissing.length) row.problems.push("missing text: " + row.expectMissing.join(" | "));
    if (!waitFailed && (!job.regionsIn || job.regionsIn.includes(st.name))) {
      for (const sel of job.visible) {
        const els = await page.locator(sel).all();
        if (!els.length) { row.problems.push(`element not found: ${sel}`); continue; }
        for (let i = 0; i < els.length; i++) {
          row.regions++;
          const why = await els[i].evaluate(clipped);
          if (why) { row.clipped++; row.problems.push(`${sel}[${i}] not fully visible: ${why}`); }
        }
      }
      // Measure every region before any region screenshot: a screenshot scrolls its element (and any scroll ancestor)
      // into view, which would otherwise judge later regions in a scroll state the viewer never opened.
      const shots = [];
      for (const sel of job.regions) {
        const els = await page.locator(sel).all();
        if (!els.length) { row.problems.push(`region not found: ${sel}`); continue; }
        for (let i = 0; i < els.length; i++) {
          row.regions++;
          const why = await els[i].evaluate(clipped);
          if (why) { row.clipped++; row.problems.push(`region ${sel}[${i}] not fully visible: ${why}`); }
          shots.push([sel, i, els[i]]);
        }
      }
      for (const [sel, i, el] of shots) {
        let share = 0;
        try { share = await ink(await el.screenshot({ timeout: 5000 }), 0.12); }
        catch (e) { row.problems.push(`region ${sel}[${i}] not capturable: ${String(e.message).split("\n")[0]}`); continue; }
        row.minRegionInk = row.minRegionInk === null ? share : Math.min(row.minRegionInk, share);
        if (share < job.minInk) row.problems.push(`region ${sel}[${i}] blank (ink ${(share * 100).toFixed(3)}%)`);
      }
    }
  } catch (e) { row.problems.push("load failed: " + String(e.message).split("\n")[0]); }
  const links = await page.evaluate(() => [...document.links].map((a) => a.origin + a.pathname)).catch(() => []);
  for (const url of abortedFetches) {
    const { origin, pathname } = new URL(url);
    const target = origin + pathname;
    // Next.js also fetches a linked page's segment files, /page/__next.*.
    if (links.some((l) => target === l || target.startsWith(l + "/__next."))) continue;
    row.problems.push(`request failed (net::ERR_ABORTED): ${url.length > 80 ? "…" + url.slice(-79) : url}`);
  }
  closing = true;
  await page.close();
  return row;
}
const plan = [];
for (const engine of Object.keys(engines)) for (const vp of job.viewports) for (const st of job.states) {
  plan.push({ vp, st, engine, url: job.url, before: false });
  if (job.against) plan.push({ vp, st, engine, url: job.against, before: true });
}
// Four pages at once at most, and only for --phones: a dozen rows a state would take minutes one by one.
const next = plan.map((p, i) => [p, i]);
await Promise.all(Array.from({ length: job.phones ? 4 : 1 }, async () => { for (let p = next.shift(); p; p = next.shift()) rows[p[1]] = await checkOne(p[0]); }));
console.log(JSON.stringify({ rows }));
} finally { for (const b of Object.values(engines)) await b.close(); }
"""


def to_url(target: str) -> str:
    if "://" in target:
        return target
    p = Path(target).resolve()
    if not p.is_file():
        raise SystemExit(f"not a file: {p}")
    return p.as_uri()


def spec_rows(path: str, before: bool) -> list:
    """The rows a project's own test wrote with checkPhone: every size in both engines for each state, or it is no check."""
    rows = json.loads(Path(path).read_text(encoding="utf-8"))
    have = {(r["engine"], r["viewport"], r["state"]) for r in rows}
    gone = sorted({(e, v, s) for e in ("chromium", "webkit") for v in PHONES for s in {r["state"] for r in rows}} - have)
    if not rows or gone:
        raise ValueError(f"{path} lacks " + (", ".join(" ".join(g) for g in gone[:6]) if rows else "every row"))
    return [dict(r, before=before) for r in rows]


def named(pairs: list, flag: str) -> dict:
    """{name: reason} of repeated NAME=REASON values; an exception without its reason is refused."""
    out = {}
    for pair in pairs:
        name, sep, why = pair.rpartition("=")
        if not sep or not name.strip() or not why.strip():
            raise ValueError(f"{flag} needs NAME=REASON, got {pair!r}")
        out[name.strip()] = why.strip()
    return out


def places(problem: str) -> tuple:
    """A text fault and in how many places the page has it."""
    said = re.fullmatch(r"(.*) \((\d+) places\)", problem)
    return (said[1], int(said[2])) if said else (problem, 1)


def compare(rows: list, moved_ok: dict) -> list:
    """The rows of the page itself, each with the controls that left the place they had before. Only a size that was fine before counts:
    where a control could not be tapped, moving it is the repair."""
    place = lambda r: (r["engine"], r["viewport"], r["state"])  # noqa: E731
    before = {place(r): r for r in rows if r["before"]}
    out = [r for r in rows if not r["before"]]
    for row in out:
        old = before.get(place(row))
        if old is None:
            if before:
                row["notes"].append("new: the page before has no such state")
            continue
        # Words that were cut, wrapped or on top of others before are listed, not failed: the author did not break them. A control always fails.
        had = dict(map(places, old["problems"]))
        was = [x for x in row["problems"] if x.startswith("text ") and places(x)[1] <= had.get(places(x)[0], 0)]
        row["problems"] = [x for x in row["problems"] if x not in was]
        row["old_text"] = was
        row["notes"] += ["there before too: " + x for x in was]
        if old.get("gone") or not old.get("controls"):
            row["problems"].append("the page before did not open or holds no control; leave --against out for a screen that is new")
            continue
        if old["clipped"]:
            row["notes"].append("not compared: before the change a control could not be tapped here")
            continue
        now = {c["key"]: c for c in row.get("controls") or []}
        row["compared"] = True
        for c in old["controls"]:
            here = now.get(c["key"])
            shift = None if here is None else (here["x"] - c["x"], here["y"] - c["y"])
            if shift and max(map(abs, shift)) <= 1:
                continue
            text = f'"{c["name"]}" ' + ("is gone" if here is None else "moved " + " and ".join(
                f"{abs(d)}px {way}" for d, way in ((shift[0], "right" if shift[0] > 0 else "left"), (shift[1], "down" if shift[1] > 0 else "up")) if abs(d) > 1))
            why = moved_ok.get(c["name"]) or (moved_ok.get("*") if here else None)   # a control that is gone is named by itself
            row.setdefault("moved", {})[c["name"]] = (text.split('" ', 1)[1], why)
            row["notes" if why else "problems"].append(text + (f" ({why})" if why else " against the page before"))
    if before and out and not any(place(r) in before for r in out):
        for row in out:
            row["problems"].append("no state of the page before has this name, so nothing was compared")
    return out


def phone_line(rows: list, against: str) -> str:
    """The one line the PR body carries (bin/pr-landing-gate.py reads it)."""
    failing = sum(1 for r in rows if r["problems"])
    moved = {n: m for r in rows for n, m in r.get("moved", {}).items()}
    compared = sum(1 for r in rows if r.get("compared"))
    shifts = "not compared" if not against else "; ".join(f"{n} {how} ({why or 'NOT NAMED'})" for n, (how, why) in sorted(moved.items())) or "none"
    if against and compared < len(rows):
        shifts += f" ({compared} of {len(rows)} rows compared; the others are new or had a control out of reach before)"
    old = sorted({x for r in rows for x in r.get("old_text", [])})
    return (f"Phones checked: {', '.join(PHONES)} in WebKit and Chromium; {len({r['state'] for r in rows})} states; "
            f"{sum(r['regions'] for r in rows)} taps; {failing} of {len(rows)} rows failing; " + (f"text faults from before: {', '.join(old)}; " if old else "") + f"moved: {shifts}")


def table(rows: list, out: Path) -> str:
    lines = [
        f"Screenshots: {out}",
        "",
        "| viewport | state | page ink | elements checked | not fully visible | min region ink | result |",
        "|---|---|---|---|---|---|---|",
    ]
    for r in rows:
        mn = "-" if r["minRegionInk"] is None else f"{r['minRegionInk'] * 100:.2f}%"
        res = "PASS" if not r["problems"] else "FAIL: " + "; ".join(r["problems"])
        if r.get("notes"):
            res += "; note: " + "; ".join(r["notes"])
        lines.append(f"| {(r['engine'] + ' ') if r.get('controls') is not None else ''}{r['viewport']} | {r['state']} | {r['ink'] * 100:.2f}% | {r['regions']} | {r['clipped']} | {mn} | {res} |")
    return "\n".join(lines)


def main(argv: list) -> int:
    if argv[:1] == ["--phone-helper"] and len(argv) == 2:
        Path(argv[1]).write_text(PHONE_HELPER.replace("@@SIZES@@", json.dumps([list(map(int, p.split("x"))) for p in PHONES])), encoding="utf-8")
        print(argv[1])
        return 0
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("artifact")
    ap.add_argument("--out", required=True)
    ap.add_argument("--viewport", action="append", default=[])
    ap.add_argument("--state", action="append", default=[])
    ap.add_argument("--region", action="append", default=[])
    ap.add_argument("--visible", action="append", default=[])
    ap.add_argument("--regions-in", action="append", default=None)
    ap.add_argument("--expect", action="append", default=[])
    ap.add_argument("--min-ink", type=float, default=0.0005)
    ap.add_argument("--wait-for", action="append", default=[])
    ap.add_argument("--wait-timeout", type=int, default=30000)
    ap.add_argument("--route", action="append", default=[])
    ap.add_argument("--phones", action="store_true")
    ap.add_argument("--against", default="")
    ap.add_argument("--moved", action="append", default=[])
    ap.add_argument("--tap-skip", action="append", default=[])
    ap.add_argument("--split-hint", default="split it into smaller pages")
    a = ap.parse_args(argv)
    states = [{"name": "default", "js": ""}]
    for s in a.state:
        name, sep, js = s.partition("=")
        if not sep or not name or name == "default":
            print(f"bad --state {s!r}: use NAME=JS, NAME not 'default'", file=sys.stderr)
            return 2
        states.append({"name": name, "js": js})
    routes = []
    for r in a.route:
        glob, sep, file = r.rpartition("=")
        if not sep or not glob or not file:
            print(f"bad --route {r!r}: use GLOB=FILE", file=sys.stderr)
            return 2
        path = Path(file).resolve()
        if not path.is_file():
            print(f"bad --route {r!r}: fixture file not found: {path}", file=sys.stderr)
            return 2
        ctype = "application/json" if path.suffix == ".json" else (mimetypes.guess_type(path.name)[0] or "application/octet-stream")
        routes.append({"glob": glob, "file": str(path), "contentType": ctype})
    out = Path(a.out).resolve()
    try:
        moved_ok, tap_skip = named(a.moved, "--moved"), named(a.tap_skip, "--tap-skip")
    except ValueError as e:
        print(e, file=sys.stderr)
        return 2
    if a.phones and (a.viewport or len(states) > MAX_PHONE_STATES):
        print(f"--phones brings its own sizes and takes at most {MAX_PHONE_STATES} states", file=sys.stderr)
        return 2
    if not a.phones and (a.against or a.moved or a.tap_skip):
        print("--against, --moved and --tap-skip belong to --phones", file=sys.stderr)
        return 2
    if not a.phones and len(a.viewport or [1]) * len(states) > MAX_ROWS:
        print(f"{len(a.viewport or [1]) * len(states)} rows exceeds the cap of {MAX_ROWS}; split the check", file=sys.stderr)
        return 2
    if a.phones and a.artifact.endswith(".json"):
        try:
            return report(spec_rows(a.artifact, False) + (spec_rows(a.against, True) if a.against else []), a, out, moved_ok)
        except (OSError, ValueError, KeyError, TypeError) as e:
            print(f"not a result of checkPhone: {e}", file=sys.stderr)
            return 2
    job = {
        "url": to_url(a.artifact),
        "outdir": str(out),
        "phones": a.phones,
        "against": to_url(a.against) if a.against else "",
        "tapSkip": [{"css": css, "why": why} for css, why in tap_skip.items()],
        "viewports": list(PHONES) if a.phones else a.viewport or ["1440x900"],
        "states": states,
        "regions": a.region,
        "visible": a.visible,
        "regionsIn": a.regions_in,
        "expect": a.expect,
        "minInk": a.min_ink,
        "settleMs": SETTLE_MS,
        "waitFor": a.wait_for,
        "waitTimeout": a.wait_timeout,
        "routes": routes,
        "maxPixels": node_playwright.SCREENSHOT_MAX_PIXELS,
        "splitHint": a.split_hint,
    }
    job["playwright"], searched = node_playwright.find()
    if not job["playwright"]:
        print(node_playwright.not_found_message(searched), file=sys.stderr)
        return 2
    with tempfile.TemporaryDirectory() as tmp:
        job_path, run_path = Path(tmp) / "job.json", Path(tmp) / "run.mjs"
        job_path.write_text(json.dumps(job), encoding="utf-8")
        run_path.write_text(NODE_RUNNER, encoding="utf-8")
        proc = subprocess.run(["node", str(run_path), str(job_path)], capture_output=True, text=True)
    if proc.returncode == 2:
        print(proc.stderr.strip(), file=sys.stderr)
        return 2
    try:
        rows = json.loads(proc.stdout.strip().splitlines()[-1])["rows"]
    except (IndexError, ValueError, KeyError):
        print(proc.stdout + proc.stderr, file=sys.stderr)
        return 2
    return report(rows, a, out, moved_ok)


def report(rows: list, a, out: Path, moved_ok: dict) -> int:
    if a.phones:
        rows = compare(rows, moved_ok)
        for row in rows:
            if not row["regions"] and not row["problems"]:
                row["problems"].append("no control found to tap")
    text = table(rows, out)
    if a.phones:
        left = sorted({x for r in rows for x in r.get("left", [])})
        text += ("\n\nNot tapped, closed or parked off the screen: " + ", ".join(left) if left else "") + "\n\n" + phone_line(rows, a.against)
        try:   # side work: how often the check runs and what it finds, for the later look at real use
            import orchestrator_log
            orchestrator_log._append([dict(t="phones-check", at=int(time.time()), states=len({r["state"] for r in rows}), taps=sum(r["regions"] for r in rows),
                                           failing=sum(1 for r in rows if r["problems"]), compared=bool(a.against), own_test=a.artifact.endswith(".json"))], orchestrator_log.log_path())
        except Exception:  # noqa: BLE001 - a log that cannot be written never fails a check
            pass
    out.mkdir(parents=True, exist_ok=True)
    (out / "pass-table.md").write_text(text + "\n", encoding="utf-8")
    print(text)
    return 1 if any(r["problems"] for r in rows) else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
