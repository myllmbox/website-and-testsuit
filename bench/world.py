#!/usr/bin/env python3
"""world.py — visual-world agent harness (single self-contained HTML world, browser preview, iterate until done).

Run an autonomous agent against an OpenAI-compatible endpoint:

    ./bench/world.py --model hy4.1-flash --url http://127.0.0.1:8000 \
        --out bench/results/hy41--world/20261227-world

Or open a preview workspace for a human/coding agent (live URL + preview.mjs screenshot tool):

    ./bench/world.py --serve-only --out /tmp/world

The agent gets tools: read_file, write_file, edit_file, list_files, preview, finish.
`preview` renders index.html in headless Chromium, captures console/page errors, network requests and
screenshots, and feeds the screenshots back to a vision-capable model. The agent edits, looks, fixes,
iterates, and decides when the world is finished.
"""
import argparse
import base64
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
PREVIEW_MJS = HERE / "preview.mjs"
DEFAULT_PROMPT = HERE / "prompts" / "world-text.txt"
ALLOWED_EXT = {".html", ".htm", ".css", ".js", ".mjs", ".md", ".txt", ".json", ".svg"}
MAX_FILE_CHARS = 500_000

SEED_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>The Ember Isles — preview</title>
<style>
  html, body { margin: 0; height: 100%; overflow: hidden; background: #0c1220; color: #e8edf7;
    font-family: ui-sans-serif, system-ui, sans-serif; }
  #stage { position: fixed; inset: 0; background: radial-gradient(ellipse at 50% 30%, #213b5c, #0b1020 68%); }
  .hint { position: fixed; left: 24px; bottom: 20px; font: 13px ui-monospace, monospace; opacity: .65; }
</style>
</head>
<body>
<div id="stage"></div>
<div class="hint">The Ember Isles — start building your world here.</div>
</body>
</html>
"""

SYSTEM_PROMPT = """You are a coding agent building an original interactive visual in a single self-contained HTML file.

You work inside a workspace with an index.html and can use these tools:
- list_files: see the workspace files.
- read_file({path}): read a text file.
- write_file({path, content}): write a complete file (start with index.html).
- edit_file({path, old, new, replace_all?}): replace an exact substring in a file.
- preview({seconds?, times?, eval_js?}): render index.html in headless Chromium. Returns JSON with
  consoleErrors, pageErrors, externalRequests, a DOM summary and screenshot paths; if vision is enabled
  you will also receive the screenshot image(s) in the next message. Use eval_js to inspect live state
  (e.g. "document.querySelector('#hud')?.textContent" or "window.__diag").
- finish({summary, force?}): declare the world complete. The harness runs a final preview first and
  rejects finish if there are console/page errors or no visual element, unless force=true.

How to work:
1. Build the world in index.html using write_file (all HTML, CSS and JavaScript inline).
2. Call preview early, look carefully at the screenshot, read console/page errors, and fix them with
   edit_file or write_file. Iterate on both correctness and visual quality: composition, lighting,
   materials, depth, motion, UI polish, responsiveness.
3. Inspect from more than one time point if the scene is animated or has a loading transition.
4. Do not stop early. Keep previewing and improving until the world genuinely matches the prompt and
   you are satisfied. Then call finish.
5. Hard constraints: one self-contained HTML file; no external assets, libraries, fonts, CDNs, images,
   fetch or network calls; no console errors; no blank screen; works offline in current Chrome at
   1280x720. Do not copy an existing demo. Aim for a distinctive, polished, fun-to-watch result.
"""

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "list_files",
            "description": "List files in the workspace.",
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "Read a file in the workspace.",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": "Write a file in the workspace (creates directories). Use for index.html or new files.",
            "parameters": {
                "type": "object",
                "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
                "required": ["path", "content"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "edit_file",
            "description": "Replace an exact substring in a workspace file. Use for targeted fixes.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "old": {"type": "string"},
                    "new": {"type": "string"},
                    "replace_all": {"type": "boolean"},
                },
                "required": ["path", "old", "new"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "preview",
            "description": "Render index.html in Chromium, return console/page errors and DOM summary, and take screenshots. Set seconds or times (seconds after load), and optional eval_js to inspect the live page.",
            "parameters": {
                "type": "object",
                "properties": {
                    "seconds": {"type": "number", "description": "Screenshot this many seconds after load (default 1.5)."},
                    "times": {"type": "array", "items": {"type": "number"}, "description": "Screenshot at these seconds after load (max 3)."},
                    "eval_js": {"type": "string", "description": "Optional JavaScript expression evaluated after the screenshots."},
                },
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "finish",
            "description": "Declare the world complete after previewing it. The harness runs a final preview and validates it.",
            "parameters": {
                "type": "object",
                "properties": {
                    "summary": {"type": "string"},
                    "force": {"type": "boolean", "description": "Finish even if the final preview still has errors."},
                },
                "required": ["summary"],
                "additionalProperties": False,
            },
        },
    },
]


def log(*a):
    print(*a, flush=True)


def make_handler(directory: Path):
    class H(SimpleHTTPRequestHandler):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, directory=str(directory), **kwargs)

        def do_GET(self):
            if self.path.split("?", 1)[0] == "/favicon.ico":
                self.send_response(204)
                self.end_headers()
                return
            super().do_GET()

        def end_headers(self):
            self.send_header("Cache-Control", "no-store, max-age=0")
            super().end_headers()

        def log_message(self, *args):
            pass

    return H


def start_server(directory: Path, host: str, port: int):
    srv = ThreadingHTTPServer((host, port), make_handler(directory))
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv


class Workspace:
    def __init__(self, out: Path, prompt: str, host: str, port: int):
        self.out = out
        self.host = host
        self.port = port
        self.out.mkdir(parents=True, exist_ok=True)
        (self.out / "shots").mkdir(exist_ok=True)
        self.prompt_path = self.out / "prompt.txt"
        if not self.prompt_path.exists():
            self.prompt_path.write_text(prompt)
        if not (self.out / "index.html").exists():
            (self.out / "index.html").write_text(SEED_HTML)
        self.server = start_server(self.out, host, port)
        self.url = f"http://{host}:{port}/index.html"
        self.step = 0
        self.last_preview = None
        self.last_preview_mtime = None

    def close(self):
        try:
            self.server.shutdown()
            self.server.server_close()
        except Exception:
            pass

    def safe_path(self, rel: str) -> Path:
        if not isinstance(rel, str) or not rel.strip():
            raise ValueError("path is required")
        p = (self.out / rel).resolve()
        if not (p == self.out or self.out in p.parents):
            raise ValueError("path escapes the workspace")
        if p != self.out and p.suffix.lower() not in ALLOWED_EXT:
            raise ValueError(f"file type not allowed: {p.suffix}")
        return p

    def list_files(self):
        return sorted(str(p.relative_to(self.out)) for p in self.out.rglob("*") if p.is_file()
                      and "shots" not in p.parts and p.name not in {"transcript.json", "result.json"})

    def read_file(self, rel):
        p = self.safe_path(rel)
        if not p.is_file():
            raise ValueError(f"no such file: {rel}")
        data = p.read_text(errors="replace")
        if len(data) > 80_000:
            raise ValueError(f"file too large to read ({len(data)} chars); read pieces or inspect via preview eval_js")
        return data

    def write_file(self, rel, content):
        if not isinstance(content, str):
            raise ValueError("content must be a string")
        if len(content) > MAX_FILE_CHARS:
            raise ValueError(f"content too large ({len(content)} chars > {MAX_FILE_CHARS})")
        p = self.safe_path(rel)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content)
        return {"ok": True, "path": rel, "chars": len(content), "lines": content.count("\n") + 1}

    def edit_file(self, rel, old, new, replace_all=False):
        if not isinstance(old, str) or not old:
            raise ValueError("old must be a non-empty string")
        if not isinstance(new, str):
            raise ValueError("new must be a string")
        p = self.safe_path(rel)
        if not p.is_file():
            raise ValueError(f"no such file: {rel}")
        s = p.read_text(errors="replace")
        n = s.count(old)
        if n == 0:
            raise ValueError("old text not found — read the file and match it exactly")
        if n > 1 and not replace_all:
            raise ValueError(f"old text appears {n} times; give more context or pass replace_all=true")
        s2 = s.replace(old, new) if replace_all else s.replace(old, new, 1)
        if len(s2) > MAX_FILE_CHARS:
            raise ValueError("resulting file too large")
        p.write_text(s2)
        return {"ok": True, "path": rel, "replaced": n if replace_all else 1, "chars": len(s2)}

    def preview(self, times=None, seconds=None, eval_js=""):
        if times is None:
            times = [float(seconds) if seconds is not None else 1.5]
        times = [max(0.0, min(20.0, float(t))) for t in list(times)[:3]]
        if not times:
            times = [1.5]
        self.step += 1
        odir = self.out / "shots" / f"step-{self.step:02d}"
        cmd = ["node", str(PREVIEW_MJS), "--url", self.url + f"?t={time.time_ns()}",
               "--out", str(odir), "--times", ",".join(str(t) for t in times),
               "--width", "1280", "--height", "720"]
        if eval_js:
            cmd += ["--eval-js", str(eval_js)]
        t0 = time.time()
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=90)
        if r.returncode != 0:
            return {"ok": False, "error": (r.stderr or r.stdout)[-3000:], "seconds": round(time.time() - t0, 2)}, []
        try:
            rep = json.loads(r.stdout.strip().splitlines()[-1])
        except Exception as e:
            return {"ok": False, "error": f"preview output not JSON: {e}: {r.stdout[-1000:]}"}, []
        rep["seconds"] = round(time.time() - t0, 2)
        self.last_preview = rep
        self.last_preview_mtime = (self.out / "index.html").stat().st_mtime if (self.out / "index.html").exists() else 0
        (odir / "preview.json").write_text(json.dumps(rep, indent=1))
        return rep, rep.get("shots", [])

    def validate(self, rep):
        errs = []
        if not rep.get("ok"):
            if rep.get("pageErrors"):
                errs.append("pageErrors: " + " | ".join(rep["pageErrors"])[:500])
            if rep.get("consoleErrors"):
                errs.append("consoleErrors: " + " | ".join(rep["consoleErrors"])[:500])
            if not rep.get("pageErrors") and not rep.get("consoleErrors") and rep.get("error"):
                errs.append(rep["error"][:300])
        ex = rep.get("externalRequests") or []
        if ex:
            errs.append("external requests found (not self-contained): " + ", ".join(ex[:4]))
        sm = rep.get("summary") or {}
        visual = len(sm.get("canvases") or []) + int(sm.get("svgs") or 0)
        if visual == 0:
            errs.append("no canvas or svg found — nothing visual to judge")
        idx = self.out / "index.html"
        if not idx.exists() or idx.stat().st_size < 500:
            errs.append("index.html missing or too small")
        return errs


def chat(base_url: str, token: str, model: str, messages, tools, max_tokens: int, temperature: float, top_p: float, thinking: bool):
    body = {
        "model": model,
        "messages": messages,
        "tools": tools,
        "tool_choice": "auto",
        "max_tokens": max_tokens,
        "temperature": temperature,
        "top_p": top_p,
    }
    if thinking:
        body["chat_template_kwargs"] = {"enable_thinking": True}
    data = json.dumps(body).encode()
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    url = base_url.rstrip("/") + "/v1/chat/completions"
    last = None
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, data=data, headers=headers)
            with urllib.request.urlopen(req, timeout=1800) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            msg = e.read().decode(errors="replace")[:2000]
            last = f"HTTP {e.code}: {msg}"
            if 400 <= e.code < 500:
                break
        except Exception as e:
            last = str(e)
        time.sleep(2 + attempt * 3)
    raise RuntimeError(f"completion failed: {last}")


def sanitize_messages(messages):
    out = []
    for m in messages:
        c = m.get("content")
        if isinstance(c, list):
            c2 = []
            for part in c:
                if part.get("type") == "image_url":
                    c2.append({"type": "image_url", "note": "<screenshot attached>"})
                else:
                    c2.append(part)
            c = c2
        mm = {k: v for k, v in m.items() if k != "content"}
        mm["content"] = c
        out.append(mm)
    return out


def execute_tool(ws: Workspace, name: str, args: dict, step: int):
    if name == "list_files":
        return {"ok": True, "files": ws.list_files()}, []
    if name == "read_file":
        return {"ok": True, "path": args.get("path"), "content": ws.read_file(args.get("path"))}, []
    if name == "write_file":
        return ws.write_file(args.get("path"), args.get("content", "")), []
    if name == "edit_file":
        return ws.edit_file(args.get("path"), args.get("old", ""), args.get("new", ""), bool(args.get("replace_all", False))), []
    if name == "preview":
        rep, shots = ws.preview(times=args.get("times"), seconds=args.get("seconds"), eval_js=args.get("eval_js", ""))
        return rep, shots
    if name == "finish":
        rep, shots = ws.preview(times=[1.5])
        errs = ws.validate(rep)
        if errs and not args.get("force"):
            return {"ok": False, "error": "final preview failed validation — fix these and finish again, or pass force=true",
                    "issues": errs, "preview": rep}, shots
        return {"ok": True, "finished": True, "summary": args.get("summary", ""), "validation": errs,
                "preview": rep}, shots
    raise ValueError(f"unknown tool: {name}")


def build_image_message(shots):
    parts = [{"type": "text", "text": "Browser preview screenshot(s) from your preview tool result. Look at the rendered image and continue iterating."}]
    for s in shots:
        try:
            b64 = base64.b64encode(Path(s["path"]).read_bytes()).decode()
            parts.append({"type": "image_url", "image_url": {"url": "data:image/png;base64," + b64}})
        except Exception:
            pass
    return {"role": "user", "content": parts}


def run_agent(ws: Workspace, args):
    prompt = Path(args.prompt).read_text()
    messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": prompt},
    ]
    transcript = []
    usage_total = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    t0 = time.time()
    finished = False
    final_summary = ""
    finish_rep = None
    tool_calls_count = 0
    vision = not args.no_vision
    for step in range(1, args.max_steps + 1):
        if time.time() - t0 > args.max_seconds:
            log(f"· budget: max_seconds {args.max_seconds}s reached")
            break
        log(f"· step {step}/{args.max_steps} · asking {args.model} …")
        try:
            resp = chat(args.url, args.token, args.model, messages, TOOLS, args.max_tokens, args.temperature, args.top_p, not args.no_thinking)
        except Exception as e:
            log(f"✗ {e}")
            if vision and "image" in str(e).lower() or "vision" in str(e).lower():
                vision = False
                log("· retrying without screenshot images (model endpoint rejected images)")
                clean = [m for m in messages if not (isinstance(m.get("content"), list) and any(p.get("type") == "image_url" for p in m["content"]))]
                messages = clean
                continue
            break
        usage = resp.get("usage") or {}
        for k in usage_total:
            usage_total[k] += int(usage.get(k) or 0)
        msg = resp["choices"][0]["message"]
        tool_calls = msg.get("tool_calls") or []
        content = msg.get("content") or ""
        if content:
            log("  assistant:", re.sub(r"\s+", " ", content)[:240])
        assistant = {"role": "assistant", "content": content}
        if tool_calls:
            assistant["tool_calls"] = tool_calls
        messages.append(assistant)
        transcript.append({"step": step, "assistant": content, "tool_calls": [tc.get("function", {}).get("name") for tc in tool_calls]})
        if not tool_calls:
            log("  (no tool call — nudging)")
            nudge = "Use the tools to build and improve index.html. Call preview after edits, inspect the screenshot and errors, and keep iterating until you call finish."
            messages.append({"role": "user", "content": nudge})
            continue
        image_added = False
        for tc in tool_calls:
            fn = tc.get("function") or {}
            name = fn.get("name")
            raw = fn.get("arguments") or "{}"
            try:
                targs = json.loads(raw) if isinstance(raw, str) else raw
            except Exception as e:
                result, shots = {"ok": False, "error": f"invalid arguments JSON: {e}"}, []
            else:
                try:
                    result, shots = execute_tool(ws, name, targs if isinstance(targs, dict) else {}, step)
                except Exception as e:
                    result, shots = {"ok": False, "error": str(e)}, []
            tool_calls_count += 1
            brief = ""
            if name == "preview":
                brief = f"preview ok={result.get('ok')} errs={len(result.get('pageErrors') or []) + len(result.get('consoleErrors') or [])} shots={len(shots)}"
            elif name == "finish":
                brief = f"finish ok={result.get('ok')} {result.get('error', '')}"
            elif result.get("error"):
                brief = f"{name} error: {result['error'][:120]}"
            else:
                brief = f"{name} ok"
            log(f"  → {name}: {brief}")
            messages.append({"role": "tool", "tool_call_id": tc.get("id", f"call_{step}"), "name": name,
                             "content": json.dumps(result, ensure_ascii=False)[:20000]})
            if name == "preview" and vision and shots and not image_added:
                messages.append(build_image_message(shots))
                image_added = True
            if name == "finish" and result.get("ok"):
                finished = True
                final_summary = result.get("summary", "")
                finish_rep = result.get("preview")
                break
        if finished:
            break
        # keep transcript file current
        (ws.out / "transcript.json").write_text(json.dumps({
            "model": args.model, "url": args.url, "prompt": str(Path(args.prompt).resolve()),
            "elapsed_s": round(time.time() - t0, 1), "usage": usage_total,
            "messages": sanitize_messages(messages), "steps": transcript,
        }, ensure_ascii=False, indent=1))
    elapsed = round(time.time() - t0, 1)
    (ws.out / "transcript.json").write_text(json.dumps({
        "model": args.model, "url": args.url, "prompt": str(Path(args.prompt).resolve()),
        "elapsed_s": elapsed, "usage": usage_total,
        "messages": sanitize_messages(messages), "steps": transcript,
    }, ensure_ascii=False, indent=1))
    result = {
        "status": "finished" if finished else "max_steps_or_budget",
        "model": args.model, "url": args.url, "elapsed_s": elapsed,
        "steps": len(transcript), "tool_calls": tool_calls_count, "usage": usage_total,
        "summary": final_summary, "final_preview": finish_rep or ws.last_preview,
        "workspace": str(ws.out), "shots": sorted(str(p.relative_to(ws.out)) for p in (ws.out / "shots").rglob("*.png")),
    }
    (ws.out / "result.json").write_text(json.dumps(result, ensure_ascii=False, indent=1))
    log(f"· {'✓ finished' if finished else '· stopped (budget)'} · {len(transcript)} steps · {elapsed}s · "
        f"{usage_total.get('total_tokens', 0)} tokens · {ws.out}")
    return 0 if finished else 2


def main():
    ap = argparse.ArgumentParser(description="visual-world agent harness (single HTML world + browser preview loop)")
    ap.add_argument("--out", help="workspace/output directory (default bench/results/world/<timestamp>)")
    ap.add_argument("--prompt", default=str(DEFAULT_PROMPT), help="task prompt file")
    ap.add_argument("--url", default="http://127.0.0.1:8000", help="OpenAI-compatible base URL")
    ap.add_argument("--model", default="hy4.1-flash", help="served model name")
    ap.add_argument("--token", default=os.environ.get("OPENAI_API_KEY", os.environ.get("API_KEY", "")), help="bearer token")
    ap.add_argument("--host", default="127.0.0.1", help="preview HTTP bind host")
    ap.add_argument("--port", type=int, default=8734, help="preview HTTP port")
    ap.add_argument("--serve-only", action="store_true", help="create workspace + live preview server, no model loop")
    ap.add_argument("--max-steps", type=int, default=24)
    ap.add_argument("--max-seconds", type=int, default=2400)
    ap.add_argument("--max-tokens", type=int, default=16000, help="per assistant turn")
    ap.add_argument("--temperature", type=float, default=0.7)
    ap.add_argument("--top-p", type=float, default=0.95)
    ap.add_argument("--no-thinking", action="store_true", help="disable model thinking via chat_template_kwargs")
    ap.add_argument("--no-vision", action="store_true", help="do not send preview screenshots back to the model")
    args = ap.parse_args()
    if not args.out:
        args.out = str(HERE / "results" / "world" / time.strftime("%Y%m%d-%H%M%S") + "-world")
    out = Path(args.out).resolve()
    prompt = Path(args.prompt).read_text()
    ws = Workspace(out, prompt, args.host, args.port)
    log(f"· workspace: {out}")
    log(f"· live preview: http://{args.host}:{args.port}/index.html")
    log(f"· screenshot/console tool: node {PREVIEW_MJS.relative_to(ROOT)} --url {ws.url} --out {out / 'shots' / 'manual'}")
    try:
        if args.serve_only:
            log("· serve-only: edit index.html; previews refresh on the next browser load/preview.mjs call. Ctrl-C to stop.")
            while True:
                time.sleep(3600)
        return run_agent(ws, args)
    except KeyboardInterrupt:
        return 130
    finally:
        ws.close()


if __name__ == "__main__":
    sys.exit(main())
