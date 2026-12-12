# Capture harness

Evidence first, implementation second. Every phase in
[the parity plan](../tradingview-parity-plan.md) starts here.

## Why a harness

REA can drive a browser and retain what happened, but a capture is only useful
if it is reproducible, immutable and readable six weeks later. This wrapper
gives each investigation a fixed home:

```
docs/evidence/
  _template.json            the finding contract
  scenarios/<slug>.json     what to open and what to do
  <slug>/
    evidence.json           REA's complete Evidence (immutable)
    run.json                exit code, timing, evidence id
    notes.json              observed / derived / inferred findings
```

## Write a scenario

Copy an existing file in `scenarios/`. The contract is deliberately small:

| Field | Required | Meaning |
| --- | --- | --- |
| `slug` | yes | Lowercase dashed name; also the output folder |
| `url` | yes | Absolute http(s) page to open |
| `viewport` | no | `{width, height}`, default 1440x900 |
| `color_scheme` | no | `dark` or `light`, default dark |
| `actions` | no | REA steps, each with `step_id` and `action` |
| `capture.events` | no | Default `console`, `page-errors`, `network` |
| `capture.network` | no | Request/response body and header retention |
| `capture.screenshot` | no | Adds a final screenshot |

### Actions

REA actions are typed and bounded. The common ones:

```json
{ "step_id": "open-indicators", "action": "click",
  "locator": { "kind": "role", "role": "button", "name": "Indicators" } }

{ "step_id": "wait-dialog", "action": "wait_for",
  "locator": { "kind": "role", "role": "dialog", "name": "Indicators" },
  "state": "visible" }

{ "step_id": "type-search", "action": "fill",
  "locator": { "kind": "css", "selector": "input[data-name=search]" },
  "value": { "source": "literal", "value": "Stochastic" } }
```

Prefer `role` locators. They survive bundle-hash churn; CSS selectors and text
do not. One action per scenario when you are learning a new surface, then chain
them once each step is stable.

## Run

```bash
node scripts/tv-capture/capture.mjs docs/evidence/scenarios/chart-default.json
node scripts/tv-capture/capture.mjs --all
```

Exit codes: `0` captured, `1` capture failed, `2` bad scenario. Failures print
`next_actions`. A slug that already has `evidence.json` is skipped — evidence is
immutable, so re-running the same investigation never silently rewrites it. Use
`TV_FORCE=1` when a re-capture is genuinely intended.

The wrapper calls `rea capture-browser-scenario` with an owned temporary
profile, so no cookies or logins leak between runs. Set `TV_CHROME` to use a
browser other than `/usr/bin/google-chrome`.

## Read the evidence

Ask a question, do not read the file top to bottom. Useful entry points:

- **What loaded** — script sources, with sizes and hashes.
- **What it called** — network transactions: method, path, origin, status.
- **What broke** — page errors and console output.
- **What it looked like** — the final screenshot.

For a bundle you intend to read, follow up with:

```bash
rea analyze-javascript-application <bundle-url-or-path> --detail summary --json
```

and page the result rather than pulling the whole graph.

## Fill the notes

`notes.json` is seeded from `_template.json`. Rules:

- One finding per claim, with a `type` of `observed`, `derived` or `inferred`.
- `observed` needs an evidence reference. `inferred` needs a stated basis.
- `unknown_next` is mandatory when a question is still open — an empty ledger
  looks like completeness and hides the gap.
- `implementation.target_files` is where the finding will land. If you cannot
  name a file, the finding is not ready to build from.

## Known constraint: the live chart page exceeds the capture deadline

`capture_browser_scenario` has a **fixed 20 s provider deadline** that no
client-side option raises (`browser.*` settings expose byte budgets only).
TradingView's chart page never reaches a settled state — it holds a live
EventSource and keeps pulling bundles — so it hits that deadline no matter how
small the event budget is. Measured: 21.4 s and `provider_timeout` with
`events: []` and 5 transactions, identical to the full capture.

Use one of these instead:

| Need | Route |
| --- | --- |
| What a page sends | A short scenario on a lighter page, or record the traffic from a HAR you already have |
| What the code does | Fetch bundles to a scratch dir, then `rea analyze-javascript-application <dir>` |
| One API endpoint | A `request` action scoped to the page origin |

### Fetching bundles for static analysis

`analyze-javascript-application` accepts a **directory or `.asar`**, not a
single file. Keep bundles outside the repo — they are someone else's shipped
code and must not be committed.

```bash
mkdir -p /tmp/tv-bundles
curl -sS -o /tmp/tv-bundles/chart.js \
  "https://static.tradingview.com/static/bundles/<bundle>.js"
rea analyze-javascript-application /tmp/tv-bundles \
  --detail summary --evidence_output /tmp/tv-bundles/ev.json --json
```

`--detail summary` requires `--evidence_output`; the complete record stays in
that bundle for follow-up reads.

## Scope discipline

Passive captures scope to the page origin by default. TradingView's data APIs
usually live on another origin, so a capture that finds no API traffic may
simply have been scoped out. Record the API origins you discover, then add them
to the next scenario's scope before concluding an endpoint is absent.

Capture only pages you are authorized to use. Do not commit raw bundles; this
harness stores evidence summaries and hashes, not redistributed application
code.
