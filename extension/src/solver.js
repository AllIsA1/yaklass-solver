/* Прямые запросы к OpenAI-совместимому API (base URL + ключ + модель из chrome.storage.local), без сервера.
   Порт yaklass_app/solvers.py. */
const TRANSIENT = [500, 502, 503, 504, 520, 521, 522, 523, 524, 525, 526, 527, 530];
const ATTEMPTS = 4, BACKOFF_S = 3;

export class SolveError extends Error {}
export class FatalSolveError extends SolveError {}            // продолжать бессмысленно: ключ/лимит, API недоступен
export class AudioUnsupported extends SolveError {}           // задание с аудио, а модель его не слушает — пропуск

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

const SYSTEM = "Ты решаешь школьное задание. Отвечай строго одним JSON-объектом без пояснений вне JSON: " +
  '{"answers": {"имя_поля": "значение"}, "confidence": 0.0-1.0}';

function promptFor(task) {
  const lines = [SYSTEM, "", "Задание:", task.text, "", "Поля для ответа:"];
  for (const f of task.fields) {
    if (f.kind === "checkbox") lines.push(`- [[${f.name}]] — выбери ВСЕ верные варианты, ответ — список номеров:`);
    else if (f.options && f.options.length) lines.push(`- [[${f.name}]] — выбери номер варианта:`);
    else lines.push(`- [[${f.name}]] — впиши значение (только число/слово, без единиц измерения)`);
    (f.options || []).forEach((o, i) => lines.push(`    ${i + 1}) ${o.text || o.value}`));
  }
  return lines.join("\n");
}

/** -> {values, confidence, evidence}. values — номер(а) вариантов для dropdown/radio/checkbox, текст для text. */
export async function solve(cfg, task, runId, log = () => {}, sleepFn = sleep) {
  const body = { model: cfg.apiModel, messages: [{ role: "system", content: SYSTEM },
                                                 { role: "user", content: promptFor(task) }], temperature: 0 };
  let last = "";
  for (let attempt = 0; attempt < 4; attempt++) {
    let r;
    try {
      r = await fetch(String(cfg.apiBase).replace(/\/+$/, "") + "/chat/completions", {
        method: "POST",
        headers: { "Content-Type": "application/json", Authorization: `Bearer ${cfg.apiKey}` },
        body: JSON.stringify(body),
      });
    } catch (e) {
      last = "API недоступен";
      if (attempt < 3) { await sleepFn(2000 * (attempt + 1)); continue; }
      throw new SolveError(`${last}: проверьте интернет и адрес API`);
    }
    if (r.status === 200) {
      const d = await r.json();
      const text = (((d.choices || [])[0] || {}).message || {}).content || "";
      const fence = text.match(/```(?:json)?\s*(\{[\s\S]*?\})\s*```/);
      let candidate = fence ? fence[1] : null;
      if (candidate === null) {
        const i = text.indexOf("{"), j = text.lastIndexOf("}");
        if (i >= 0 && j > i) candidate = text.slice(i, j + 1);
      }
      if (!candidate) throw new SolveError("Модель вернула ответ без JSON");
      let data;
      try { data = JSON.parse(candidate); } catch (e) {
        last = "некорректный JSON";
        if (attempt < 3) { await sleepFn(1000); continue; }
        throw new SolveError("Некорректный JSON в ответе модели");
      }
      const answers = data.answers || data;
      // номер(а) варианта -> value опции, как на сервере
      const values = {};
      for (const f of task.fields) {
        if (!(f.name in answers)) throw new SolveError(`Нет ответа для поля ${f.name}`);
        const pick = (x) => {
          const idx = parseInt(String(x).trim().replace(/[.)\s]+$/, ""), 10);
          if (!f.options || !f.options.length) return String(x).trim();
          if (!(idx >= 1 && idx <= f.options.length)) throw new SolveError(`${f.name}: вариант ${x} вне 1..${f.options.length}`);
          return f.options[idx - 1].value;
        };
        if (f.kind === "checkbox") {
          const items = Array.isArray(answers[f.name]) ? answers[f.name] : String(answers[f.name]).split(/[,\s;]+/).filter(Boolean);
          if (!items.length) throw new SolveError(`${f.name}: не выбран ни один вариант`);
          values[f.name] = [...new Set(items.map(pick))].join(",");
        } else if (f.options && f.options.length && Array.isArray(answers[f.name])) {
          throw new SolveError(`${f.name}: ожидался один вариант`);
        } else {
          values[f.name] = pick(answers[f.name]);
        }
      }
      return { values, confidence: Number(data.confidence ?? 0.5), evidence: data.evidence || "" };
    }
    if (r.status === 401 || r.status === 403) throw new FatalSolveError("API-ключ отклонён — проверьте настройки API");
    if (r.status === 429) {
      const wait = Math.min(30, parseInt(r.headers.get("Retry-After") || "5", 10) || 5);
      log(`  API просит подождать ${wait} с`);
      await sleepFn(wait * 1000);
      continue;
    }
    if (TRANSIENT.includes(r.status)) {
      last = `API ответил ${r.status}`;
      if (attempt < 3) { await sleepFn(BACKOFF_S * (attempt + 1) * 1000); continue; }
      throw new SolveError(last);
    }
    throw new SolveError(`API ответил ${r.status}`);
  }
  throw new SolveError(`API недоступен: ${last}`);
}
