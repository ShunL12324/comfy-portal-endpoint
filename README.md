# ComfyUI Portal Endpoint

[![Version](https://img.shields.io/badge/version-1.3.1-blue.svg)](https://github.com/ShunL12324/comfy-portal-endpoint/releases)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)
[![ComfyUI](https://img.shields.io/badge/ComfyUI-Extension-green.svg)](https://github.com/comfyanonymous/ComfyUI)

REST API extension for ComfyUI that handles workflow management and UI → API format conversion. Built for [Comfy Portal](https://github.com/ShunL12324/comfy-portal).

Conversion runs in a **headless Chromium browser** (via [Playwright](https://playwright.dev/python/)) that loads the real ComfyUI frontend — ensuring full compatibility with all node types including custom nodes.

## Installation

```bash
cd ComfyUI/custom_nodes
git clone https://github.com/ShunL12324/comfy-portal-endpoint
pip install -r comfy-portal-endpoint/requirements.txt
```

Use the `pip` of the Python that runs ComfyUI.

Or search **comfy-portal-endpoint** in ComfyUI Manager, which installs the Python package as well.

Restart ComfyUI. On first startup the extension downloads the Chromium browser of Playwright, which can take a few minutes.
It installs no Python packages and no system packages.

On Linux, Chromium also needs some system libraries. If they are missing, the first conversion
fails, and its answer, the log and `/cpe/health` say so. Install them once, as root, with the Python that runs ComfyUI:

```bash
python -m playwright install-deps chromium
```

Small Docker images can lack `libatomic1` as well, which Playwright itself needs. Install that one first with `apt-get`.

## API

All endpoints are under ComfyUI's HTTP server. Prefix with `/api` when using the default proxy.

| Endpoint | Method | Description |
|----------|--------|-------------|
| `/cpe/health` | GET | Browser status |
| `/cpe/workflow/list` | GET | List workflow files |
| `/cpe/workflow/get?filename=` | GET | Read a workflow file |
| `/cpe/workflow/save` | POST | Save a workflow file |
| `/cpe/workflow/convert` | POST | Convert UI format → API format |
| `/cpe/workflow/get-and-convert?filename=` | GET | Read + convert in one call (recommended) |

### `GET /cpe/health`

Returns headless browser status: `not_installed` | `not_initialized` | `initializing` | `ready` | `error`

```json
{ "status": "success", "browser": { "status": "ready" } }
```

When something has to be installed first, `status` is `not_installed`, `missing` names it (`playwright`, `chromium` or
`system_libraries`), and `error` holds the command to run. Everything but the conversion works without it. The next
conversion looks again. Only a new Playwright needs a restart of ComfyUI.

### `GET /cpe/workflow/list`

Lists all `.json` files in `user/default/workflows/`.

The answer also holds `converter`, a number that goes up when the same file would convert to something else than
before. A client that keeps converted workflows can convert them again when it does. Versions before 1.3.0 don't send it.

```json
{
  "status": "success",
  "converter": 2,
  "workflows": [
    { "filename": "my_workflow.json", "size": 4096, "modified": 1706000000.0 }
  ]
}
```

### `GET /cpe/workflow/get`

| Param | Required | Description |
|-------|----------|-------------|
| `filename` | Yes | Path relative to workflows directory |

```json
{ "status": "success", "filename": "my_workflow.json", "workflow": "<raw JSON string>" }
```

### `POST /cpe/workflow/save`

| Field | Required | Description |
|-------|----------|-------------|
| `workflow` | Yes | Workflow JSON as string |
| `name` | No | Filename (auto-generated if omitted), relative to the workflows directory. Subfolders are created. A name that leads out of the directory gets a `400` |

### `POST /cpe/workflow/convert`

Post the workflow JSON object directly as the request body.

| Status | Meaning |
|--------|---------|
| `200` | Success |
| `400` | Invalid body |
| `503` | Browser unavailable |

```json
{
  "status": "success",
  "data": {
    "workflow": {
      "1": {
        "inputs": { "ckpt_name": "model.safetensors" },
        "class_type": "CheckpointLoaderSimple",
        "_meta": { "title": "Load Checkpoint" }
      }
    }
  }
}
```

`data` can also hold `seed_control`: what the web app does to a number after each run, read from its
"control after generate" setting. It is optional and left out when there is nothing to report. Clients that
don't know it can ignore it, and a client must not expect an entry for every seed.

```json
"seed_control": {
  "3": { "seed": "randomize" },
  "6:2": { "noise_seed": "fixed" }
}
```

Keys are the node ids and input names of `workflow`. Values are `fixed`, `increment`, `decrement` or `randomize`.

`data` can also hold `source_text`: texts that the web app writes anew for every run, as they were written. `workflow`
still holds the text of this one conversion. Only texts that came out different are listed, and only when the web app
would have changed them. Optional, like `seed_control`.

```json
"source_text": {
  "6": { "text": { "value": "a {red|blue} hat", "kind": "choices" } },
  "12:9": { "filename_prefix": {
    "value": "%date:yyyy-MM-dd%/%KSampler.seed%", "kind": "names",
    "refs": { "KSampler.seed": ["3", "seed"] } } }
}
```

| `kind` | What to do before a run |
|--------|-------------------------|
| `choices` | Pick one of `{a\|b}`, also nested. `\{`, `\|` and `\}` stand for themselves, `//` and `/* */` comments go |
| `names` | Fill in `%date:format%` with the current time, and `%node.input%` with the value of the input that `refs` gives as `[node id, input]`, with `/ ? < > \ : * \| "` and control characters turned into `_`. Leave anything else as it is |
| `names+choices` | First `names`, then `choices` |

Nodes that are muted or bypassed are not in `workflow`: it is what the web app sends, and it is ready to run. `data` can
also hold `off`, which describes them, so that a client can offer to turn them on. Optional, like `seed_control`.

```json
"off": {
  "modes": { "8": "bypass", "10": "mute" },
  "nodes": { "8": { "class_type": "LoraLoader", "inputs": {}, "_meta": {} }, "10:7": {}, "10:9": {} },
  "links": { "5": { "model": ["8", 0] } },
  "values": { "2": { "text": "a cabin" } },
  "ports": { "8": { "inputs": [["MODEL", ["1", 0]], ["COMBO", null]], "outputs": [["MODEL", ["8", 0]]] } }
}
```

| Field | Meaning |
|-------|---------|
| `modes` | The nodes and subgraphs that are off, and how: `mute` or `bypass`. A subgraph is listed with its own id, the nodes in it are in `nodes` as `10:7` |
| `nodes` | Those nodes, in the form of `workflow`, with their links as if everything were on |
| `links` | Inputs of nodes in `workflow` that lead to one of them once everything is on |
| `values` | What an input holds itself, for when nothing comes in through its link |
| `ports` | Inputs and outputs of each of them, in the order of the web page, as `[type, link]`. For an output, `link` is how others refer to it |

`workflow` with `nodes` and `links` put in is the graph with everything on. To run it with some of it off, follow each link
into a part that is off, by the outermost of its ids that is off. A muted part gives nothing: the input falls back to
`values`, or goes. A bypassed part hands on one of its inputs: the one in the same place as the output, if its type fits
both the output and the input that asks. Otherwise the first of exactly the type that is asked for, otherwise the first
that fits both. Go on from there. Never run a node of `nodes` that is off.

`data` can also hold `groups`: the groups of the web page with their nodes, also those that are off. A node is listed in the
innermost group around it, and a subgraph with its own id.

```json
"groups": [
  { "id": "group-1", "title": "Upscale", "node_ids": ["8", "10"], "color": "#3f789e" },
  { "id": "group-2", "title": "Finish", "node_ids": ["12"], "all_node_ids": ["8", "10", "12"] }
],
"group_switches": [{ "mode": "bypass", "group_ids": ["group-1", "group-2"], "limit": "max one" }]
```

`all_node_ids` is there when a group has other groups in it: every node that stands in its box, also those that are listed
with an inner group. `node_ids` can be empty then. These are the nodes that the web page turns on or off with the group.

`group_switches` tells what the Fast Groups Muter and Bypasser nodes of [rgthree-comfy](https://github.com/rgthree/rgthree-comfy)
are set to, one entry for each node. `mode` is how it turns a group off, and `group_ids` are the groups that match its
title and color filter. With the `limit` `max one`, turning a group on turns the others of the entry off. `always one` also
keeps the last one on. Both fields are optional.

First request ~5–15s (cold start). Subsequent ~1–2s.

### `GET /cpe/workflow/get-and-convert`

Same as `/cpe/workflow/convert` but reads the file server-side. Takes `filename` query param. Response includes an additional `filename` field.

## How It Works

```
Client → HTTP → ComfyUI PromptServer
                    ↓
              comfy-portal-endpoint
                    ↓
              Headless Chromium (page pool)
              ┌──────────┐ ┌──────────┐
              │ Page 1   │ │ Page 2   │
              │ ComfyUI  │ │ ComfyUI  │
              │ Frontend │ │ Frontend │
              └──────────┘ └──────────┘
```

Each conversion request acquires a page from the pool, reloads it for clean state, runs `graphToPrompt()` via `page.evaluate()`, and returns the page to the pool. Default pool size is 2 for concurrent requests.

First request takes ~5–15s (browser cold start). Subsequent requests ~1–2s.

## Troubleshooting

| Issue | Fix |
|-------|-----|
| `503` on convert | Open `/cpe/health`: `error` says what is missing and the command to install it |
| Linux: missing `.so` libs | As root: `python -m playwright install-deps chromium` |
| Docker: browser won't launch | Add `RUN python -m playwright install --with-deps chromium` to the Dockerfile |
| `error` in `/cpe/health` | Auto-recovers on next request. Check logs for details |

## Known Limitations

- Not compatible with [ComfyUI-Login](https://github.com/liusida/ComfyUI-Login) or any extension that blocks/intercepts the ComfyUI frontend from loading. The headless browser needs full access to the frontend to perform workflow conversion. This is expected behavior and we have no plans to address it.

## Changelog

### v1.3.1
- Stop installing Python packages at startup. Playwright comes from `requirements.txt`, which ComfyUI Manager installs
- Stop installing system packages on Linux at startup. When they are missing, a refused conversion, the log and `/cpe/health` give the command
- Report what is missing in the `missing` field of `/cpe/health`
- Refuse names that lead out of the workflows directory in `save`, `get` and `get-and-convert`
- Save into subfolders that don't exist yet

### v1.3.0
- Keep the links that [Use Everywhere](https://github.com/chrisgoringe/cg-use-everywhere) broadcasts. They were missing from converted workflows, so runs were refused
- Report the "control after generate" setting of every seed in the optional `seed_control` field
- Report texts with `{a|b}` choices, dates and `%node.input%` names as they were written, in the optional `source_text` field. `workflow` holds one pick, so clients repeated it in every run
- Report nodes that are muted or bypassed in the optional `off` field, so that clients can turn them on. `workflow` stays without them
- Report the groups of the web page in the optional `groups` field, and the settings of Fast Groups Muter and Bypasser nodes in `group_switches`
- Report the `converter` revision with the list of workflows, so that clients know when to convert a workflow again
- Report disk capacity over `/cpe/system/storage`

### v1.2.1
- Use ComfyUI native `app.loadGraphData` + `app.graphToPrompt` for workflow conversion so subgraph workflows expand correctly (fixes `class_type: null` / UNKNOWN_NODE in Comfy Portal)
- Keep legacy `__cpe_graphToPrompt` fallback for older ComfyUI frontends
- Wait for the native API specifically before converting. The previous readiness check accepted *either* the native API or the legacy helper, and the legacy helper is available ~8s earlier — so the native path above never actually ran, and virtual nodes (`Note`, `Reroute`) were emitted instead of dropped. Falling back to the legacy helper now logs a warning instead of happening silently
- Stop reloading the page before every conversion. The frontend persists the open workflow and restores it asynchronously on load, which raced `loadGraphData` and could finish after it — so a conversion returned the *previous* workflow's graph, and every workflow converted to whatever was converted before it. Reloading is now only done on the retry path
- Reject a converted graph containing nodes that aren't in the requested workflow. That failure returned wrong data rather than an error, which no caller could detect

### v1.2.0
- Page pool for concurrent conversions (default 2 pages)
- Auto-install system deps on Linux (`playwright install-deps`)
- Auto-install pip via `get-pip.py` fallback
- Robust process cleanup via driver PID
- Auto-replace broken pages in pool
- Fixed duplicate log output

### v1.1.0
- Replaced WebSocket architecture with Playwright headless browser
- Works on headless servers, Docker, cloud VMs
- Auto-installs Playwright + Chromium on first startup
- Added `/cpe/health` endpoint and auto-recovery

### v1.0.2
- Fixed array widget values, updated for ComfyUI frontend v1.9.10+
- Improved group node handling and virtual node support

## License

[MIT](LICENSE) © 2025 Shun.L
