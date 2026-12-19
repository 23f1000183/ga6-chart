"""
GA6 'The chart without a CSV' agent - runs on GitHub Actions.

Polls the GA6 night-chart status every 30 s. When a chart opens it:
  1. renders the chart page in headless Chromium and saves its HTML/text/screenshot/network data
  2. an LLM (via AI Pipe) writes + runs an extraction script until it gets a valid report.json
  3. commits + pushes those three files, builds the commit permalink
  4. submits the permalink to /night-chart-submit and retries (with feedback) until full marks

Secrets (repo Settings > Secrets > Actions): GA6_EMAIL, GA6_QUIZSIGN, AIPIPE_TOKEN.
Nothing secret is written to the repo; URLs are never printed (logs are public).
"""
import json
import re
import os
import pathlib
import subprocess
import sys
import time
import traceback
import urllib.parse

import requests
from playwright.sync_api import sync_playwright

BASE = "https://exam.sanand.workers.dev"
QID = "q-night-chart-server"
EMAIL = os.environ["GA6_EMAIL"].strip()
SIGN = os.environ["GA6_QUIZSIGN"].strip()
REPO = pathlib.Path.cwd()
TMP = pathlib.Path("/tmp/night")
CAPTURE = TMP / "capture"
END = time.time() + int(os.environ.get("RUN_MINUTES", "350")) * 60
MAX_ATTEMPTS = 5
PARAMS = {"email": EMAIL, "quizSign": SIGN, "questionId": QID}
CHART_URL = BASE + "/questionData?" + urllib.parse.urlencode(PARAMS)

TASK = """Extract exact revenue from an interactive chart and publish a public GitHub report.json.
Accuracy determines marks. Publish a JSON object with "assignment" (the ID shown on your chart)
and "values" (date codes mapped to whole-dollar integers). Missing or wrong dates score zero.
Include README.md and extract.txt at the same commit; put the extraction script or reproducible
agent instructions in extract.txt.
Example: {"assignment":"YOUR-ID","values":{"D01":12345,"D02":67890}}.
Do not publish sign-in links, tokens or student emails."""

# ---------- keep secrets out of the (public) Actions logs ----------
SECRET_FORMS = {
    v for s in (EMAIL, SIGN)
    for v in (s, urllib.parse.quote(s, safe=""), urllib.parse.quote_plus(s))
    if v
}
for s in SECRET_FORMS:
    print(f"::add-mask::{s}", flush=True)


def clean(text):
    text = str(text)
    for s in sorted(SECRET_FORMS, key=len, reverse=True):
        text = text.replace(s, "***")
    return text


def log(*a):
    print(time.strftime("%Y-%m-%d %H:%M:%S UTC  ", time.gmtime()) + clean(" ".join(map(str, a))), flush=True)


def sh(cmd):
    r = subprocess.run(cmd, shell=True, cwd=REPO, capture_output=True, text=True)
    return r.returncode, (r.stdout or "") + (r.stderr or "")


# ---------- exam endpoints ----------
def status():
    r = requests.get(BASE + "/night-chart-status", params=PARAMS, timeout=30,
                     headers={"Cache-Control": "no-store"})
    if not r.ok:
        raise RuntimeError(f"status HTTP {r.status_code} (quizSign expired?)")
    return r.json()


BROWSER_HEADERS = {
    "Content-Type": "application/json",
    "Origin": BASE,
    "Referer": BASE + "/tds-2026-09-ga6",
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"),
    "Accept": "*/*",
}


def submit_via_browser(link):
    """POST exactly like the GA6 page does: fetch() from a real Chromium page on the exam origin."""
    with sync_playwright() as p:
        b = p.chromium.launch()
        pg = b.new_page()
        try:
            pg.goto(BASE + "/tds-2026-09-ga6", wait_until="domcontentloaded", timeout=60000)
        except Exception:
            pass
        res = pg.evaluate("""async ([email, sign, url]) => {
            const r = await fetch('/night-chart-submit', {method: 'POST',
                headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({email, quizSign: sign, url})});
            let d; try { d = await r.json(); } catch (e) { d = {error: 'HTTP ' + r.status}; }
            if (!r.ok && !d.error) d.error = 'HTTP ' + r.status;
            return d; }""", [EMAIL, SIGN, link])
        b.close()
    return res


def submit_via_requests(link):
    r = requests.post(BASE + "/night-chart-submit", timeout=120, headers=BROWSER_HEADERS,
                      data=json.dumps({"email": EMAIL, "quizSign": SIGN, "url": link}))
    try:
        data = r.json()
    except Exception:
        data = {"error": r.text[:300]}
    if not r.ok:
        data.setdefault("error", f"HTTP {r.status_code}")
    return data


def submit(perma, nwo, sha):
    """Try the official permalink first; only if the server itself errors, try other valid forms."""
    variants = [perma,
                f"https://github.com/{nwo}/blob/{sha}/report.json?raw=true",
                f"https://raw.githubusercontent.com/{nwo}/{sha}/report.json"]
    res = {"error": "not submitted"}
    for v in variants:
        for name, fn in (("browser", submit_via_browser), ("requests", submit_via_requests)):
            try:
                res = fn(v)
            except Exception as e:
                res = {"error": f"{name} submit failed: {e}"}
            log(f"submit[{name}] {v.split('/')[-1] if 'raw.git' not in v else 'raw'} ->", json.dumps(res)[:300])
            if "correct" in res or "score" in res:
                return res                      # graded
            if "redirect" not in str(res.get("error", "")).lower() and "failed" not in str(res.get("error", "")):
                return res                      # a real validation error - report it back
    return res


# ---------- capture chart ----------
CODE_RE = re.compile(r"\bD\d{2,3}\b")
NUM_RE = re.compile(r"(?:[$₹€£]\s?)?\d{1,3}(?:,\d{3})+(?:\.\d+)?|(?:[$₹€£]\s?)\d+(?:\.\d+)?|\b\d+(?:\.\d+)?\b")

# JS run inside the chart page: reads the data the chart library keeps on its elements
# (d3 __data__, Chart.js, Plotly, Highcharts, ECharts), point positions, axis ticks.
STRUCT_JS = r"""() => {
  const CODE = /^\s*D\d{2,3}\s*$/;
  const recs = [];
  const numKeys = o => Object.keys(o).filter(k => typeof o[k] === 'number' && isFinite(o[k]));
  const pickNum = o => {
    const ks = numKeys(o); if (!ks.length) return null;
    const pref = ks.find(k => /rev|value|amount|sales|total|usd|money|y$/i.test(k));
    return o[pref || ks[ks.length - 1]];
  };
  const fromObj = (o, src) => {
    if (!o || typeof o !== 'object' || Array.isArray(o)) return;
    const code = Object.values(o).find(v => typeof v === 'string' && CODE.test(v));
    const v = pickNum(o);
    if (code && v !== null) recs.push({code: code.trim(), value: v, src});
  };
  const fromAny = (d, src, depth) => {
    if (depth > 3 || d == null) return;
    if (Array.isArray(d)) { d.slice(0, 500).forEach(x => fromAny(x, src, depth + 1)); return; }
    if (typeof d === 'object') { fromObj(d, src);
      for (const k of Object.keys(d).slice(0, 40)) { const v = d[k]; if (v && typeof v === 'object') fromAny(v, src, depth + 1); } }
  };
  try { document.querySelectorAll('svg *').forEach(e => { if (e.__data__ !== undefined) fromAny(e.__data__, 'd3', 0); }); } catch (e) {}
  try { const C = window.Chart; const inst = C && (C.instances ? Object.values(C.instances) : []);
    (inst || []).forEach(ch => { const d = ch.data || ch.config.data; const labels = d.labels || [];
      d.datasets.forEach(ds => ds.data.forEach((v, i) => {
        const n = typeof v === 'number' ? v : (v && (v.y ?? v.value));
        const code = typeof labels[i] === 'string' && CODE.test(labels[i]) ? labels[i] : (v && v.x);
        if (typeof n === 'number' && typeof code === 'string' && CODE.test(code)) recs.push({code: code.trim(), value: n, src: 'chartjs'});
        else if (v && typeof v === 'object') fromObj(v, 'chartjs'); })); }); } catch (e) {}
  try { document.querySelectorAll('.js-plotly-plot').forEach(gd => (gd.data || []).forEach(t => (t.x || []).forEach((x, i) => {
        if (typeof x === 'string' && CODE.test(x) && typeof t.y[i] === 'number') recs.push({code: x.trim(), value: t.y[i], src: 'plotly'}); }))); } catch (e) {}
  try { (window.Highcharts && Highcharts.charts || []).forEach(ch => ch && ch.series.forEach(se => se.points.forEach(pt => {
        const code = pt.category || pt.name; if (typeof code === 'string' && CODE.test(code)) recs.push({code: code.trim(), value: pt.y, src: 'highcharts'}); }))); } catch (e) {}
  try { if (window.echarts) document.querySelectorAll('div').forEach(el => { const ins = echarts.getInstanceByDom(el); if (!ins) return;
        const op = ins.getOption(); const cats = ((op.xAxis || [])[0] || {}).data || [];
        (op.series || []).forEach(se => (se.data || []).forEach((v, i) => { const n = typeof v === 'number' ? v : (v && (Array.isArray(v.value) ? v.value[1] : v.value));
          const c = cats[i] && (cats[i].value || cats[i]); if (typeof c === 'string' && CODE.test(c) && typeof n === 'number') recs.push({code: c.trim(), value: n, src: 'echarts'}); })); }); } catch (e) {}

  // point positions (screen coordinates): circles / small markers and line-path vertices
  const pts = [];
  document.querySelectorAll('svg circle, svg ellipse').forEach(c => { const r = c.getBoundingClientRect();
    if (r.width > 0 && r.width < 40) pts.push({x: r.x + r.width / 2, y: r.y + r.height / 2, kind: 'marker'}); });
  document.querySelectorAll('svg path, svg polyline').forEach(p => {
    const fill = getComputedStyle(p).fill; const d = p.getAttribute('d') || p.getAttribute('points') || '';
    if (!(fill === 'none' || fill === 'transparent' || fill === 'rgba(0, 0, 0, 0)')) return;
    if (/[CcSsQqTtAaHhVv]/.test(d.replace(/e[-+]/g, ''))) return;     // only straight polylines
    const nums = (d.match(/-?\d*\.?\d+(?:e[-+]?\d+)?/g) || []).map(Number);
    if (nums.length < 8) return;
    const m = p.getScreenCTM(); if (!m) return;
    for (let i = 0; i + 1 < nums.length; i += 2) { const x = nums[i], y = nums[i + 1];
      pts.push({x: m.a * x + m.c * y + m.e, y: m.b * x + m.d * y + m.f, kind: 'vertex'}); } });

  // numeric axis ticks (for the y scale) and code labels (for x)
  const ticks = [], codes = [];
  document.querySelectorAll('svg text, svg tspan, div, span').forEach(e => {
    if (e.children.length) return; const t = (e.textContent || '').trim(); const r = e.getBoundingClientRect();
    if (!r.width) return;
    if (CODE.test(t)) codes.push({code: t, x: r.x + r.width / 2, y: r.y + r.height / 2});
    const m = t.replace(/[$₹€£,\s]/g, '').match(/^(-?\d+(?:\.\d+)?)([kKmM]?)$/);
    if (m) { let v = parseFloat(m[1]); if (/k/i.test(m[2])) v *= 1e3; if (/m/i.test(m[2])) v *= 1e6;
      ticks.push({v, x: r.x + r.width / 2, y: r.y + r.height / 2}); } });
  return {recs, pts: pts.slice(0, 600), ticks, codes};
}"""


def fit(xs, ys):
    """least-squares line y = a*x + b"""
    n = len(xs)
    mx, my = sum(xs) / n, sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    if sxx == 0:
        return None
    a = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sxx
    return a, my - a * mx


def structure_probe(page):
    """Chart-library data + per-point hovering. Returns (data_votes, point_records, geom_values, codes)."""
    try:
        st = page.evaluate(STRUCT_JS)
    except Exception as e:
        log("structure probe failed:", str(e)[:200])
        return [], [], {}, []
    data = st.get("recs", [])
    labels = st.get("codes", [])
    # unique points, by x (one per date) - prefer markers, else line vertices
    pts = [p for p in st.get("pts", []) if p["kind"] == "marker"] or [p for p in st.get("pts", [])]
    uniq = []
    for p_ in sorted(pts, key=lambda q: q["x"]):
        if not uniq or abs(p_["x"] - uniq[-1]["x"]) > 3:
            uniq.append(p_)
    # x position -> date code, from the axis labels (handles axes that label only every 2nd date)
    code_of = {}
    lab = sorted({(round(l["x"]), int(l["code"].strip()[1:])) for l in labels})
    width = max(len(l["code"].strip()) - 1 for l in labels) if labels else 2
    if len(lab) >= 2:
        f = fit([x for x, _ in lab], [n for _, n in lab])
        if f:
            for i, p_ in enumerate(uniq):
                n = round(f[0] * p_["x"] + f[1])
                if n >= 1:
                    code_of[i] = f"D{n:0{width}d}"
    # hover each point exactly (and slightly around it) and record tooltips
    base = set(page.inner_text("body").splitlines())
    recs = []
    for i, p_ in enumerate(uniq[:200]):
        for dx, dy in ((0, 0), (0, -3), (2, 0), (-2, 0), (0, 3)):
            try:
                page.mouse.move(1, 1)                 # leave, so the next hover fires fresh events
                page.wait_for_timeout(30)
                page.mouse.move(p_["x"] + dx, p_["y"] + dy, steps=3)
                page.wait_for_timeout(120)
                txt = page.inner_text("body")
            except Exception:
                continue
            new = [l.strip() for l in txt.splitlines() if l.strip() and l not in base]
            if new:
                recs.append({"x": p_["x"], "y": p_["y"], "tag": "point", "code": code_of.get(i),
                             "text": " | ".join(new)[:400]})
                break
    page.mouse.move(1, 1)
    # geometry estimate (last resort): y pixel -> value from the numeric axis ticks
    geom = {}
    ticks = st.get("ticks", [])
    if ticks and uniq and code_of:
        left = min(t["x"] for t in ticks)
        ycol = [t for t in ticks if abs(t["x"] - left) < 60]
        if len(ycol) >= 2:
            f = fit([t["y"] for t in ycol], [t["v"] for t in ycol])
            if f:
                for i, p_ in enumerate(uniq):
                    if i in code_of:
                        geom[code_of[i]] = round(f[0] * p_["y"] + f[1])
    codes = sorted(set(code_of.values()) | {d["code"] for d in data}, key=lambda c: int(c[1:]))
    log(f"structure probe: {len(data)} library data points, {len(uniq)} chart points, "
        f"{len(recs)} point tooltips, {len(codes)} codes")
    return data, recs, geom, codes


def hover_probe(page, step=4, levels=12):
    """Hover every chart element (several points on each) and sweep the plot densely.
    Returns (records, label_positions). Each record: {"x","y","tag","text"} where text is the text
    that appeared (tooltip) while the mouse was there."""
    records, seen = [], set()
    base = set(page.inner_text("body").splitlines())

    def snap(x, y, tag):
        try:
            txt = page.inner_text("body")
        except Exception:
            return
        new = [l.strip() for l in txt.splitlines() if l.strip() and l not in base]
        if new:
            t = " | ".join(new)[:400]
            records.append({"x": round(x, 1), "y": round(y, 1), "tag": tag, "text": t})
            seen.add(t)

    # axis/legend labels that look like date codes, with their positions
    labels = page.evaluate(r"""() => {
        const out = []; const re = /^\s*D\d{2,3}\s*$/;
        for (const e of document.querySelectorAll('body *')) {
            if (e.children.length) continue;
            const t = (e.textContent || '').trim();
            if (re.test(t)) { const r = e.getBoundingClientRect(); out.push({code: t, x: r.x + r.width / 2, y: r.y + r.height / 2}); }
        }
        return out; }""")

    charts = [c for c in page.query_selector_all("svg, canvas") if (c.bounding_box() or {}).get("width", 0) >= 150]
    for ci, ch in enumerate(charts[:3]):
        cb = ch.bounding_box()
        if ch.evaluate("e => e.tagName.toLowerCase()") == "svg":
            for i, el in enumerate(ch.query_selector_all("rect, path, circle, ellipse, polygon, line, g")[:800]):
                try:
                    bb = el.bounding_box()
                    if not bb or bb["width"] < 1 and bb["height"] < 1:
                        continue
                    if bb["width"] > 0.9 * cb["width"] and bb["height"] > 0.9 * cb["height"]:
                        continue  # background
                    cx = bb["x"] + bb["width"] / 2
                    for fy in (0.5, 0.15, 0.85):
                        y = bb["y"] + bb["height"] * fy
                        page.mouse.move(cx, y)
                        page.wait_for_timeout(90)
                        snap(cx, y, f"el{i}")
                except Exception:
                    pass
        # dense sweep across the whole plot area
        for k in range(levels):
            y = cb["y"] + cb["height"] * (0.04 + 0.92 * k / max(levels - 1, 1))
            x = cb["x"] + 1
            while x < cb["x"] + cb["width"]:
                page.mouse.move(x, y)
                page.wait_for_timeout(25)
                snap(x, y, f"sweep{ci}")
                x += step
    page.mouse.move(1, 1)
    log(f"hover probe: {len(records)} tooltip sightings, {len(seen)} distinct texts, {len(labels)} axis labels")
    return records, labels


def deterministic_extract(records, labels, page_text, sdata=(), scodes=()):
    """Read exact values from the chart library's data and tooltip text. Returns (values, codes, notes)."""
    from collections import Counter, defaultdict
    tip_codes = {c for r in records for c in CODE_RE.findall(r["text"])}
    codes = sorted(set(CODE_RE.findall(page_text)) | {l["code"].strip() for l in labels}
                   | tip_codes | set(scodes), key=lambda c: int(c[1:]))
    votes = defaultdict(Counter)
    notes = []
    for d in sdata:
        v = d.get("value")
        if isinstance(v, (int, float)) and abs(v - round(v)) < 1e-6:
            votes[d["code"]][int(round(v))] += 3        # the chart's own data: strongest evidence
    point_xs = [(r["x"], r["code"]) for r in records if r.get("code")]
    for r in records:
        t = r["text"]
        nums = NUM_RE.findall(t)
        if not nums:
            continue
        if r.get("code") and not CODE_RE.findall(t):
            in_text = [r["code"]]
            money = [n for n in nums if re.search(r"[$₹€£,]", n)] or nums
            votes[in_text[0]][max(int(float(re.sub(r"[^\d.]", "", n))) for n in money)] += 1
            continue
        # prefer money-looking numbers (currency sign or thousands separators), else the largest
        money = [n for n in nums if re.search(r"[$₹€£,]", n)] or nums
        val = max(int(float(re.sub(r"[^\d.]", "", n))) for n in money)
        in_text = CODE_RE.findall(t)
        if len(set(in_text)) == 1:
            votes[in_text[0]][val] += 1
        elif not in_text and point_xs:
            nx, nc = min(point_xs, key=lambda q: abs(q[0] - r["x"]))
            if abs(nx - r["x"]) < 15:
                votes[nc][val] += 0.5
        elif not in_text and labels:
            nearest = min(labels, key=lambda l: abs(l["x"] - r["x"]))
            if abs(nearest["x"] - r["x"]) < 40:
                votes[nearest["code"].strip()][val] += 0.5   # weaker evidence: matched by position
    values = {}
    for c in codes:
        if votes[c]:
            (v, n), *rest = votes[c].most_common()
            values[c] = v
            if rest:
                notes.append(f"{c}: conflicting tooltip values {dict(votes[c])}, using {v}")
    return values, codes, notes


def find_assignment(page_text):
    m = re.search(r"Assignment(?:\s*ID)?\s*[:#]?\s*([A-Za-z0-9_-]{6,})", page_text, re.I)
    if m:
        return m.group(1)
    m = re.search(r"\b[0-9a-f]{20,40}\b", page_text)
    return m.group(0) if m else None


LAST_PROBE = None
PROBE_STEP = 4


def capture_chart():
    CAPTURE.mkdir(parents=True, exist_ok=True)
    for f in CAPTURE.glob("*"):
        f.unlink()
    (TMP / "chart_url.txt").write_text(CHART_URL, encoding="utf-8")
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(viewport={"width": 1600, "height": 1000})
        responses = []
        page.on("response", lambda r: responses.append(r))
        page.goto(CHART_URL, wait_until="networkidle", timeout=90000)
        page.wait_for_timeout(5000)
        global LAST_PROBE
        try:
            sdata, precs, geom, scodes = structure_probe(page)
            recs, labels = hover_probe(page, step=PROBE_STEP)
            recs = precs + recs
            LAST_PROBE = (recs, labels, page.inner_text("body"), sdata, geom, scodes)
            lines = [f"[x={r['x']} y={r['y']} {r['tag']}] {r['text']}" for r in recs]
            uniq = list(dict.fromkeys(r["text"] for r in recs))
            (CAPTURE / "hover_tooltips.txt").write_text(
                "AXIS LABELS: " + json.dumps(labels) + "\n\nDISTINCT TOOLTIP TEXTS:\n" + "\n".join(uniq)
                + "\n\nALL SIGHTINGS (position, tooltip):\n" + "\n".join(lines[:3000]), encoding="utf-8")
        except Exception as e:
            LAST_PROBE = None
            log("hover probe failed:", e)
        (CAPTURE / "page.html").write_text(page.content(), encoding="utf-8")
        (CAPTURE / "page_text.txt").write_text(page.inner_text("body"), encoding="utf-8")
        try:
            page.screenshot(path=str(CAPTURE / "page.png"), full_page=True)
        except Exception:
            pass
        # dump any JS globals that look like data
        try:
            g = page.evaluate("""() => {
                const out = {};
                for (const k of Object.keys(window)) {
                  try { const v = window[k];
                    if (v && typeof v === 'object' && !(v instanceof Node) && k.length < 40) {
                      const s = JSON.stringify(v); if (s && s.length < 500000) out[k] = JSON.parse(s);
                    } } catch (e) {}
                }
                return out; }""")
            (CAPTURE / "window_globals.json").write_text(json.dumps(g, indent=1)[:2_000_000], encoding="utf-8")
        except Exception:
            pass
        for i, r in enumerate(responses):
            try:
                ct = r.headers.get("content-type", "")
                if any(k in ct for k in ("json", "javascript", "text", "csv", "svg")):
                    name = "".join(c if c.isalnum() or c in "._-" else "_" for c in r.url.split("?")[0][-50:])
                    (CAPTURE / f"resp_{i:03d}_{name}.txt").write_text(
                        r.url.split("?")[0] + "\n\n" + r.text(), encoding="utf-8")
            except Exception:
                pass
        browser.close()
    log("Captured files:", ", ".join(sorted(f.name for f in CAPTURE.iterdir())))


# ---------- LLM agent via AI Pipe ----------
AIPIPE = os.environ.get("AIPIPE_TOKEN", "").strip()
MODEL = "gpt-4.1"                    # stronger model; mini guessed values last time
LLM_URL = "https://aipipe.org/openai/v1/chat/completions"   # AI Pipe OpenAI proxy (OpenRouter side is out of credits)
for _k in (AIPIPE, os.environ.get("GEMINI_API_KEY", "").strip()):
    if _k:
        print(f"::add-mask::{_k}", flush=True)
MESSAGES = []          # conversation kept across retries within one open window
LAST_CODE = ""

SYSTEM = """You are an expert data-extraction agent solving a timed exam task unattended.
You write ONE complete Python 3 script per reply, inside a single ```python code block, nothing else.
The script runs on Ubuntu with: stdlib, requests, beautifulsoup4, lxml, playwright (chromium installed).
Environment variables available to the script:
  CAPTURE_DIR = folder with captured files of the rendered chart page (page.html, page_text.txt,
                window_globals.json, resp_*.txt network responses, page.png)
  CHART_URL   = the live chart URL (secret: read it ONLY from os.environ, never hard-code or print it)
The script must PRINT to stdout exactly one JSON object and nothing else:
  {"assignment": "<ID shown on the chart>", "values": {"D01": 12345, "D02": 67890, ...}}
Every date code on the chart must be present; values are exact whole-dollar integers.
NEVER hard-code, invent, estimate, scale, interpolate or round values (e.g. multiplying "bucket" numbers) - estimates
score ZERO. Only exact whole-dollar revenue figures count. Where to find them, in order:
  1. hover_tooltips.txt - text that appeared when each point was hovered (tooltips). Usually exact.
  2. data embedded in page.html / scripts / resp_*.txt (decode any encoding or obfuscation).
  3. If neither has every value, write a Playwright script that opens CHART_URL, hovers over EACH
     data point (or sweeps the mouse across the plot) and reads the tooltip text / fetched data.
Every date code shown on the chart's axis must have a value.
If the numbers are only available interactively, use playwright (sync API, headless) on CHART_URL:
hover each point / read tooltips / evaluate JS on the page.
Never print emails, tokens or URLs."""


# ---------- AI providers: Gemini (free) first, AI Pipe as fallback ----------
GEMINI_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
GEMINI_BASE = "https://generativelanguage.googleapis.com/v1beta/openai"
_GEMINI_MODELS = None
_LAST_GOOD = None


def gemini_models():
    """Candidate models, best first: newest Flash models, then newest Flash-Lite ones.
    (Names change often, and the big models are sometimes overloaded.)"""
    global _GEMINI_MODELS
    if _GEMINI_MODELS is not None:
        return _GEMINI_MODELS
    flash, lite = [], []
    try:
        r = requests.get(GEMINI_BASE + "/models", timeout=30,
                         headers={"Authorization": f"Bearer {GEMINI_KEY}"})
        ids = [m["id"].split("/")[-1] for m in r.json().get("data", [])]
        bad = ("image", "tts", "audio", "live", "embed", "thinking", "exp", "8b", "omni")

        def ver(i):
            nums = re.findall(r"\d+(?:\.\d+)?", i)
            return (float(nums[0]) if nums else 0, "preview" not in i, -len(i))
        for i in ids:
            if i.startswith("gemini-") and "flash" in i and not any(b in i for b in bad):
                (lite if "lite" in i else flash).append(i)
        flash.sort(key=ver, reverse=True)
        lite.sort(key=ver, reverse=True)
    except Exception as e:
        log("could not list Gemini models:", e)
    _GEMINI_MODELS = (flash[:2] + lite[:3]) or ["gemini-flash-lite-latest", "gemini-flash-latest"]
    log("Gemini models to try:", ", ".join(_GEMINI_MODELS))
    return _GEMINI_MODELS


def chat(payload, timeout=60):
    """POST an OpenAI-style chat request to all Gemini candidate models AT ONCE and return the
    first successful answer (the free models are often overloaded or slow); AI Pipe is the
    fallback. Returns the response JSON."""
    global _LAST_GOOD
    import concurrent.futures as cf
    errors = []

    def call(name, url, key, model, t):
        r = requests.post(url, timeout=t, headers={"Authorization": f"Bearer {key}"},
                          json=dict(payload, model=model))
        if not r.ok:
            raise RuntimeError(f"{model} HTTP {r.status_code}: {r.text[:120]}")
        return model, r.json()

    if GEMINI_KEY:
        models = gemini_models()
        pool = cf.ThreadPoolExecutor(max_workers=len(models))
        futs = [pool.submit(call, "Gemini", GEMINI_BASE + "/chat/completions", GEMINI_KEY, m, timeout)
                for m in models]
        try:
            for f in cf.as_completed(futs, timeout=timeout + 5):
                try:
                    model, j = f.result()
                except Exception as e:
                    errors.append(str(e)[:150])
                    continue
                if model != _LAST_GOOD:
                    _LAST_GOOD = model
                    log("Using AI model", model)
                pool.shutdown(wait=False, cancel_futures=True)
                return j
        except cf.TimeoutError:
            errors.append(f"Gemini: no answer within {timeout}s")
        pool.shutdown(wait=False, cancel_futures=True)
        log("Gemini failed:", " | ".join(errors)[:400])
    if AIPIPE:
        try:
            return call("AI Pipe", LLM_URL, AIPIPE, MODEL, timeout)[1]
        except Exception as e:
            errors.append(str(e)[:150])
    raise RuntimeError("All AI providers failed: " + " | ".join(errors))


def llm(messages):
    return chat({"messages": messages, "temperature": 0})["choices"][0]["message"]["content"] or ""


def capture_context(limit=90000):
    parts = []
    order = {"hover_tooltips.txt": 0, "page_text.txt": 1}
    files = sorted(CAPTURE.iterdir(), key=lambda f: (order.get(f.name, 2), f.name))
    for f in files:
        if f.suffix == ".png":
            continue
        t = f.read_text(encoding="utf-8", errors="ignore")
        parts.append(f"=== FILE {f.name} ({len(t)} chars; showing up to 20000) ===\n{t[:20000]}")
    return clean("\n\n".join(parts)[:limit])


def run_script(code):
    path = TMP / "extract.py"
    path.write_text(code, encoding="utf-8")
    env = dict(os.environ, CAPTURE_DIR=str(CAPTURE), CHART_URL=CHART_URL)
    for k in ("AIPIPE_TOKEN", "GEMINI_API_KEY", "GA6_QUIZSIGN", "GA6_EMAIL", "GITHUB_TOKEN"):
        env.pop(k, None)
    try:
        r = subprocess.run([sys.executable, str(path)], cwd=TMP, env=env,
                           capture_output=True, text=True, timeout=180)
        return r.stdout, r.stderr
    except subprocess.TimeoutExpired:
        return "", "Script timed out after 180 s"


def parse_report(out):
    try:
        m = re.search(r"\{.*\}", out, re.S)
        d = json.loads(m.group(0))
        if isinstance(d.get("assignment"), str) and isinstance(d.get("values"), dict) and d["values"]:
            d["values"] = {str(k): int(round(float(v))) for k, v in d["values"].items()}
            return d
    except Exception:
        pass
    return None


def ask_llm(feedback):
    """Agent loop: model writes a script, we run it, feed back output until a valid report."""
    global LAST_CODE
    import base64
    if not MESSAGES:
        content = [{"type": "text", "text": "TASK:\n" + TASK + "\n\nCAPTURED PAGE DATA:\n" + capture_context()}]
        png = CAPTURE / "page.png"
        if png.exists():
            content.append({"type": "image_url", "image_url": {
                "url": "data:image/png;base64," + base64.b64encode(png.read_bytes()).decode()}})
        MESSAGES[:] = [{"role": "system", "content": SYSTEM}, {"role": "user", "content": content}]
    elif feedback:
        MESSAGES.append({"role": "user", "content":
            f"Grader result for the last report: {feedback}. Some values are wrong or missing. "
            "Re-examine the data carefully and write an improved script."})
    for step in range(1, 7):
        log(f"LLM step {step} ({MODEL})")
        reply = llm(MESSAGES)
        MESSAGES.append({"role": "assistant", "content": reply})
        m = re.search(r"```(?:python)?\s*(.*?)```", reply, re.S)
        if not m:
            MESSAGES.append({"role": "user", "content": "Reply with one ```python code block only."})
            continue
        code = m.group(1)
        out, err = run_script(code)
        log("script stdout:", out[-800:], "| stderr:", err[-600:])
        report = parse_report(out)
        if report:
            LAST_CODE = code
            (REPO / "report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
            (REPO / "extract.txt").write_text(
                "# Extraction script (generated by an LLM agent via AI Pipe).\n"
                "# Run with CAPTURE_DIR=<saved chart page files> and CHART_URL=<your chart link>.\n\n"
                + clean(code), encoding="utf-8")
            (REPO / "README.md").write_text(
                "# GA6 - The chart without a CSV\n\n"
                "`report.json` holds revenue values extracted from the interactive chart by an "
                "unattended agent running on GitHub Actions (see `extract.txt` and "
                "`.github/workflows/night-chart.yml`).\n", encoding="utf-8")
            return
        MESSAGES.append({"role": "user", "content": clean(
            f"Script output was not a valid report.\nSTDOUT:\n{out[-3000:]}\nSTDERR:\n{err[-3000:]}\n"
            "Fix it and reply with the full corrected script.")})
    log("LLM could not produce a valid report this attempt.")


def valid_report():
    try:
        d = json.loads((REPO / "report.json").read_text(encoding="utf-8"))
        ok = isinstance(d.get("assignment"), str) and isinstance(d.get("values"), dict) and d["values"]
        if ok:
            d["values"] = {k: int(round(float(v))) for k, v in d["values"].items()}
            (REPO / "report.json").write_text(json.dumps(d, indent=2), encoding="utf-8")
            log("report.json:", d["assignment"], len(d["values"]), "values")
        return bool(ok)
    except Exception as e:
        log("report.json invalid:", e)
        return False


def scrub_files():
    for name in ("report.json", "extract.txt", "README.md"):
        f = REPO / name
        if f.exists():
            t = f.read_text(encoding="utf-8")
            if "quizSign" in t or any(s in t for s in SECRET_FORMS):
                f.write_text(clean(t).replace("quizSign", "SIGN"), encoding="utf-8")
                log("Removed secret text from", name)
    if not (REPO / "README.md").exists():
        (REPO / "README.md").write_text("# GA6 night chart report\n\nreport.json extracted by an AI agent.\n")
    if not (REPO / "extract.txt").exists():
        (REPO / "extract.txt").write_text("Values extracted by an LLM agent from the rendered chart page and its data.\n")


def publish():
    scrub_files()
    sh("git add report.json extract.txt README.md")
    sh('git commit -m "Update report"')
    sh("git pull --rebase")
    code, out = sh("git push")
    if code:
        log("git push failed:", out[-500:])
    _, sha = sh("git rev-parse HEAD")
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    link = f"https://github.com/{repo}/blob/{sha.strip()}/report.json"
    log("Permalink:", link)
    return link


# ---------- main loop ----------
MAX_GRADED = 6          # the server grades at most 30 reports per chart - spend them carefully


def write_report(assignment, values, method):
    (REPO / "report.json").write_text(json.dumps({"assignment": assignment, "values": values}, indent=2),
                                      encoding="utf-8")
    (REPO / "extract.txt").write_text(method, encoding="utf-8")
    (REPO / "README.md").write_text(
        "# GA6 - The chart without a CSV\n\n`report.json` holds revenue values read from the interactive "
        "chart's tooltips by an unattended agent on GitHub Actions (see `extract.txt` and "
        "`agent/night_agent.py`).\n", encoding="utf-8")


EXTRACT_METHOD = """Extraction method (automated, see agent/night_agent.py):
1. Open the chart URL in headless Chromium (Playwright).
2. Hover the mouse over every SVG element of the chart (centre, top and bottom of each bar/point)
   and sweep the whole plot area in a dense grid, recording any tooltip text that appears.
3. Parse each tooltip: the date code (e.g. D07) and the money value shown (e.g. $72,100).
   Tooltips without a code are matched to the nearest x-axis label.
4. Take the value seen most often for each date code; require every date code on the chart.
5. Write {"assignment": <ID shown on the chart>, "values": {code: whole-dollar integer}}.
"""


def plausible(values, codes):
    """Reject placeholder or invented reports."""
    if not codes or set(values) != set(codes):
        return False, f"covers {len(values)}/{len(codes)} date codes"
    v = list(values.values())
    if v == list(range(1, len(v) + 1)) or len(set(v)) == 1 or min(v) < 1:
        return False, "values look like placeholders"
    return True, ""


def handle_window():
    """One open window. Prefer exact tooltip values parsed by code; the LLM is only a fallback,
    and its numbers must appear in the captured tooltips. Few graded submissions."""
    global PROBE_STEP
    feedback, graded, tries, last_values = "", 0, 0, None
    MESSAGES.clear()
    while True:
        st = status()
        if not st.get("active"):
            log("Window closed.")
            return
        if float(st.get("score") or 0) >= 1:
            return
        if graded >= MAX_GRADED or tries >= 20:
            log(f"Stopping for this window (graded={graded}, tries={tries}).")
            return
        tries += 1
        PROBE_STEP = 4 if tries == 1 else 2          # denser sweep on later tries
        capture_chart()
        values, codes, assignment, method = {}, [], None, EXTRACT_METHOD
        if LAST_PROBE:
            recs, labels, page_text, sdata, geom, scodes = LAST_PROBE
            values, codes, notes = deterministic_extract(recs, labels, page_text, sdata, scodes)
            assignment = find_assignment(page_text)
            for n in notes:
                log("note:", n)
            log(f"tooltip parse: {len(values)}/{len(codes)} codes, assignment={assignment}")
        ok, why = plausible(values, codes)
        if not (ok and assignment):
            log("Tooltip parse incomplete (" + (why or "no assignment id") + "); asking the AI.")
            ask_llm(feedback or ("Tooltip parsing found " + json.dumps(values) + " for codes " + json.dumps(codes)
                                 + ". Fill the gaps by hovering the missing points with Playwright."))
            d = {}
            try:
                d = json.loads((REPO / "report.json").read_text(encoding="utf-8"))
                ai_vals = {k: int(v) for k, v in d.get("values", {}).items()}
            except Exception:
                ai_vals = {}
            tip_nums = set()
            for d in (LAST_PROBE[3] if LAST_PROBE else []):
                tip_nums.add(int(round(d["value"])))
            for r in (LAST_PROBE[0] if LAST_PROBE else []):
                tip_nums |= {int(float(re.sub(r"[^\d.]", "", n))) for n in NUM_RE.findall(r["text"])}
            merged = dict(ai_vals)
            merged.update(values)                     # exact tooltip values always win
            invented = [k for k, v in merged.items() if k not in values and tip_nums and v not in tip_nums]
            if invented:
                log("AI values not seen in any tooltip (not submitting them):", invented)
            ok, why = plausible(merged, codes or sorted(merged))
            if not ok or invented:
                log("Still no trustworthy report:", why or "unverified AI values")
                geom = LAST_PROBE[4] if LAST_PROBE else {}
                if tries >= 3 and geom and graded < 2:
                    gv = dict(geom)
                    gv.update(values)
                    gok, _ = plausible(gv, codes or sorted(gv))
                    if gok and assignment:
                        log("Submitting a best-effort report read from the chart geometry.")
                        values = gv
                        method = EXTRACT_METHOD + "\nMissing values were read from point positions against the axis scale.\n"
                        write_report(assignment, values, method)
                        link = publish()
                        _, sha = sh("git rev-parse HEAD")
                        res = submit(link, os.environ.get("GITHUB_REPOSITORY", ""), sha.strip())
                        log("Submission result:", json.dumps(res)[:400])
                        if "correct" in res or "score" in res:
                            graded += 1
                            last_values = values
                            feedback = f"{res.get('correct')}/{res.get('total')} exact values correct"
                        if float(res.get("score") or 0) >= 1:
                            (REPO / "stop.flag").write_text("done")
                            return
                continue
            values, assignment = merged, assignment or d.get("assignment")
            method = EXTRACT_METHOD + "\nGaps were filled by an AI-written Playwright script, verified against tooltips.\n"
        if values == last_values:
            log("Same values as the last graded report - re-probing more densely instead of resubmitting.")
            continue
        write_report(assignment, values, method)
        link = publish()
        _, sha = sh("git rev-parse HEAD")
        res = submit(link, os.environ.get("GITHUB_REPOSITORY", ""), sha.strip())
        log("Submission result:", json.dumps(res)[:400])
        err = str(res.get("error", ""))
        if "correct" in res or "score" in res:
            graded += 1
            last_values = values
        if float(res.get("score") or 0) >= 1:
            log("FULL MARKS!")
            (REPO / "stop.flag").write_text("done")
            return
        if "distinct reports have been graded" in err:
            log("Server grading limit reached for this chart - stopping.")
            return
        if "correct" in res:
            feedback = f"{res.get('correct')}/{res.get('total')} exact values correct"
        elif "redirect" in err.lower() or err.startswith("HTTP 5"):
            time.sleep(60)


def main():
    log("Watcher started; will run until", time.strftime("%H:%M UTC", time.gmtime(END)))
    while time.time() < END:
        try:
            st = status()
            score = float(st.get("score") or 0)
            if score >= 1:
                log("Best score is already", score, "- nothing to do.")
                (REPO / "stop.flag").write_text("done")
                return
            if not st.get("active"):
                log("not open | best score", score)
            else:
                log("*** CHART IS OPEN *** deadline:", st.get("deadline"))
                handle_window()
                if (REPO / "stop.flag").exists():
                    return
        except Exception:
            log("error:", traceback.format_exc()[-1200:])
        time.sleep(30)
    log("Time budget used up; the next run takes over.")


if __name__ == "__main__":
    sys.exit(main())
