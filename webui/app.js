"use strict";

(() => {
  const $ = (id) => document.getElementById(id);
  const form = $("parameter-form");
  const state = { token: null, connected: false, pending: false, planning: false, cursor: 0, job: { status: "idle" }, metrics: {}, route: null, roadPlan: null, report: null, config: null, logs: [], dirty: false, routeSignature: "", roadSignature: "", reportSignature: "", selectedPoint: null, lastJitter: 3, roadCamera: { zoom: 1, x: 0, y: 0 }, polling: false, toastTimer: null };
  Object.assign(state, { manualPoints: [], manualHistory: [], manualEditing: false, manualSelected: null, manualDirty: false, manualListSignature: "", roadProjection: null, suppressMapClick: false, capabilities: null, view: "console" });
  Object.assign(state, { projectVersion: "等待后端版本", update: null, updateChecking: false, updateAutoRequested: false, updateError: false, updateAttemptedAt: null });
  Object.assign(state, { schedules: null, scheduleChecked: false, schedulePending: false, scheduleError: null, scheduleRequestError: "", scheduleSignature: "" });
  Object.assign(state, { mapLibrary: null, mapLibraryChecked: false, mapPending: false, mapSwitching: false, mapBusyKind: "", mapError: "", mapEpoch: 0 });
  const activeStates = new Set(["running", "starting", "stopping"]);
  const actions = { run: "路线运行", check: "环境自检", "read-state": "状态读取", "prepare-route": "路线校准", offline: "离线验证", "sensor-test": "传感器自检" };
  const scenarioNames = { "normal_read_1.65s": "正常读取 · 1.65 秒", "slow_read_3s": "慢读取 · 3 秒", "late_takeover_60s": "延后接管 · 60 秒", "gps_bias_1.3m_lag_1s": "GPS 偏差与滞后", "missing_6s_recovery": "短暂失读后恢复", prolonged_missing: "持续失读时停止", pause_10s_resume: "暂停 10 秒后恢复", app_withholds_checkpoint: "未确认打卡时停止" };
  const number = (value) => value !== null && value !== undefined && value !== "" && Number.isFinite(Number(value)) ? Number(value) : null;
  const configNumber = (name) => number($(name).value);
  const isBusy = () => activeStates.has(state.job?.status);
  const svgNS = "http://www.w3.org/2000/svg";
  const svgNode = (tag, attributes = {}, text) => { const element = document.createElementNS(svgNS, tag); for (const [key, value] of Object.entries(attributes)) element.setAttribute(key, String(value)); if (text !== undefined) element.textContent = text; return element; };

  function clockText(seconds) {
    if (number(seconds) === null) return "—";
    const value = Math.max(0, Math.floor(Number(seconds)));
    return [Math.floor(value / 3600), Math.floor(value / 60) % 60, value % 60].map((part) => String(part).padStart(2, "0")).join(":");
  }
  function paceText(seconds) {
    if (number(seconds) === null || seconds <= 0) return "—";
    const rounded = Math.round(Number(seconds));
    return `${Math.floor(rounded / 60)}′${String(rounded % 60).padStart(2, "0")}″`;
  }
  function showToast(message, kind = "") {
    clearTimeout(state.toastTimer);
    const toast = $("toast");
    toast.textContent = message;
    toast.className = `toast ${kind}`;
    toast.hidden = false;
    state.toastTimer = setTimeout(() => { toast.hidden = true; }, kind === "error" ? 7000 : 4200);
  }
  function setView(view, anchor, updateUrl = true) {
    const about = view === "about", selectedAnchor = anchor || (about ? "about" : "overview");
    state.view = about ? "about" : "console";
    $("console-view").hidden = about; $("about-view").hidden = !about;
    $("page-title").textContent = about ? "关于与使用说明" : "运行控制台";
    $("page-eyebrow").textContent = about ? "PROJECT / ABOUT & GUIDE" : "CAMPUS RUN / CONTROL CENTER";
    $("page-intro").textContent = about ? "了解这个适配分支、使用流程与已知测试边界。" : "配置路线与目标，掌握每一次任务的运行状态。";
    for (const link of document.querySelectorAll(".nav-link")) {
      const active = link.dataset.view === state.view && link.dataset.anchor === selectedAnchor;
      link.classList.toggle("active", active);
      if (active) link.setAttribute("aria-current", "page"); else link.removeAttribute("aria-current");
    }
    if (updateUrl && window.history?.pushState && window.location?.hash !== `#${selectedAnchor}`) window.history.pushState(null, "", `#${selectedAnchor}`);
    $(selectedAnchor)?.scrollIntoView?.({ block: "start", behavior: "auto" });
  }
  function viewFromLocation() {
    const anchor = String(window.location?.hash || "#overview").slice(1);
    if (["about", "about-guide"].includes(anchor)) setView("about", anchor, false);
    else setView("console", ["overview", "parameters", "schedule", "logs"].includes(anchor) ? anchor : "overview", false);
  }
  function renderProjectInfo(project = {}) {
    const version = String(project.version || "");
    state.projectVersion = /^[A-Za-z0-9._+-]{1,64}$/.test(version) ? version : "等待后端版本";
    $("about-version").textContent = state.projectVersion;
    const releaseVersion = /^v?\d+\.\d+\.\d+(?:-([A-Za-z0-9.-]+))?(?:\+[A-Za-z0-9.-]+)?$/.exec(state.projectVersion);
    $("about-version-type").textContent = releaseVersion ? releaseVersion[1] ? "预发布" : "正式版" : "版本信息";
    const repository = "https://github.com/xiyuchengxu/budao-lepao", upstream = "https://github.com/wmuj/budao-lepao";
    $("about-repository").setAttribute("href", project.repository_url === repository ? project.repository_url : repository);
    $("about-upstream").setAttribute("href", project.upstream_url === upstream ? project.upstream_url : upstream);
    $("about-license").textContent = "MIT License · Copyright © 2026 wmuj";
    renderUpdate();
  }
  function safeUpdateLink(value, download = false) {
    if (typeof value !== "string" || value.length > 2048) return null;
    const release = /^https:\/\/github\.com\/xiyuchengxu\/budao-lepao\/releases\/tag\/[A-Za-z0-9._%+~-]+$/;
    const asset = /^https:\/\/github\.com\/xiyuchengxu\/budao-lepao\/releases\/download\/[A-Za-z0-9._%+~-]+\/[A-Za-z0-9._%+~-]+\.zip$/i;
    return (download ? asset : release).test(value) ? value : null;
  }
  function renderUpdate(payload) {
    if (payload && typeof payload === "object") state.update = payload;
    const update = state.update || {}, status = state.updateChecking ? "checking" : state.updateError ? "unavailable" : update.status || "current";
    const labels = { current: "尚未检查", checking: "正在检查", up_to_date: "已是最新版", update_available: "发现新版本", unavailable: "检查失败", no_release: "尚无公开版本" };
    const messages = { current: "每次打开控制台会自动检查一次；也可手动检查。", checking: "正在查询 fork 的公开 GitHub Release，不会修改程序或配置。", up_to_date: "当前版本已与最新公开 Release 对齐。", update_available: "有新版本可用。请先阅读发布说明，下载后手动解压到新目录。", unavailable: "暂时无法完成更新检查；运行控制不受影响，可稍后手动重试。", no_release: "fork 暂无可用的公开 Release，请稍后重试。" };
    const versionText = (value, fallback) => typeof value === "string" && /^[A-Za-z0-9._+-]{1,64}$/.test(value) ? value : fallback;
    $("update-current-version").textContent = versionText(update.current_version, state.projectVersion);
    const latest = versionText(update.latest_version, "—");
    $("update-latest-version").textContent = state.updateError && latest !== "—" ? `${latest}（上次）` : latest;
    const checked = state.updateError ? state.updateAttemptedAt : update.checked_at;
    const date = checked ? new Date(checked) : null;
    $("update-checked-at").textContent = date && !Number.isNaN(date.getTime()) ? date.toLocaleString("zh-CN", { hour12: false, timeZone: "Asia/Shanghai" }) : "尚未检查";
    $("update-status").textContent = labels[status] || "检查失败";
    $("update-status").className = `subtle-badge ${status === "update_available" || status === "up_to_date" ? "locked" : status === "unavailable" ? "dirty" : ""}`;
    $("update-message").textContent = messages[status] || messages.unavailable;
    $("update-check-button").disabled = !state.connected || !state.token || state.updateChecking;
    $("update-check-button").textContent = state.updateChecking ? "正在检查…" : "检查更新";
    const releaseUrl = status === "update_available" ? safeUpdateLink(update.release_url) : null;
    const assetUrl = releaseUrl ? safeUpdateLink(update.download_url, true) : null;
    const matchingAsset = assetUrl && assetUrl.split("/").slice(-2, -1)[0] === releaseUrl.split("/").pop() ? assetUrl : null;
    for (const [id, download] of [["update-release-link", false], ["update-download-link", true]]) {
      const url = download ? matchingAsset : releaseUrl;
      $(id).hidden = !url;
      if (url) $(id).setAttribute("href", url); else $(id).removeAttribute("href");
    }
    const notes = typeof update.notes === "string" ? update.notes : "";
    $("update-notes").textContent = notes ? notes.length > 12000 ? notes.slice(0, 12000) + "\n…完整说明请查看发布页。" : notes : "尚无发布说明。";
  }
  async function checkUpdates() {
    if (!state.connected || !state.token || state.updateChecking) return null;
    state.updateChecking = true; state.updateError = false; state.updateAttemptedAt = new Date().toISOString(); renderUpdate();
    try {
      const payload = await request("/api/update-check", "POST", {}, 10000, { preserveSession: true });
      if (!payload.update || typeof payload.update !== "object") throw new Error("Invalid update response");
      renderUpdate(payload.update);
      return payload.update;
    } catch (_) {
      state.updateError = true;
      return null;
    } finally {
      state.updateChecking = false; renderUpdate();
    }
  }
  function autoCheckUpdates() {
    if (state.updateAutoRequested || !state.connected || !state.token) return Promise.resolve(null);
    state.updateAutoRequested = true;
    return checkUpdates();
  }
  function renderScheduleDraft() {
    const config = currentConfig(), action = $("schedule-action").value || "offline";
    const running = action === "run";
    $("schedule-impact").className = `schedule-impact${running ? " schedule-impact-run" : ""}`;
    $("schedule-impact").textContent = running ? "运行路线会在触发时控制模拟器，并可能创建实际跑步记录。请核对自动起跑、自动结束及全部运行参数。" : "离线自检只验证保存的路线模型，不控制设备，也不创建跑步记录。";
    const app = config.app === "sports-world" ? "运动世界" : "步道乐跑";
    const km = number(config.km), pace = number(config.pace);
    $("schedule-config-summary").textContent = `${app} · 实例 ${config.vm_index ?? "—"} · ${km === null ? "—" : km.toFixed(2)} km · ${pace === null ? "—" : paceText(pace * 60)} / km · ${config.cps ?? "—"} 个目标点`;
  }
  function updateScheduleControls() {
    const supported = Array.isArray(state.schedules);
    const canManage = state.connected && Boolean(state.token) && supported && !state.scheduleError && !state.schedulePending;
    $("schedule-time").disabled = !canManage;
    $("schedule-action").disabled = !canManage;
    $("schedule-add-button").disabled = !canManage || state.pending || state.planning || state.manualEditing || state.mapPending;
    $("schedule-add-button").title = state.manualEditing ? "请先结束地图打点，再保存定时任务的参数快照" : "保存当前表单参数，按电脑本地时间每日触发";
    $("schedule-add-button").lastChild.textContent = state.schedulePending ? "正在保存…" : "添加每日任务";
    for (const button of $("schedule-list").querySelectorAll(".schedule-row-action")) button.disabled = !canManage;
    const error = state.scheduleError || (state.scheduleChecked && !supported ? "后台尚不支持定时任务，请关闭原 WebUI 命令窗口，重新运行 start_webui.bat 并刷新网页。" : "") || state.scheduleRequestError;
    $("schedule-error").hidden = !error;
    $("schedule-error").textContent = error;
    renderScheduleDraft();
  }
  function renderSchedules(schedules, scheduleError) {
    if (Array.isArray(schedules)) state.schedules = schedules;
    if (scheduleError !== undefined) state.scheduleError = typeof scheduleError === "string" && scheduleError ? scheduleError : null;
    const supported = Array.isArray(state.schedules), entries = supported ? state.schedules : [];
    $("schedule-count").textContent = state.scheduleError ? "定时设置异常" : supported ? `${entries.filter((entry) => entry.enabled).length} 已启用 / ${entries.length} 条` : state.scheduleChecked ? "后台需更新" : "等待读取";
    $("schedule-empty").hidden = entries.length > 0;
    $("schedule-empty").textContent = !supported ? state.scheduleChecked ? "定时任务功能暂不可用。" : "正在读取定时任务…" : "还没有定时任务。选择时间后，可添加当前参数的每日任务。";
    const signature = JSON.stringify(entries);
    if (signature !== state.scheduleSignature) {
      state.scheduleSignature = signature;
      const rows = entries.map((entry) => {
        const row = document.createElement("li"); row.className = "schedule-row";
        const heading = document.createElement("div"); heading.className = "schedule-row-heading";
        const time = document.createElement("strong"); time.className = "schedule-row-time"; time.textContent = entry.time || "—";
        const detail = document.createElement("div"); detail.className = "schedule-row-detail";
        const title = document.createElement("strong"); title.textContent = `每天 · ${entry.action === "run" ? "运行路线" : "离线自检"}`;
        const description = document.createElement("span"); description.textContent = `使用保存时的参数快照 · ${entry.action === "run" ? "控制设备与实际记录" : "不控制设备"}`;
        detail.append(title, description);
        const badge = document.createElement("span"); badge.className = `schedule-enabled ${entry.enabled ? "" : "is-disabled"}`; badge.textContent = entry.enabled ? "已启用" : "已停用";
        heading.append(time, detail, badge);
        const history = document.createElement("div"); history.className = "schedule-last-result";
        const result = document.createElement("span");
        const resultLabels = { started: "已启动", skipped: "已跳过", failed: "触发失败" };
        result.className = `schedule-result ${["started", "skipped", "failed"].includes(entry.last_result) ? entry.last_result : ""}`;
        result.textContent = entry.last_date ? `${entry.last_date} · ${resultLabels[entry.last_result] || "状态待确认"}` : "尚未触发";
        const message = document.createElement("p"); message.textContent = entry.last_message || (entry.last_date ? "请查看实时日志了解详情。" : "等待下一个有效触发时刻。后台关闭或忙碌时不会补跑。");
        history.append(result, message);
        const controls = document.createElement("div"); controls.className = "schedule-row-controls";
        const toggle = document.createElement("button"); toggle.type = "button"; toggle.className = "schedule-row-action"; toggle.textContent = entry.enabled ? "停用" : "启用";
        toggle.setAttribute("aria-label", `${entry.enabled ? "停用" : "启用"}每天 ${entry.time} 的${entry.action === "run" ? "运行路线" : "离线自检"}`);
        toggle.addEventListener("click", () => mutateSchedule({ id: entry.id, enabled: !entry.enabled }, entry.enabled ? "定时任务已停用；当前执行中的任务不受影响。" : "定时任务已启用，仍使用添加时的参数快照。"));
        const remove = document.createElement("button"); remove.type = "button"; remove.className = "schedule-row-action schedule-delete"; remove.textContent = "删除";
        remove.setAttribute("aria-label", `删除每天 ${entry.time} 的${entry.action === "run" ? "运行路线" : "离线自检"}`);
        remove.addEventListener("click", () => mutateSchedule({ id: entry.id, delete: true }, "定时设置已删除；当前执行中的任务不受影响。"));
        controls.append(toggle, remove); row.append(heading, history, controls); return row;
      });
      $("schedule-list").replaceChildren(...rows);
    }
    updateScheduleControls();
  }
  async function mutateSchedule(body, successMessage) {
    if (!state.connected || !state.token || state.schedulePending || !Array.isArray(state.schedules) || state.scheduleError) return;
    state.schedulePending = true; state.scheduleRequestError = ""; updateScheduleControls();
    try {
      const payload = await request("/api/schedules", "POST", body);
      if (!Array.isArray(payload.schedules)) throw new Error("后台未返回定时任务列表，请刷新状态后核对本次操作结果。");
      renderSchedules(payload.schedules, payload.schedule_error);
      showToast(successMessage, "success");
    } catch (error) {
      state.scheduleRequestError = error.message; showToast(error.message, "error");
    } finally { state.schedulePending = false; updateScheduleControls(); }
  }
  const normalizedMapPath = (value) => String(value || "").trim().replace(/\\/g, "/").replace(/^\.\//, "").toLowerCase();
  function mapEntryFor(path) {
    return state.mapLibrary?.maps.find((entry) => normalizedMapPath(entry.path) === normalizedMapPath(path)) || null;
  }
  function currentMapIsDraft() {
    const path = $("road_path").value;
    const entry = mapEntryFor(path);
    if (entry) return entry.reviewed !== true;
    const payload = state.roadPlan, metadata = payload?.plan?.source_metadata || payload?.source;
    return normalizedMapPath(payload?.config?.road_path) === normalizedMapPath(path) && metadata && typeof metadata === "object" && metadata.reviewed === false;
  }
  function mapLibraryUnlocked() {
    return state.connected && Boolean(state.token) && Array.isArray(state.mapLibrary?.maps) && !state.mapPending && !state.pending && !state.planning && !isBusy() && !state.manualEditing;
  }
  function updateMapLibraryControls() {
    const supported = Array.isArray(state.mapLibrary?.maps), unlocked = mapLibraryUnlocked();
    const current = mapEntryFor($("road_path").value), choice = mapEntryFor($("map-library-select").value);
    $("map-library-select").disabled = !unlocked;
    $("map-import-button").disabled = !unlocked;
    $("map-refresh-button").disabled = !unlocked;
    $("map-select-button").disabled = !unlocked || !choice;
    $("map-select-button").textContent = state.mapSwitching ? "正在切换…" : "切换地图";
    $("map-import-button").textContent = state.mapBusyKind === "import" ? "正在导入…" : "导入 GeoJSON";
    $("map-refresh-button").textContent = state.mapBusyKind === "refresh" ? "正在刷新…" : "刷新列表";
    $("road_path").disabled = state.mapPending;
    $("map-current-name").textContent = current?.name || ($("road_path").value.trim() ? "自定义路径" : "尚未选择地图");
    $("map-current-path").textContent = $("road_path").value.trim() || "—";
    const draft = currentMapIsDraft();
    $("map-current-review").textContent = draft ? "草稿只预览" : current?.reviewed === true ? "已核对可规划" : "核对状态待确认";
    $("map-current-review").className = `subtle-badge ${draft ? "dirty" : current?.reviewed === true ? "locked" : ""}`;
    let message;
    if (!supported) message = state.mapLibraryChecked ? "后台尚不支持地图库，请重新运行 start_webui.bat 并刷新。高级设置中的道路文件路径仍可手动填写。" : "正在读取本机地图库。";
    else if (state.mapError) message = state.mapError;
    else if (state.mapPending) message = state.mapSwitching ? "正在切换当前道路文件并读取新地图背景；不会启动任务或操作设备。" : state.mapBusyKind === "import" ? "正在把所选 GeoJSON 保存到本机地图库，不会自动切换地图。" : "正在刷新本机地图列表，当前参数保留。";
    else if (state.manualEditing) message = "请先结束手动打点，再导入或切换地图；已有草稿点会保留。";
    else if (choice && normalizedMapPath(choice.path) !== normalizedMapPath($("road_path").value)) message = `待切换：${choice.name || choice.path} · ${choice.reviewed === true ? "已核对可规划" : "草稿只预览"}。点击“切换地图”才会保存道路文件选择。`;
    else if (draft) message = "当前地图尚未核对，只显示道路与障碍，不能规划或运行；请核对数据后重新导入已核对文件。";
    else message = current ? "当前地图已标为核对完成；校准点位并重新规划后，才可运行路线。" : "当前使用高级设置中的道路文件路径；刷新列表不会改动该输入。";
    $("map-library-message").textContent = message;
    $("map-library-message").className = `map-library-message${state.mapError ? " error" : ""}`;
  }
  function renderMapLibrary(payload, preferredPath) {
    if (payload && Array.isArray(payload.maps)) {
      const previous = $("map-library-select").value;
      const maps = payload.maps.filter((entry) => entry && typeof entry.path === "string" && typeof entry.name === "string");
      state.mapLibrary = { maps, selected: typeof payload.selected === "string" ? payload.selected : "" };
      const candidates = [preferredPath, previous, $("road_path").value, state.mapLibrary.selected];
      const choice = candidates.map((path) => maps.find((entry) => normalizedMapPath(entry.path) === normalizedMapPath(path))).find(Boolean);
      const options = maps.map((entry) => {
        const option = document.createElement("option"); option.value = entry.path;
        const source = { example: "示例", local: "本地", imported: "已导入" }[entry.source] || "本地";
        option.textContent = `${entry.name} · ${entry.reviewed === true ? "已核对" : "草稿"} · ${source}`;
        return option;
      });
      if (!options.length) { const option = document.createElement("option"); option.value = ""; option.textContent = "地图库暂无地图，请导入 GeoJSON"; options.push(option); }
      $("map-library-select").replaceChildren(...options);
      $("map-library-select").value = choice?.path || maps[0]?.path || "";
      state.roadSignature = "";
    }
    updateMapLibraryControls();
  }
  async function refreshMapLibrary() {
    if (!mapLibraryUnlocked()) return;
    state.mapPending = true; state.mapBusyKind = "refresh"; state.mapError = ""; updateDisabled();
    try {
      const payload = await request("/api/maps");
      if (!Array.isArray(payload.maps)) throw new Error("后台未返回有效地图列表，请刷新网页后重试。");
      renderMapLibrary(payload);
    } catch (error) { state.mapError = error.message; showToast(error.message, "error"); }
    finally { state.mapPending = false; state.mapBusyKind = ""; renderRoadPlan(state.roadPlan); updateDisabled(); }
  }
  async function importMapFile(file) {
    if (!file || !mapLibraryUnlocked()) return;
    if (!Number.isFinite(file.size) || file.size <= 0 || file.size > 1024 * 1024) { showToast("请选择非空 UTF-8 GeoJSON 文件，每个文件不超过 1 MiB。", "error"); return; }
    state.mapPending = true; state.mapBusyKind = "import"; state.mapError = ""; updateDisabled();
    try {
      let text;
      try { text = new TextDecoder("utf-8", { fatal: true }).decode(await file.arrayBuffer()); }
      catch (_) { throw new Error("无法按 UTF-8 读取这个文件，请另存为 UTF-8 GeoJSON 后重试。"); }
      const payload = await request("/api/maps", "POST", { filename: file.name, text });
      if (!Array.isArray(payload.maps) || !payload.imported?.path) throw new Error("导入结果未确认，请刷新地图库核对后再试。");
      renderMapLibrary(payload, payload.imported.path);
      showToast("地图已保存在本机并预选；点击“切换地图”后才会应用。", "success");
    } catch (error) { state.mapError = error.message; showToast(error.message, "error"); }
    finally { state.mapPending = false; state.mapBusyKind = ""; $("map-file-input").value = ""; renderRoadPlan(state.roadPlan); updateDisabled(); }
  }
  async function selectLibraryMap() {
    const choice = mapEntryFor($("map-library-select").value);
    if (!choice || !mapLibraryUnlocked()) return;
    const previousPath = $("road_path").value;
    state.mapPending = true; state.mapSwitching = true; state.mapBusyKind = "select"; state.mapError = ""; state.mapEpoch += 1;
    updateDisabled(); renderRoadPlan(state.roadPlan, true);
    try {
      const payload = await request("/api/maps/select", "POST", { path: choice.path });
      if (!Array.isArray(payload.maps) || typeof payload.selected !== "string" || !payload.road_plan || typeof payload.road_plan !== "object") throw new Error("切换结果未确认，请刷新地图库并核对当前道路文件。");
      if (state.config) state.config = { ...state.config, road_path: payload.selected };
      if ($("road_path").value === previousPath) $("road_path").value = payload.selected;
      else state.dirty = true;
      renderMapLibrary(payload, payload.selected);
      state.roadPlan = payload.road_plan;
      state.roadCamera = { zoom: 1, x: 0, y: 0 };
      updateForm(false);
      showToast("道路文件已切换；其他参数与手动草稿保留，请核对新地图并重新规划。", "success");
    } catch (error) {
      state.mapError = error.message;
      if (state.roadPlan) state.roadPlan = { ...state.roadPlan, available: false, status: "stale", plan: null };
      showToast(error.message, "error");
    } finally {
      state.mapPending = false; state.mapSwitching = false; state.mapBusyKind = ""; state.mapEpoch += 1;
      renderRoadPlan(state.roadPlan, true); updateDisabled();
    }
  }
  function setConnected(connected) {
    state.connected = connected;
    $("connection-badge").className = `connection-badge ${connected ? "connected" : "disconnected"}`;
    $("connection-label").textContent = connected ? "本机已连接" : "连接中断";
    $("sidebar-light").classList.toggle("connected", connected);
    $("connection-alert").hidden = connected;
    updateDisabled();
  }
  async function request(path, method = "GET", payload, timeoutMs = 10000, options = {}) {
    const headers = { Accept: "application/json" };
    if (method !== "GET") { headers["Content-Type"] = "application/json"; headers["X-Console-Token"] = state.token || ""; }
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), timeoutMs);
    try {
      const response = await fetch(path, { method, headers, signal: controller.signal, cache: "no-store", credentials: "same-origin", ...(payload === undefined ? {} : { body: JSON.stringify(payload) }) });
      let body;
      try { body = await response.json(); } catch (_) { throw new Error(`本地服务返回了无效响应（HTTP ${response.status}）`); }
      if (!response.ok) {
        if (response.status === 403 && method !== "GET" && !options.preserveSession) state.token = null;
        throw new Error(body.error || body.message || `操作失败（HTTP ${response.status}）`);
      }
      return body;
    } catch (error) {
      if (error.name === "AbortError") throw new Error("本地服务响应超时，请查看任务状态后重试。");
      throw error;
    } finally { clearTimeout(timeout); }
  }
  function currentConfig() {
    const sports = $("app").value === "sports-world";
    const cps = configNumber("cps");
    return { app: $("app").value, vm_index: configNumber("vm_index"), pace: configNumber("pace"), km: configNumber("km"), cps,
      mandatory_cps: sports && cps !== 0 ? configNumber("mandatory_cps") : 0,
      auto_start: $("auto_start").checked, auto_finish: $("auto_finish").checked, skip_check: $("skip_check").checked,
      start_lat: sports ? null : configNumber("start_lat"), start_lon: sports ? null : configNumber("start_lon"),
      apk_path: $("apk_path").value.trim(), route_path: $("route_path").value.trim(), road_path: $("road_path").value.trim(),
      routing_mode: $("routing_mode").value, jitter_m: $("jitter_enabled").checked ? configNumber("jitter_m") : 0,
      planning_method: $("planning_method").value, manual_waypoints: state.manualPoints.map((point) => [...point]),
      cadence_spm: $("cadence_mode").value === "custom" ? configNumber("cadence_spm") : null,
      sensor_mode: $("sensor_mode").value };
  }
  function cadenceOutputCap() {
    const reported = number(state.capabilities?.cadence?.output_cap_spm);
    return reported !== null && reported > 0 && reported <= 200 ? reported : 200;
  }
  function routeView(route = state.route) {
    const config = currentConfig();
    const normalizePath = (path) => String(path || "").trim().replace(/\\/g, "/").replace(/^\.\//, "").replace(/\/+$/, "").toLowerCase();
    const pathMatches = normalizePath(route?.path) === normalizePath(config.route_path);
    const sourceVm = number(route?.source?.vm_index);
    const vmMatches = sourceVm === null || sourceVm === config.vm_index;
    const points = Array.isArray(route?.points) ? route.points : [];
    const origin = route?.origin;
    const geometry = points.length > 0 && Array.isArray(origin) && origin.length === 2 && origin.every((value) => number(value) !== null) && points.every((point) => pointCoordinate(point).every((value) => value !== null));
    // A schema-readable old JSON file is not proof that the latest calibration
    // succeeded. Only the backend's explicit ready state permits running.
    const legacyBackend = route && typeof route === "object" && !route.status &&
      (Object.prototype.hasOwnProperty.call(route, "available") || Object.prototype.hasOwnProperty.call(route, "points"));
    let status = legacyBackend ? "backend-outdated" : route?.status || (route?.available ? "unverified" : "missing");
    const attempt = route?.last_attempt;
    if (status === "ready" && ["failed", "cancelled", "interrupted"].includes(attempt?.status)) status = "invalid";
    if (status === "ready" && (!pathMatches || !vmMatches)) status = "configuration-changed";
    const usable = route?.available === true && status === "ready" && geometry && pathMatches && vmMatches;
    const details = {
      ready: { badge: `${points.length} 点文件已验证`, title: "校准路线已保存", message: "路线文件已验证；点位或起点变化后，请重新校准。" },
      calibrating: { badge: "正在校准", title: "等待本次校准完成", message: "本次校准尚未完成，旧路线不会显示或用于启动。" },
      invalid: { badge: "已停用", title: ["failed", "cancelled", "interrupted"].includes(attempt?.status) ? "上次校准未成功" : "这条路线暂不可用", message: route?.error || attempt?.message || "上次校准失败或被中断，旧路线已停用。请重新校准成功后再启动。" },
      unverified: { badge: "旧文件未验证", title: "旧路线不能用于本次运行", message: "这个文件没有可确认的成功校准记录。请在准备页重新校准；离线模型通过不能启用旧路线。" },
      missing: { badge: "待校准", title: "还没有可用路线", message: route?.error || "请在未记录的校园跑准备页完成五点校准。" },
      "backend-outdated": { badge: "后台需重启", title: "后台仍是旧版本", message: "后台仍是旧版本，请关闭原 WebUI 命令窗口，重新运行 start_webui.bat 并刷新网页。" },
      "configuration-changed": { badge: "配置不匹配", title: "需要验证当前路线配置", message: !pathMatches ? "路线文件路径已修改，请先保存参数并校验新文件；旧文件不作为当前预览。" : `这条路线校准于实例 ${sourceVm}，与当前实例不一致，请切回原实例或重新校准。` },
    };
    return { usable, status, points, origin, attempt, ...(details[status] || details.unverified), historical: route?.historical || null };
  }
  function fillConfig(config) {
    for (const name of ["app", "vm_index", "pace", "km", "cps", "mandatory_cps", "apk_path", "route_path", "start_lat", "start_lon"]) if ($(name)) $(name).value = config[name] === null || config[name] === undefined ? "" : String(config[name]);
    $("road_path").value = config.road_path ?? "data/campus-example.geojson";
    $("routing_mode").value = config.routing_mode === "roads_only" ? "roads_only" : "obstacle_avoidance";
    $("sensor_mode").value = config.sensor_mode === "android-di" ? "android-di" : "shake";
    const cadence = number(Object.prototype.hasOwnProperty.call(config, "cadence_spm") ? config.cadence_spm : 130);
    $("cadence_mode").value = cadence === null ? "automatic" : "custom";
    $("cadence_spm").value = String(cadence ?? 130);
    $("planning_method").value = config.planning_method === "manual" ? "manual" : "automatic";
    state.manualPoints = Array.isArray(config.manual_waypoints) ? config.manual_waypoints.filter(validLatLon).map((point) => point.map(Number)) : [];
    state.manualSelected = null; state.manualHistory = []; state.manualDirty = false; state.manualEditing = false;
    const jitter = Math.max(0, Math.min(3, number(config.jitter_m) ?? 3));
    $("jitter_m").value = String(jitter);
    $("jitter_enabled").checked = jitter > 0;
    if (jitter > 0) state.lastJitter = jitter;
    for (const name of ["auto_start", "auto_finish", "skip_check"]) $(name).checked = Boolean(config[name]);
    $("pace-range").value = $("pace").value;
    state.config = { ...config };
    state.dirty = false;
    updateForm(false);
  }
  function updateForm(markDirty = true) {
    if (markDirty) state.dirty = true;
    const sports = $("app").value === "sports-world";
    const free = configNumber("cps") === 0;
    $("cps").max = sports ? "5" : "20";
    $("mandatory-field").hidden = !sports;
    $("sports-path-fields").hidden = !sports;
    $("start-coordinate-fields").hidden = sports;
    $("routing-mode-field").hidden = !sports;
    $("jitter-settings").hidden = !sports;
    $("road-plan-panel").hidden = !sports;
    if (!sports || free) $("mandatory_cps").value = "0";
    $("mandatory_cps").disabled = !sports || free;
    $("start_lat").disabled = sports;
    $("start_lon").disabled = sports;
    const pace = configNumber("pace") || 6;
    const target = configNumber("km");
    $("pace-readout").textContent = `${paceText(pace * 60)} / km`;
    $("pace-range").style.background = `linear-gradient(to right,#bddc70 ${(pace - 3.5) / 4 * 100}%,#e8edf0 ${(pace - 3.5) / 4 * 100}%)`;
    const cadence = currentConfig().cadence_spm, cadenceCap = cadenceOutputCap();
    const di = $("sensor_mode").value === "android-di";
    const cadenceSummary = `${di ? "DI 实验通道" : "shake 原方式"} · ${cadence === null ? "步频自动" : `步频目标 ${cadence}，程序请求上限 ${cadenceCap}`}`;
    $("target-summary").textContent = `${free ? `目标 ${target ?? "—"} 公里 · 配速 ${paceText(pace * 60)} · 无打卡要求` : `目标 ${target ?? "—"} 公里 · 配速 ${paceText(pace * 60)} · ${configNumber("cps") ?? "—"} 个点位${sports ? `，含 ${configNumber("mandatory_cps") ?? "—"} 个必经点` : ""}`} · ${cadenceSummary}`;
    $("cadence-readout").textContent = `${$("cadence_mode").value === "custom" ? `目标 ${cadence ?? "—"}` : "自动按配速"} / 程序请求上限 ${cadenceCap} 步/分`;
    const capped = cadence !== null && cadence > cadenceCap;
    $("cadence-settings")?.classList.toggle("cadence-capped", capped);
    $("sensor-mode-note").textContent = di ? "DI 为可选实验通道；已在受控 MuMu Android 12 短测中，由独立观察确认 130 附近的传感器交付，不等于 App 实际计步。" : "默认保留原 MuMu shake 方式；高频请求可能被 MuMu 忽略，不保证传感器事件与请求一一对应。";
    $("cadence-limit-note").textContent = `${capped ? `目标高于程序请求上限，请求会限幅到 ${cadenceCap} 步/分。` : `程序最多请求 ${cadenceCap} 步/分。`}${di ? "DI 的短测交付结果不保证其他实例或长时表现；传感器交付与 App 计步需分别核对。" : "MuMu 可能忽略高频请求；程序请求频率不等于实际传感器事件频率。"}`;
    $("version-label").textContent = sports ? "运动世界 7.4.01" : "步道乐跑";
    $("route-panel").hidden = !sports;
    const reportApp = state.report?.app || "sports-world";
    $("offline-panel").hidden = !sports && reportApp !== "lepao";
    $("calibration-note").hidden = !sports;
    $("route-path-hint").textContent = routeView().message;
    const strict = $("routing_mode").value === "roads_only";
    $("routing-mode-hint").textContent = strict ? "只使用道路 / 步道，避开建筑与障碍；起点不在道路附近时会报错，不会强行连线。" : "可从操场、空地出发，始终避开建筑与障碍；未核对的数据会单独标示。";
    $("road-plan-description").textContent = strict ? "沿道路显示打卡段、补里程段与备用延长路线；不是 App 已跑轨迹。" : "显示避障通行路线的打卡段、补里程段与备用延长路线；允许操场与空地，不穿建筑和障碍。";
    $("jitter_m").disabled = !$("jitter_enabled").checked;
    const jitter = currentConfig().jitter_m ?? 0;
    $("jitter-readout").textContent = jitter > 0 ? `${jitter.toFixed(1)} m` : "关闭";
    $("road-target-distance").textContent = target === null ? "— km" : `${target.toFixed(2)} km`;
    $("road-mode-label").textContent = strict ? "2档 严格沿路" : "1档 避障通行";
    $("road-jitter-label").textContent = jitter > 0 ? `前方浮动 ≤ ${jitter.toFixed(1)} m` : "轨迹浮动已关闭";
    $("offline-action-title").textContent = sports ? "道路离线验证" : "离线验证";
    $("offline-action-description").textContent = sports ? "先规划当前参数路线；不控制设备" : "运行乐跑模拟场景；不控制设备";
    renderRoadPlan(state.roadPlan);
    renderReport(state.report);
    updateDisabled();
    updateMetrics();
  }
  function updateDisabled() {
    const busy = isBusy();
    const enabled = state.connected && Boolean(state.token) && !state.pending && !state.planning;
    updateScheduleControls();
    $("parameter-fields").disabled = !enabled || busy;
    $("cadence_mode").disabled = !enabled || busy;
    $("cadence_spm").disabled = !enabled || busy || $("cadence_mode").value !== "custom";
    $("update-check-button").disabled = !state.connected || !state.token || state.updateChecking;
    const routeRequired = $("app").value === "sports-world";
    const draftMap = routeRequired && currentMapIsDraft();
    const routeBlocked = routeRequired && !routeView().usable;
    const planBlocked = routeRequired && !roadPlanView().usable;
    $("start-button").disabled = !enabled || busy || state.mapPending || routeBlocked || planBlocked;
    $("start-button").title = draftMap ? "当前地图为待核对草稿，只可预览，不能规划或运行" : routeBlocked ? "需要成功校准且与当前实例一致的起点和点位" : planBlocked ? "请按当前参数规划完整路线后再启动" : "启动所选运行任务";
    $("plan-road-button").disabled = !enabled || busy || state.mapPending || !routeRequired || routeBlocked || draftMap;
    if (state.manualEditing) $("plan-road-button").disabled = true;
    $("plan-road-button").title = draftMap ? "地图待核对，只可预览；请核对数据后重新导入已核对文件" : state.manualEditing ? "请先结束打点，再显式规划完整路线" : routeBlocked ? "请先完成当前实例的点位校准" : "仅在本机计算完整路线，不控制设备";
    $("plan-road-button").lastChild.textContent = state.planning ? "正在规划…" : "规划完整路线";
    $("stop-button").disabled = !enabled || !busy || state.job.status === "stopping";
    $("save-button").disabled = !enabled || busy || state.mapPending;
    for (const button of document.querySelectorAll("[data-action]")) {
      const sports = $("app").value === "sports-world";
      const offlineBlocked = button.dataset.action === "offline" && sports && planBlocked;
      button.disabled = !enabled || busy || state.mapPending || offlineBlocked || (button.dataset.action === "prepare-route" && !sports);
      if (button.dataset.action === "sensor-test") { button.disabled = !enabled || busy || state.mapPending || !sports; button.title = sports ? "仅非记录页测试8周期，不点击GO、不修改GPS、不创建或结束记录；恢复以日志证据为准" : "传感器自检目前仅适用于运动世界的已知非记录页"; }
      if (button.dataset.action === "offline") button.title = offlineBlocked ? "请先校准并规划当前参数的完整路线，再执行道路离线验证" : sports ? "对当前完整道路计划运行离线场景，不控制设备" : "执行乐跑离线模拟，不控制设备";
    }
    renderManualEditor();
    updateMapLibraryControls();
    const badge = $("config-badge");
    badge.textContent = busy ? "运行中锁定" : state.dirty ? "未保存更改" : "已保存";
    badge.className = `subtle-badge ${busy ? "locked" : state.dirty ? "dirty" : ""}`;
  }
  function updateMetrics() {
    // Finished-task readings must retain the target that produced them, even
    // when the parameter form is being changed for the next task.
    const config = state.job?.id && state.job?.config ? state.job.config : currentConfig();
    const metrics = state.metrics || {};
    const target = number(config.km) || 2.05;
    const distance = number(metrics.distance_km);
    const progress = distance === null ? 0 : Math.max(0, Math.min(100, distance / target * 100));
    $("distance-value").textContent = distance === null ? "—" : distance.toFixed(2);
    $("distance-target").textContent = `目标 ${target.toFixed(2)} km`;
    $("distance-percent").textContent = `${Math.round(progress)}%`;
    $("distance-progress").style.width = `${progress}%`;
    $("distance-heading").textContent = state.job?.action === "offline" ? "离线仿真里程" : "App 里程";
    $("elapsed-value").textContent = clockText(metrics.elapsed_s);
    $("pace-label").textContent = number(metrics.pace_s_per_km) && metrics.pace_s_per_km > 0 ? `当前 ${paceText(metrics.pace_s_per_km)} / km` : "配速尚未读取";
    $("pace-target").textContent = `目标 ${paceText((number(config.pace) || 6) * 60)}`;
    $("checkpoint-value").textContent = number(metrics.punched) ?? "—";
    $("checkpoint-target").textContent = `/ ${config.cps ?? 3} 点`;
    $("mandatory-value").textContent = config.app === "sports-world" ? `必经点 ${number(metrics.mandatory_punched) ?? "—"} / ${config.mandatory_cps ?? 1}` : "按 App 打卡要求";
    $("checkpoint-note").textContent = state.job?.action === "offline" ? "离线模型" : "以 App 确认为准";
  }
  function updateJob(job) {
    // A new snapshot replaces the job, including any outcome from its predecessor.
    if (job) state.job = job;
    const status = state.job?.status || "idle";
    const action = actions[state.job?.action] || "任务";
    const finishPending = status === "completed" && state.job?.outcome === "finish_pending" && state.job?.action === "run" && state.job?.config?.app === "sports-world";
    const labels = { idle: "待机", starting: "启动中", running: "运行中", stopping: "停止中", completed: "已完成", failed: "执行失败", stopped: "已停止" };
    const titles = { idle: "准备就绪", starting: `正在启动${action}`, running: `${action}进行中`, stopping: "正在停止控制任务", completed: `${action}已完成`, failed: `${action}未完成`, stopped: "控制任务已停止" };
    const statusLabel = finishPending ? "提交待核对" : labels[status] || status;
    const tone = finishPending ? "pending" : activeStates.has(status) ? status === "stopping" ? "stopping" : "running" : status === "failed" ? "failed" : "";
    $("job-state").textContent = statusLabel;
    $("job-state").className = `state-pill ${tone}`;
    $("state-orbit").className = `state-orbit ${tone}`;
    $("control-title").textContent = finishPending ? "记录已结束，提交待核对" : titles[status] || action;
    const descriptions = { idle: "选择运行参数，或先执行一次离线验证。", starting: "正在建立任务，请稍候。", running: state.job.action === "offline" ? state.job?.config?.app === "lepao" ? "乐跑模拟场景验证中，不控制设备或真实记录。" : "当前完整道路计划的离线场景验证中，不控制设备或真实记录。" : "参数已锁定，任务输出会持续同步到日志。", stopping: "正在请求退出并等待清理完成，请勿重复启动。", completed: state.job.action === "run" ? "控制进程已退出，请以 App 记录与日志为准。" : "任务已退出，可查看日志和结果。", failed: "请查看日志中的具体原因，调整后再重试。", stopped: "控制程序已停止；App 内记录不会因此自动结束或保存。" };
    if (state.job.action === "sensor-test") Object.assign(descriptions, { starting: "正在准备非记录页传感器自检，不会点击 GO、修改 GPS 或创建记录。", running: "传感器自检进行中，请等待日志中的独立观察、NORMAL 模式及基线恢复核验。", stopping: "正在停止自检并等待恢复核验；API 回执不代表模式和基线已恢复。", completed: "传感器自检任务已退出；请查看日志中的独立观察与模式、基线恢复证据。", failed: "传感器自检未完成，请查看日志中的具体错误和恢复状态。", stopped: "自检控制已停止，请查看日志确认传感器模式和基线恢复状态。" });
    const jobApp = state.job?.config?.app === "sports-world" ? "运动世界" : state.job?.config?.app === "lepao" ? "步道乐跑" : "";
    $("control-description").textContent = finishPending ? "已确认离开跑步记录页；尚未确认成绩提交/保存，请在 App 核对。" : `${jobApp ? `${jobApp} · ` : ""}${descriptions[status] || "请查看日志了解当前状态。"}`;
    $("task-value").textContent = statusLabel;
    $("task-value").classList.toggle("pending", finishPending);
    $("task-duration").textContent = state.job.id ? `任务时长 ${clockText(state.job.elapsed_s ?? state.job.duration_s)}` : "未启动任务";
    $("task-pid").textContent = `PID ${state.job.pid ?? "—"}`;
    $("log-live-label").textContent = isBusy() ? action : state.job.id ? `${action} · ${statusLabel}` : "等待任务";
    updateDisabled();
  }
  function appendLogs(entries) {
    if (!Array.isArray(entries) || !entries.length) return;
    $("log-empty")?.remove();
    const output = $("log-output");
    const fragment = document.createDocumentFragment();
    for (const entry of entries) {
      const seq = number(entry.seq);
      if (seq !== null && seq <= state.cursor) continue;
      const text = String(entry.text ?? entry.message ?? "").replace(/\x1b\[[0-9;]*m/g, "");
      state.logs.push({ ...entry, text });
      const line = document.createElement("div");
      const level = String(entry.level || "info");
      line.className = `log-line ${["error", "warning", "success", "system"].includes(level) ? level : ""}`;
      const timestamp = document.createElement("span"); timestamp.className = "log-time";
      if (entry.ts) { const date = new Date(typeof entry.ts === "number" ? entry.ts * 1000 : entry.ts); timestamp.textContent = Number.isNaN(date.getTime()) ? String(entry.ts).slice(0, 12) : date.toLocaleTimeString("zh-CN", { hour12: false, timeZone: "Asia/Shanghai" }); } else timestamp.textContent = "—";
      const content = document.createElement("span"); content.className = "log-text"; content.textContent = text;
      line.append(timestamp, content); fragment.append(line);
      if (seq !== null) state.cursor = Math.max(state.cursor, seq);
    }
    output.append(fragment);
    while (state.logs.length > 1500) { state.logs.shift(); output.firstElementChild?.remove(); }
    $("log-counter").textContent = `${state.logs.length} 行`;
    if ($("auto-scroll").checked) output.scrollTop = output.scrollHeight;
  }
  function pointCoordinate(point) {
    return [number(point.latitude ?? point.lat), number(point.longitude ?? point.lon)];
  }
  function matchesCurrentConfig(saved, ignored = []) {
    const config = currentConfig();
    return Boolean(saved && typeof saved === "object" && Object.keys(config).every((key) => {
      if (ignored.includes(key)) return true;
      const expected = config[key], actual = saved[key];
      if (typeof expected === "number") return number(actual) === expected;
      if (Array.isArray(expected)) return Array.isArray(actual) && JSON.stringify(actual) === JSON.stringify(expected);
      if (expected === null) return actual === null || actual === undefined;
      return actual === expected;
    }));
  }
  function roadPlanView(payload = state.roadPlan) {
    const sameConfig = matchesCurrentConfig(payload?.config, ["cadence_spm", "sensor_mode"]);
    const path = payload?.plan?.path;
    const validPath = Array.isArray(path) && path.length >= 2 && path.every(validLatLon);
    const draftMap = currentMapIsDraft();
    const usable = !state.planning && !state.mapSwitching && !draftMap && !state.manualDirty && !state.manualEditing && payload?.available === true && payload?.status === "ready" && payload?.route_verified === true && sameConfig && validPath && routeView().usable;
    let status = payload?.status || "missing";
    if (payload && (!sameConfig || !routeView().usable || state.manualDirty || state.manualEditing) && status !== "missing") status = "stale";
    if (payload?.available && !validPath) status = "error";
    if (state.planning) status = "planning";
    if (draftMap && !state.planning) status = "draft";
    const details = {
      ready: { badge: "计划可用", title: "完整路线已规划", message: "这是当前参数下的静态计划，不代表设备当前位置或 App 已跑轨迹。" },
      stale: { badge: "需要重新规划", title: "参数或校准已变化", message: "旧计划彩线已隐藏。请确认当前起点与参数，然后点击“规划完整路线”；重新规划前不能启动。" },
      error: { badge: "规划失败", title: "没有生成可用路线", message: payload?.error || "道路不连通或点位不可达。请核对本地道路与障碍数据，不会退回直线连接。" },
      missing: { badge: "尚未规划", title: routeView().usable ? "按当前参数规划完整路线" : "先校准点位，再规划完整路线", message: "仅点击“规划完整路线”时在本机计算；打开页面不会控制设备或请求在线地图。" },
      planning: { badge: "正在规划", title: "正在计算完整路线", message: "正在本机计算道路通行与补程路线，不控制设备。计算完成前，旧计划彩线保持隐藏。" },
      draft: { badge: "草稿只预览", title: "当前地图尚未核对", message: "地图待核对，只可预览道路与障碍，不能规划或启动。请核对坐标、道路连通和校园边界后，重新导入已核对文件。" },
    };
    if (status === "ready" && !usable) status = "stale";
    return { usable, status, ...(details[status] || details.missing) };
  }
  function validLatLon(point) {
    return Array.isArray(point) && point.length >= 2 && number(point[0]) !== null && number(point[1]) !== null && Math.abs(Number(point[0])) <= 90 && Math.abs(Number(point[1])) <= 180;
  }
  function geographicDistance(a, b) {
    if (!validLatLon(a) || !validLatLon(b)) return 0;
    const radians = Math.PI / 180, dLat = (b[0] - a[0]) * radians, dLon = (b[1] - a[1]) * radians;
    const h = Math.sin(dLat / 2) ** 2 + Math.cos(a[0] * radians) * Math.cos(b[0] * radians) * Math.sin(dLon / 2) ** 2;
    return 6371000 * 2 * Math.asin(Math.min(1, Math.sqrt(h)));
  }
  function polylineDistance(path) {
    return Array.isArray(path) ? path.slice(1).reduce((sum, point, index) => sum + geographicDistance(path[index], point), 0) : 0;
  }
  function manualUnlocked() {
    return state.connected && Boolean(state.token) && !state.pending && !state.planning && !state.mapPending && !isBusy() && $("app").value === "sports-world";
  }
  function renderManualEditor() {
    const unlocked = manualUnlocked(), selected = state.manualSelected;
    if (!unlocked) state.manualEditing = false;
    $("manual-toggle-button").disabled = !unlocked || !state.roadProjection;
    $("planning_method").disabled = !unlocked;
    $("manual-toggle-button").textContent = state.manualEditing ? "结束打点" : "启用打点";
    $("manual-toggle-button").setAttribute("aria-pressed", String(state.manualEditing));
    $("road-map-svg").classList.toggle("manual-editing", state.manualEditing);
    $("manual-point-count").textContent = `${state.manualPoints.length} / 64`;
    $("manual-undo-button").disabled = !unlocked || !state.manualHistory.length;
    $("manual-clear-button").disabled = !unlocked || !state.manualPoints.length;
    $("manual-editor-state").textContent = state.manualEditing ? "打点中 · 轻点添加，拖动移图" : state.manualDirty ? "点位已修改，须重新规划" : state.manualPoints.length ? `${state.manualPoints.length} 个手动途经点` : "尚未添加手动点";
    $("manual-editor-state").className = state.manualDirty ? "manual-editor-state-dirty" : "";
    $("manual-editor-hint").textContent = $("planning_method").value === "manual" ? "从校准起点按 M 顺序出发，依次确认所有选中的独立打卡点（可多于目标数），再安全接路补距。打点中可点击 C 校准点加入顺序；完成计划打卡后的普通控制点须在道路附近（最多 10 米内吸附）。草稿不会直接控制设备，须结束打点并显式规划通过。" : "自动模式会保留手动草稿，但不参与路线。若要依次经过手动点，请选择“手动规划整条路线”。打点时轻点添加，拖动只移图，不会直接操作设备。";
    const listSignature = JSON.stringify([state.manualPoints, selected, unlocked]);
    if (listSignature !== state.manualListSignature) {
      state.manualListSignature = listSignature;
      $("manual-point-list").replaceChildren();
      state.manualPoints.forEach((coordinate, index) => {
        const item = document.createElement("li"), select = document.createElement("button"), badge = document.createElement("span"), text = document.createElement("code"), remove = document.createElement("button"), up = document.createElement("button"), down = document.createElement("button"), actions = document.createElement("span");
        item.className = selected === index ? "selected" : ""; select.type = remove.type = up.type = down.type = "button"; select.className = "manual-point-select"; select.disabled = !unlocked; badge.className = "manual-point-number"; badge.textContent = `M${index + 1}`; text.textContent = coordinate.map((value) => value.toFixed(6)).join(", "); select.setAttribute("aria-label", `选择手动点 ${index + 1}，${text.textContent}`); select.append(badge, text); select.addEventListener("click", () => selectManualPoint(index)); remove.className = "manual-point-remove"; remove.textContent = "删除"; remove.disabled = !unlocked; remove.setAttribute("aria-label", `删除手动点 ${index + 1}`); remove.addEventListener("click", () => changeManualPoints(state.manualPoints.filter((_, at) => at !== index), Math.min(index, state.manualPoints.length - 2))); actions.className = "manual-point-actions";
        for (const [button, direction, label] of [[up, -1, "上移"], [down, 1, "下移"]]) { button.textContent = direction < 0 ? "↑" : "↓"; button.disabled = !unlocked || index + direction < 0 || index + direction >= state.manualPoints.length; button.setAttribute("aria-label", `${label}手动点 M${index + 1}`); button.title = label; button.addEventListener("click", () => moveManualPoint(index, direction)); }
        actions.append(up, down, remove); item.append(select, actions); $("manual-point-list").append(item);
      });
    }
    const coordinate = state.manualPoints[selected];
    $("manual-coordinate-fields").hidden = !coordinate;
    const coordinateSignature = JSON.stringify([selected, coordinate]);
    if (coordinate && state.manualCoordinateSignature !== coordinateSignature) {
      state.manualCoordinateSignature = coordinateSignature;
      $("manual-lat").value = coordinate[0].toFixed(7); $("manual-lon").value = coordinate[1].toFixed(7);
      $("manual-coordinate-title").textContent = `修改手动点 M${selected + 1}`;
    }
    for (const name of ["manual-lat", "manual-lon", "manual-apply-coordinate", "manual-delete-selected"]) $(name).disabled = !unlocked || !coordinate;
  }
  function selectManualPoint(index) {
    if (!Number.isInteger(index) || !state.manualPoints[index]) return;
    state.manualSelected = index;
    renderManualEditor();
    drawManualPoints();
  }
  function changeManualPoints(points, selected = null, remember = true) {
    if (!manualUnlocked()) return;
    if (!Array.isArray(points) || points.length > 64 || !points.every((point) => validLatLon(point) && Math.abs(Number(point[0])) <= 85)) { showToast("最多添加 64 个有效坐标点，纬度须在 ±85° 以内。", "error"); return; }
    if (remember) {
      state.manualHistory.push({ points: state.manualPoints.map((point) => [...point]), selected: state.manualSelected });
      if (state.manualHistory.length > 100) state.manualHistory.shift();
    }
    state.manualPoints = points.map((point) => point.map((value) => Math.round(Number(value) * 1e8) / 1e8));
    state.manualSelected = Number.isInteger(selected) && selected >= 0 && selected < points.length ? selected : null;
    state.manualDirty = true;
    state.dirty = true;
    renderRoadPlan(state.roadPlan, true);
    renderReport(state.report);
    updateDisabled();
  }
  function addManualPoint(coordinate) {
    if (!state.manualEditing || !manualUnlocked()) return;
    if (state.manualPoints.length >= 64) return showToast("已达到 64 个手动点上限，请删除或修改已有点。", "error");
    if (state.manualPoints.length && geographicDistance(state.manualPoints[state.manualPoints.length - 1], coordinate) < .5) return showToast("这个位置与上一个点过近，未重复添加。");
    changeManualPoints([...state.manualPoints, coordinate], state.manualPoints.length);
  }
  function moveManualPoint(index, direction) {
    const destination = index + direction;
    if (!manualUnlocked() || !state.manualPoints[index] || !state.manualPoints[destination]) return;
    const points = state.manualPoints.map((point) => [...point]);
    [points[index], points[destination]] = [points[destination], points[index]];
    const selected = state.manualSelected === index ? destination : state.manualSelected === destination ? index : state.manualSelected;
    changeManualPoints(points, selected);
  }
  function drawManualPoints() {
    $("manual-waypoint-markers")?.remove();
    const world = $("road-map-world"), projection = state.roadProjection;
    if (!world || !projection) return;
    const markers = svgNode("g", { id: "manual-waypoint-markers" });
    state.manualPoints.forEach((coordinate, index) => {
      const [x, y] = projection.project(coordinate);
      if (x < -24 || x > 984 || y < -24 || y > 624) return;
      const group = svgNode("g", { class: `manual-waypoint-marker ${state.manualSelected === index ? "selected" : ""}`, tabindex: 0, role: "button", "aria-label": `手动草稿点 M${index + 1}，${coordinate.map((value) => value.toFixed(6)).join(", ")}；尚须显式规划` });
      group.append(svgNode("circle", { cx: x, cy: y, r: 23, class: "manual-marker-halo" }), svgNode("circle", { cx: x, cy: y, r: 13, fill: "#eff8fc", stroke: "#5294ae", "stroke-width": 2, "stroke-dasharray": "3 2" }), svgNode("text", { x, y: y + 3.8, fill: "#4c8ca6", "font-size": 10, "font-weight": 650, "text-anchor": "middle", "pointer-events": "none" }, `M${index + 1}`));
      group.addEventListener("click", () => { if (!state.suppressMapClick) selectManualPoint(index); }); group.addEventListener("keydown", (event) => { if (event.key === "Enter" || event.key === " ") { event.preventDefault(); selectManualPoint(index); } }); markers.append(group);
    });
    world.append(markers);
  }
  function createRoadProjection(coordinates) {
    const reference = coordinates[0], cosLatitude = Math.cos(reference[0] * Math.PI / 180);
    const local = ([lat, lon]) => [(Number(lon) - reference[1]) * cosLatitude * 111320, -(Number(lat) - reference[0]) * 111320];
    const bounds = coordinates.map(local), extent = bounds.reduce((box, [x, y]) => ({ minX: Math.min(box.minX, x), maxX: Math.max(box.maxX, x), minY: Math.min(box.minY, y), maxY: Math.max(box.maxY, y) }), { minX: Infinity, maxX: -Infinity, minY: Infinity, maxY: -Infinity });
    const scale = Math.min(854 / Math.max(100, extent.maxX - extent.minX), 500 / Math.max(100, extent.maxY - extent.minY));
    const centerX = (extent.minX + extent.maxX) / 2, centerY = (extent.minY + extent.maxY) / 2;
    return {
      project: (coordinate) => { const [x, y] = local(coordinate); return [480 + (x - centerX) * scale, 300 + (y - centerY) * scale]; },
      unproject: ([x, y]) => [reference[0] - ((y - 300) / scale + centerY) / 111320, reference[1] + ((x - 480) / scale + centerX) / (cosLatitude * 111320)],
    };
  }
  function manualCoordinateFromClient(clientX, clientY) {
    const svg = $("road-map-svg"), matrix = $("road-map-world")?.getScreenCTM();
    if (!matrix || !state.roadProjection) return null;
    try {
      const point = svg.createSVGPoint(); point.x = clientX; point.y = clientY;
      const local = point.matrixTransform(matrix.inverse());
      const coordinate = state.roadProjection.unproject([local.x, local.y]);
      return validLatLon(coordinate) && Math.abs(coordinate[0]) <= 85 ? coordinate : null;
    } catch (_) { return null; }
  }
  function setRoadCamera() {
    const camera = state.roadCamera;
    $("road-map-world")?.setAttribute("transform", `translate(${camera.x} ${camera.y}) translate(480 300) scale(${camera.zoom}) translate(-480 -300)`);
    $("road-zoom-in").disabled = camera.zoom >= 5;
    $("road-zoom-out").disabled = camera.zoom <= 1;
  }
  function renderRoadPlan(payload, force = false) {
    state.roadPlan = payload;
    const signature = JSON.stringify([payload, currentConfig(), routeView().usable, state.planning, state.manualEditing, state.manualDirty]);
    if (!force && signature === state.roadSignature) return;
    state.roadSignature = signature;
    const view = roadPlanView(payload), plan = payload?.plan || {}, config = currentConfig();
    const backgroundMatches = !payload?.config?.road_path || normalizedMapPath(payload.config.road_path) === normalizedMapPath(config.road_path);
    $("road-plan-status").textContent = state.planning ? "正在规划" : view.badge;
    $("road-plan-status").className = `subtle-badge ${view.usable ? "locked" : view.status === "missing" ? "" : "dirty"}`;
    const warnings = view.usable && Array.isArray(plan.warnings) ? plan.warnings.filter((item) => typeof item === "string") : [];
    $("road-plan-alert").hidden = view.usable ? !warnings.length : view.status === "missing";
    $("road-plan-alert").className = `road-plan-alert ${view.status === "error" ? "error" : ""}`;
    $("road-plan-alert").textContent = view.usable ? warnings.join("；") : view.message;
    $("road-map-empty-title").textContent = state.planning ? "正在计算完整路线" : view.title;
    $("road-map-empty-description").textContent = view.message;
    $("road-map-selection").textContent = view.usable ? "选择编号点查看校准坐标与道路停留点。拖动查看，使用缩放按钮调整视野。" : backgroundMatches ? "仅显示当前地图背景；没有启用任何旧计划彩线。图中数据不代表当前 GPS。" : "预览对应另一道路文件，尚未应用当前输入路径；旧计划彩线未启用。";
    const setDistance = (id, value) => { $(id).textContent = view.usable && number(value) !== null ? `${Math.round(Number(value))} m` : "—"; };
    $("road-total-distance").replaceChildren(document.createTextNode(view.usable && number(plan.planned_distance_m) !== null ? (Number(plan.planned_distance_m) / 1000).toFixed(2) : "—"), Object.assign(document.createElement("small"), { textContent: "km" }));
    setDistance("road-checkpoint-distance", plan.checkpoint_distance_m);
    const joinDistance = number(plan.road_join_distance_m), checkpointDistance = number(plan.checkpoint_distance_m);
    setDistance("road-join-distance", joinDistance !== null && checkpointDistance !== null ? Math.max(0, joinDistance - checkpointDistance) : null);
    setDistance("road-fill-distance", number(plan.planned_distance_m) !== null && checkpointDistance !== null ? Number(plan.planned_distance_m) - Math.max(joinDistance ?? checkpointDistance, checkpointDistance) : null);
    setDistance("road-extension-distance", polylineDistance(plan.extension_loop));
    const metadata = plan.source_metadata || (typeof payload?.source === "object" ? payload.source : {});
    const sourceName = metadata.source || (typeof payload?.source === "string" ? payload.source : "");
    $("road-source-name").textContent = sourceName || "本地道路数据（尚未载入）";
    $("road-review-status").textContent = metadata.reviewed === true ? "数据已核对" : "数据待核对";
    $("road-review-status").className = `road-review-status ${metadata.reviewed === true ? "reviewed" : ""}`;
    $("road-source-note").textContent = metadata.provenance ? String(metadata.provenance) : "道路与障碍来自本地文件；请核对校园通行条件。缺路或不可达时不使用直线替代。";
    $("road-source-path").textContent = metadata.network_path || payload?.config?.road_path || config.road_path;
    $("road-attribution").textContent = metadata.attribution ? String(metadata.attribution) : "未加载在线地图或底图服务";
    $("road-osm-attribution").hidden = !/openstreetmap|\bosm\b/i.test([metadata.source, metadata.attribution, metadata.provenance].filter(Boolean).join(" "));
    $("road-stop-list").replaceChildren();
    $("resolved-waypoint-list").replaceChildren();
    $("resolved-waypoints").hidden = true;
    $("road-checkpoint-intent").hidden = !view.usable || plan.planning_method !== "manual";
    $("road-checkpoint-intent").textContent = `手动计划 ${Array.isArray(plan.checkpoints) ? plan.checkpoints.length : 0} 个打卡点，目标至少 ${config.cps} 个；所有计划打卡确认后再接入道路。`;
    const svg = $("road-map-svg"); svg.replaceChildren();
    const features = Array.isArray(payload?.map?.features) ? payload.map.features : [];
    const geometryParts = (feature) => {
      const geometry = feature?.geometry;
      if (!geometry || !Array.isArray(geometry.coordinates)) return [];
      if (geometry.type === "LineString") return [{ rings: [geometry.coordinates], polygon: false }];
      if (geometry.type === "MultiLineString") return geometry.coordinates.map((line) => ({ rings: [line], polygon: false }));
      if (geometry.type === "Polygon") return [{ rings: geometry.coordinates, polygon: true }];
      if (geometry.type === "MultiPolygon") return geometry.coordinates.map((polygon) => ({ rings: polygon, polygon: true }));
      return [];
    };
    const mapParts = features.flatMap((feature) => geometryParts(feature).map((part) => ({ ...part, kind: feature?.properties?.kind || "road", name: String(feature?.properties?.name || "") }))).filter((part) => Array.isArray(part.rings) && part.rings.length && part.rings.every((ring) => Array.isArray(ring) && ring.length >= 2 && ring.every((point) => Array.isArray(point) && validLatLon([point[1], point[0]]))));
    const backgroundCoordinates = mapParts.flatMap((part) => part.rings.flatMap((ring) => ring.map((point) => [Number(point[1]), Number(point[0])])));
    const plannedCoordinates = view.usable ? [...plan.path, ...(Array.isArray(plan.extension_loop) ? plan.extension_loop.filter(validLatLon) : [])] : [];
    const allCoordinates = [...backgroundCoordinates, ...plannedCoordinates];
    const hasMap = allCoordinates.length > 1;
    $("road-map-empty").hidden = hasMap;
    $("road-map-controls").hidden = !hasMap;
    $("road-map-caption").hidden = !hasMap;
    $("road-map-caption").textContent = view.usable ? "校准起点 · 静态路线计划 · WGS-84" : backgroundMatches ? "当前地图背景 · 旧计划未启用" : "其他道路文件背景 · 当前路径待应用";
    if (!hasMap) { state.roadProjection = null; svg.setAttribute("hidden", ""); renderManualEditor(); return; }
    svg.removeAttribute("hidden");
    state.roadProjection = createRoadProjection(allCoordinates);
    const { project } = state.roadProjection;
    const pathData = (line, close = false, geojson = false) => {
      if (!Array.isArray(line) || line.length < 2) return "";
      const coordinates = geojson ? line.map((point) => [point[1], point[0]]) : line;
      if (!coordinates.every(validLatLon)) return "";
      return coordinates.map((point, index) => `${index ? "L" : "M"}${project(point).join(" ")}`).join(" ") + (close ? " Z" : "");
    };
    const world = svgNode("g", { id: "road-map-world" }); svg.append(world);
    const buildings = svgNode("g"), roads = svgNode("g"), boundary = svgNode("g"); world.append(buildings, roads, boundary);
    for (const part of mapParts) {
      const path = part.rings.map((ring) => pathData(ring, part.polygon, true)).join(" ");
      if (!path) continue;
      let shape;
      if (part.kind === "building" || part.kind === "obstacle") {
        shape = svgNode("path", { d: path, fill: part.kind === "building" ? "#e0e5db" : "#e8e2d6", stroke: part.kind === "building" ? "#b9c3b5" : "#c5baa5", "stroke-width": 1, "fill-rule": "evenodd", "vector-effect": "non-scaling-stroke" }); buildings.append(shape);
      } else if (part.kind === "campus_boundary") {
        shape = svgNode("path", { d: path, fill: "none", stroke: "#8d9b76", "stroke-width": 1.5, "stroke-dasharray": "6 5", "vector-effect": "non-scaling-stroke" }); boundary.append(shape);
      } else if (part.kind === "road") {
        roads.append(svgNode("path", { d: path, fill: "none", stroke: "#fff", "stroke-width": 6, "stroke-linecap": "round", "stroke-linejoin": "round", "vector-effect": "non-scaling-stroke" }));
        shape = svgNode("path", { d: path, fill: "none", stroke: "#c3cbc2", "stroke-width": 2.4, "stroke-linecap": "round", "stroke-linejoin": "round", "vector-effect": "non-scaling-stroke" }); roads.append(shape);
      }
      if (shape && part.name) shape.append(svgNode("title", {}, part.name));
    }
    if (routeView().usable) {
      const calibration = svgNode("g", { id: "road-calibration-markers" });
      state.route.points.forEach((point, index) => {
        const coordinate = pointCoordinate(point), [x, y] = project(coordinate), name = point.name || `校准点 ${index + 1}`;
        if (x < -24 || x > 984 || y < -24 || y > 624) return;
        const group = svgNode("g", { class: "calibration-map-point", tabindex: 0, role: "button", "aria-label": `C${index + 1} ${name}${point.mandatory ? "，必经点" : ""}；打点中点击加入手动顺序` });
        group.append(svgNode("circle", { cx: x, cy: y, r: 17, fill: point.mandatory ? "#fff0d8" : "#eef3e5", stroke: point.mandatory ? "#ddb165" : "#aab997", "stroke-width": 1.5 }), svgNode("text", { x, y: y + 4, fill: point.mandatory ? "#b78636" : "#81946a", "font-size": 11, "text-anchor": "middle", "font-weight": 600 }, `C${index + 1}`));
        const activate = (event) => { if (event?.type === "click" && state.suppressMapClick) return; if (state.manualEditing) addManualPoint(coordinate); else $("road-map-selection").textContent = `C${index + 1} ${name}${point.mandatory ? " · 必经" : ""} · 校准坐标 ${coordinate.map((value) => value.toFixed(6)).join(", ")}；启用打点后可加入手动顺序。`; };
        group.addEventListener("click", activate); group.addEventListener("keydown", (event) => { if (event.key === "Enter" || event.key === " ") { event.preventDefault(); activate(); } }); calibration.append(group);
      });
      world.append(calibration);
      if (!view.usable && validLatLon(state.route.origin) && project(state.route.origin).every((value, index) => value >= -24 && value <= (index === 0 ? 984 : 624))) {
        const [x, y] = project(state.route.origin);
        world.append(svgNode("circle", { cx: x, cy: y, r: 8, fill: "#536b47", stroke: "#fff", "stroke-width": 2 }), svgNode("text", { x, y: y + 25, fill: "#71845f", "font-size": 12, "text-anchor": "middle", stroke: "#f5f7f0", "stroke-width": 3, "paint-order": "stroke" }, "起 · 校准起点"));
      }
    }
    if (view.usable) {
      const extension = pathData(plan.extension_loop);
      if (extension) world.append(svgNode("path", { d: extension, fill: "none", stroke: "#9aaed0", "stroke-width": 3, "stroke-dasharray": "5 7", "stroke-linecap": "round", "stroke-linejoin": "round", "vector-effect": "non-scaling-stroke", opacity: .75 }));
      const checkpoints = Array.isArray(plan.checkpoints) ? plan.checkpoints : [];
      const lastStop = checkpoints.length ? Math.max(0, Math.min(plan.path.length - 1, Math.trunc(number(checkpoints[checkpoints.length - 1].path_index) ?? 0))) : 0;
      const checkpointPath = checkpoints.length ? pathData(plan.path.slice(0, lastStop + 1)) : "";
      const joinIndex = Math.max(lastStop, Math.min(plan.path.length - 1, Math.trunc(number(plan.road_join_path_index) ?? lastStop)));
      const joinPath = pathData(plan.path.slice(lastStop, joinIndex + 1)), fillerPath = pathData(plan.path.slice(joinIndex));
      for (const [path, color] of [[checkpointPath, "#4f995d"], [joinPath, "#3e96b0"], [fillerPath, "#7865bd"]]) if (path) world.append(svgNode("path", { d: path, fill: "none", stroke: color, "stroke-width": 4, "stroke-linecap": "round", "stroke-linejoin": "round", "vector-effect": "non-scaling-stroke" }));
      const addMarker = (coordinate, label, kind, detail, caption = "") => {
        if (!validLatLon(coordinate)) return;
        const [x, y] = project(coordinate), color = kind === "mandatory" ? "#d99935" : kind === "finish" ? "#7865bd" : kind === "origin" ? "#435d3f" : kind === "join" ? "#3e96b0" : "#57965b";
        const group = svgNode("g", { class: "road-plan-marker", "data-kind": kind, tabindex: 0, role: "button", "aria-label": detail });
        group.append(svgNode("circle", { cx: x, cy: y, r: 24, class: "marker-highlight" }), svgNode("circle", { cx: x, cy: y, r: kind === "origin" || kind === "finish" ? 10 : 13, fill: color, stroke: "#fff", "stroke-width": 3 }), svgNode("text", { x, y: y + 4, fill: "#fff", "font-size": 11, "font-weight": 700, "text-anchor": "middle", "pointer-events": "none" }, label));
        if (caption) group.append(svgNode("text", { x, y: y + (kind === "origin" ? 29 : -22), fill: color, "font-size": 12, "text-anchor": "middle", stroke: "#f5f7f0", "stroke-width": 3, "paint-order": "stroke", "pointer-events": "none" }, caption));
        const select = (event) => { if (event?.type === "click" && state.suppressMapClick) return; for (const node of world.querySelectorAll(".selected")) node.classList.remove("selected"); group.classList.add("selected"); $("road-map-selection").textContent = detail; };
        group.addEventListener("click", select); group.addEventListener("focus", select); group.addEventListener("keydown", (event) => { if (event.key === "Enter" || event.key === " ") { event.preventDefault(); select(); } }); group.append(svgNode("title", {}, detail)); world.append(group);
      };
      addMarker(plan.path[0], "起", "origin", `校准时起点 ${plan.path[0].map((value) => Number(value).toFixed(6)).join(", ")}；不是当前设备 GPS`, "校准起点");
      addMarker(plan.path[plan.path.length - 1], "终", "finish", `计划终点 ${plan.path[plan.path.length - 1].map((value) => Number(value).toFixed(6)).join(", ")}；走完整个主路径且 App 里程与打卡达标后才请求结束`, "计划终点");
      if (validLatLon(plan.road_join_position) && geographicDistance(plan.path[0], plan.road_join_position) > 1) addMarker(plan.road_join_position, "路", "join", `安全接路点 ${plan.road_join_position.map((value) => Number(value).toFixed(6)).join(", ")}；其后沿道路补足里程`, "接路点");
      checkpoints.forEach((point, index) => {
        const coordinate = pointCoordinate(point), approach = [number(point.approach_latitude), number(point.approach_longitude)];
        const name = point.name || `点位 ${index + 1}`, travelled = number(point.distance_m);
        const detail = `${index + 1}. ${name}${point.mandatory ? "（必经）" : ""} · 校准点 ${coordinate.map((value) => value === null ? "—" : value.toFixed(6)).join(", ")} · 道路停留点 ${approach.map((value) => value === null ? "—" : value.toFixed(6)).join(", ")} · 累计 ${travelled === null ? "—" : Math.round(travelled)} m`;
        if (validLatLon(approach)) { const [x, y] = project(approach); world.append(svgNode("circle", { cx: x, cy: y, r: 4, fill: "#fff", stroke: "#4f995d", "stroke-width": 2 })); }
        addMarker(coordinate, String(index + 1), point.mandatory ? "mandatory" : "ordinary", detail);
        const item = document.createElement("li"), badge = document.createElement("span"), content = document.createElement("div"), title = document.createElement("strong"), note = document.createElement("span");
        badge.className = `road-stop-index ${point.mandatory ? "mandatory" : ""}`; badge.textContent = String(index + 1); content.className = "road-stop-content"; title.textContent = `${name}${point.mandatory ? " · 必经" : ""}`; note.textContent = `累计 ${travelled === null ? "—" : Math.round(travelled)} m · 以 App 确认为准`; content.append(title, note); item.append(badge, content); item.title = detail; $("road-stop-list").append(item);
      });
      const resolved = Array.isArray(plan.resolved_waypoints) ? plan.resolved_waypoints : [];
      $("resolved-waypoints").hidden = plan.planning_method !== "manual" || !resolved.length;
      resolved.forEach((point, index) => {
        const original = pointCoordinate(point), actual = [number(point.resolved_latitude), number(point.resolved_longitude)];
        if (!validLatLon(original) || !validLatLon(actual)) return;
        const offset = geographicDistance(original, actual), item = document.createElement("li");
        item.textContent = `M${index + 1} · ${point.checkpoint_name || (point.phase === "road" ? "道路途经点" : "打卡段途经点")}\n${actual.map((value) => value.toFixed(6)).join(", ")}\n${offset >= .1 ? `吸附偏移 ${offset.toFixed(1)} m` : "保留原坐标"}`;
        item.title = `解析坐标 ${actual.map((value) => value.toFixed(6)).join(", ")} · 累计 ${Math.round(number(point.distance_m) ?? 0)} m`;
        $("resolved-waypoint-list").append(item);
        if (offset >= .1) { const [x, y] = project(actual); world.append(svgNode("circle", { cx: x, cy: y, r: 4.5, fill: "#3e96b0", stroke: "#fff", "stroke-width": 1.5 })); }
      });
    }
    svg.append(svgNode("text", { x: 30, y: 31, fill: "#8d9b7e", "font-size": 14, "font-weight": 600 }, "N ↑"));
    setRoadCamera();
    drawManualPoints();
    renderManualEditor();
  }
  function renderRoute(route, force = false) {
    state.route = route;
    const signature = `${JSON.stringify(route)}|${$("route_path").value}|${$("vm_index").value}`;
    if (!force && signature === state.routeSignature) return;
    state.routeSignature = signature;
    const view = routeView(route);
    const { points, origin } = view;
    const valid = view.usable;
    // SVGElement does not reflect the HTML `hidden` property in every browser.
    // Toggle the real attribute so the shared [hidden] rule is removed too.
    if (valid) $("route-svg").removeAttribute("hidden");
    else $("route-svg").setAttribute("hidden", "");
    $("route-empty").hidden = Boolean(valid);
    $("route-status").textContent = view.badge;
    $("route-status").className = `route-status ${valid ? "ready" : view.status === "invalid" ? "invalid" : ""}`;
    $("route-panel").classList.toggle("route-unavailable", !valid);
    $("route-warning").hidden = valid || view.status === "missing";
    $("route-warning").textContent = view.message;
    $("route-empty-title").textContent = view.title;
    $("route-empty-description").textContent = view.status === "backend-outdated" ? "请先重启后台。旧版校准状态不会显示，也不能用于启动。" : view.status === "missing" ? view.message : "旧路线图已隐藏。完成新的校准后，这里才会显示可运行路线。";
    $("route-legend").hidden = !valid;
    $("route-detail").hidden = !valid;
    $("route-file").textContent = route?.path || currentConfig().route_path || ".sports-world-route.json";
    $("route-point-list").replaceChildren();
    $("route-detail").textContent = "选择图中的点位，可查看校准时坐标。";
    const historicalOrigin = view.historical?.origin;
    const displayedOrigin = valid ? origin : historicalOrigin;
    const hasOrigin = Array.isArray(displayedOrigin) && displayedOrigin.length === 2 && displayedOrigin.every((value) => number(value) !== null);
    $("route-origin-label").textContent = valid ? "校准时起点" : "旧文件起点（未启用）";
    $("route-origin-value").textContent = hasOrigin ? displayedOrigin.map((value) => Number(value).toFixed(6)).join(", ") : "没有可用校准数据";
    const calibratedAt = route?.calibrated_at || view.historical?.calibrated_at;
    const fileTime = calibratedAt || view.historical?.updated_at || route?.updated_at;
    $("route-time-label").textContent = calibratedAt ? "上次成功校准" : "旧文件修改时间";
    const parsedTime = fileTime ? new Date(fileTime) : null;
    $("route-time-value").textContent = parsedTime && !Number.isNaN(parsedTime.getTime()) ? parsedTime.toLocaleString("zh-CN", { hour12: false, timeZone: "Asia/Shanghai" }) : "—";
    if (!valid) { $("route-svg").replaceChildren(); return; }
    const originLat = Number(origin[0]), originLon = Number(origin[1]);
    const local = points.map((point) => { const [lat, lon] = pointCoordinate(point); return { ...point, lat, lon, x: (lon - originLon) * Math.cos(originLat * Math.PI / 180) * 111320, y: -(lat - originLat) * 111320 }; });
    const minX = Math.min(0, ...local.map((point) => point.x)), maxX = Math.max(0, ...local.map((point) => point.x));
    const minY = Math.min(0, ...local.map((point) => point.y)), maxY = Math.max(0, ...local.map((point) => point.y));
    const scale = Math.min(330 / Math.max(80, maxX - minX), 230 / Math.max(80, maxY - minY));
    const project = (x, y) => [220 + (x - (minX + maxX) / 2) * scale, 159 + (y - (minY + maxY) / 2) * scale];
    const svg = $("route-svg"); svg.replaceChildren();
    const grid = svgNode("g", { stroke: "#e6ecdE", "stroke-width": 1 });
    for (let x = 20; x <= 440; x += 40) grid.append(svgNode("line", { x1: x, y1: 0, x2: x, y2: 320 }));
    for (let y = 0; y <= 320; y += 40) grid.append(svgNode("line", { x1: 0, y1: y, x2: 440, y2: y }));
    svg.append(grid);
    svg.append(svgNode("text", { x: 417, y: 23, fill: "#9dab89", "font-size": 10, "text-anchor": "middle" }, "N"));
    svg.append(svgNode("line", { x1: 417, y1: 30, x2: 417, y2: 49, stroke: "#acb896", "stroke-width": 1 }));
    const projectedOrigin = project(0, 0);
    const originGroup = svgNode("g"); originGroup.append(svgNode("circle", { cx: projectedOrigin[0], cy: projectedOrigin[1], r: 8, fill: "#f7faf1", stroke: "#526748", "stroke-width": 1.5 }), svgNode("circle", { cx: projectedOrigin[0], cy: projectedOrigin[1], r: 3, fill: "#526748" }), svgNode("text", { x: projectedOrigin[0], y: projectedOrigin[1] + 24, fill: "#7f8d72", "font-size": 11, "text-anchor": "middle" }, "校准时起点")); svg.append(originGroup);
    for (let index = 0; index < local.length; index++) {
      const point = local[index], [x, y] = project(point.x, point.y);
      const group = svgNode("g", { class: "route-map-point", tabindex: 0, role: "button", "aria-label": `${point.name || `点位 ${index + 1}`}，${point.mandatory ? "必经点" : "普通点"}`, "data-kind": point.mandatory ? "mandatory" : "ordinary" });
      group.append(svgNode("circle", { cx: x, cy: y, r: 23, class: "point-halo" }), svgNode("circle", { cx: x, cy: y, r: point.mandatory ? 13 : 10, fill: point.mandatory ? "#e9aa50" : "#aac76d", stroke: "#fff", "stroke-width": 3 }), svgNode("text", { x, y: y + 3.6, fill: "#fff", "font-size": point.mandatory ? 10 : 9, "font-weight": 700, "text-anchor": "middle" }, point.mandatory ? "必" : String(index + 1)));
      const select = () => { for (const node of svg.querySelectorAll(".selected")) node.classList.remove("selected"); group.classList.add("selected"); $("route-detail").textContent = `${point.name || `点位 ${index + 1}`} · 校准时坐标 ${point.lat.toFixed(6)}, ${point.lon.toFixed(6)}`; };
      group.addEventListener("click", select); group.addEventListener("focus", select); group.addEventListener("keydown", (event) => { if (event.key === "Enter" || event.key === " ") { event.preventDefault(); select(); } }); svg.append(group);
      const li = document.createElement("li"), badge = document.createElement("span"), name = document.createElement("span"), distance = document.createElement("span"); badge.className = `point-list-index ${point.mandatory ? "mandatory" : ""}`; badge.textContent = point.mandatory ? "必" : String(index + 1); name.className = "point-list-name"; name.textContent = point.name || `点位 ${index + 1}`; distance.className = "point-list-distance"; distance.textContent = `${Math.round(Math.hypot(point.x, point.y))} m`; li.append(badge, name, distance); $("route-point-list").append(li);
    }
  }
  function renderReport(payload) {
    const report = payload?.report || payload?.data || payload;
    state.report = report;
    const signature = JSON.stringify([report, currentConfig(), state.roadPlan?.plan_sha256, roadPlanView().usable]);
    if (signature === state.reportSignature) return;
    state.reportSignature = signature;
    const results = Array.isArray(report?.results) ? report.results.filter((result) => result && typeof result === "object") : [];
    const roadReport = report?.validation_kind === "road-execution";
    const hasIdentity = Boolean(report?.config && typeof report.config === "object" && typeof report?.plan_sha256 === "string" && report.plan_sha256);
    const sameConfig = matchesCurrentConfig(report?.config);
    const samePlan = hasIdentity && state.roadPlan?.plan_sha256 === report.plan_sha256 && roadPlanView().usable;
    const current = roadReport && hasIdentity && sameConfig && samePlan;
    $("report-context").hidden = !results.length;
    $("report-context").className = `report-context ${current ? "current" : "historical"}`;
    $("report-kind").textContent = roadReport ? "道路执行模型" : "原控制模型 · 旧报告";
    $("report-currentness").textContent = !roadReport ? "历史模型结果" : !hasIdentity ? "历史报告 · 来源未确认" : !sameConfig ? "历史报告 · 非当前参数" : !samePlan ? "历史报告 · 非当前计划" : "当前参数 · 当前计划";
    $("report-context-note").textContent = !roadReport ? "原有模型场景的通过结果不表示完整道路路线已通过离线验证。请先规划当前路线，再执行道路离线验证。" : !hasIdentity ? "报告缺少参数或计划标识，无法确认属于当前路线；请重新执行道路离线验证。" : !current ? "参数、点位或道路计划已变化。这份报告保留供参考，请对当前计划重新验证。" : "报告对应当前参数与计划。离线通过不代表真实 App 里程、打卡或最终成绩达标。";
    $("report-description").textContent = results.length && !roadReport ? "下方保留原控制模型报告；完整道路路线需要重新执行道路离线验证。" : "使用当前完整道路计划进行离线验证；不会操作设备，也不能替代 App 实测。";
    $("report-summary-label").textContent = roadReport ? "道路执行场景通过" : "原控制模型场景通过";
    $("offline-empty").hidden = Boolean(results.length);
    $("offline-results").hidden = !results.length;
    const passed = results.filter((result) => result.passed).length;
    $("report-count").textContent = `${passed} / ${results.length}`;
    $("report-status").textContent = results.length ? report.overall_pass ? "全部通过" : "需检查" : "尚无报告";
    $("report-status").className = `report-status ${results.length ? report.overall_pass ? "passed" : "failed" : ""}`;
    $("report-row-list").replaceChildren();
    for (const result of results) {
      const row = document.createElement("div"); row.className = "report-row"; row.title = result.error || (number(result.actual_km) !== null ? `${result.actual_km} km · ${clockText(result.elapsed_s)} · ${paceText(result.pace_s_per_km)} / km` : result.scenario || "");
      const icon = document.createElement("span"); icon.className = `report-icon ${result.passed ? "" : "failed"}`; const symbol = svgNode("svg", { class: "icon", "aria-hidden": "true" }); symbol.append(svgNode("use", { href: result.passed ? "#i-check" : "#i-info" })); icon.append(symbol);
      const label = document.createElement("span"); label.className = "report-row-label"; label.textContent = roadReport ? result.scenario || "道路验证场景" : scenarioNames[result.scenario] || result.scenario || "验证场景";
      const value = document.createElement("span"); value.className = `report-row-result ${result.passed ? "" : "failed"}`; value.textContent = result.passed ? result.outcome === "stopped" ? "正确停止" : "通过" : "未通过"; row.append(icon, label, value); $("report-row-list").append(row);
      if (result.checks && typeof result.checks === "object") {
        const entries = Array.isArray(result.checks) ? result.checks.map((check, index) => [String(index + 1), check]) : Object.entries(result.checks);
        if (entries.length) {
          const details = document.createElement("details"), summary = document.createElement("summary"), checks = document.createElement("ul"); details.className = "report-checks"; summary.textContent = `查看 ${entries.length} 项检查`;
          for (const [name, check] of entries) {
            const item = document.createElement("li");
            if (typeof check === "boolean") { item.textContent = `${name}：${check ? "通过" : "未通过"}`; item.className = check ? "passed" : "failed"; }
            else if (check && typeof check === "object") { const title = check.name || check.label || check.check || name; item.textContent = `${title}${typeof check.passed === "boolean" ? `：${check.passed ? "通过" : "未通过"}` : ""}${check.message ? ` · ${check.message}` : ""}`; if (check.passed === false) item.className = "failed"; }
            else item.textContent = `${name}：${String(check ?? "—")}`;
            checks.append(item);
          }
          details.append(summary, checks); $("report-row-list").append(details);
        }
      }
    }
  }
  function applySnapshot(snapshot, options = {}) {
    if (!snapshot || typeof snapshot !== "object") return;
    if (snapshot.map_library && !options.skipMapPreview) { state.mapLibraryChecked = true; renderMapLibrary(snapshot.map_library); }
    if ("schedules" in snapshot || "schedule_error" in snapshot) { state.scheduleChecked = true; renderSchedules(snapshot.schedules, snapshot.schedule_error); }
    if (snapshot.capabilities && typeof snapshot.capabilities === "object") state.capabilities = snapshot.capabilities;
    if (snapshot.update && typeof snapshot.update === "object") renderUpdate(snapshot.update);
    if (snapshot.job) updateJob(snapshot.job);
    if (snapshot.metrics) state.metrics = snapshot.metrics;
    appendLogs(snapshot.logs);
    if (number(snapshot.cursor) !== null) state.cursor = Math.max(state.cursor, Number(snapshot.cursor));
    if ("route" in snapshot) renderRoute(snapshot.route);
    if ("road_plan" in snapshot && !options.skipMapPreview) renderRoadPlan(snapshot.road_plan);
    if ("offline_report" in snapshot) renderReport(snapshot.offline_report);
    updateMetrics();
    updateForm(false);
  }
  function validateForm(action) {
    if (!form.reportValidity()) return false;
    const config = currentConfig();
    if (!["android-di", "shake"].includes(config.sensor_mode)) { showToast("请选择原 shake 方式或可选 Android DI 实验通道。", "error"); return false; }
    if (action === "sensor-test" && config.app !== "sports-world") { showToast("传感器自检仅适用于运动世界已知的非记录页。", "error"); return false; }
    if ($("cadence_mode").value === "custom" && (!Number.isInteger(config.cadence_spm) || config.cadence_spm < 45 || config.cadence_spm > 200)) { showToast("自定义步频须为 45 到 200 之间的整数步/分。", "error"); return false; }
    if (["run", "road-plan", "offline"].includes(action) && config.app === "sports-world" && currentMapIsDraft()) { showToast("当前地图为待核对草稿，只可预览；请先核对数据，再导入已核对文件。", "error"); return false; }
    if (["run", "road-plan", "offline"].includes(action) && config.app === "sports-world" && state.manualEditing) { showToast("请先结束打点，再规划或验证路线。", "error"); return false; }
    if (["run", "road-plan", "offline"].includes(action) && config.app === "sports-world" && config.planning_method === "manual" && !config.manual_waypoints.length) { showToast("手动整条路线至少需要 1 个途经点，并须包含足够打卡点与必经点。", "error"); return false; }
    if ((config.start_lat === null) !== (config.start_lon === null)) { showToast("起始纬度和经度需要同时填写，或同时留空。", "error"); return false; }
    if (["run", "road-plan", "offline"].includes(action) && config.app === "sports-world" && !config.route_path) { showToast("请填写已校准的五点路线文件路径。", "error"); return false; }
    if (["run", "road-plan", "offline"].includes(action) && config.app === "sports-world" && !routeView().usable) { showToast(routeView().message, "error"); return false; }
    if (["run", "road-plan", "offline"].includes(action) && config.app === "sports-world" && !config.road_path) { document.querySelector(".advanced-settings").open = true; $("road_path").focus(); showToast("请填写本机校园道路 GeoJSON 文件路径。", "error"); return false; }
    if (["run", "offline"].includes(action) && config.app === "sports-world" && !roadPlanView().usable) { showToast(action === "offline" ? "请先规划当前参数的完整路线，再执行道路离线验证。" : roadPlanView().message, "error"); return false; }
    if (config.jitter_m === null || config.jitter_m < 0 || config.jitter_m > 3) { showToast("轨迹浮动上限必须在 0 到 3 米之间。", "error"); return false; }
    if (action === "prepare-route" && !config.apk_path) { document.querySelector(".advanced-settings").open = true; $("apk_path").focus(); showToast("请先填写运动世界 APK 的本机完整路径。", "error"); return false; }
    return true;
  }
  async function startAction(action) {
    if (!state.connected || state.pending || state.mapPending || isBusy() || !validateForm(action)) return;
    state.pending = true; updateDisabled();
    try {
      const result = await request("/api/jobs", "POST", { action, config: currentConfig() });
      if (result.job) updateJob(result.job);
      if (result.status && typeof result.status === "object") applySnapshot(result.status);
      showToast(`${actions[action] || "任务"}已提交。`, "success");
      await poll(true);
    } catch (error) { showToast(error.message, "error"); }
    finally { state.pending = false; updateDisabled(); }
  }
  async function poll(force = false) {
    if (state.polling && !force) return;
    if (!state.token) return bootstrap();
    state.polling = true;
    const mapEpoch = state.mapEpoch;
    try { const snapshot = await request(`/api/status?after=${encodeURIComponent(state.cursor)}`); setConnected(true); applySnapshot(snapshot, { skipMapPreview: mapEpoch !== state.mapEpoch || state.mapSwitching }); }
    catch (_) { setConnected(false); }
    finally { state.polling = false; }
  }
  async function bootstrap() {
    if (state.polling) return;
    state.polling = true;
    try {
      const payload = await request("/api/bootstrap");
      state.token = payload.token;
      if (!state.token) throw new Error("本地服务未提供会话令牌");
      if (payload.capabilities && typeof payload.capabilities === "object") state.capabilities = payload.capabilities;
      const config = payload.config || payload.defaults;
      renderProjectInfo(payload.project || {});
      if (config && !state.dirty && !isBusy()) fillConfig(config);
      $("project-path").textContent = payload.project?.path || "本地项目";
      $("sidebar-host").textContent = window.location.host;
      if (payload.project?.app_version && $("app").value === "sports-world") $("version-label").textContent = `运动世界 ${payload.project.app_version}`;
      setConnected(true);
      applySnapshot(payload.status?.job ? payload.status : payload);
      if (payload.route) renderRoute(payload.route);
      if (payload.road_plan) renderRoadPlan(payload.road_plan);
      if (payload.offline_report) renderReport(payload.offline_report);
      if (payload.update) renderUpdate(payload.update);
      state.scheduleChecked = true;
      if (!Array.isArray(payload.schedules) && !Array.isArray(payload.status?.schedules)) state.schedules = null;
      renderSchedules(payload.schedules, payload.schedule_error);
      state.mapLibraryChecked = true;
      if (!Array.isArray(payload.map_library?.maps)) state.mapLibrary = null;
      renderMapLibrary(payload.map_library);
      renderRoadPlan(state.roadPlan, true); updateDisabled();
      void autoCheckUpdates();
    } catch (_) { setConnected(false); }
    finally { state.polling = false; }
  }

  form.addEventListener("submit", (event) => event.preventDefault());
  $("map-library-select").addEventListener("change", updateMapLibraryControls);
  $("map-refresh-button").addEventListener("click", refreshMapLibrary);
  $("map-import-button").addEventListener("click", () => { if (mapLibraryUnlocked()) $("map-file-input").click?.(); });
  $("map-file-input").addEventListener("change", () => importMapFile($("map-file-input").files?.[0]));
  $("map-select-button").addEventListener("click", selectLibraryMap);
  $("schedule-form").addEventListener("submit", (event) => {
    event.preventDefault();
    if ($("schedule-add-button").disabled || !$("schedule-form").reportValidity()) return;
    const time = $("schedule-time").value, action = $("schedule-action").value || "offline";
    if (!/^([01]\d|2[0-3]):[0-5]\d$/.test(time)) { showToast("请选择有效的每日时间（HH:MM）。", "error"); return; }
    if (!["run", "offline"].includes(action) || !validateForm("save")) return;
    void mutateSchedule({ time, action, config: currentConfig() }, "每日任务已添加并启用，使用添加时保存的参数；不会立即执行。");
  });
  $("schedule-action").addEventListener("change", renderScheduleDraft);
  form.addEventListener("input", (event) => {
    if (event.target.id === "pace") $("pace-range").value = $("pace").value;
    if (event.target.id === "pace-range") $("pace").value = $("pace-range").value;
    if (event.target.id === "jitter_enabled") $("jitter_m").value = $("jitter_enabled").checked ? String(state.lastJitter || 3) : "0";
    if (event.target.id === "jitter_m") { const jitter = Math.max(0, Math.min(3, configNumber("jitter_m") ?? 0)); $("jitter_m").value = String(jitter); $("jitter_enabled").checked = jitter > 0; if (jitter > 0) state.lastJitter = jitter; }
    updateForm();
    if (["route_path", "vm_index"].includes(event.target.id)) renderRoute(state.route, true);
  });
  $("app").addEventListener("change", () => { const sports = $("app").value === "sports-world"; $("cps").value = sports ? "3" : "2"; $("mandatory_cps").value = sports ? "1" : "0"; updateForm(); renderRoute(state.route, true); });
  $("cps").addEventListener("change", () => { updateForm(); renderRoute(state.route, true); });
  $("save-button").addEventListener("click", async () => {
    if (!validateForm("save") || state.pending || state.mapPending || isBusy()) return;
    state.pending = true; updateDisabled();
    try { const payload = await request("/api/config", "POST", { config: currentConfig() }); if (payload.capabilities && typeof payload.capabilities === "object") state.capabilities = payload.capabilities; fillConfig(payload.config || currentConfig()); showToast("参数已保存，下次启动时生效。", "success"); }
    catch (error) { showToast(error.message, "error"); }
    finally { state.pending = false; updateDisabled(); }
  });
  $("start-button").addEventListener("click", () => startAction("run"));
  $("update-check-button").addEventListener("click", () => checkUpdates());
  $("plan-road-button").addEventListener("click", async () => {
    if (!state.connected || state.pending || state.planning || state.mapPending || isBusy() || !validateForm("road-plan")) return;
    const config = currentConfig();
    state.planning = true; updateDisabled(); renderRoadPlan(state.roadPlan, true);
    try {
      const result = await request("/api/road-plan", "POST", { config }, 60000);
      if (result.config) fillConfig(result.config);
      state.roadPlan = result;
      state.roadCamera = { zoom: 1, x: 0, y: 0 };
      showToast(result.available && result.status === "ready" ? "完整路线已规划。此操作没有控制设备。" : result.error || "未生成可用道路路线，请核对本地数据。", result.available && result.status === "ready" ? "success" : "error");
    } catch (error) { showToast(error.message, "error"); await poll(true); }
    finally { state.planning = false; renderRoadPlan(state.roadPlan, true); updateDisabled(); }
  });
  $("road-zoom-in").addEventListener("click", () => { state.roadCamera.zoom = Math.min(5, state.roadCamera.zoom * 1.4); setRoadCamera(); });
  $("road-zoom-out").addEventListener("click", () => { state.roadCamera.zoom = Math.max(1, state.roadCamera.zoom / 1.4); if (state.roadCamera.zoom === 1) { state.roadCamera.x = 0; state.roadCamera.y = 0; } setRoadCamera(); });
  $("road-zoom-reset").addEventListener("click", () => { state.roadCamera = { zoom: 1, x: 0, y: 0 }; setRoadCamera(); });
  $("planning_method").addEventListener("change", () => { state.dirty = true; updateForm(); });
  $("manual-toggle-button").addEventListener("click", () => { if (!manualUnlocked() || !state.roadProjection) return; state.manualEditing = !state.manualEditing; renderRoadPlan(state.roadPlan, true); renderReport(state.report); updateDisabled(); });
  $("manual-undo-button").addEventListener("click", () => { if (!manualUnlocked() || !state.manualHistory.length) return; const previous = state.manualHistory.pop(); changeManualPoints(previous.points, previous.selected, false); });
  $("manual-clear-button").addEventListener("click", () => { if (state.manualPoints.length) changeManualPoints([]); });
  $("manual-delete-selected").addEventListener("click", () => { const index = state.manualSelected; if (Number.isInteger(index) && state.manualPoints[index]) changeManualPoints(state.manualPoints.filter((_, at) => at !== index), Math.min(index, state.manualPoints.length - 2)); });
  $("manual-apply-coordinate").addEventListener("click", () => {
    if (!manualUnlocked() || !state.manualPoints[state.manualSelected] || !$("manual-lat").reportValidity() || !$("manual-lon").reportValidity()) return;
    const coordinate = [number($("manual-lat").value), number($("manual-lon").value)];
    if (!validLatLon(coordinate) || Math.abs(coordinate[0]) > 85) return showToast("请输入有效经纬度，纬度须在 ±85° 以内。", "error");
    changeManualPoints(state.manualPoints.map((point, at) => at === state.manualSelected ? coordinate : point), state.manualSelected);
  });
  let roadDrag = null;
  $("road-map-svg").addEventListener("pointerdown", (event) => { if (event.button !== 0) return; state.suppressMapClick = false; const rect = $("road-map-svg").getBoundingClientRect(); roadDrag = { pointer: event.pointerId, startX: event.clientX, startY: event.clientY, x: state.roadCamera.x, y: state.roadCamera.y, moved: false, marker: Boolean(event.target.closest(".road-plan-marker,.manual-waypoint-marker,.calibration-map-point")), factor: Math.min(rect.width / 960, rect.height / 600) }; });
  $("road-map-svg").addEventListener("pointermove", (event) => { if (!roadDrag || event.pointerId !== roadDrag.pointer || !roadDrag.factor) return; if (!roadDrag.moved && Math.hypot(event.clientX - roadDrag.startX, event.clientY - roadDrag.startY) > 6) { roadDrag.moved = true; $("road-map-svg").setPointerCapture(event.pointerId); } if (!roadDrag.moved) return; $("road-map-svg").classList.add("dragging"); state.roadCamera.x = roadDrag.x + (event.clientX - roadDrag.startX) / roadDrag.factor; state.roadCamera.y = roadDrag.y + (event.clientY - roadDrag.startY) / roadDrag.factor; setRoadCamera(); });
  const finishRoadDrag = () => { roadDrag = null; $("road-map-svg").classList.remove("dragging"); };
  $("road-map-svg").addEventListener("pointerup", (event) => { const gesture = roadDrag; if (!gesture || event.pointerId !== gesture.pointer) return; const tap = !gesture.moved && Math.hypot(event.clientX - gesture.startX, event.clientY - gesture.startY) <= 6; state.suppressMapClick = !tap; finishRoadDrag(); if (tap && !gesture.marker && state.manualEditing) { const coordinate = manualCoordinateFromClient(event.clientX, event.clientY); if (coordinate) addManualPoint(coordinate); } });
  $("road-map-svg").addEventListener("pointercancel", () => { state.suppressMapClick = true; finishRoadDrag(); });
  $("road-map-svg").addEventListener("lostpointercapture", () => { if (roadDrag) { state.suppressMapClick = true; finishRoadDrag(); } });
  for (const button of document.querySelectorAll("[data-action]")) button.addEventListener("click", () => startAction(button.dataset.action));
  $("stop-button").addEventListener("click", async () => {
    if (!isBusy() || state.pending) return;
    state.pending = true; updateDisabled();
    try { const payload = await request("/api/stop", "POST", {}); if (payload.job) updateJob(payload.job); showToast("已请求停止，正在等待控制程序清理退出。"); await poll(true); }
    catch (error) { showToast(error.message, "error"); }
    finally { state.pending = false; updateDisabled(); }
  });
  $("clear-logs").addEventListener("click", () => { state.logs = []; $("log-output").replaceChildren(); const empty = document.createElement("div"); empty.id = "log-empty"; empty.className = "log-empty"; empty.textContent = "日志视图已清空，新输出会继续显示。"; $("log-output").append(empty); $("log-counter").textContent = "0 行"; });
  $("download-logs").addEventListener("click", () => { if (!state.logs.length) return showToast("暂无可下载的日志。"); const content = state.logs.map((entry) => `${entry.ts ? `[${entry.ts}] ` : ""}${entry.text}`).join("\n"); const url = URL.createObjectURL(new Blob(["\ufeff", content], { type: "text/plain;charset=utf-8" })); const link = document.createElement("a"); link.href = url; link.download = `sportsworld-logs-${new Date().toISOString().slice(0, 10)}.txt`; document.body.append(link); link.click(); link.remove(); setTimeout(() => URL.revokeObjectURL(url), 1000); });
  for (const link of document.querySelectorAll("[data-view]")) link.addEventListener("click", (event) => { event.preventDefault(); setView(link.dataset.view, link.dataset.anchor); });
  window.addEventListener("hashchange", viewFromLocation);
  window.addEventListener("popstate", viewFromLocation);
  window.addEventListener("online", () => poll());
  viewFromLocation();
  updateForm(false);
  bootstrap();
  setInterval(() => { if (!document.hidden) poll(); }, 1000);
  document.addEventListener("visibilitychange", () => { if (!document.hidden) poll(); });
})();
