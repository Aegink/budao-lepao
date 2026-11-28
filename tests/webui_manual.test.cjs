"use strict";

// Dependency-free DOM harness: no browser, HTTP server, network or device.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const test = require("node:test");
const root = path.resolve(__dirname, "..");

function matrix(a = 1, d = 1, e = 0, f = 0) {
  return { a, d, e, f, inverse() { return matrix(1 / a, 1 / d, -e / a, -f / d); }, apply(point) { return { x: a * point.x + e, y: d * point.y + f }; } };
}

function harness(options = {}) {
  const elements = new Map(), actions = [], viewLinks = [], navLinks = [];
  const descendants = (node) => [node, ...(node.children || []).flatMap(descendants)];
  class Element {
    constructor(tag = "div") {
      Object.assign(this, { tagName: tag, value: "", checked: false, hidden: false, disabled: false, children: [], attributes: {}, dataset: {}, style: {}, listeners: {}, textContent: "", lastChild: { textContent: "" }, className: "", parentNode: null });
      this.classList = {
        add: (name) => { if (!this.className.split(" ").includes(name)) this.className += ` ${name}`; },
        remove: (name) => { this.className = this.className.split(" ").filter((value) => value !== name).join(" "); },
        toggle: (name, enabled) => { enabled ? this.classList.add(name) : this.classList.remove(name); },
      };
    }
    setAttribute(key, value) { this.attributes[key] = String(value); if (key === "id") elements.set(value, this); if (key === "class") this.className = String(value); }
    removeAttribute(key) { delete this.attributes[key]; }
    append(...nodes) { for (const node of nodes) { node.parentNode = this; this.children.push(node); } }
    remove() { if (this.parentNode) this.parentNode.children = this.parentNode.children.filter((node) => node !== this); for (const node of descendants(this)) if (elements.get(node.attributes?.id) === node) elements.delete(node.attributes.id); }
    replaceChildren(...nodes) { for (const node of [...this.children]) node.remove?.(); this.children = []; this.append(...nodes); }
    addEventListener(name, handler) { (this.listeners[name] ||= []).push(handler); }
    dispatch(name, values = {}) { const event = { type: name, target: this, button: 0, pointerId: 1, preventDefault() {}, ...values }; return Promise.all((this.listeners[name] || []).map((handler) => handler(event))); }
    closest(selector) { return selector.split(",").some((part) => this.className.split(" ").includes(part.trim().slice(1))) ? this : this.parentNode?.closest?.(selector) || null; }
    querySelectorAll(selector) { return descendants(this).slice(1).filter((node) => selector.startsWith(".") && node.className?.split(" ").includes(selector.slice(1))); }
    reportValidity() { return true; }
    setPointerCapture() { this.captureCalls = (this.captureCalls || 0) + 1; }
    getBoundingClientRect() { return { x: 40, y: 100, width: 480, height: 360 }; }
    getScreenCTM() {
      // SVG 960x600 is letterboxed inside a 480x360 viewport; world carries pan/zoom.
      const match = this.attributes.transform?.match(/translate\(([-\d.]+) ([-\d.]+)\) translate\(480 300\) scale\(([-\d.]+)\)/);
      const [x, y, zoom] = match ? match.slice(1).map(Number) : [0, 0, 1];
      return matrix(.5 * zoom, .5 * zoom, 40 + .5 * (x + 480 * (1 - zoom)), 130 + .5 * (y + 300 * (1 - zoom)));
    }
    createSVGPoint() { return { x: 0, y: 0, matrixTransform(transform) { return transform.apply(this); } }; }
  }
  const html = fs.readFileSync(path.join(root, "webui/index.html"), "utf8");
  for (const match of html.matchAll(/<([a-z][a-z0-9]*)\b([^>]*)>/g)) {
    const attrs = Object.fromEntries([...match[2].matchAll(/([\w-]+)="([^"]*)"/g)].map((entry) => [entry[1], entry[2]]));
    if (!attrs.id && !attrs["data-action"] && !attrs["data-view"]) continue;
    const element = new Element(match[1]); element.value = attrs.value || ""; element.checked = /\bchecked\b/.test(match[2]);
    for (const [key, value] of Object.entries(attrs)) element.setAttribute(key, value);
    if (attrs["data-action"]) { element.dataset.action = attrs["data-action"]; actions.push(element); }
    if (attrs["data-view"]) { element.dataset.view = attrs["data-view"]; element.dataset.anchor = attrs["data-anchor"]; viewLinks.push(element); }
    if (element.className.split(" ").includes("nav-link")) navLinks.push(element);
  }
  elements.get("app").value = "sports-world"; elements.get("routing_mode").value = "obstacle_avoidance"; elements.get("planning_method").value = "automatic"; elements.get("cadence_mode").value = options.cadenceMode || "custom"; elements.get("sensor_mode").value = options.sensorMode || "shake";
  const document = { getElementById: (id) => elements.get(id) || null, createElement: (tag) => new Element(tag), createElementNS: (_, tag) => new Element(tag), createTextNode: (text) => ({ textContent: text }), querySelectorAll: (selector) => selector === "[data-action]" ? actions : selector === "[data-view]" ? viewLinks : selector === ".nav-link" ? navLinks : [], addEventListener() {} };
  const window = { location: { hash: "" }, addEventListener() {} }; window.history = { pushState: (_, __, hash) => { window.location.hash = hash; } };
  const context = { document, window, setTimeout() { return 0; }, clearTimeout() {}, setInterval() {}, Number, Math, Date, Set, Array, JSON, AbortController, fetch: options.fetch || (() => { throw new Error("unexpected network call in a frontend test"); }) };
  const source = fs.readFileSync(path.join(root, "webui/app.js"), "utf8");
  const instrumented = source.replace(/  updateForm\(false\);\r?\n  bootstrap\(\);[\s\S]*?\n\}\)\(\);\s*$/, "  globalThis.api = {state,currentConfig,fillConfig,roadPlanView,renderRoadPlan,renderReport,updateJob,updateForm,updateDisabled,validateForm,applySnapshot,changeManualPoints,addManualPoint,moveManualPoint,createRoadProjection,manualCoordinateFromClient,setRoadCamera,setView,viewFromLocation,renderProjectInfo,startAction,bootstrap,poll,checkUpdates,autoCheckUpdates,renderUpdate};\n})();");
  assert.notEqual(instrumented, source, "startup instrumentation must match the current source");
  vm.createContext(context); vm.runInContext(instrumented, context);
  const api = context.api; api.state.connected = true; api.state.token = "test-only";
  api.state.route = { available: true, status: "ready", path: ".sports-world-route.json", source: { vm_index: 1 }, origin: [31, 120], points: Array.from({ length: 5 }, (_, index) => ({ name: `校准点${index + 1}`, latitude: 31 + index * .0002, longitude: 120.001, mandatory: index === 0 })) };
  const payload = { available: true, status: "ready", route_verified: true, config: JSON.parse(JSON.stringify(api.currentConfig())), plan_sha256: "fixture", plan: { planning_method: "automatic", path: [[31, 120], [31, 120.001], [31.001, 120.001], [31.001, 120.002]], checkpoints: [{ name: "必经点", mandatory: true, latitude: 31, longitude: 120.001, approach_latitude: 31, approach_longitude: 120.001, path_index: 1, distance_m: 100 }], road_join_path_index: 2, road_join_distance_m: 211, road_join_position: [31.001, 120.001], checkpoint_distance_m: 100, planned_distance_m: 311, extension_loop: [[31.001, 120.002], [31.002, 120.002], [31.002, 120.001], [31.001, 120.002]], source_metadata: {} }, map: { features: [{ properties: { kind: "campus_boundary" }, geometry: { type: "Polygon", coordinates: [[[119.997, 30.997], [120.003, 30.997], [120.003, 31.003], [119.997, 31.003], [119.997, 30.997]]] } }] } };
  api.renderRoadPlan(payload); api.updateDisabled();
  return { ...api, elements, actions, descendants, payload, window, html };
}

test("manual click coordinate reverses letterboxing, zoom and pan", () => {
  const h = harness(), coordinate = [31.001234, 120.000789];
  for (const camera of [{ zoom: 1, x: 0, y: 0 }, { zoom: 2.8, x: 213, y: -92 }, { zoom: 5, x: -301, y: 174 }]) {
    h.state.roadCamera = camera; h.setRoadCamera();
    const projected = h.state.roadProjection.project(coordinate);
    const screen = h.elements.get("road-map-world").getScreenCTM().apply({ x: projected[0], y: projected[1] });
    const actual = h.manualCoordinateFromClient(screen.x, screen.y);
    assert(Math.abs(actual[0] - coordinate[0]) < 1e-10);
    assert(Math.abs(actual[1] - coordinate[1]) < 1e-10);
  }
});

test("a tap adds one point; drag, return-drag, cancellation and lost capture add none", () => {
  const h = harness(), svg = h.elements.get("road-map-svg");
  h.elements.get("manual-toggle-button").dispatch("click");
  svg.dispatch("pointerdown", { clientX: 250, clientY: 250 }); svg.dispatch("pointerup", { clientX: 251, clientY: 252 });
  assert.equal(h.state.manualPoints.length, 1);
  for (const end of ["pointerup", "pointercancel", "lostpointercapture"]) {
    svg.dispatch("pointerdown", { clientX: 200, clientY: 200 }); svg.dispatch("pointermove", { clientX: 250, clientY: 230 }); svg.dispatch(end, { clientX: 201, clientY: 201 });
    assert.equal(h.state.manualPoints.length, 1, end);
  }
});

test("calibration C points add to M order, while dragging a C point does not add it", () => {
  const h = harness(), svg = h.elements.get("road-map-svg"); h.elements.get("manual-toggle-button").dispatch("click");
  let calibration = h.elements.get("road-calibration-markers").children[0];
  svg.dispatch("pointerdown", { target: calibration, clientX: 200, clientY: 200 }); svg.dispatch("pointerup", { target: calibration, clientX: 200, clientY: 200 }); calibration.dispatch("click");
  assert.equal(svg.captureCalls || 0, 0, "marker taps must retain native click targeting; capture only after a real drag");
  assert.equal(h.state.manualPoints.length, 1);
  assert.deepEqual(JSON.parse(JSON.stringify(h.state.manualPoints[0])), [31, 120.001]);
  calibration = h.elements.get("road-calibration-markers").children[1];
  svg.dispatch("pointerdown", { target: calibration, clientX: 200, clientY: 200 }); svg.dispatch("pointermove", { target: calibration, clientX: 220, clientY: 210 }); svg.dispatch("pointerup", { target: calibration, clientX: 220, clientY: 210 }); calibration.dispatch("click");
  assert.equal(svg.captureCalls, 1);
  assert.equal(h.state.manualPoints.length, 1);
});

test("draft changes hide every execution line, invalidate actions and preserve only independent markers", () => {
  const h = harness(); assert.equal(h.roadPlanView().usable, true);
  h.changeManualPoints([[31.0005, 120.0005]], 0);
  assert.equal(h.roadPlanView().usable, false);
  assert.equal(h.elements.get("start-button").disabled, true);
  assert.equal(h.actions.find((button) => button.dataset.action === "offline").disabled, true);
  const colors = new Set(["#4f995d", "#3e96b0", "#7865bd"]);
  assert.equal(h.descendants(h.elements.get("road-map-svg")).filter((node) => node.tagName === "path" && colors.has(node.attributes.stroke)).length, 0);
  assert.equal(h.elements.get("manual-waypoint-markers").children.length, 1);
  assert.equal(h.elements.get("road-calibration-markers").children.length, 5);
});

test("reorder, coordinate update, clear and undo operate on the same serialized draft", () => {
  const h = harness(); h.changeManualPoints([[31, 120], [31.001, 120.001]], 0); h.moveManualPoint(0, 1);
  assert.equal(h.state.manualSelected, 1);
  assert.equal(h.currentConfig().manual_waypoints[0][0], 31.001);
  h.elements.get("manual-lat").value = "31.002"; h.elements.get("manual-lon").value = "120.002"; h.elements.get("manual-apply-coordinate").dispatch("click");
  assert.equal(h.currentConfig().manual_waypoints[1][0], 31.002);
  h.elements.get("manual-clear-button").dispatch("click"); assert.equal(h.state.manualPoints.length, 0);
  h.elements.get("manual-undo-button").dispatch("click"); assert.equal(h.state.manualPoints.length, 2); assert.equal(h.state.manualPoints[1][0], 31.002);
});

test("the 64 point limit and persisted automatic/manual drafts are respected", () => {
  const h = harness(); h.state.manualEditing = true;
  h.changeManualPoints(Array.from({ length: 64 }, (_, index) => [31 + index * .00001, 120]));
  h.addManualPoint([31.01, 120]); assert.equal(h.state.manualPoints.length, 64);
  const config = { ...h.currentConfig(), planning_method: "manual", manual_waypoints: [[31.0001, 120.0002]] };
  h.fillConfig(config); assert.equal(h.currentConfig().planning_method, "manual"); assert.equal(h.state.manualPoints.length, 1); assert.equal(h.state.manualDirty, false);
  h.elements.get("planning_method").value = "automatic"; h.elements.get("planning_method").dispatch("change");
  assert.equal(h.currentConfig().manual_waypoints.length, 1, "automatic keeps the draft for future editing");
});

test("ready road plans draw three phases and the road-join marker", () => {
  const h = harness(), paths = h.descendants(h.elements.get("road-map-svg")).filter((node) => node.tagName === "path");
  for (const color of ["#4f995d", "#3e96b0", "#7865bd"]) assert(paths.some((node) => node.attributes.stroke === color), color);
  assert.equal(h.elements.get("road-join-distance").textContent, "111 m");
  assert.equal(h.elements.get("road-fill-distance").textContent, "100 m");
  assert(h.descendants(h.elements.get("road-map-svg")).some((node) => node.attributes?.["data-kind"] === "join"));
});

test("strict-road joins before checkpoints produce no negative or overlapping join phase", () => {
  const h = harness(); h.elements.get("routing_mode").value = "roads_only";
  const payload = JSON.parse(JSON.stringify(h.payload)); payload.config = JSON.parse(JSON.stringify(h.currentConfig()));
  Object.assign(payload.plan, { road_join_path_index: 0, road_join_distance_m: 0, road_join_position: payload.plan.path[0] });
  h.renderRoadPlan(payload, true);
  assert.equal(h.elements.get("road-join-distance").textContent, "0 m");
  assert.equal(h.elements.get("road-fill-distance").textContent, "211 m");
  const nodes = h.descendants(h.elements.get("road-map-svg"));
  assert.equal(nodes.filter((node) => node.tagName === "path" && node.attributes.stroke === "#3e96b0").length, 0);
  assert.equal(nodes.filter((node) => node.attributes?.["data-kind"] === "join").length, 0, "do not cover the starting marker");
});

test("manual resolution displays snapped coordinates and extra planned checkpoints as an at-least goal", () => {
  const h = harness(), config = { ...h.currentConfig(), planning_method: "manual", manual_waypoints: [[31, 120.001]] };
  h.fillConfig(config);
  const payload = JSON.parse(JSON.stringify(h.payload)); payload.config = config;
  Object.assign(payload.plan, { planning_method: "manual", checkpoints: Array.from({ length: 4 }, () => payload.plan.checkpoints[0]), resolved_waypoints: [{ index: 0, latitude: 31, longitude: 120.001, resolved_latitude: 31.00001, resolved_longitude: 120.001, path_index: 1, distance_m: 100, checkpoint_name: "必经点", phase: "checkpoint" }] });
  h.renderRoadPlan(payload, true);
  assert.equal(h.elements.get("resolved-waypoints").hidden, false);
  assert.match(h.elements.get("resolved-waypoint-list").children[0].textContent, /31\.000010, 120\.001000/);
  assert.match(h.elements.get("resolved-waypoint-list").children[0].textContent, /吸附偏移/);
  assert.match(h.elements.get("road-checkpoint-intent").textContent, /手动计划 4 个打卡点，目标至少 3 个/);
});

test("automatic cadence serializes null while keeping the default custom draft at 130", () => {
  const h = harness({ cadenceMode: "automatic" }); h.updateForm(false);
  assert.equal(h.currentConfig().cadence_spm, null);
  assert.equal(h.elements.get("cadence_spm").value, "130");
  assert.equal(h.elements.get("cadence_spm").disabled, true);
  assert.match(h.elements.get("cadence-readout").textContent, /自动按配速 \/ 程序请求上限 200/);
  assert.match(h.elements.get("cadence-limit-note").textContent, /MuMu 可能忽略高频请求/);
  assert.match(h.elements.get("target-summary").textContent, /步频自动/);
});

test("custom cadence warns about output capping without changing pace, jitter or route", () => {
  const h = harness(), before = h.currentConfig();
  h.elements.get("cadence_mode").value = "custom";
  h.elements.get("parameter-form").dispatch("input", { target: h.elements.get("cadence_mode") });
  const after = h.currentConfig();
  assert.equal(after.cadence_spm, 130);
  assert.equal(h.elements.get("cadence_spm").disabled, false);
  assert.match(h.elements.get("cadence-readout").textContent, /目标 130 \/ 程序请求上限 200/);
  assert.match(h.elements.get("sensor-mode-note").textContent, /默认保留原 MuMu shake/);
  assert.match(h.elements.get("sensor-mode-note").textContent, /高频请求可能被 MuMu 忽略/);
  for (const key of ["pace", "jitter_m", "route_path", "road_path", "planning_method", "manual_waypoints"])
    assert.equal(JSON.stringify(after[key]), JSON.stringify(before[key]), key);
  assert.equal(h.roadPlanView().usable, true, "cadence does not invalidate geometry");
  assert.equal(h.elements.get("start-button").disabled, false);
});

test("cadence validates finite integers from 45 through 200, and automatic ignores the disabled draft", () => {
  const h = harness(); h.elements.get("cadence_mode").value = "custom";
  for (const value of ["", "44", "201", "240", "45.5", "200.5", "NaN", "Infinity"]) {
    h.elements.get("cadence_spm").value = value;
    assert.equal(h.validateForm("save"), false, value);
  }
  for (const value of ["45", "84", "130", "180", "200"]) {
    h.elements.get("cadence_spm").value = value;
    assert.equal(h.validateForm("save"), true, value);
  }
  h.elements.get("cadence_mode").value = "automatic"; h.elements.get("cadence_spm").value = "bad draft";
  assert.equal(h.validateForm("save"), true);
  assert.equal(h.currentConfig().cadence_spm, null);
});

test("cadence preserves saved custom values and returns automatic settings to the 130 draft", () => {
  const h = harness(), base = h.currentConfig();
  h.fillConfig({ ...base, cadence_spm: 172 });
  assert.equal(h.elements.get("cadence_mode").value, "custom");
  assert.equal(h.elements.get("cadence_spm").value, "172");
  assert.equal(h.currentConfig().cadence_spm, 172);
  h.fillConfig({ ...base, cadence_spm: null });
  assert.equal(h.elements.get("cadence_mode").value, "automatic");
  assert.equal(h.elements.get("cadence_spm").value, "130");
  assert.equal(h.elements.get("cadence_spm").disabled, true);
});

test("busy or pending tasks lock both cadence controls and restore the selected mode", () => {
  const h = harness(); h.elements.get("cadence_mode").value = "custom";
  for (const status of ["running", "stopping"]) {
    h.state.job = { status }; h.updateDisabled();
    assert.equal(h.elements.get("cadence_mode").disabled, true);
    assert.equal(h.elements.get("cadence_spm").disabled, true);
  }
  h.state.job = { status: "completed" }; h.updateDisabled();
  assert.equal(h.elements.get("cadence_mode").disabled, false);
  assert.equal(h.elements.get("cadence_spm").disabled, false);
  h.state.pending = true; h.updateDisabled();
  assert.equal(h.elements.get("cadence_mode").disabled, true);
  assert.equal(h.elements.get("cadence_spm").disabled, true);
});

test("capability snapshots accept a 200 request cap and never claim an actual MuMu acceptance rate", () => {
  const h = harness({ sensorMode: "shake" }); h.elements.get("cadence_mode").value = "custom";
  h.applySnapshot({ capabilities: { cadence: { channel: "mumu-shake", output_cap_spm: 80 } } });
  assert.match(h.elements.get("cadence-readout").textContent, /程序请求上限 80/);
  assert.match(h.elements.get("cadence-limit-note").textContent, /请求会限幅到 80/);
  h.applySnapshot({ capabilities: { cadence: { channel: "mumu-shake", output_cap_spm: 200 } } });
  assert.match(h.elements.get("cadence-readout").textContent, /程序请求上限 200/);
  assert.match(h.elements.get("cadence-limit-note").textContent, /MuMu 可能忽略高频请求/);
  h.applySnapshot({ capabilities: { cadence: { channel: "mumu-shake", output_cap_spm: 240 } } });
  assert.match(h.elements.get("cadence-readout").textContent, /程序请求上限 200/);
});

test("cadence changes keep an existing geometry plan but mark full-config reports historical", () => {
  const h = harness({ cadenceMode: "automatic" });
  h.renderReport({ validation_kind: "road-execution", config: JSON.parse(JSON.stringify(h.currentConfig())), plan_sha256: "fixture", overall_pass: true, results: [{ scenario: "道路执行", passed: true }] });
  assert.equal(h.elements.get("report-currentness").textContent, "当前参数 · 当前计划");
  h.elements.get("cadence_mode").value = "custom";
  h.elements.get("parameter-form").dispatch("input", { target: h.elements.get("cadence_mode") });
  assert.equal(h.roadPlanView().usable, true);
  assert.equal(h.elements.get("report-currentness").textContent, "历史报告 · 非当前参数");
  const oldPlan = JSON.parse(JSON.stringify(h.payload)); delete oldPlan.config.cadence_spm;
  h.renderRoadPlan(oldPlan, true); assert.equal(h.roadPlanView().usable, true, "old geometry config remains compatible");
});

test("saving cadence uses the visible value and restores the backend response without a real request", async () => {
  const calls = [];
  const h = harness({ fetch: async (url, options) => { const body = JSON.parse(options.body); calls.push({ url, body }); return { ok: true, status: 200, json: async () => ({ config: body.config, capabilities: { cadence: { output_cap_spm: 200 } } }) }; } });
  h.elements.get("cadence_mode").value = "custom"; h.elements.get("cadence_spm").value = "176";
  await h.elements.get("save-button").dispatch("click");
  assert.equal(calls.length, 1);
  assert.equal(calls[0].url, "/api/config");
  assert.equal(calls[0].body.config.cadence_spm, 176);
  assert.equal(h.elements.get("cadence_spm").value, "176");
  assert.equal(h.state.dirty, false);
});

test("completed SportsWorld runs with finish_pending warn about submission without remaining busy", () => {
  const h = harness();
  h.updateJob({ id: "pending-run", action: "run", status: "completed", outcome: "finish_pending", exit_code: 3, config: { app: "sports-world" } });
  assert.equal(h.elements.get("control-title").textContent, "记录已结束，提交待核对");
  assert.equal(h.elements.get("job-state").textContent, "提交待核对");
  assert.equal(h.elements.get("task-value").textContent, "提交待核对");
  assert.equal(h.elements.get("control-description").textContent, "已确认离开跑步记录页；尚未确认成绩提交/保存，请在 App 核对。");
  for (const id of ["job-state", "state-orbit", "task-value"]) assert.match(h.elements.get(id).className, /\bpending\b/);
  assert.equal(h.state.job.status, "completed");
  assert.equal(h.elements.get("parameter-fields").disabled, false);
  assert.equal(h.elements.get("stop-button").disabled, true);
});

test("a normal completed snapshot clears the preceding pending outcome and warning presentation", () => {
  const h = harness();
  h.updateJob({ id: "old-pending", action: "run", status: "completed", outcome: "finish_pending", config: { app: "sports-world" } });
  h.updateJob({ id: "new-completed", action: "run", status: "completed", exit_code: 0, config: { app: "sports-world" } });
  assert.equal(h.state.job.outcome, undefined);
  assert.equal(h.elements.get("control-title").textContent, "路线运行已完成");
  assert.equal(h.elements.get("job-state").textContent, "已完成");
  assert.equal(h.elements.get("task-value").textContent, "已完成");
  for (const id of ["job-state", "state-orbit", "task-value"]) assert.doesNotMatch(h.elements.get(id).className, /\bpending\b/);
});

test("failed history and unrelated jobs are never reinterpreted as finish_pending", () => {
  const h = harness();
  h.updateJob({ id: "previous", action: "run", status: "completed", outcome: "finish_pending", config: { app: "sports-world" } });
  h.updateJob({ id: "historical-failed", action: "run", status: "failed", exit_code: 1, config: { app: "sports-world" } });
  assert.equal(h.state.job.outcome, undefined);
  assert.equal(h.elements.get("job-state").textContent, "执行失败");
  assert.equal(h.elements.get("control-title").textContent, "路线运行未完成");
  assert.match(h.elements.get("job-state").className, /\bfailed\b/);
  for (const value of [{ status: "failed", action: "run", config: { app: "sports-world" } }, { status: "completed", action: "check", config: { app: "sports-world" } }, { status: "completed", action: "run", config: { app: "lepao" } }]) {
    h.updateJob({ id: "unrelated", outcome: "finish_pending", ...value });
    assert.doesNotMatch(h.elements.get("job-state").className, /\bpending\b/);
    assert.notEqual(h.elements.get("task-value").textContent, "提交待核对");
  }
});

test("new profiles retain shake and custom 130 while explicit DI and legacy automatic survive", () => {
  const h = harness(); h.updateForm(false);
  assert.match(h.html.match(/<select id="sensor_mode">([\s\S]*?)<\/select>/)[1], /^<option value="shake">/);
  assert.equal(h.currentConfig().sensor_mode, "shake");
  assert.equal(h.currentConfig().cadence_spm, 130);
  const legacy = { ...h.currentConfig() }; delete legacy.sensor_mode; delete legacy.cadence_spm;
  h.fillConfig(legacy);
  assert.equal(h.currentConfig().sensor_mode, "shake");
  assert.equal(h.currentConfig().cadence_spm, 130);
  h.fillConfig({ ...legacy, sensor_mode: "shake", cadence_spm: null });
  assert.equal(h.currentConfig().sensor_mode, "shake");
  assert.equal(h.currentConfig().cadence_spm, null);
  assert.equal(h.elements.get("cadence_spm").disabled, true);
  h.fillConfig({ ...legacy, sensor_mode: "android-di", cadence_spm: 179 });
  assert.equal(h.currentConfig().sensor_mode, "android-di");
  assert.equal(h.currentConfig().cadence_spm, 179);
});

test("sensor mode changes preserve geometry but invalidate complete-config reports", () => {
  const h = harness();
  h.renderReport({ validation_kind: "road-execution", config: JSON.parse(JSON.stringify(h.currentConfig())), plan_sha256: "fixture", overall_pass: true, results: [{ scenario: "道路执行", passed: true }] });
  h.elements.get("sensor_mode").value = "android-di";
  h.elements.get("parameter-form").dispatch("input", { target: h.elements.get("sensor_mode") });
  assert.equal(h.roadPlanView().usable, true);
  assert.equal(h.elements.get("report-currentness").textContent, "历史报告 · 非当前参数");
  assert.match(h.elements.get("sensor-mode-note").textContent, /DI 为可选实验通道/);
  assert.match(h.elements.get("sensor-mode-note").textContent, /独立观察确认 130/);
  h.state.job = { status: "running" }; h.updateDisabled();
  assert.equal(h.elements.get("parameter-fields").disabled, true);
});

test("sensor self-test requires no road plan and is unavailable while busy or outside SportsWorld", () => {
  const h = harness(); h.state.route = null; h.state.roadPlan = null; h.updateDisabled();
  assert.equal(h.elements.get("sensor-test-button").disabled, false);
  assert.equal(h.validateForm("sensor-test"), true);
  h.state.job = { status: "running" }; h.updateDisabled();
  assert.equal(h.elements.get("sensor-test-button").disabled, true);
  h.state.job = { status: "idle" }; h.elements.get("app").value = "lepao"; h.updateForm(false);
  assert.equal(h.elements.get("sensor-test-button").disabled, true);
  assert.equal(h.validateForm("sensor-test"), false);
});

test("self-test posts only sensor-test and never treats an API acknowledgement as recovery proof", async () => {
  const calls = []; let job;
  const h = harness({ fetch: async (url, options) => {
    calls.push({ url, method: options.method, body: options.body ? JSON.parse(options.body) : null });
    if (url === "/api/jobs") { const config = JSON.parse(options.body).config; job = { id: "sensor-only", action: "sensor-test", status: "running", config }; return { ok: true, status: 202, json: async () => ({ job, api_acknowledged: true }) }; }
    return { ok: true, status: 200, json: async () => ({ job, logs: [], cursor: 0 }) };
  } });
  await h.elements.get("sensor-test-button").dispatch("click");
  const posted = calls.filter((call) => call.method === "POST");
  assert.equal(posted.length, 1); assert.equal(posted[0].body.action, "sensor-test");
  assert.equal(posted[0].body.config.sensor_mode, "shake");
  assert.equal(posted[0].body.config.cadence_spm, 130);
  assert.match(h.elements.get("control-description").textContent, /独立观察、NORMAL 模式及基线恢复核验/);
  h.updateJob({ ...job, status: "completed", api_acknowledged: true });
  assert.match(h.elements.get("control-description").textContent, /请查看日志中的独立观察/);
  assert.doesNotMatch(h.elements.get("control-description").textContent, /恢复成功/);
  h.elements.get("sensor_mode").value = "android-di";
  await h.elements.get("sensor-test-button").dispatch("click");
  const explicit = calls.filter((call) => call.method === "POST");
  assert.equal(explicit.length, 2);
  assert.equal(explicit[1].body.action, "sensor-test");
  assert.equal(explicit[1].body.config.sensor_mode, "android-di", "explicit experimental selection must survive self-test submission");
});

test("about and guide are separate views that keep unsaved parameters, waypoints and camera", async () => {
  const h = harness(); h.elements.get("km").value = "2.6";
  h.changeManualPoints([[31.0002, 120.0003]], 0); h.state.roadCamera = { zoom: 2.4, x: 75, y: -24 };
  const before = JSON.stringify([h.currentConfig(), h.state.manualHistory, h.state.roadCamera]);
  await h.elements.get("nav-about").dispatch("click");
  assert.equal(h.state.view, "about");
  assert.equal(h.elements.get("console-view").hidden, true);
  assert.equal(h.elements.get("about-view").hidden, false);
  assert.equal(h.window.location.hash, "#about");
  assert.equal(h.elements.get("nav-about").attributes["aria-current"], "page");
  await h.elements.get("nav-guide").dispatch("click");
  assert.equal(h.window.location.hash, "#about-guide");
  await h.elements.get("nav-overview").dispatch("click");
  assert.equal(h.state.view, "console");
  assert.equal(h.elements.get("about-view").hidden, true);
  assert.equal(JSON.stringify([h.currentConfig(), h.state.manualHistory, h.state.roadCamera]), before);
});

test("location navigation and project info expose only release metadata and fixed public repositories", () => {
  const h = harness();
  h.window.location.hash = "#about-guide"; h.viewFromLocation(); assert.equal(h.state.view, "about");
  h.window.location.hash = "#logs"; h.viewFromLocation(); assert.equal(h.state.view, "console");
  h.renderProjectInfo({ version: "3.0.0-rc.1", repository_url: "https://github.com/xiyuchengxu/budao-lepao", upstream_url: "https://github.com/wmuj/budao-lepao", path: "C:\\Private\\not-public", coordinates: [31.123456, 120.123456] });
  assert.equal(h.elements.get("about-version").textContent, "3.0.0-rc.1");
  for (const id of ["about-repository", "about-upstream"]) { assert.match(h.elements.get(id).attributes.href, /^https:\/\/github\.com\//); assert.match(h.elements.get(id).attributes.rel, /noopener/); assert.equal(h.elements.get(id).attributes.target, "_blank"); }
  h.renderProjectInfo({ version: "C:\\Private\\not-public", repository_url: "file:///private", upstream_url: "http://localhost/private" });
  assert.equal(h.elements.get("about-version").textContent, "等待后端版本");
  assert.equal(h.elements.get("about-repository").attributes.href, "https://github.com/xiyuchengxu/budao-lepao");
  const about = h.html.slice(h.html.indexOf('<section class="about-view"'), h.html.indexOf("</main>"));
  assert.doesNotMatch(about, /tianping|project-path|route-origin|\b[A-Za-z]:\\|\b\d+\.\d{4,}\s*,\s*\d+\.\d{4,}/i);
  assert.match(about, /原作者 wmuj/); assert.match(about, /MIT/);
  assert.match(about, /默认保留原 shake 方式/); assert.match(about, /DI 注入为可选实验通道/);
});

test("About labels stable versions as official without changing the optional experimental DI description", () => {
  const h = harness();
  for (const version of ["3.0.0", "3.0.0+build.1"]) {
    h.renderProjectInfo({ version });
    assert.equal(h.elements.get("about-version-type").textContent, "正式版");
    assert.equal(h.elements.get("about-version").textContent, version);
  }
  assert.match(h.html, /DI 注入为可选实验通道/);
  assert.equal(h.currentConfig().sensor_mode, "shake");
});

test("About distinguishes RC releases and missing version information", () => {
  const h = harness();
  for (const version of ["3.0.0-rc.1", "3.0.0-rc.2"]) {
    h.renderProjectInfo({ version });
    assert.equal(h.elements.get("about-version-type").textContent, "预发布");
  }
  h.renderProjectInfo({});
  assert.equal(h.elements.get("about-version-type").textContent, "版本信息");
  assert.equal(h.elements.get("about-version").textContent, "等待后端版本");
});

test("fictional default roads do not overwrite an explicitly saved local road path", () => {
  const h = harness(); assert.equal(h.currentConfig().road_path, "data/campus-example.geojson");
  h.fillConfig({ ...h.currentConfig(), road_path: "data/private-campus.geojson" });
  assert.equal(h.currentConfig().road_path, "data/private-campus.geojson");
});

test("bootstrap automatically checks once and polling or About navigation never repeats the update request", async () => {
  let h, updateCalls = 0, cached = { status: "current", current_version: "3.0.0-rc.1" };
  h = harness({ fetch: async (url, options) => {
    if (url === "/api/update-check") { updateCalls++; assert.equal(options.method, "POST"); assert.equal(options.headers["X-Console-Token"], "test-only"); assert.deepEqual(JSON.parse(options.body), {}); cached = { status: "up_to_date", current_version: "3.0.0-rc.1", latest_version: "3.0.0-rc.1", checked_at: "2026-01-01T00:00:00Z" }; return { ok: true, status: 200, json: async () => ({ ok: true, update: cached }) }; }
    const status = { job: { status: "idle" }, logs: [], cursor: 0, update: cached };
    return { ok: true, status: 200, json: async () => url === "/api/bootstrap" ? { token: "test-only", config: h.currentConfig(), project: { version: "3.0.0-rc.1" }, status, update: cached } : status };
  } });
  await h.bootstrap(); await new Promise(setImmediate);
  assert.equal(updateCalls, 1); assert.equal(h.state.updateAutoRequested, true);
  await h.poll(); h.setView("about"); h.setView("console"); await h.bootstrap(); await h.autoCheckUpdates();
  assert.equal(updateCalls, 1);
  assert.equal(h.elements.get("update-status").textContent, "已是最新版");
});

test("update checking has its own loading state and does not lock running controls", async () => {
  let complete;
  const h = harness({ fetch: () => new Promise((resolve) => { complete = resolve; }) });
  const checking = h.checkUpdates();
  assert.equal(h.elements.get("update-check-button").disabled, true);
  assert.equal(h.elements.get("update-check-button").textContent, "正在检查…");
  assert.equal(h.state.pending, false);
  assert.equal(h.elements.get("parameter-fields").disabled, false);
  complete({ ok: true, status: 200, json: async () => ({ update: { status: "no_release", current_version: "3.0.0-rc.1", checked_at: "2026-01-01T00:00:00Z" } }) });
  await checking;
  assert.equal(h.elements.get("update-check-button").disabled, false);
  assert.equal(h.elements.get("update-status").textContent, "尚无公开版本");
});

test("failed update requests preserve the control session and can be manually retried", async () => {
  let calls = 0;
  const h = harness({ fetch: async () => { calls++; return calls === 1 ? { ok: false, status: 403, json: async () => ({ error: "private local error details must not appear in About" }) } : { ok: true, status: 200, json: async () => ({ update: { status: "up_to_date", current_version: "3.0.0-rc.1", latest_version: "3.0.0-rc.1" } }) }; } });
  await h.autoCheckUpdates();
  assert.equal(h.state.token, "test-only"); assert.equal(h.state.connected, true);
  assert.equal(h.elements.get("update-status").textContent, "检查失败");
  assert.match(h.elements.get("update-message").textContent, /运行控制不受影响/);
  assert.doesNotMatch(h.elements.get("update-message").textContent, /private local/);
  await h.elements.get("update-check-button").dispatch("click");
  assert.equal(calls, 2); assert.equal(h.elements.get("update-status").textContent, "已是最新版");
});

test("update notes stay literal text and downloads require the same fixed-fork release tag", () => {
  const h = harness(), release = "https://github.com/xiyuchengxu/budao-lepao/releases/tag/v3.1.0";
  const asset = "https://github.com/xiyuchengxu/budao-lepao/releases/download/v3.1.0/budao-lepao.zip";
  h.renderUpdate({ status: "update_available", current_version: "3.0.0-rc.1", latest_version: "3.1.0", release_url: release, download_url: asset, notes: "<img src=x onerror=alert(1)>\n# Public notes" });
  assert.equal(h.elements.get("update-release-link").hidden, false); assert.equal(h.elements.get("update-download-link").hidden, false);
  assert.equal(h.elements.get("update-download-link").attributes.href, asset);
  assert.equal(h.elements.get("update-notes").textContent, "<img src=x onerror=alert(1)>\n# Public notes");
  assert.match(h.elements.get("update-download-link").attributes.rel, /noopener/);
  for (const bad of ["https://evil.example/asset.zip", "https://github.com/wmuj/budao-lepao/releases/download/v3.1.0/a.zip", asset + "?redirect=elsewhere", asset.replace("v3.1.0", "v2.0.0"), asset.replace(".zip", ".exe")]) {
    h.renderUpdate({ status: "update_available", release_url: release, download_url: bad });
    assert.equal(h.elements.get("update-download-link").hidden, true, bad);
  }
  h.renderUpdate({ status: "update_available", release_url: "javascript:alert(1)", download_url: asset });
  assert.equal(h.elements.get("update-release-link").hidden, true); assert.equal(h.elements.get("update-download-link").hidden, true);
});

test("an available release without a ZIP still exposes the release page without an invented download", () => {
  const h = harness();
  h.renderUpdate({ status: "update_available", current_version: "3.0.0-rc.1", latest_version: "3.1.0", checked_at: "2026-01-01T00:00:00Z", release_url: "https://github.com/xiyuchengxu/budao-lepao/releases/tag/v3.1.0", download_url: null, notes: "Read release notes before manually extracting." });
  assert.equal(h.elements.get("update-release-link").hidden, false);
  assert.equal(h.elements.get("update-download-link").hidden, true);
  assert.equal(h.elements.get("update-latest-version").textContent, "3.1.0");
  assert.notEqual(h.elements.get("update-checked-at").textContent, "尚未检查");
});
