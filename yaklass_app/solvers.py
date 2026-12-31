"""Решатель приложения: свой OpenAI-совместимый API, запросы к модели идут прямо с этого ПК."""
from __future__ import annotations

from collections.abc import Callable

from yaklass_bot.config import Config
from yaklass_bot.models import Task
from yaklass_bot.pipeline import solve as pipeline_solve
from yaklass_bot.solver.api import ApiProvider
from yaklass_bot.solver.audio import AudioConf, AudioHelper
from yaklass_bot.solver.base import Answer

from .settings import AppSettings

Log = Callable[[str], None]


class LocalSolver:
    """Свой API: ключ и запросы остаются на этом ПК."""

    def __init__(self, s: AppSettings, api_key: str, stt_key: str = ""):
        a = dict(s.own_api)
        a["api_key"], a["api_key_env"] = api_key, ""
        self.provider = ApiProvider(a)
        stt_url = str(a.get("stt_base_url", "") or "").strip().rstrip("/")
        # ключ отправляем только своему адресу: без адреса STT — ключ API на адрес API; с адресом — ключ STT
        # (ключ API — лишь если адрес STT совпадает с адресом API)
        if not stt_url:
            key = api_key
        else:
            key = stt_key or (api_key if stt_url == str(a["base_url"]).rstrip("/") else "")
        self.audio = AudioHelper(AudioConf(
            mode=str(a.get("audio_mode", "transcribe")), base_url=stt_url or a["base_url"],
            model=str(a.get("stt_model", "") or "whisper-1"), api_key=key))
        self.cfg = Config()
        self.cfg.searxng_url = s.searxng_url.rstrip("/")
        self.cfg.search_mode = s.search_mode

    def solve(self, task: Task, log: Log = lambda m: None) -> Answer:
        return pipeline_solve(self.cfg, self.provider, task, log=log, audio=self.audio)


def make_solver(s: AppSettings, own_api_key: str, own_stt_key: str = "") -> LocalSolver:
    return LocalSolver(s, own_api_key, own_stt_key)
