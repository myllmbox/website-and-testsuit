# myllmbox.com — model report

The source of [myllmbox.com](https://myllmbox.com): a head-to-head report of local LLM stacks. Pick any two entries and the
page scores them side by side on four blocks: spec sheet, gauntlet speed, visual quality and throughput, all from measured
data.

Anyone can add an entry: run the same two scripts against your serve, build the entry, open a pull request.
**How: [CONTRIBUTING.md](CONTRIBUTING.md).**

## What's here

| path | what |
|---|---|
| `static/` | the site: `index.html`, `app.js` (scores and draws everything in the browser), `styles.css`, `report.json` (all the data), `report.js` (the same data as a script), `runs/<id>/` (every gauntlet page), `prompts/` |
| `bench/` | the measuring tools: `gauntlet.py`, `site.py`, `test.py` (the engine both use), `make-entry.py`, `prompts/` |
| `results/<id>/` | raw runs a pull request brings for review (archived and removed after the merge) |
| `AGENTS.md` | how it all works, for people and coding agents |

## View it locally

```bash
python3 -m http.server 8400 -d static     # → http://localhost:8400
```

`?a=<id>&b=<id>` picks the two entries (ids are in `static/report.json`).


## Visual worlds — agent harness

`bench/world.py` runs the interactive visual task in [`bench/prompts/world-text.txt`](bench/prompts/world-text.txt)
as an agent loop, or opens a preview workspace for a coding agent / human:

```bash
# autonomous agent (OpenAI-compatible endpoint; vision-capable model recommended)
./bench/world.py --model hy4.1-flash --url http://127.0.0.1:8000 \
    --out bench/results/world/20261227-hy41-world

# workspace + live preview server only (no model loop)
./bench/world.py --serve-only --out /tmp/world
node bench/preview.mjs --url http://127.0.0.1:8734/index.html --out /tmp/world/shots/manual
```

The agent works on `index.html` with `read_file`, `write_file`, `edit_file`, `list_files`, `preview` and `finish`.
`preview` renders the page in headless Chromium, captures console/page errors, failed and external network requests,
a DOM summary and screenshots; screenshots are sent back to vision-capable models so the agent can see what it made,
fix it, and keep iterating until it calls `finish`. `finish` runs a final preview and rejects the stop while there
are errors or no visual element (unless `force=true`). Every run leaves `index.html`, `shots/step-NN/`,
`transcript.json`, and `result.json` in its output folder.

`bench/preview.mjs` has no npm dependencies: Node 22+ (built-in WebSocket/fetch) and a Chromium binary
(`CHROME_BIN`, a Playwright cache under `~/.cache/ms-playwright`, or system `chromium`/`google-chrome`).

## The tests in one paragraph

**Gauntlet**: two one-shot prompts ([pasture](bench/prompts/pasture-text.txt), [fish](bench/prompts/fish-text.txt)) ask
for a self-contained animated HTML scene, with thinking on, 6 runs each, one request at a time. The 12 rendered pages are the
quality score; the speed while thinking and while writing the code is the gauntlet speed. **Throughput**: four prompt types
(mixed, prose, code, structured JSON) at c = 1, 2, 4, 6, 8, 12, 16 concurrent requests, thinking off, 3 runs per cell.
