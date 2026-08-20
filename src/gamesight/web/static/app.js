const elements = {
  health: document.querySelector("#health-status"),
  version: document.querySelector("#version"),
  games: document.querySelector("#game-count"),
  tasks: document.querySelector("#task-count"),
  gameBadge: document.querySelector("#game-badge"),
  taskBadge: document.querySelector("#task-badge"),
  serviceState: document.querySelector("#service-state"),
  statusDot: document.querySelector(".status-dot"),
  checkedAt: document.querySelector("#checked-at"),
  eventMessage: document.querySelector("#event-message"),
  refresh: document.querySelector("#refresh"),
};

function timestamp() {
  return new Intl.DateTimeFormat("zh-CN", { hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false }).format(new Date());
}

function setServiceState(ready, message) {
  elements.health.textContent = ready ? "READY" : "UNAVAILABLE";
  elements.serviceState.textContent = ready ? "本地服务已连接" : "本地服务不可用";
  elements.statusDot.classList.toggle("ready", ready);
  elements.checkedAt.textContent = timestamp();
  elements.eventMessage.textContent = message;
}

async function refreshDashboard() {
  elements.refresh.disabled = true;
  elements.refresh.textContent = "正在刷新";
  try {
    const [health, games, tasks] = await Promise.all([
      fetch("/api/health").then((response) => response.ok ? response.json() : Promise.reject(response.status)),
      fetch("/api/games").then((response) => response.json()),
      fetch("/api/tasks").then((response) => response.json()),
    ]);
    elements.version.textContent = `v${health.version}`;
    elements.games.textContent = games.games.length;
    elements.tasks.textContent = tasks.tasks.length;
    elements.gameBadge.textContent = games.games.length;
    elements.taskBadge.textContent = tasks.tasks.length;
    setServiceState(true, "已成功同步本地 API 状态。");
  } catch (error) {
    setServiceState(false, "无法读取本地 API；请确认 FastAPI 服务仍在运行。");
  } finally {
    elements.refresh.disabled = false;
    elements.refresh.textContent = "刷新状态";
  }
}

elements.refresh.addEventListener("click", refreshDashboard);
refreshDashboard();
