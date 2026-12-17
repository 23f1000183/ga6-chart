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
def hover_probe(page):
    """Hover every small chart element and sweep across the plot; record any text that appears
    (tooltips), plus attributes/<title> of each element. Exact values usually show up here."""
    out = []
    base = set(page.inner_text("body").splitlines())
    seen = set()

    def snap(tag):
        try:
            txt = page.inner_text("body")
        except Exception:
            return
        new = [l.strip() for l in txt.splitlines() if l.strip() and l not in base]
        key = "\n".join(new)
        if new and key not in seen:
            seen.add(key)
            out.append(f"[{tag}] " + " | ".join(new)[:500])

    els = page.query_selector_all("svg circle, svg rect, svg path, svg g, [data-label], [data-value], [data-index]")
    out.append(f"=== {len(els)} candidate chart elements ===")
    for i, el in enumerate(els[:600]):
        try:
            info = el.evaluate("""e => { const t = e.querySelector && e.querySelector('title');
                const attrs = {}; for (const a of e.attributes) if (!['d','style','class','fill','stroke'].includes(a.name) || a.name.startsWith('data')) attrs[a.name] = a.value.slice(0,80);
                return {tag: e.tagName, title: t ? t.textContent : null, aria: e.getAttribute('aria-label'), attrs}; }""")
            if info.get("title") or info.get("aria") or any(k.startswith("data") for k in info["attrs"]):
                out.append(f"<el{i}> {json.dumps(info)[:400]}")
            bb = el.bounding_box()
            if not bb or bb["width"] > 60 or bb["height"] > 400 or bb["width"] == 0:
                continue
            page.mouse.move(bb["x"] + bb["width"] / 2, bb["y"] + bb["height"] / 2)
            page.wait_for_timeout(120)
            snap(f"hover el{i} {info['tag']}")
        except Exception:
            pass
    out.append("=== sweep ===")
    for sel in ("canvas", "svg"):
        for el in page.query_selector_all(sel)[:2]:
            bb = el.bounding_box()
            if not bb or bb["width"] < 200:
                continue
            for fy in (0.3, 0.5, 0.7, 0.9):
                x = bb["x"] + 2
                while x < bb["x"] + bb["width"]:
                    page.mouse.move(x, bb["y"] + bb["height"] * fy)
                    page.wait_for_timeout(35)
                    snap(f"sweep {sel} x={int(x - bb['x'])} y={int(fy * 100)}%")
                    x += 5
    log(f"hover probe: {len(seen)} distinct tooltip texts")
    return "\n".join(out)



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
        try:
            (CAPTURE / "hover_tooltips.txt").write_text(hover_probe(page), encoding="utf-8")
        except Exception as e:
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
NEVER estimate, scale, interpolate or round values (e.g. multiplying "bucket" numbers) - estimates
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
def handle_window():
    """One open window: extract, publish once per new report, submit; re-extract only on graded feedback."""
    feedback = ""
    MESSAGES.clear()
    extractions = 0
    last_link = None
    last_err_wait = 30
    while True:
        st = status()
        if not st.get("active"):
            log("Window closed.")
            return
        if float(st.get("score") or 0) >= 1:
            return
        if last_link is None:
            if extractions >= 4:
                log("No more extraction attempts this window.")
                return
            extractions += 1
            capture_chart()
            ask_llm(feedback)
            if not valid_report():
                feedback = "report.json was missing or invalid"
                continue
            last_link = publish()
        _, sha = sh("git rev-parse HEAD")
        sha = sha.strip()
        nwo = os.environ.get("GITHUB_REPOSITORY", "")
        res = submit(last_link, nwo, sha)
        log("Submission result:", json.dumps(res)[:400])
        if float(res.get("score") or 0) >= 1:
            log("FULL MARKS!")
            (REPO / "stop.flag").write_text("done")
            return
        if "correct" in res:                       # graded but not perfect -> improve the extraction
            feedback = f"{res.get('correct')}/{res.get('total')} exact values correct"
            last_link = None
            continue
        err = str(res.get("error", ""))
        if "redirect" in err.lower() or "failed" in err.lower() or err.startswith("HTTP 5"):
            log(f"Server-side error; resubmitting the same report in {last_err_wait}s (no new commit).")
            time.sleep(last_err_wait)
            last_err_wait = min(last_err_wait * 2, 300)
            continue
        feedback = err or "submission rejected"     # validation error about our report
        last_link = None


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
