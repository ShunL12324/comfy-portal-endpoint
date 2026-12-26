import asyncio
import atexit
import enum
import os
import signal
from typing import Optional, Any, List

from . import setup_browser
from .logger import get_logger

logger = get_logger()

# Raise this whenever the same workflow file converts to something else than before. Clients that
# keep converted workflows compare it with the number they stored and convert them again once.
# 1 (never reported): up to v1.2.1. 2: Use Everywhere links, seed_control,
# source_text, off, groups and group_switches.
CONVERTER = 2

# Runs inside the ComfyUI page. Converts a workflow and reads what the web app would do to every
# seed after a run. Nothing in here may turn a workflow that used to convert into a failure.
CONVERT_JS = r"""async (workflowData) => {
    const MODES = ['fixed', 'increment', 'decrement', 'randomize'];

    // "Use Everywhere" adds its broadcast links only while the web app queues a run, so a plain
    // graphToPrompt() leaves those inputs empty. It offers its own call for everybody else.
    const withBroadcastLinks = async (plain) => {
        if (typeof window.app.ue_modified_prompt !== 'function') return plain;
        try {
            const full = (await window.app.ue_modified_prompt())?.output;
            const complete = full && Object.entries(plain).every(
                ([id, node]) => full[id]?.class_type === node.class_type
                    && Object.keys(node.inputs || {}).every(key => key in (full[id].inputs || {}))
            );
            return complete ? full : plain;
        } catch (e) {
            console.warn('[comfy-portal-endpoint] Use Everywhere links skipped:', e);
            return plain;
        }
    };

    // The value of every widget as it was saved. The conversion picks words, fills in dates and replaces -1.
    const saved = new Map();
    const remember = (graph, seen = new Set()) => {
        if (!graph || seen.has(graph)) return;
        seen.add(graph);
        for (const node of graph._nodes || graph.nodes || []) {
            for (const widget of node.widgets || []) saved.set(widget, widget.value);
            remember(node.subgraph, seen);
        }
    };

    const isSeed = (key) => ['seed', 'noise_seed'].includes(String(key).split('.').pop());

    // A control that an extension took off the node (rgthree, Efficiency) stays linked but does nothing.
    const widgetMode = (node, widget) =>
        widget?.linkedWidgets?.find(linked => MODES.includes(linked?.value) && node.widgets?.includes(linked))?.value;

    // Finds the widgets that set an input: the one that holds the value first, then the one it was made for.
    // `path` holds the node and the subgraph nodes around it, the outermost first.
    const widgetsOf = (path, key) => {
        const { node, graph } = path[path.length - 1];
        const index = (node.inputs || []).findIndex(i => i.name === key || i.widget?.name === key);
        const widget = (node.widgets || []).find(w => w.name === key);
        const here = widget ? [{ node, widget }] : [];
        const linkId = index >= 0 ? node.inputs[index].link : null;
        if (linkId == null) return here;
        const link = graph.getLink?.(linkId) ?? graph.links?.get?.(linkId) ?? graph.links?.[linkId];
        if (!link) return [];
        // A value that comes in through the edge of a subgraph is set on the subgraph node.
        if (path.length > 1 && String(link.origin_id) === '-10') {
            const name = graph.inputs?.[link.origin_slot]?.name;
            const outer = widgetsOf(path.slice(0, -1), name);
            const slot = (path[path.length - 2].node.inputs || []).find(i => i.name === name);
            return slot?.link != null ? outer : [...outer, ...here];
        }
        const origin = graph.getNodeById(link.origin_id);
        if (origin?.type === 'PrimitiveNode' && origin.widgets?.[0]) {
            return [{ node: origin, widget: origin.widgets[0] }, ...here];
        }
        if (origin?.type === 'Reroute' && origin.inputs?.[0]) {
            return widgetsOf([...path.slice(0, -1), { node: origin, graph }], origin.inputs[0].name);
        }
        return [];
    };

    const savedValue = ({ widget }) => saved.has(widget) ? saved.get(widget) : widget.value;

    const modeOf = (path, key) => {
        const widgets = widgetsOf(path, key);
        if (!widgets.length) return undefined;
        for (const { node, widget } of widgets) {
            const mode = widgetMode(node, widget);
            if (mode) return mode;
            if (node.type === 'PrimitiveNode') break; // Its value rules, whatever the other end is set to.
        }
        // Some extensions drop the control and use -1, -2 and -3 instead. Any other value stays.
        if (!isSeed(key)) return undefined;
        return { '-1': 'randomize', '-2': 'increment', '-3': 'decrement' }[String(savedValue(widgets[0]))] ?? 'fixed';
    };

    // The node and the subgraph nodes around it for an id of the converted graph, such as '12:9'.
    const pathOf = (id) => {
        const path = [];
        let graph = window.app.graph;
        for (const part of id.split(':')) {
            const node = graph?.getNodeById(part) ?? graph?.getNodeById(Number(part));
            if (!node) return null;
            path.push({ node, graph });
            graph = node.subgraph;
        }
        return path;
    };

    // "%KSampler.seed%" names a node the way the web app looks it up: by its search name, then by its title.
    const referencesIn = (text, paths) => {
        const refs = {};
        for (const [, name] of text.matchAll(/%([^%]+)%/g)) {
            const parts = name.split('.');
            if (parts.length !== 2) continue;
            const hit = paths.find(p => p.node.properties?.['Node name for S&R'] === parts[0])
                ?? paths.find(p => p.node.title === parts[0]);
            if (hit) refs[name] = [hit.id, parts[1]];
        }
        return refs;
    };

    // Texts that the web app writes anew for every run, as they were written. Only those that came out different.
    const readSourceText = (output) => {
        const found = {};
        const paths = Object.keys(output).map(id => ({ id, path: pathOf(id) })).filter(p => p.path)
            .map(p => ({ ...p, node: p.path[p.path.length - 1].node }));
        for (const { id, path } of paths) {
            for (const [key, value] of Object.entries(output[id].inputs || {})) {
                if (typeof value !== 'string') continue;
                try {
                    const widgets = widgetsOf(path, key);
                    const text = widgets.length ? savedValue(widgets[0]) : undefined;
                    if (typeof text !== 'string' || text === value) continue;
                    const picks = widgets.some(w => w.widget.dynamicPrompts) && /[{}\\]|\/\/|\/\*/.test(text);
                    // A primitive fills in names only when it is told to, and does so before words are picked.
                    const first = widgets[0].node;
                    const fills = /%[^%]+%/.test(text) && (first.type === 'PrimitiveNode'
                        ? !!first.properties?.['Run widget replace on values'] : !picks);
                    if (!picks && !fills) continue;
                    const entry = { value: text, kind: picks ? (fills ? 'names+choices' : 'choices') : 'names' };
                    const refs = fills ? referencesIn(text, paths) : {};
                    if (Object.keys(refs).length) entry.refs = refs;
                    (found[id] ??= {})[key] = entry;
                } catch (e) {
                    console.warn('[comfy-portal-endpoint] No source text for node', id, e);
                }
            }
        }
        return found;
    };

    const readSeedControl = (output) => {
        const found = {};
        for (const [id, item] of Object.entries(output)) {
            try {
                const path = pathOf(id);
                if (!path) continue;
                for (const [key, value] of Object.entries(item.inputs || {})) {
                    if (!Number.isInteger(value)) continue;
                    const mode = modeOf(path, key);
                    if (mode) (found[id] ??= {})[key] = mode;
                }
            } catch (e) {
                console.warn('[comfy-portal-endpoint] No seed setting for node', id, e);
            }
        }
        return found;
    };

    const MUTE = 2, BYPASS = 4;
    const isLink = (value) => Array.isArray(value) && value.length === 2 && typeof value[1] === 'number';
    const same = (a, b) => JSON.stringify(a) === JSON.stringify(b);
    const isKnown = (node) => !!window.LiteGraph?.registered_node_types?.[node.type];

    // Every node with its id in the converted graph. A subgraph is listed before what it holds.
    const everyNode = function* (graph, prefix = [], path = []) {
        for (const node of graph?._nodes || graph?.nodes || []) {
            const here = [...path, { node, graph }];
            const ids = [...prefix, node.id];
            yield { id: ids.join(':'), node, path: here };
            if (node.subgraph) yield* everyNode(node.subgraph, ids, here);
        }
    };

    // The output that feeds an input once everything is on, as [id, slot].
    const sourceOf = (path, slot, depth = 0) => {
        const { node, graph } = path[path.length - 1];
        const linkId = node?.inputs?.[slot]?.link;
        if (linkId == null || depth > 200) return null;
        const link = graph.getLink?.(linkId) ?? graph.links?.get?.(linkId) ?? graph.links?.[linkId];
        if (!link) return null;
        if (path.length > 1 && String(link.origin_id) === '-10') {
            return sourceOf(path.slice(0, -1), link.origin_slot, depth + 1);
        }
        const origin = graph.getNodeById(link.origin_id);
        return origin ? outputOf([...path.slice(0, -1), { node: origin, graph }], link.origin_slot, depth + 1) : null;
    };
    const outputOf = (path, slot, depth = 0) => {
        const { node, graph } = path[path.length - 1];
        if (depth > 200) return null;
        if (node.subgraph) {
            const inner = node.resolveSubgraphOutputLink?.(slot);
            return inner?.outputNode
                ? outputOf([...path, { node: inner.outputNode, graph: node.subgraph }], inner.link.origin_slot, depth + 1)
                : null;
        }
        if (node.isVirtualNode) {
            if (node.mode === MUTE) return null;
            const other = node.resolveVirtualOutput?.(slot);
            if (other) {
                const at = [...everyNode(window.app.graph)].find(n => n.node === other.node);
                return at ? outputOf(at.path, other.slot, depth + 1) : null;
            }
            const link = node.getInputLink?.(slot);
            const from = link && graph.getNodeById(link.origin_id);
            return from ? outputOf([...path.slice(0, -1), { node: from, graph }], link.origin_slot, depth + 1)
                : sourceOf(path, 0, depth + 1);
        }
        return [path.map(p => p.node.id).join(':'), slot];
    };

    const fits = (a, b) => !a || !b || a === '*' || b === '*' || String(a).toLowerCase().split(',')
        .some(x => String(b).toLowerCase().split(',').includes(x));

    // What a link becomes while `modes` are off: the rule of the web app for muted and bypassed nodes.
    const throughOff = (link, type, modes, ports) => {
        const seen = new Set();
        while (link) {
            const parts = link[0].split(':');
            const key = parts.map((_, i) => parts.slice(0, i + 1).join(':')).find(k => modes[k]);
            if (!key) return link;
            const { inputs = [], outputs = [] } = ports[key] ?? {};
            const slot = outputs.findIndex(([, from]) => same(from, link));
            if (modes[key] === 'mute' || slot < 0 || seen.has(key + '/' + slot)) return null;
            seen.add(key + '/' + slot);
            const [made] = outputs[slot];
            const ok = ([t]) => fits(t, made) && fits(t, type);
            let pick = -1;
            if (!type || type === '*') pick = inputs.length > slot ? slot : 0;
            else if (inputs[slot] && ok(inputs[slot])) pick = slot;
            else {
                pick = inputs.findIndex(([t]) => t === type);
                if (pick < 0) pick = inputs.findIndex(ok);
            }
            if (!inputs[pick]) return null;
            [type, link] = inputs[pick];
        }
        return null;
    };

    // Nodes that are muted or bypassed are not part of a converted graph. This describes them on the side, so that a
    // client can offer to turn them on: the graph is converted once more with everything on, and the difference is told.
    const readOff = async (output) => {
        const all = [...everyNode(window.app.graph)];
        // A node that is not installed can't be turned on. One that only wires (Reroute, Anything Everywhere) keeps
        // doing what it did: its links lead from and to other nodes, and nobody could tell which were its own.
        const units = all.filter(({ node }) =>
            [MUTE, BYPASS].includes(node.mode) && (node.subgraph || (!node.isVirtualNode && isKnown(node)
                && !/^(Anything Everywhere|Seed Everywhere$|Prompts Everywhere$)/.test(node.comfyClass || node.type))));
        if (!units.length) return null;
        const before = new Map(units.map(({ node }) => [node, node.mode]));
        const modes = Object.fromEntries(units.map(({ id, node }) => [id, node.mode === MUTE ? 'mute' : 'bypass']));
        const off = { modes, nodes: {}, links: {}, values: {}, ports: {} };
        let full;
        try {
            for (const node of before.keys()) node.mode = 0;
            full = await withBroadcastLinks((await window.app.graphToPrompt()).output);
            const places = new Map(all.map(n => [n.id, n]));
            for (const { id, node, path } of units) {
                off.ports[id] = {
                    inputs: (node.inputs || []).map((input, i) => [String(input.type ?? '*'),
                        node.subgraph ? sourceOf(path, i)
                            : isLink(full[id]?.inputs?.[input.name]) ? full[id].inputs[input.name] : null]),
                    outputs: (node.outputs || []).map((o, i) => [String(o.type ?? '*'), outputOf(path, i)]),
                };
            }
            const isOff = (id) => id.split(':').some((_, i, parts) => modes[parts.slice(0, i + 1).join(':')]);
            for (const [id, item] of Object.entries(full)) {
                if (!output[id] && (!item.class_type || !isOff(id))) continue;
                const node = places.get(id)?.node;
                const kept = output[id]?.inputs;
                for (const [key, link] of Object.entries(item.inputs || {})) {
                    if (!isLink(link) || !isOff(link[0])) continue;
                    if (kept) {
                        // Told only when the rule leads back to what the web app sends now.
                        const type = node?.inputs?.find(i => i.name === key)?.type;
                        const now = throughOff(link, type, modes, off.ports);
                        if (!same(now, isLink(kept[key]) ? kept[key] : null)) continue;
                        (off.links[id] ??= {})[key] = link;
                    }
                    // What the input holds itself, for when nothing comes in.
                    const widget = node?.widgets?.find(w => w.name === key && w.options?.serialize !== false);
                    const value = kept && key in kept && !isLink(kept[key]) ? kept[key]
                        : widget && !Array.isArray(widget.value) ? widget.value : undefined;
                    if (value != null) (off.values[id] ??= {})[key] = value;
                }
                if (!output[id]) off.nodes[id] = item;
            }
        } finally {
            for (const [node, mode] of before) node.mode = mode;
        }
        // A unit of which nothing came through has nothing to turn on.
        const ids = Object.keys(off.nodes);
        for (const key of Object.keys(modes)) {
            if (ids.some(id => id === key || id.startsWith(key + ':'))) continue;
            delete modes[key];
            delete off.ports[key];
        }
        if (!ids.length) return null;
        for (const key of ['links', 'values', 'ports']) if (!Object.keys(off[key]).length) delete off[key];
        return off;
    };

    // The groups of the web page. A node is listed in the innermost one; a subgraph with its own id. `all` tells which
    // nodes stand in the box, when groups inside it have some of them.
    const readGroups = (ids) => {
        const found = [];
        const pen = document.createElement('canvas').getContext('2d');
        const idOf = new Map();
        const isUsed = (id) => ids.some(other => other === id || other.startsWith(id + ':'));
        const read = (graph, prefix) => {
            const groups = [...(graph?._groups || graph?.groups || [])];
            // The page measures a node when it draws it, so nodes of a subgraph nobody opened have no place yet.
            for (const node of groups.length ? graph._nodes || [] : []) {
                if (node.boundingRect?.[2] === 0) node.updateArea?.(pen);
            }
            for (const group of groups) group.recomputeInsideNodes?.();
            const area = (group) => (group.size?.[0] ?? 0) * (group.size?.[1] ?? 0);
            const nodesOf = new Map(groups.map(g => [g, [...(g._nodes || g.nodes || [])]]));
            const owner = new Map();
            for (const group of [...groups].sort((a, b) => area(a) - area(b))) {
                for (const node of nodesOf.get(group)) if (!owner.has(node)) owner.set(node, group);
            }
            groups.forEach((group, index) => {
                const name = (n) => [...prefix, n.id].join(':');
                const members = nodesOf.get(group).filter(n => owner.get(n) === group).map(name).filter(isUsed);
                const all = nodesOf.get(group).map(name).filter(isUsed);
                const title = String(group.title ?? '').trim();
                if (!all.length || !title) return;
                const entry = { id: [...prefix, 'group-' + (group.id > 0 ? group.id : 'n' + index)].join(':'), title, node_ids: members };
                if (all.length > members.length) entry.all_node_ids = all;
                if (typeof group.color === 'string' && group.color) entry.color = group.color;
                found.push(entry);
                idOf.set(entry.id, { group, graph });
            });
            for (const node of graph?._nodes || graph?.nodes || []) {
                if (node.subgraph) read(node.subgraph, [...prefix, node.id]);
            }
        };
        read(window.app.graph, []);
        return { groups: found, places: idOf };
    };

    // Nodes that turn whole groups on and off: how they turn one off, which groups they list, and how many may be on.
    const readGroupSwitches = (places) => {
        const hex = (color) => {
            const text = String(color).trim().toLowerCase();
            const plain = (window.LGraphCanvas?.node_colors?.[text]?.groupcolor ?? text).replace('#', '').toLowerCase();
            return plain.length === 3 ? [...plain].map(c => c + c).join('') : plain;
        };
        const found = [];
        const seen = new Set();
        for (const { node } of everyNode(window.app.graph)) {
            const kind = String(node.type).match(/^Fast Groups (Muter|Bypasser) \(rgthree\)$/)?.[1];
            if (!kind || seen.has(node)) continue;
            seen.add(node);
            const { matchColors, matchTitle, showAllGraphs, toggleRestriction } = node.properties ?? {};
            const colors = String(matchColors ?? '').split(',').filter(c => c.trim()).map(hex);
            const wanted = String(matchTitle ?? '').trim();
            let title = null;
            try { if (wanted) title = new RegExp(wanted, 'i'); } catch (e) { continue; }
            const ids = [...places].filter(([, { group, graph }]) =>
                (!colors.length || (group.color && colors.includes(hex(group.color))))
                && (!title || title.test(group.title))
                && (showAllGraphs !== false || !node.graph || node.graph === graph)).map(([id]) => id);
            if (!ids.length) continue;
            const entry = { mode: kind === 'Muter' ? 'mute' : 'bypass', group_ids: ids };
            if (['max one', 'always one'].includes(toggleRestriction)) entry.limit = toggleRestriction;
            found.push(entry);
        }
        return found;
    };

    try {
        let output;
        let seedControl = {}, sourceText = {}, off = null, groups = [], groupSwitches = [];
        if (window.app?.loadGraphData && window.app?.graphToPrompt) {
            await window.app.loadGraphData(workflowData);
            try { remember(window.app.graph); } catch (e) { /* the values are read later then */ }
            output = await withBroadcastLinks((await window.app.graphToPrompt()).output);
            // Last of all, for it converts the graph again. The result above is settled by then.
            const settled = JSON.stringify(output);
            seedControl = readSeedControl(output);
            try { sourceText = readSourceText(output); } catch (e) { /* the converted texts are enough */ }
            try {
                off = await readOff(output);
                if (off) {
                    const more = readSeedControl(off.nodes);
                    const texts = readSourceText({ ...off.nodes, ...output });
                    for (const id of Object.keys(off.nodes)) {
                        if (more[id]) seedControl[id] = more[id];
                        if (texts[id]) sourceText[id] = texts[id];
                    }
                }
            } catch (e) {
                off = null;
                console.warn('[comfy-portal-endpoint] Nodes that are off are left out:', e);
            }
            try {
                const read = readGroups([...Object.keys(output), ...Object.keys(off?.nodes ?? {})]);
                groups = read.groups;
                groupSwitches = readGroupSwitches(read.places);
            } catch (e) {
                console.warn('[comfy-portal-endpoint] Groups are left out:', e);
            }
            output = JSON.parse(settled);
        } else {
            const graph = new window.LGraph();
            graph.configure(workflowData, false);
            output = (await window.__cpe_graphToPrompt(graph)).output;
        }

        // The failure this guards against returned a *different*
        // workflow rather than an error, which the caller has no way
        // to notice. Every emitted node must trace back to a node in
        // the input ('114:77' is subgraph node 77 inside node 114).
        const known = new Set((workflowData.nodes || []).map(n => String(n.id)));
        const foreign = Object.keys(output).filter(
            id => !known.has(String(id).split(':')[0])
        );
        if (foreign.length) {
            return {
                success: false,
                error: 'Converted graph does not match the requested workflow'
                     + ' (unexpected nodes: ' + foreign.slice(0, 5).join(', ') + ')',
            };
        }

        return { success: true, workflow: output, seed_control: seedControl, source_text: sourceText, off, groups,
                 group_switches: groupSwitches };
    } catch (e) {
        return { success: false, error: e.message || String(e) };
    }
}"""

# Default number of pages in the pool
DEFAULT_POOL_SIZE = 2


class BrowserStatus(enum.Enum):
    NOT_INSTALLED = "not_installed"
    NOT_INITIALIZED = "not_initialized"
    INITIALIZING = "initializing"
    READY = "ready"
    ERROR = "error"


class HeadlessBrowserManager:
    """Manages a headless Chromium browser with a page pool for workflow conversion.

    Uses Playwright to load the ComfyUI frontend in a headless browser,
    then converts workflows via page.evaluate(). Prefers ComfyUI's native
    app.loadGraphData + app.graphToPrompt (required for subgraph workflows),
    falling back to the bundled __cpe_graphToPrompt helper on older frontends.
    A pool of pages allows concurrent conversions without blocking.
    """

    def __init__(self, pool_size: int = DEFAULT_POOL_SIZE):
        self._status: BrowserStatus = BrowserStatus.NOT_INITIALIZED
        self._error_message: Optional[str] = None
        self._missing: Optional[str] = None
        self._playwright = None
        self._browser = None
        self._driver_pid: Optional[int] = None
        self._contexts: List = []
        self._page_pool: asyncio.Queue = None
        self._pool_size = pool_size
        self._init_lock: Optional[asyncio.Lock] = None
        self._warned_legacy_fallback = False

        # Register synchronous cleanup at process exit
        atexit.register(self._sync_cleanup)

    def _get_init_lock(self) -> asyncio.Lock:
        """Lazily create the init lock (must be in an event loop context)."""
        if self._init_lock is None:
            self._init_lock = asyncio.Lock()
        return self._init_lock

    @property
    def status(self) -> BrowserStatus:
        return self._status

    @property
    def error_message(self) -> Optional[str]:
        return self._error_message

    @property
    def missing(self) -> Optional[str]:
        """What has to be installed before anything can be converted, as far as known."""
        return self._missing

    def set_missing(self, missing: Optional[str]) -> None:
        """Remember what is missing. The next conversion looks again, so installing it is enough."""
        self._missing = missing
        if missing:
            self._status = BrowserStatus.NOT_INSTALLED
            self._error_message = setup_browser.how_to_fix(missing)

    def _get_comfyui_url(self) -> str:
        """Get the ComfyUI server URL from PromptServer instance."""
        from server import PromptServer

        server_instance = PromptServer.instance
        address = server_instance.address
        port = server_instance.port

        # Map 0.0.0.0 to 127.0.0.1 for local access
        if address == "0.0.0.0":
            address = "127.0.0.1"

        return f"http://{address}:{port}"

    async def _wait_for_comfyui_ready(self, page) -> None:
        """Wait for ComfyUI frontend to be fully loaded on a page."""
        # Wait for LiteGraph to be loaded (window.LGraph)
        await page.wait_for_function(
            "() => typeof window.LGraph !== 'undefined'",
            timeout=30000,
        )

        # Wait for ComfyUI's native conversion API specifically — not "native or
        # legacy". `window.__cpe_graphToPrompt` is set when our extension module
        # evaluates, which is ~8s before ComfyUI finishes its async setup and
        # assigns `window.app`. An either/or gate therefore always resolved on the
        # legacy helper, and _do_convert then found `window.app` still undefined
        # and took the fallback branch — every single time. Subgraph containers
        # came out as `class_type: null` and virtual nodes (Note, Reroute) were
        # never dropped, which is exactly what the native path exists to avoid.
        from playwright.async_api import TimeoutError as PlaywrightTimeoutError

        try:
            await page.wait_for_function(
                """() => typeof window.app?.loadGraphData === 'function'
                       && typeof window.app?.graphToPrompt === 'function'""",
                timeout=60000,
            )
        except PlaywrightTimeoutError:
            # Frontend genuinely predates the native API. Fall back, but say so —
            # silent fallback is what made this bug expensive to find.
            if not self._warned_legacy_fallback:
                self._warned_legacy_fallback = True
                logger.warning(
                    "ComfyUI native conversion API unavailable; using the legacy "
                    "helper. Subgraph workflows will not convert correctly."
                )
            await page.wait_for_function(
                "() => typeof window.__cpe_graphToPrompt === 'function'",
                timeout=30000,
            )

        # Wait for ComfyUI node types to be registered
        await page.wait_for_function(
            """() => {
                if (typeof LiteGraph === 'undefined') return false;
                const types = LiteGraph.registered_node_types;
                return types && Object.keys(types).length > 0;
            }""",
            timeout=60000,
        )

    async def _create_page(self, comfyui_url: str):
        """Create a new browser context + page and wait for ComfyUI to load."""
        context = await self._browser.new_context()
        page = await context.new_page()

        await page.goto(comfyui_url, timeout=60000, wait_until="domcontentloaded")
        await self._wait_for_comfyui_ready(page)

        self._contexts.append(context)
        return page

    async def initialize(self) -> None:
        """Initialize the headless browser and create a pool of pages.

        This is idempotent - if already READY, it returns immediately.
        Uses _init_lock to prevent concurrent initialization.
        """
        if self._status == BrowserStatus.READY and self._page_pool is not None:
            return

        init_lock = self._get_init_lock()
        async with init_lock:
            # Double-check after acquiring lock
            if self._status == BrowserStatus.READY and self._page_pool is not None:
                return

            # Clean up any leftover resources from a previous failed state
            if self._browser is not None:
                await self._cleanup()
            self._status = BrowserStatus.INITIALIZING
            self._error_message = None

            try:
                from playwright.async_api import async_playwright
            except ImportError:
                self.set_missing(setup_browser.PLAYWRIGHT)
                logger.error(self._error_message)
                raise RuntimeError(self._error_message)

            try:
                comfyui_url = self._get_comfyui_url()
                logger.info("Initializing headless browser for ComfyUI at %s", comfyui_url)

                # Start Playwright
                self._playwright = await async_playwright().start()

                # Launch Chromium with memory-optimized flags
                self._browser = await self._playwright.chromium.launch(
                    headless=True,
                    args=[
                        "--no-sandbox",
                        "--disable-gpu",
                        "--disable-dev-shm-usage",
                        "--disable-extensions",
                        "--disable-background-networking",
                        "--disable-default-apps",
                        "--disable-sync",
                        "--disable-translate",
                        "--no-first-run",
                        "--mute-audio",
                    ],
                )

                # Capture Playwright driver PID for reliable atexit cleanup.
                # The driver subprocess manages Chromium — killing it cascades
                # to the browser process as well.
                try:
                    transport = self._playwright._connection._transport
                    self._driver_pid = transport._proc.pid
                    logger.info("Playwright driver PID: %d", self._driver_pid)
                except Exception:
                    logger.warning("Could not capture Playwright driver PID")

                # Create page pool
                self._page_pool = asyncio.Queue()
                self._contexts = []

                logger.info("Creating %d browser pages...", self._pool_size)
                for i in range(self._pool_size):
                    logger.info("Loading ComfyUI page %d/%d...", i + 1, self._pool_size)
                    page = await self._create_page(comfyui_url)
                    await self._page_pool.put(page)

                node_count = await (await self._peek_page()).evaluate(
                    "() => Object.keys(LiteGraph.registered_node_types).length"
                )
                logger.info("ComfyUI node types registered: %d types loaded", node_count)

                self._status = BrowserStatus.READY
                self._missing = None
                logger.info(
                    "Headless browser initialized with %d pages, ready for workflow conversion",
                    self._pool_size,
                )

            except Exception as e:
                self._status = BrowserStatus.ERROR
                self._error_message = f"Failed to initialize headless browser: {str(e)}"
                # Playwright's driver says nothing about why it can't start. The check at startup did.
                known = self._missing if "Connection closed while reading from the driver" in str(e) else None
                self.set_missing(setup_browser.missing_from_message(str(e)) or known)
                logger.error(self._error_message)
                # Clean up partial initialization
                await self._cleanup()
                raise RuntimeError(self._error_message) from e

    async def _peek_page(self):
        """Get a page from the pool temporarily for inspection, then put it back."""
        page = await self._page_pool.get()
        await self._page_pool.put(page)
        return page

    async def _cleanup(self) -> None:
        """Clean up all browser resources."""
        try:
            # Drain and close all pages
            if self._page_pool is not None:
                while not self._page_pool.empty():
                    try:
                        page = self._page_pool.get_nowait()
                        await page.close()
                    except Exception:
                        pass
                self._page_pool = None

            # Close all contexts
            for ctx in self._contexts:
                try:
                    await ctx.close()
                except Exception:
                    pass
            self._contexts = []

            if self._browser is not None:
                try:
                    await self._browser.close()
                except Exception:
                    pass
                self._browser = None

            if self._playwright is not None:
                try:
                    await self._playwright.stop()
                except Exception:
                    pass
                self._playwright = None

            self._driver_pid = None
        except Exception as e:
            logger.error("Error during browser cleanup: %s", str(e))

    def _sync_cleanup(self) -> None:
        """Synchronous cleanup for atexit — kills Playwright driver process by PID.

        The Playwright driver (a Node.js subprocess) manages the Chromium browser.
        Killing the driver cascades to the browser process automatically.
        """
        if self._driver_pid is not None:
            try:
                os.kill(self._driver_pid, signal.SIGTERM)
                logger.info("Sent SIGTERM to Playwright driver (PID %d)", self._driver_pid)
            except ProcessLookupError:
                pass  # Already exited
            except Exception as e:
                logger.error("Error killing Playwright driver (PID %d): %s", self._driver_pid, str(e))

    async def shutdown(self) -> None:
        """Gracefully shut down the browser."""
        logger.info("Shutting down headless browser...")
        await self._cleanup()
        self._status = BrowserStatus.NOT_INITIALIZED
        self._error_message = None
        logger.info("Headless browser shut down")

    async def convert_workflow(self, workflow_data: dict) -> dict:
        """Convert a workflow from UI format to API format.

        Acquires a page from the pool, performs the conversion, and returns
        the page to the pool. Multiple conversions can run concurrently
        up to the pool size.

        Args:
            workflow_data: The workflow JSON data in UI format.

        Returns:
            ``{"workflow": …}`` in API format, plus the optional ``seed_control``,
            ``source_text``, ``off``, ``groups`` and ``group_switches`` (see the README).

        Raises:
            RuntimeError: If browser is not available or conversion fails.
        """
        # Ensure browser is initialized
        if self._status != BrowserStatus.READY:
            await self.initialize()

        # Acquire a page from the pool (blocks if all pages are busy)
        page = await self._page_pool.get()
        try:
            result = await self._do_convert(page, workflow_data)
            # Page is healthy — return it to the pool
            await self._page_pool.put(page)
            return result
        except Exception as first_error:
            logger.warning(
                "Workflow conversion failed, attempting recovery: %s",
                str(first_error),
            )
            # Recovery: reload to reset a page that may be wedged, then retry.
            try:
                result = await self._do_convert(page, workflow_data, reload=True)
                # Recovered — page is healthy again
                await self._page_pool.put(page)
                logger.info("Recovery successful, conversion completed on retry")
                return result
            except Exception as retry_error:
                # Page is likely broken — discard it and create a replacement
                logger.error("Recovery failed, replacing broken page")
                await self._replace_page(page)
                self._error_message = f"Conversion failed after retry: {str(retry_error)}"
                logger.error(self._error_message)
                raise RuntimeError(self._error_message) from retry_error

    async def _replace_page(self, broken_page) -> None:
        """Discard a broken page and create a fresh replacement for the pool.

        If replacement fails, puts a sentinel None into the pool to prevent
        deadlock, then triggers a full re-initialization on next request.
        """
        try:
            await broken_page.close()
        except Exception:
            pass

        try:
            comfyui_url = self._get_comfyui_url()
            new_page = await self._create_page(comfyui_url)
            await self._page_pool.put(new_page)
            logger.info("Replaced broken page with a fresh one")
        except Exception as e:
            logger.error("Failed to create replacement page: %s", str(e))
            # Mark as needing re-initialization so the next request
            # triggers a full browser restart instead of deadlocking.
            self._status = BrowserStatus.ERROR
            self._error_message = "Page pool degraded, will re-initialize on next request"

    async def _do_convert(self, page, workflow_data: dict, reload: bool = False) -> dict:
        """Execute the actual conversion in a browser page.

        Does NOT reload by default. `app.loadGraphData` fully replaces the active
        graph, so reloading is unnecessary — and it is actively harmful: the
        frontend persists the open workflow and restores it during startup, and
        that restore is async. Reloading raced our load and could finish after
        it, so `graphToPrompt` returned the *previous* conversion's workflow.
        Every workflow then converted to whatever was converted before it.

        Reloading is reserved for the retry path, where the page may be wedged
        and a reset is worth the risk.
        """
        if reload:
            await page.reload(wait_until="domcontentloaded", timeout=30000)
        await self._wait_for_comfyui_ready(page)

        result = await page.evaluate(
            CONVERT_JS,
            workflow_data,
        )

        if not result.get("success"):
            raise RuntimeError(f"JS conversion error: {result.get('error', 'Unknown error')}")

        data = {"workflow": result["workflow"]}
        # Optional: left out when there is nothing to say, so callers must not depend on it.
        for key in ("seed_control", "source_text", "off", "groups", "group_switches"):
            if result.get(key):
                data[key] = result[key]
        return data


# Singleton instance
_browser_manager: Optional[HeadlessBrowserManager] = None


def get_browser_manager() -> HeadlessBrowserManager:
    """Get the global HeadlessBrowserManager singleton."""
    global _browser_manager
    if _browser_manager is None:
        _browser_manager = HeadlessBrowserManager()
    return _browser_manager
