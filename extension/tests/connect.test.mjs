import assert from "node:assert/strict";
import { test } from "node:test";
import { DEFAULTS, validateConfig } from "../src/connect.js";

test("валидация настроек API", () => {
  assert.equal(validateConfig({ apiBase: "https://api.example.com/v1", apiKey: "sk-x", apiModel: "m" }), null);
  assert.match(validateConfig({ apiBase: "", apiKey: "k", apiModel: "m" }), /адрес/i);
  assert.match(validateConfig({ apiBase: "ftp://x", apiKey: "k", apiModel: "m" }), /адрес/i);
  assert.match(validateConfig({ apiBase: "https://x", apiKey: "", apiModel: "m" }), /ключ/i);
  assert.match(validateConfig({ apiBase: "https://x", apiKey: "k", apiModel: "" }), /модель/i);
});

test("значения по умолчанию", () => {
  assert.ok(DEFAULTS.apiBase && DEFAULTS.apiModel);
  assert.equal(DEFAULTS.apiKey, "");
});
