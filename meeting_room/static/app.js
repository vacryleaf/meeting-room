(() => {
  "use strict";

  const state = {
    token: sessionStorage.getItem("meeting-room-dispatcher-token") || "",
    rooms: [],
    roomDetails: new Map(),
    roles: [],
    launchConfigs: [],
    selectedRoomId: null,
    selectedRoom: null,
    events: [],
    service: { health: null, ready: null },
    taskFilter: "ALL",
    taskSearch: "",
    loading: false,
    activeView: "dashboard",
    roleDetail: null,
  };

  const $ = (id) => document.getElementById(id);
  const els = {
    token: $("dispatcher-token"),
    tokenToggle: $("toggle-token"),
    connectionDot: $("connection-dot"),
    connectionMessage: $("connection-message"),
    roomList: $("room-list"),
    roomListEmpty: $("room-list-empty"),
    serviceStatus: $("service-status"),
    drainService: $("drain-service"),
    globalError: $("global-error"),
    workspace: $("room-workspace"),
    noRoom: $("no-room-state"),
    roomStatus: $("room-status-badge"),
    roomName: $("selected-room-name"),
    roomId: $("selected-room-id"),
    roomMeta: $("room-meta"),
    meetingNotes: $("meeting-notes"),
    meetingNotesEmpty: $("meeting-notes-empty"),
    taskLeaderboard: $("task-leaderboard"),
    taskLeaderboardEmpty: $("task-leaderboard-empty"),
    taskLeaderboardCount: $("task-leaderboard-count"),
    roomCreatedAt: $("room-created-at"),
    roomUpdatedAt: $("room-updated-at"),
    roomCloseDeadline: $("room-close-deadline"),
    roomMemberCount: $("room-member-count"),
    roomMemberList: $("room-member-list"),
    roomMemberEmpty: $("room-member-empty"),
    roomRoleOptions: $("room-role-options"),
    roomRoleEmpty: $("room-role-empty"),
    taskBody: $("task-table-body"),
    taskEmpty: $("task-empty"),
    taskSearch: $("task-search"),
    taskFilter: $("task-state-filter"),
    roleList: $("role-list"),
    roleEmpty: $("role-empty"),
    eventList: $("event-list"),
    eventEmpty: $("event-empty"),
    taskDetail: $("task-detail-content"),
    toastRegion: $("toast-region"),
    navDashboard: $("nav-dashboard"),
    navConfig: $("nav-config"),
    metricGrid: document.querySelector(".metric-grid"),
    configWorkspace: $("config-workspace"),
    configSubtitle: $("config-subtitle"),
    launchConfigBody: $("launch-config-body"),
    launchConfigEmpty: $("launch-config-empty"),
    roleManageBody: $("role-manage-body"),
    roleManageEmpty: $("role-manage-empty"),
    roleDetailContent: $("role-detail-content"),
    sessionTabs: $("session-engine-tabs"),
    sessionContent: $("session-content"),
    roomInitiatedChat: $("room-initiated-chat"),
    stepsList: $("steps-list"),
    stepsEmpty: $("steps-empty"),
  };

  function escapeHtml(value) {
    return String(value ?? "")
      .replaceAll("&", "&amp;")
      .replaceAll("<", "&lt;")
      .replaceAll(">", "&gt;")
      .replaceAll('"', "&quot;")
      .replaceAll("'", "&#039;");
  }

  function formatTime(value, fallback = "—") {
    if (value === null || value === undefined || value === "") return fallback;
    const date = new Date(Number(value) * 1000);
    if (Number.isNaN(date.getTime())) return fallback;
    return new Intl.DateTimeFormat("zh-CN", {
      month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", second: "2-digit",
    }).format(date);
  }

  function formatRelative(value) {
    if (value === null || value === undefined) return "—";
    const seconds = Math.max(0, Math.round(Date.now() / 1000 - Number(value)));
    if (seconds < 60) return `${seconds} 秒前`;
    if (seconds < 3600) return `${Math.floor(seconds / 60)} 分钟前`;
    if (seconds < 86400) return `${Math.floor(seconds / 3600)} 小时前`;
    return `${Math.floor(seconds / 86400)} 天前`;
  }

  function initials(value) {
    const text = String(value || "?").trim();
    return text.slice(0, 2).toUpperCase();
  }

  function jsonText(value) {
    if (value === null || value === undefined) return "—";
    try { return JSON.stringify(value, null, 2); } catch (_) { return String(value); }
  }

  function showToast(message, type = "success") {
    const toast = document.createElement("div");
    toast.className = `toast ${type}`;
    toast.textContent = message;
    els.toastRegion.appendChild(toast);
    window.setTimeout(() => toast.remove(), 3600);
  }

  function showError(message) {
    els.globalError.textContent = message;
    els.globalError.classList.remove("hidden");
  }

  function clearError() {
    els.globalError.textContent = "";
    els.globalError.classList.add("hidden");
  }

  function randomKey(prefix) {
    if (window.crypto && window.crypto.randomUUID) return `${prefix}-${window.crypto.randomUUID()}`;
    return `${prefix}-${Date.now()}-${Math.random().toString(16).slice(2)}`;
  }

  async function api(path, options = {}) {
    const headers = { Accept: "application/json", "X-Request-ID": randomKey("web-req"), ...(options.headers || {}) };
    if (state.token) headers.Authorization = `Bearer ${state.token}`;
    if (options.body !== undefined) {
      headers["Content-Type"] = "application/json";
      options.body = JSON.stringify(options.body);
    }
    const response = await fetch(path, { ...options, headers });
    const text = await response.text();
    let body = {};
    if (text) {
      try { body = JSON.parse(text); } catch (_) { body = { raw: text }; }
    }
    if (!response.ok) {
      const error = body.error || {};
      const message = error.message || body.raw || `请求失败（HTTP ${response.status}）`;
      const requestId = body.request_id ? ` · request_id ${body.request_id}` : "";
      const failure = new Error(`${message}${requestId}`);
      failure.httpStatus = response.status;
      failure.responseBody = body;
      throw failure;
    }
    return body;
  }

  async function loadDashboard({ keepSelection = true } = {}) {
    state.loading = true;
    clearError();
    try {
      const [health, roomResponse] = await Promise.all([
        api("/healthz"),
        api("/v1/rooms"),
      ]);
      let ready;
      try {
        ready = await api("/readyz");
      } catch (error) {
        if (error.httpStatus === 503 && error.responseBody?.status === "not_ready") {
          ready = error.responseBody;
        } else {
          throw error;
        }
      }
      state.service = { health, ready };
      state.rooms = roomResponse.rooms || [];
      const details = await Promise.all(state.rooms.map(async (room) => {
        try { return [room.room_id, (await api(`/v1/rooms/${encodeURIComponent(room.room_id)}`))]; }
        catch (_) { return [room.room_id, { room, tasks: [] }]; }
      }));
      state.roomDetails = new Map(details);
      if (!keepSelection || !state.selectedRoomId || !state.roomDetails.has(state.selectedRoomId)) {
        state.selectedRoomId = state.rooms[0]?.room_id || null;
      }
      state.selectedRoom = state.selectedRoomId ? state.roomDetails.get(state.selectedRoomId) || null : null;
      if (state.selectedRoomId) await loadEvents();
      await loadRoles();
      await loadLaunchConfigs();
      renderAll();
    } catch (error) {
      state.service = { health: null, ready: null };
      renderServiceStatus();
      showError(error.message);
      showToast(error.message, "error");
    } finally {
      state.loading = false;
    }
  }

  async function loadRoles() {
    try {
      state.roles = (await api("/v1/roles")).roles || [];
      els.connectionMessage.textContent = "已连接控制面；角色只读可见，写操作需调度方 Token。";
    } catch (error) {
      state.roles = [];
      els.connectionMessage.textContent = `角色列表加载失败：${error.message}`;
    }
    renderRoomRoleOptions();
  }

  async function loadEvents() {
    if (!state.selectedRoomId) {
      state.events = [];
      return;
    }
    try {
      state.events = (await api(`/v1/rooms/${encodeURIComponent(state.selectedRoomId)}/events?after=0&limit=100`)).events || [];
    } catch (error) {
      state.events = [];
      showError(error.message);
    }
  }

  async function selectRoom(roomId) {
    state.selectedRoomId = roomId;
    state.selectedRoom = state.roomDetails.get(roomId) || null;
    state.events = [];
    renderAll();
    try {
      state.selectedRoom = await api(`/v1/rooms/${encodeURIComponent(roomId)}`);
      state.roomDetails.set(roomId, state.selectedRoom);
      await loadEvents();
      renderAll();
    } catch (error) {
      showError(error.message);
      showToast(error.message, "error");
    }
  }

  function renderAll() {
    renderConnection();
    renderServiceStatus();
    renderNav();
    renderRooms();
    renderMetrics();
    renderWorkspace();
    renderRoles();
    renderConfigView();
  }

  function renderNav() {
    els.navDashboard.classList.toggle("active", state.activeView === "dashboard");
    els.navConfig.classList.toggle("active", state.activeView === "config");
  }

  function switchView(view) {
    state.activeView = view;
    renderNav();
    const configMode = view === "config";
    els.metricGrid.classList.toggle("hidden", configMode);
    if (configMode) {
      els.workspace.classList.add("hidden");
      els.noRoom.classList.add("hidden");
      els.configWorkspace.classList.remove("hidden");
      renderConfigView();
    } else {
      els.configWorkspace.classList.add("hidden");
      renderWorkspace();
    }
  }

  function renderConnection() {
    if (document.activeElement !== els.token) els.token.value = state.token;
    if (state.service.health?.status === "ok") {
      els.connectionDot.className = "status-dot";
    } else {
      els.connectionDot.className = "status-dot status-dot-muted";
    }
  }

  function renderServiceStatus() {
    const ready = state.service.ready;
    const health = state.service.health;
    els.serviceStatus.className = "service-status";
    if (!health) {
      els.serviceStatus.classList.add("service-status-loading");
      els.serviceStatus.innerHTML = '<span class="status-dot status-dot-muted"></span><span>服务不可用</span>';
      return;
    }
    if (ready?.status === "not_ready") {
      els.serviceStatus.classList.add("service-status-danger");
      const label = ready.reason === "session_dispatch_not_configured" ? "等待会话适配器" : "服务未就绪";
      els.serviceStatus.innerHTML = `<span class="status-dot status-dot-danger"></span><span>${escapeHtml(label)}</span>`;
      return;
    }
    if (health.draining) {
      els.serviceStatus.classList.add("service-status-danger");
      els.serviceStatus.innerHTML = '<span class="status-dot status-dot-danger"></span><span>服务排空中</span>';
      return;
    }
    els.serviceStatus.innerHTML = '<span class="status-dot"></span><span>服务运行正常</span>';
  }

  function renderRooms() {
    els.roomList.innerHTML = state.rooms.map((room) => {
      const detail = state.roomDetails.get(room.room_id);
      const taskCount = detail?.tasks?.length ?? 0;
      const name = room.metadata?.name || `未命名会议室 · ${room.room_id.slice(-6)}`;
      const statusClass = String(room.status || "").toLowerCase();
      return `<button class="room-item ${room.room_id === state.selectedRoomId ? "active" : ""}" data-room-id="${escapeHtml(room.room_id)}" type="button">
        <span class="room-item-title"><span>${escapeHtml(name)}</span><span class="room-count">${taskCount}</span></span>
        <span class="room-item-meta"><i class="room-status-mini ${statusClass}"></i>${escapeHtml(room.status)}<span>·</span>${escapeHtml(formatRelative(room.updated_at))}</span>
      </button>`;
    }).join("");
    els.roomListEmpty.classList.toggle("hidden", state.rooms.length !== 0);
  }

  function renderMetrics() {
    const tasks = state.selectedRoom?.tasks || [];
    const running = tasks.filter((task) => ["ASSIGNED", "RUNNING"].includes(task.state)).length;
    const joinedMembers = (state.selectedRoom?.members || []).filter((member) => member.status === "JOINED").length;
    $("metric-rooms").textContent = String(state.rooms.length);
    $("metric-tasks").textContent = String(tasks.length);
    $("metric-running").textContent = String(running);
    $("metric-roles").textContent = String(joinedMembers);
    $("metric-tasks-caption").textContent = state.selectedRoom ? "当前会议室" : "选择会议室后查看";
  }

  function renderWorkspace() {
    const detail = state.selectedRoom;
    const hasRoom = Boolean(detail?.room);
    const configMode = state.activeView === "config";
    els.workspace.classList.toggle("hidden", !hasRoom || configMode);
    els.noRoom.classList.toggle("hidden", hasRoom || configMode);
    if (!hasRoom || configMode) {
      els.taskBody.replaceChildren();
      els.eventList.replaceChildren();
      return;
    }
    const room = detail.room;
    const name = room.metadata?.name || `未命名会议室 · ${room.room_id.slice(-6)}`;
    els.roomName.textContent = name;
    els.roomId.textContent = room.room_id;
    els.roomStatus.textContent = room.status;
    els.roomStatus.className = `status-badge ${String(room.status).toLowerCase()}`;
    const metaChips = Object.entries(room.metadata || {})
      .filter(([key, value]) => key !== "name" && valueIsDisplayable(value))
      .slice(0, 5)
      .map(([key, value]) => `<span class="meta-chip"><strong>${escapeHtml(key)}</strong> ${escapeHtml(typeof value === "object" ? JSON.stringify(value) : value)}</span>`);
    const projectChips = [];
    if (room.project_id) projectChips.push(`<span class="meta-chip"><strong>项目</strong> ${escapeHtml(room.project_id)}</span>`);
    if (room.project_dir) projectChips.push(`<span class="meta-chip"><strong>项目目录</strong> ${escapeHtml(room.project_dir)}</span>`);
    els.roomMeta.innerHTML = projectChips.concat(metaChips).join("");
    els.roomCreatedAt.textContent = formatTime(room.created_at);
    els.roomUpdatedAt.textContent = formatTime(room.updated_at);
    els.roomCloseDeadline.textContent = formatTime(room.close_deadline);
    els.roomInitiatedChat.textContent = room.initiated_chat_id || "—";
    $("close-room").disabled = room.status !== "OPEN";
    $("archive-room").disabled = room.status !== "CLOSED";
    renderMeetingNotes(detail.meeting_notes ?? room.meeting_notes);
    renderTaskLeaderboard(detail.task_leaderboard || []);
    renderTasks(detail.tasks || []);
    renderRoomMembers(detail.members || []);
    renderEvents();
    renderSteps(state.events);
  }

  function renderMeetingNotes(notes) {
    const hasNotes = notes !== null && notes !== undefined && notes !== "" && !(Array.isArray(notes) && notes.length === 0);
    els.meetingNotes.classList.toggle("hidden", !hasNotes);
    els.meetingNotesEmpty.classList.toggle("hidden", hasNotes);
    if (!hasNotes) {
      els.meetingNotes.innerHTML = "";
      return;
    }
    els.meetingNotes.innerHTML = `<pre>${escapeHtml(typeof notes === "string" ? notes : jsonText(notes))}</pre>`;
  }

  function renderTaskLeaderboard(items) {
    els.taskLeaderboardCount.textContent = items.length ? `${items.length} 项` : "暂无数据";
    els.taskLeaderboardEmpty.classList.toggle("hidden", items.length !== 0);
    els.taskLeaderboard.innerHTML = items.slice(0, 8).map((item) => {
      const conversation = item.conversation_id
        ? `<span class="conversation-chip" title="${escapeHtml(item.conversation_id)}">对话 ${escapeHtml(item.conversation_id)}</span>`
        : '<span class="conversation-empty">无对话 ID</span>';
      return `<div class="leaderboard-row"><span class="leaderboard-rank">${escapeHtml(item.rank)}</span><div class="leaderboard-main"><strong title="${escapeHtml(item.task_id)}">${escapeHtml(item.task_id)}</strong><span>${escapeHtml(item.assigned_role_id || "未分配")} · 优先级 ${escapeHtml(item.priority)} · ${conversation}</span></div><span class="leaderboard-score"><span class="state-pill state-${String(item.state).toLowerCase().replaceAll("_", "-")}">${escapeHtml(item.state)}</span></span></div>`;
    }).join("");
  }

  function valueIsDisplayable(value) {
    return value !== null && value !== undefined && value !== "";
  }

  function renderTasks(tasks) {
    const needle = state.taskSearch.trim().toLowerCase();
    const filtered = tasks.filter((task) => {
      if (state.taskFilter !== "ALL" && task.state !== state.taskFilter) return false;
      if (!needle) return true;
      return [task.task_id, task.task_name, task.assigned_role_id, task.conversation_id, task.initiated_role_id, task.initiated_chat_id, ...(task.capabilities || [])].join(" ").toLowerCase().includes(needle);
    });
    els.taskBody.innerHTML = filtered.map((task) => {
      const stateClass = `state-${String(task.state).toLowerCase().replaceAll("_", "-")}`;
      const capabilities = (task.capabilities || []).length ? task.capabilities.map((item) => `<span class="capability-chip">${escapeHtml(item)}</span>`).join("") : '<span class="muted-text">—</span>';
      const cancelAction = ["NEW", "READY", "ASSIGNED", "RUNNING", "WAITING_CHILDREN"].includes(task.state) ? `<button class="row-action cancel" type="button" data-cancel-task="${escapeHtml(task.task_id)}">取消</button>` : "";
      const name = task.task_name || task.task_id;
      const initiator = task.initiated_role_id ? `<span class="initiator-chip" title="发起角色 ${escapeHtml(task.initiated_role_id)} · chat ${escapeHtml(task.initiated_chat_id || "")}">发起 ${escapeHtml(task.initiated_role_id)}${task.initiated_chat_id ? " · " + escapeHtml(task.initiated_chat_id.slice(0, 8)) : ""}</span>` : "";
      return `<tr>
        <td class="task-id-cell"><strong title="${escapeHtml(task.task_id)}">${escapeHtml(name)}</strong><span>${task.parent_id ? `子任务 · ${escapeHtml(task.parent_id.slice(-10))}` : "根任务"} · ${escapeHtml(task.task_id.slice(-10))}</span></td>
        <td><span class="state-pill ${stateClass}">${escapeHtml(task.state)}</span></td>
        <td>${task.conversation_id ? `<span class="conversation-chip" title="${escapeHtml(task.conversation_id)}">${escapeHtml(task.conversation_id)}</span>` : '<span class="conversation-empty">—</span>'}${initiator}</td>
        <td>${capabilities}</td>
        <td>${escapeHtml(task.attempt)} / ${escapeHtml(task.max_attempts)}</td>
        <td title="${escapeHtml(formatTime(task.updated_at))}">${escapeHtml(formatRelative(task.updated_at))}</td>
        <td><button class="row-action" type="button" data-task-id="${escapeHtml(task.task_id)}">详情</button>${cancelAction}</td>
      </tr>`;
    }).join("");
    els.taskEmpty.classList.toggle("hidden", filtered.length !== 0);
  }

  function renderRoles() {
    const detail = state.selectedRoom;
    const members = detail?.members || [];
    els.roleEmpty.classList.toggle("hidden", members.length !== 0);
    if (!members.length) {
      els.roleList.innerHTML = "";
      const emptyTitle = els.roleEmpty.querySelector("strong");
      const emptyText = els.roleEmpty.querySelector("span");
      if (detail) {
        emptyTitle.textContent = "本会议室暂无角色";
        emptyText.textContent = "可点击“邀请角色”邀请全局角色入会，入会后才能接收本室任务。";
      } else {
        emptyTitle.textContent = "选择会议室查看其角色";
        emptyText.textContent = "在左侧选择一个会议室，这里展示该会议室内已入会或受邀的角色。";
      }
      return;
    }
    els.roleList.innerHTML = members.map((member) => {
      const status = String(member.status || "INVITED").toLowerCase();
      const joinedAt = member.joined_at ? `已入会 · ${escapeHtml(formatTime(member.joined_at, "刚刚"))}` : "已邀请，等待入会";
      return `<div class="role-item"><div class="role-avatar">${escapeHtml(initials(member.role_id))}</div><div class="role-main"><strong title="${escapeHtml(member.role_id)}">${escapeHtml(member.role_id)}</strong><span>${joinedAt}</span></div><div class="role-state ${status}"><i class="status-dot"></i>${escapeHtml(member.status || "INVITED")}</div></div>`;
    }).join("");
  }

  function renderRoomRoleOptions() {
    const selected = new Set([...document.querySelectorAll('input[name="room-role"]:checked')].map((input) => input.value));
    if (!state.roles.length) {
      els.roomRoleOptions.innerHTML = "";
      els.roomRoleEmpty.textContent = "当前没有已注册角色。";
      els.roomRoleEmpty.classList.remove("hidden");
      return;
    }
    els.roomRoleOptions.innerHTML = state.roles.map((role) => {
      const capabilities = (role.capabilities || []).join(" · ") || "无能力标签";
      const checked = selected.has(role.role_id) ? " checked" : "";
      return `<label class="role-option"><input type="checkbox" name="room-role" value="${escapeHtml(role.role_id)}"${checked}><span class="role-option-body"><strong>${escapeHtml(role.role_id)}</strong><small>${escapeHtml(capabilities)} · ${escapeHtml(role.status || "OFFLINE")}</small></span></label>`;
    }).join("");
    els.roomRoleEmpty.textContent = "角色必须自行入会后才能接收任务；本页发出邀请需要调度方 Token。";
    els.roomRoleEmpty.classList.remove("hidden");
  }

  function renderRoomMembers(members) {
    els.roomMemberCount.textContent = members.length ? `${members.length} 个` : "暂无成员";
    els.roomMemberEmpty.classList.toggle("hidden", members.length !== 0);
    els.roomMemberList.innerHTML = members.map((member) => {
      const status = String(member.status || "INVITED").toLowerCase();
      const sessionRows = [
        ["固定会话", member.session_key],
        ["Session ID", member.session_id],
        ["Conversation ID", member.conversation_id],
      ].map(([label, value]) => `<div class="member-session-row"><span>${label}</span><code title="${escapeHtml(value || "")}">${escapeHtml(value || "未回传")}</code></div>`).join("");
      return `<div class="room-member-item"><div class="room-member-heading"><div class="role-avatar">${escapeHtml(initials(member.role_id))}</div><div class="role-main"><strong title="${escapeHtml(member.role_id)}">${escapeHtml(member.role_id)}</strong><span>加入时间：${escapeHtml(formatTime(member.joined_at, "尚未入会"))}</span></div><span class="member-status ${status}">${escapeHtml(member.status || "INVITED")}</span></div><div class="member-session-list">${sessionRows}</div></div>`;
    }).join("");
  }

  function renderEvents() {
    els.eventList.innerHTML = state.events.slice().reverse().map((event) => {
      const payload = event.payload && Object.keys(event.payload).length ? JSON.stringify(event.payload) : "无附加数据";
      return `<div class="event-item"><span class="event-time">${escapeHtml(formatTime(event.created_at))}</span><div><div class="event-type">${escapeHtml(event.event_type)}</div><div class="event-detail" title="${escapeHtml(payload)}">${escapeHtml(payload)}</div></div><span class="event-id">#${escapeHtml(event.event_id)}</span></div>`;
    }).join("");
    els.eventEmpty.classList.toggle("hidden", state.events.length !== 0);
  }

  function openModal(id) {
    if (id === "room-modal") renderRoomRoleOptions();
    $(id).classList.remove("hidden");
  }
  function closeModal(id) { $(id).classList.add("hidden"); }

  async function createRoom(event) {
    event.preventDefault();
    const submitButton = event.currentTarget.querySelector('button[type="submit"]');
    const name = $("room-name").value.trim();
    const purpose = $("room-purpose").value.trim();
    const selectedRoleIds = [...document.querySelectorAll('input[name="room-role"]:checked')].map((input) => input.value);
    if (!name) return;
    submitButton.disabled = true;
    let roomId = null;
    try {
      const metadata = { name };
      if (purpose) metadata.purpose = purpose;
      const projectDir = $("room-project-dir").value.trim();
      if (projectDir) metadata.project_dir = projectDir;
      const created = await api("/v1/rooms", { method: "POST", body: metadata });
      roomId = created.room?.room_id || null;
      if (roomId && selectedRoleIds.length) {
        const context = { source: "management_console" };
        if (purpose) context.purpose = purpose;
        await api(`/v1/rooms/${encodeURIComponent(roomId)}/members/invite`, {
          method: "POST",
          headers: { "Idempotency-Key": randomKey("web-invite") },
          body: { role_ids: selectedRoleIds, context },
        });
      }
      closeModal("room-modal");
      $("room-form").reset();
      showToast(selectedRoleIds.length ? `会议室已创建，并已发出 ${selectedRoleIds.length} 个角色邀请` : `会议室已创建：${roomId || "成功"}`);
    } catch (error) {
      closeModal("room-modal");
      $("room-form").reset();
      if (roomId) {
        showToast(`会议室已创建，但角色邀请失败：${error.message}`, "error");
        showError(`会议室 ${roomId} 已创建，但角色邀请失败：${error.message}`);
      } else {
        showToast(error.message, "error");
        showError(error.message);
      }
    } finally {
      submitButton.disabled = false;
      await loadDashboard({ keepSelection: true });
      if (roomId && state.roomDetails.has(roomId)) await selectRoom(roomId);
    }
  }

  async function createTask(event) {
    event.preventDefault();
    if (!state.selectedRoomId) return;
    const submitButton = event.currentTarget.querySelector('button[type="submit"]');
    let payload;
    try { payload = JSON.parse($("task-payload").value); } catch (_) { showToast("Payload 必须是合法 JSON", "error"); return; }
    if (!payload || Array.isArray(payload) || typeof payload !== "object") { showToast("Payload 必须是 JSON 对象", "error"); return; }
    const capabilities = $("task-capabilities").value.split(",").map((item) => item.trim()).filter(Boolean);
    const body = { payload, capabilities, max_attempts: Number($("task-max-attempts").value), priority: Number($("task-priority").value) };
    submitButton.disabled = true;
    try {
      const response = await api(`/v1/rooms/${encodeURIComponent(state.selectedRoomId)}/tasks`, { method: "POST", headers: { "Idempotency-Key": randomKey("web-task") }, body });
      closeModal("task-modal");
      showToast(`任务已创建：${response.task?.task_id || "成功"}`);
      await loadDashboard();
    } catch (error) { showToast(error.message, "error"); showError(error.message); }
    finally { submitButton.disabled = false; }
  }

  async function cancelTask(taskId) {
    if (!window.confirm(`确认取消任务 ${taskId}？`)) return;
    try {
      await api(`/v1/tasks/${encodeURIComponent(taskId)}/cancel`, { method: "POST", headers: { "Idempotency-Key": randomKey("web-cancel") }, body: {} });
      showToast("任务已取消");
      closeModal("task-detail-modal");
      await loadDashboard();
    } catch (error) { showToast(error.message, "error"); showError(error.message); }
  }

  async function closeRoom() {
    if (!state.selectedRoom?.room) return;
    const room = state.selectedRoom.room;
    if (!window.confirm(`确认关闭会议室“${room.metadata?.name || room.room_id}”？关闭后不再接受新任务。`)) return;
    try {
      await api(`/v1/rooms/${encodeURIComponent(room.room_id)}/close`, { method: "POST", headers: { "Idempotency-Key": randomKey("web-close") }, body: {} });
      showToast("会议室已进入 DRAINING");
      await loadDashboard();
    } catch (error) { showToast(error.message, "error"); showError(error.message); }
  }

  async function archiveRoom() {
    if (!state.selectedRoom?.room) return;
    const room = state.selectedRoom.room;
    if (!window.confirm(`确认归档会议室“${room.metadata?.name || room.room_id}”？归档后该会议室从列表隐藏，数据保留以作审计。`)) return;
    try {
      await api(`/v1/rooms/${encodeURIComponent(room.room_id)}/archive`, { method: "POST", headers: { "Idempotency-Key": randomKey("web-archive") }, body: {} });
      showToast("会议室已归档");
      await loadDashboard();
    } catch (error) { showToast(error.message, "error"); showError(error.message); }
  }

  async function drainService() {
    if (!state.token) { showToast("请先输入调度方 Token", "error"); return; }
    if (!window.confirm("确认排空服务？所有开放会议室将停止接收新任务。")) return;
    try {
      await api("/admin/drain", { method: "POST", body: {} });
      showToast("服务已进入排空状态");
      await loadDashboard();
    } catch (error) { showToast(error.message, "error"); showError(error.message); }
  }

  async function showTaskDetail(taskId) {
    const task = (state.selectedRoom?.tasks || []).find((item) => item.task_id === taskId);
    if (!task) return;
    openModal("task-detail-modal");
    $("task-detail-title").textContent = task.task_id;
    els.taskDetail.innerHTML = '<div class="empty-state"><span>加载任务详情…</span></div>';
    try {
      const detail = await api(`/v1/tasks/${encodeURIComponent(taskId)}`);
      const fullTask = detail.task || task;
      const lease = detail.lease || null;
      const children = detail.children || [];
      const canCancel = ["NEW", "READY", "ASSIGNED", "RUNNING", "WAITING_CHILDREN"].includes(fullTask.state);
      const sessionAction = fullTask.conversation_id ? `<button class="button button-secondary" type="button" data-session-chat="${escapeHtml(fullTask.conversation_id)}">查看会话</button>` : "";
      els.taskDetail.innerHTML = `<div class="detail-heading"><span class="state-pill state-${String(fullTask.state).toLowerCase().replaceAll("_", "-")}">${escapeHtml(fullTask.state)}</span><span class="mono muted-text">${escapeHtml(fullTask.task_id)}</span></div>
        <div class="detail-grid"><div class="detail-stat"><span>尝试次数</span><strong>${escapeHtml(fullTask.attempt)} / ${escapeHtml(fullTask.max_attempts)}</strong></div><div class="detail-stat"><span>分配角色</span><strong>${escapeHtml(fullTask.assigned_role_id || "未分配")}</strong></div><div class="detail-stat"><span>子任务数</span><strong>${escapeHtml(children.length)}</strong></div><div class="detail-stat"><span>对话 ID</span><strong title="${escapeHtml(fullTask.conversation_id || "")}">${escapeHtml(fullTask.conversation_id || "未提供")}</strong></div><div class="detail-stat"><span>Session ID</span><strong title="${escapeHtml(fullTask.session_id || "")}">${escapeHtml(fullTask.session_id || "未回传")}</strong></div><div class="detail-stat"><span>固定会话</span><strong title="${escapeHtml(fullTask.session_key || "")}">${escapeHtml(fullTask.session_key || "未绑定")}</strong></div></div>
        <div class="detail-section"><h4>Payload</h4><pre class="code-block">${escapeHtml(jsonText(fullTask.payload))}</pre></div>
        ${fullTask.result ? `<div class="detail-section"><h4>结果</h4><pre class="code-block">${escapeHtml(jsonText(fullTask.result))}</pre></div>` : ""}
        ${fullTask.error ? `<div class="detail-section"><h4>错误</h4><pre class="code-block">${escapeHtml(jsonText(fullTask.error))}</pre></div>` : ""}
        ${children.length ? `<div class="detail-section"><h4>子任务</h4><pre class="code-block">${escapeHtml(jsonText(children))}</pre></div>` : ""}
        ${lease ? `<div class="detail-section"><h4>活动租约</h4><pre class="code-block">${escapeHtml(jsonText(lease))}</pre></div>` : ""}
        <div class="detail-actions">${sessionAction}${canCancel ? `<button class="button button-danger" type="button" data-detail-cancel="${escapeHtml(fullTask.task_id)}">取消任务</button>` : ""}<button class="button button-secondary" type="button" data-close-modal="task-detail-modal">关闭</button></div>`;
    } catch (error) {
      els.taskDetail.innerHTML = `<div class="alert alert-error">${escapeHtml(error.message)}</div>`;
    }
  }

  async function loadLaunchConfigs() {
    if (!state.token) {
      state.launchConfigs = [];
      return;
    }
    try {
      state.launchConfigs = (await api("/v1/launch-configs")).launch_configs || [];
    } catch (error) {
      state.launchConfigs = [];
    }
  }

  function renderConfigView() {
    if (state.activeView !== "config") return;
    renderLaunchConfigs();
    renderRoleManage();
  }

  function renderLaunchConfigs() {
    els.launchConfigBody.innerHTML = state.launchConfigs.map((config) => {
      const boundRoles = state.roles.filter((role) => role.launch_config_id === config.launch_config_id);
      const boundText = boundRoles.length ? boundRoles.map((role) => escapeHtml(role.role_id)).join("、") : '<span class="muted-text">未绑定</span>';
      const enabledMark = config.enabled ? "" : ' <span class="muted-text">（停用）</span>';
      return `<tr>
        <td><strong title="${escapeHtml(config.name)}">${escapeHtml(config.name)}</strong>${enabledMark}${config.is_default ? ' <span class="default-chip">默认</span>' : ""}<span class="muted-text"> · ${escapeHtml(config.launch_config_id.slice(-8))}</span></td>
        <td><span class="conversation-chip">${escapeHtml(config.launch_method)}</span></td>
        <td title="${escapeHtml(config.model || "")}">${escapeHtml(config.model || "—")}</td>
        <td>${escapeHtml(config.thinking_effort || "—")}</td>
        <td>${config.is_default ? "✓" : "—"}</td>
        <td>${boundText}</td>
        <td><span class="row-actions">
          <button class="row-action" type="button" data-edit-config="${escapeHtml(config.launch_config_id)}">编辑</button>
          ${config.is_default ? "" : `<button class="row-action" type="button" data-default-config="${escapeHtml(config.launch_config_id)}">设默认</button>`}
          <button class="row-action" type="button" data-role-by-config="${escapeHtml(config.launch_config_id)}">绑定角色</button>
          <button class="row-action danger" type="button" data-delete-config="${escapeHtml(config.launch_config_id)}">删除</button>
        </span></td>
      </tr>`;
    }).join("");
    els.launchConfigEmpty.classList.toggle("hidden", state.launchConfigs.length !== 0);
  }

  function renderRoleManage() {
    if (!state.roles.length) {
      els.roleManageBody.replaceChildren();
      els.roleManageEmpty.classList.remove("hidden");
      els.roleManageEmpty.querySelector("strong").textContent = "暂无角色";
      return;
    }
    els.roleManageBody.innerHTML = state.roles.map((role) => {
      const config = state.launchConfigs.find((item) => item.launch_config_id === role.launch_config_id);
      const configText = config ? `${escapeHtml(config.launch_method)} · ${escapeHtml(config.name || "")}` : '<span class="muted-text">未绑定</span>';
      return `<tr>
        <td><strong title="${escapeHtml(role.role_id)}">${escapeHtml(role.role_name || role.role_id)}</strong><span class="muted-text"> · ${escapeHtml(role.role_id)}</span></td>
        <td><span class="state-pill state-${String(role.status || "OFFLINE").toLowerCase()}">${escapeHtml(role.status)}</span></td>
        <td>${(role.capabilities || []).length ? role.capabilities.map((item) => `<span class="capability-chip">${escapeHtml(item)}</span>`).join("") : '<span class="muted-text">—</span>'}</td>
        <td title="${escapeHtml(role.role_dir || "")}" class="mono">${escapeHtml(role.role_dir || "—")}</td>
        <td>${configText}</td>
        <td>${escapeHtml(role.active_leases)} / ${escapeHtml(role.concurrency_limit)}</td>
        <td><button class="row-action" type="button" data-role-detail="${escapeHtml(role.role_id)}">详情</button></td>
      </tr>`;
    }).join("");
    els.roleManageEmpty.classList.toggle("hidden", state.roles.length !== 0);
  }

  function openLaunchConfigModal(configId) {
    const config = configId ? state.launchConfigs.find((item) => item.launch_config_id === configId) : null;
    $("launch-config-title").textContent = config ? "编辑启动配置" : "新增启动配置";
    $("lc-name").value = config?.name || "";
    $("lc-method").value = config?.launch_method || "claude";
    $("lc-model").value = config?.model || "";
    $("lc-effort").value = config?.thinking_effort || "";
    $("lc-base-url").value = config?.base_url || "";
    $("lc-api-key").value = "";
    $("lc-description").value = config?.description || "";
    $("lc-extra-args").value = (config?.extra_args || []).join(" ");
    $("lc-default").checked = Boolean(config?.is_default);
    $("lc-enabled").checked = config ? Boolean(config.enabled) : true;
    $("lc-secret-hint").textContent = config ? `API Key 已脱敏为 ${config.api_key || "—"}；留空则保持不变。` : "API Key 将明文存储于本地数据库，展示时脱敏。";
    $("launch-config-form").dataset.configId = config?.launch_config_id || "";
    $("launch-config-form").dataset.editMode = config ? "1" : "";
    openModal("launch-config-modal");
  }

  async function submitLaunchConfig(event) {
    event.preventDefault();
    const submitButton = event.currentTarget.querySelector('button[type="submit"]');
    const body = {
      name: $("lc-name").value.trim(),
      launch_method: $("lc-method").value,
      model: $("lc-model").value.trim() || null,
      base_url: $("lc-base-url").value.trim() || null,
      api_key: $("lc-api-key").value.trim() || null,
      thinking_effort: $("lc-effort").value.trim() || null,
      description: $("lc-description").value.trim() || null,
      extra_args: $("lc-extra-args").value.split(/\s+/).filter(Boolean),
      is_default: $("lc-default").checked,
      enabled: $("lc-enabled").checked,
    };
    if (!body.name) { showToast("请输入配置名称", "error"); return; }
    submitButton.disabled = true;
    const configId = $("launch-config-form").dataset.configId;
    try {
      if (configId) {
        await api(`/v1/launch-configs/${encodeURIComponent(configId)}`, { method: "POST", body });
        showToast("启动配置已更新");
      } else {
        await api("/v1/launch-configs", { method: "POST", body });
        showToast("启动配置已创建");
      }
      closeModal("launch-config-modal");
      await loadLaunchConfigs();
      renderConfigView();
    } catch (error) { showToast(error.message, "error"); showError(error.message); }
    finally { submitButton.disabled = false; }
  }

  async function defaultConfig(configId) {
    if (!window.confirm("确认将该配置设为默认启动配置？")) return;
    try {
      await api(`/v1/launch-configs/${encodeURIComponent(configId)}/default`, { method: "POST", body: {} });
      showToast("默认启动配置已更新");
      await loadLaunchConfigs();
      renderConfigView();
    } catch (error) { showToast(error.message, "error"); showError(error.message); }
  }

  async function deleteConfig(configId) {
    if (!window.confirm("确认删除该启动配置？绑定它的角色将解除绑定。")) return;
    try {
      await api(`/v1/launch-configs/${encodeURIComponent(configId)}`, { method: "DELETE" });
      showToast("启动配置已删除");
      await loadRoles();
      await loadLaunchConfigs();
      renderConfigView();
    } catch (error) { showToast(error.message, "error"); showError(error.message); }
  }

  function openRoleModal(selectedConfigId = "") {
    $("role-form").reset();
    renderConfigOptions($("role-reg-config"), selectedConfigId);
    openModal("role-modal");
  }

  function renderConfigOptions(select, selectedId) {
    select.innerHTML = ['<option value="">（不绑定）</option>'].concat(state.launchConfigs.map((config) => `<option value="${escapeHtml(config.launch_config_id)}" ${config.launch_config_id === selectedId ? "selected" : ""}>${escapeHtml(config.name)} · ${escapeHtml(config.launch_method)}${config.is_default ? "（默认）" : ""}</option>`)).join("");
  }

  async function submitRoleRegistration(event) {
    event.preventDefault();
    const submitButton = event.currentTarget.querySelector('button[type="submit"]');
    const roleId = $("role-reg-id").value.trim();
    const token = $("role-reg-token").value.trim();
    if (!roleId || !token) { showToast("请填写角色 ID 与 Token", "error"); return; }
    const body = {
      role_id: roleId,
      token,
      role_name: $("role-reg-name").value.trim() || null,
      role_dir: $("role-reg-dir").value.trim() || null,
      launch_config_id: $("role-reg-config").value || null,
      capabilities: $("role-reg-caps").value.split(",").map((item) => item.trim()).filter(Boolean),
      concurrency_limit: Number($("role-reg-limit").value) || 1,
    };
    submitButton.disabled = true;
    try {
      await api("/v1/roles", { method: "POST", body });
      showToast(`角色已注册：${roleId}`);
      closeModal("role-modal");
      await loadRoles();
      renderConfigView();
      renderRoomRoleOptions();
    } catch (error) { showToast(error.message, "error"); showError(error.message); }
    finally { submitButton.disabled = false; }
  }

  async function showRoleDetail(roleId) {
    openModal("role-detail-modal");
    $("role-detail-title").textContent = roleId;
    els.roleDetailContent.innerHTML = '<div class="empty-state"><span>加载角色详情…</span></div>';
    try {
      const detail = await api(`/v1/roles/${encodeURIComponent(roleId)}`);
      const role = detail.role || {};
      const config = detail.launch_config || null;
      const leases = detail.active_leases || [];
      const memberships = detail.memberships || [];
      const configBlock = config ? `
        <div class="detail-section"><h4>启用配置绑定</h4><pre class="code-block">${escapeHtml(jsonText(config))}</pre></div>` : '';
      els.roleDetailContent.innerHTML = `<div class="detail-heading"><span class="state-pill state-${String(role.status || "OFFLINE").toLowerCase()}">${escapeHtml(role.status)}</span><span class="mono muted-text">${escapeHtml(role.role_id)}</span></div>
        <div class="detail-grid"><div class="detail-stat"><span>角色名</span><strong>${escapeHtml(role.role_name || "—")}</strong></div><div class="detail-stat"><span>活跃租约</span><strong>${escapeHtml(role.active_leases)} / ${escapeHtml(role.concurrency_limit)}</strong></div><div class="detail-stat"><span>加入会议室</span><strong>${escapeHtml(memberships.length)}</strong></div></div>
        <div class="detail-section"><h4>角色目录</h4><pre class="code-block">${escapeHtml(role.role_dir || "未配置")}</pre></div>
        <div class="detail-section"><h4>能力</h4><pre class="code-block">${escapeHtml(jsonText(role.capabilities || []))}</pre></div>
        ${configBlock}
        ${leases.length ? `<div class="detail-section"><h4>活跃租约</h4><pre class="code-block">${escapeHtml(jsonText(leases))}</pre></div>` : ""}
        ${memberships.length ? `<div class="detail-section"><h4>会议室成员</h4><pre class="code-block">${escapeHtml(jsonText(memberships))}</pre></div>` : ""}
        <div class="detail-actions"><button class="button button-secondary" type="button" data-close-modal="role-detail-modal">关闭</button></div>`;
    } catch (error) {
      els.roleDetailContent.innerHTML = `<div class="alert alert-error">${escapeHtml(error.message)}</div>`;
    }
  }

  function renderSteps(events) {
    const stepOrder = [
      ["ROOM_CREATED", "会议创建"],
      ["ROOM_DRAINING", "会议排空"],
      ["ROOM_CLOSED", "会议关闭"],
      ["ROLE_INVITED", "角色邀请"],
      ["ROLE_JOINED_ROOM", "角色入会"],
      ["TASK_CREATED", "任务创建"],
      ["TASK_READY", "任务就绪"],
      ["TASK_ASSIGNED", "任务派发"],
      ["TASK_RUNNING", "执行中"],
      ["TASK_WAITING_CHILDREN", "等待子任务"],
      ["TASK_SUCCEEDED", "任务成功"],
      ["TASK_FAILED", "任务失败"],
      ["TASK_CANCELLED", "任务取消"],
      ["LEASE_OFFERED", "租约下发"],
      ["LEASE_ACCEPTED", "租约接受"],
      ["SESSION_DISPATCHED", "会话派发"],
    ];
    const labels = Object.fromEntries(stepOrder);
    const latest = events.slice(-30);
    const stepLabels = latest.map((event) => labels[event.event_type] || event.event_type);
    const unique = [...new Set(stepLabels)];
    els.stepsEmpty.classList.toggle("hidden", unique.length !== 0);
    els.stepsList.innerHTML = unique.map((label, index) => `<span class="step-item"><i class="step-dot"></i>${escapeHtml(label)}${index < unique.length - 1 ? " →" : ""}</span>`).join("");
  }

  async function showSession(chatId, engine = "claude") {
    openModal("session-modal");
    $("session-modal-title").textContent = `会话记录 · ${chatId}`;
    els.sessionTabs.innerHTML = ['claude', 'codex', 'dsh'].map((item) => `<button class="session-tab ${item === engine ? "active" : ""}" type="button" data-session-engine="${item}" data-session-chat="${escapeHtml(chatId)}">${item}</button>`).join("");
    els.sessionContent.innerHTML = '<div class="empty-state"><span>加载会话记录…</span></div>';
    try {
      const result = await api(`/v1/sessions/lookup?engine=${encodeURIComponent(engine)}&chat_id=${encodeURIComponent(chatId)}`);
      renderSessionMessages(result);
    } catch (error) {
      els.sessionContent.innerHTML = `<div class="alert alert-error">${escapeHtml(error.message)}</div>`;
    }
  }

  function renderSessionMessages(result) {
    if (!result.found || !result.messages || !result.messages.length) {
      els.sessionContent.innerHTML = `<div class="empty-state"><span class="empty-icon">◈</span><strong>未找到本地会话记录</strong><span>${escapeHtml(result.error || "该会话可能未落盘或已清理。")}</span></div>`;
      return;
    }
    els.sessionContent.innerHTML = result.messages.map((message, index) => {
      const roleClass = message.role === "assistant" ? "assistant" : message.role === "user" ? "user" : "tool";
      const kindChip = message.kind === "tool_use" ? '<span class="kp">tool_use</span>' : message.kind === "tool_result" ? '<span class="kp">tool_result</span>' : message.kind === "thinking" ? '<span class="kp">thinking</span>' : "";
      return `<div class="session-message ${roleClass}"><div class="session-message-head">${escapeHtml(message.role)} ${kindChip}<span class="session-time">${escapeHtml(String(message.timestamp || "").slice(0, 19).replace("T", " "))}</span></div><pre class="session-text">${escapeHtml(message.text)}</pre></div>`;
    }).join("");
  }

  function bindEvents() {
    els.navDashboard.addEventListener("click", () => switchView("dashboard"));
    els.navConfig.addEventListener("click", () => switchView("config"));
    $("refresh-config").addEventListener("click", async () => {
      await Promise.all([loadLaunchConfigs(), loadRoles()]);
      renderConfigView();
      renderRoomRoleOptions();
      showToast("已刷新角色与启动配置");
    });
    $("new-launch-config").addEventListener("click", () => openLaunchConfigModal(null));
    $("new-role").addEventListener("click", () => openRoleModal(""));
    $("launch-config-form").addEventListener("submit", submitLaunchConfig);
    $("role-form").addEventListener("submit", submitRoleRegistration);
    $("save-token").addEventListener("click", async () => {
      state.token = els.token.value.trim();
      if (state.token) sessionStorage.setItem("meeting-room-dispatcher-token", state.token);
      else sessionStorage.removeItem("meeting-room-dispatcher-token");
      await loadDashboard();
      showToast(state.token ? "Token 已保存到当前浏览器会话" : "已清除 Token");
    });
    els.token.addEventListener("keydown", (event) => { if (event.key === "Enter") $("save-token").click(); });
    els.tokenToggle.addEventListener("click", () => {
      const visible = els.token.type === "text";
      els.token.type = visible ? "password" : "text";
      els.tokenToggle.textContent = visible ? "显示" : "隐藏";
    });
    $("refresh-all").addEventListener("click", () => loadDashboard());
    $("refresh-room").addEventListener("click", () => loadDashboard());
    $("refresh-roles").addEventListener("click", async () => { await loadRoles(); renderRoles(); renderMetrics(); });
    $("refresh-events").addEventListener("click", async () => { await loadEvents(); renderEvents(); });
    $("new-room-shortcut").addEventListener("click", () => openModal("room-modal"));
    $("new-room-empty").addEventListener("click", () => openModal("room-modal"));
    $("new-task").addEventListener("click", () => openModal("task-modal"));
    $("room-form").addEventListener("submit", createRoom);
    $("task-form").addEventListener("submit", createTask);
    $("close-room").addEventListener("click", closeRoom);
    $("archive-room").addEventListener("click", archiveRoom);
    els.drainService.addEventListener("click", drainService);
    els.taskSearch.addEventListener("input", (event) => { state.taskSearch = event.target.value; renderTasks(state.selectedRoom?.tasks || []); });
    els.taskFilter.addEventListener("change", (event) => { state.taskFilter = event.target.value; renderTasks(state.selectedRoom?.tasks || []); });
    document.addEventListener("click", (event) => {
      const roomButton = event.target.closest("[data-room-id]");
      if (roomButton) { selectRoom(roomButton.dataset.roomId); return; }
      const taskButton = event.target.closest("[data-task-id]");
      if (taskButton) { showTaskDetail(taskButton.dataset.taskId); return; }
      const cancelButton = event.target.closest("[data-cancel-task]");
      if (cancelButton) { cancelTask(cancelButton.dataset.cancelTask); return; }
      const detailCancel = event.target.closest("[data-detail-cancel]");
      if (detailCancel) { cancelTask(detailCancel.dataset.detailCancel); return; }
      const editConfig = event.target.closest("[data-edit-config]");
      if (editConfig) { openLaunchConfigModal(editConfig.dataset.editConfig); return; }
      const defaultConfigBtn = event.target.closest("[data-default-config]");
      if (defaultConfigBtn) { defaultConfig(defaultConfigBtn.dataset.defaultConfig); return; }
      const deleteConfigBtn = event.target.closest("[data-delete-config]");
      if (deleteConfigBtn) { deleteConfig(deleteConfigBtn.dataset.deleteConfig); return; }
      const roleByConfig = event.target.closest("[data-role-by-config]");
      if (roleByConfig) { openRoleModal(roleByConfig.dataset.roleByConfig); return; }
      const roleDetailBtn = event.target.closest("[data-role-detail]");
      if (roleDetailBtn) { showRoleDetail(roleDetailBtn.dataset.roleDetail); return; }
      const sessionChat = event.target.closest("[data-session-chat]");
      if (sessionChat) { showSession(sessionChat.dataset.sessionChat, sessionChat.dataset.sessionEngine || "claude"); return; }
      const closeButton = event.target.closest("[data-close-modal]");
      if (closeButton) { closeModal(closeButton.dataset.closeModal); }
    });
    document.querySelectorAll(".modal").forEach((modal) => modal.addEventListener("click", (event) => { if (event.target === modal) closeModal(modal.id); }));
    document.addEventListener("keydown", (event) => { if (event.key === "Escape") document.querySelectorAll(".modal:not(.hidden)").forEach((modal) => closeModal(modal.id)); });
  }

  bindEvents();
  renderAll();
  loadDashboard();
  window.setInterval(() => { if (!document.hidden && !state.loading) loadDashboard(); }, 15000);
})();
