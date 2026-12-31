/* Настройки API прямого подключения: base URL, ключ, модель. Хранятся в chrome.storage.local. */
export const DEFAULTS = { apiBase: "https://api.openai.com/v1", apiKey: "", apiModel: "gpt-4o-mini" };

export async function loadConfig() {
  const d = await chrome.storage.local.get(["config"]);
  return { ...DEFAULTS, ...(d.config || {}) };
}

export async function saveConfig(cfg) {
  await chrome.storage.local.set({ config: cfg });
}

export function validateConfig(cfg) {
  if (!cfg.apiBase || !/^https?:\/\//.test(cfg.apiBase)) return "Неверный адрес API (нужен http:// или https://)";
  if (!cfg.apiKey) return "Не задан API-ключ";
  if (!cfg.apiModel) return "Не задана модель";
  return null;
}
