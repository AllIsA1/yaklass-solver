/* Сервис-воркер расширения: настройки прямого API (base URL + ключ + модель в chrome.storage.local),
   выполнение работ, история. Страницы ЯКласса обрабатывает контент-скрипт. */
import { loadConfig, saveConfig, validateConfig } from "./connect.js";
import { Runner, STATUS_NAMES, pending, summarize } from "./runner.js";
import { openTab, snap, trackTabs } from "./tabs.js";

const VERSION = chrome.runtime.getManifest().version;
const DEFAULT_BASE = "https://www.yaklass.ru";
const HISTORY_MAX = 300, LOG_MAX = 400;

let cfg = { apiBase: "https://api.openai.com/v1", apiKey: "", apiModel: "gpt-4o-mini", baseUrl: DEFAULT_BASE };
let run = null;                                          // {runner, workId, state: running|paused, title}
let logLines = [];
let works = [];

trackTabs();

// ---------------------------------------------------------------- хранилище и события
async function load() {
  cfg = { ...cfg, ...(await loadConfig()) };
}
const save = () => saveConfig(cfg);
const config = () => cfg;

function log(text) {
  for (const line of String(text).split("\n")) {
    if (!line.trim()) continue;
    logLines.push(`${new Date().toLocaleTimeString("ru-RU")}  ${line}`);
  }
  if (logLines.length > LOG_MAX) logLines = logLines.slice(-LOG_MAX);
  broadcast({ event: "log" });
}

function broadcast(msg) { chrome.runtime.sendMessage(msg).catch(() => {}); }            // попап может быть закрыт
const send = (msg) => broadcast(msg);

function setState(state, workId = "", title = "") {
  broadcast({ event: "state" });
}

// ---------------------------------------------------------------- работы
async function listWorks() {
  if (run) return works;
  let tabId;
  try {
    tabId = await openTab(`${cfg.baseUrl}/TestWork`, false);
    const s = await snap(tabId);
    if (s.blocked) { log("ЯКласс показал страницу блокировки или проверки — список работ недоступен"); send({ type: "error", message: "ЯКласс показал страницу блокировки или проверки" }); return works; }
    if (!s.works.length && !/\/TestWork/i.test(s.url)) { send({ type: "error", message: "В браузере не выполнен вход в ЯКласс" }); log("Не выполнен вход в ЯКласс"); return works; }
    works = s.works.map((w) => ({ id: w.work_id, subject: w.subject, title: w.title, deadline: fmtDeadline(w.deadline_utc_ms) }));
    await chrome.storage.local.set({ works });
    broadcast({ event: "works" });
    return works;
  } catch (e) {
    log(`Не удалось получить список работ: ${e.message}`);
    return works;
  } finally {
    if (tabId) chrome.tabs.remove(tabId).catch(() => {});
  }
}

function fmtDeadline(ms) {
  if (!ms) return "";
  const d = new Date(ms);
  const p = (n) => String(n).padStart(2, "0");
  return `${p(d.getDate())}.${p(d.getMonth() + 1)} ${p(d.getHours())}:${p(d.getMinutes())}`;
}

async function startWork(workId, mode, style) {
  if (!/^\d{1,12}$/.test(workId)) return { ok: false, why: "Некорректный номер работы" };
  if (!["auto", "dry"].includes(mode)) return { ok: false, why: "Некорректный режим" };
  if (!["normal", "fast"].includes(style)) {
    return { ok: false, why: "Скрытный режим в расширении пока недоступен — выберите обычный или быстрый" };
  }
  if (!cfg.apiKey) return { ok: false, why: "Не задан API-ключ — укажите его на главной" };
  if (run) return { ok: false, why: "Уже выполняется другая работа" };
  const known = works.find((w) => w.id === workId);
  const runner = new Runner({ config: () => ({ baseUrl: cfg.baseUrl, apiBase: cfg.apiBase, apiKey: cfg.apiKey, apiModel: cfg.apiModel }), log, progress: (done, total, note) => { if (run) run.progress = { done, total, note }; broadcast({ event: "progress" }); } });
  run = { runner, workId, state: "running", title: known ? known.title : "", mode, style, startedAt: Date.now(), progress: null };
  setState("running", workId, run.title);
  const started = run;
  (async () => {
    let res;
    try {
      res = await runner.run(workId, mode, style);
    } catch (e) {
      log(`Ошибка выполнения: ${e.message}`);
      await addHistory({ work_id: workId, title: run ? run.title : "", mode, style, completed: false, stopped: false, fatal: "",
                         percent: null, earned: null, total: null, summary: {}, note: `Ошибка: ${e.message}`.slice(0, 300), problems: [],
                         elapsed_s: Math.round((Date.now() - started.startedAt) / 1000) });
      res = null;
    }
    if (res) {
      const title = res.title || started.title;
      const summary = summarize(res.outcomes);
      log(`\nИтоги: ${Object.entries(summary).map(([k, v]) => `${k} ${v}`).join(", ")}\n${res.completed ? "Работа завершена." : "Работа НЕ завершена."} ${res.note}`);
      await addHistory({ work_id: workId, title, mode, style, completed: res.completed, stopped: res.stopped, fatal: res.fatal,
                         percent: res.percent, earned: res.earned, total: res.total, summary, note: res.note,
                         style_label: mode === "dry" ? "без отправки" : style === "fast" ? "быстро" : "обычно",
                         problems: pending(res.outcomes).slice(0, 20).map((o) => ({ position: o.position, status: STATUS_NAMES[o.status] || o.status, note: (o.note || "").slice(0, 200) })),
                         elapsed_s: Math.round((Date.now() - started.startedAt) / 1000) });
    }
    run = null;
    setState("idle");
  })();
  return { ok: true };
}

function pauseRun() { if (run && run.state === "running") { run.runner.control.pause(); run.state = "paused"; setState("paused", run.workId, run.title); } }
function resumeRun() { if (run && run.state === "paused") { run.runner.control.resume(); run.state = "running"; setState("running", run.workId, run.title); } }
function stopRun() { if (run) run.runner.control.stop(); }

// ---------------------------------------------------------------- история
async function addHistory(entry) {
  const d = await chrome.storage.local.get(["history"]);
  const items = (d.history || []).concat([{ ts: Math.floor(Date.now() / 1000), style_label: entry.mode === "dry" ? "без отправки" : "обычно", ...entry }]);
  await chrome.storage.local.set({ history: items.slice(-HISTORY_MAX) });
  broadcast({ event: "history" });
}

// ---------------------------------------------------------------- сообщения из окна расширения
const api = {
  async getState() {
    const d = await chrome.storage.local.get(["history", "works"]);
    return {
      version: VERSION, linked: !!cfg.apiKey, apiBase: cfg.apiBase, apiModel: cfg.apiModel, note: "",
      run: run ? { state: run.state, workId: run.workId, title: run.title, progress: run.progress } : null,
      works: works.length ? works : d.works || [], history: (d.history || []).slice().reverse(), log: logLines,
    };
  },
  async saveApi({ apiBase, apiKey, apiModel }) {
    const next = { ...cfg, apiBase: String(apiBase || "").trim() || cfg.apiBase, apiKey: String(apiKey || "").trim(), apiModel: String(apiModel || "").trim() || cfg.apiModel };
    const err = validateConfig(next);
    if (err) return { ok: false, error: err };
    cfg = next;
    await save();
    return { ok: true };
  },
  async listWorks() { const w = await listWorks(); return { ok: true, works: w }; },
  async startWork({ workId, mode, style }) { return startWork(String(workId), mode, style); },
  async pause() { pauseRun(); return { ok: true }; },
  async resume() { resumeRun(); return { ok: true }; },
  async stop() { stopRun(); return { ok: true }; },
  async clearHistory() { await chrome.storage.local.set({ history: [] }); broadcast({ event: "history" }); return { ok: true }; },
};

chrome.runtime.onMessage.addListener((msg, sender, respond) => {
  if (msg && msg.content === "hello" && sender.tab) {                    // контент-скрипт: «это моя вкладка с работой?»
    respond({ auto: !!(run && run.runner.tabId === sender.tab.id) });
    return false;
  }
  const own = sender.url && sender.url.startsWith(chrome.runtime.getURL(""));   // страницы самого расширения, не сайта
  if (!msg || !msg.api || !own || !api[msg.api]) return false;
  api[msg.api](msg).then(respond, (e) => respond({ ok: false, error: String((e && e.message) || e) }));
  return true;
});

init();
async function init() { await load(); }
chrome.runtime.onStartup.addListener(init);
chrome.runtime.onInstalled.addListener(init);
