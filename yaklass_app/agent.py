"""Агент: следит за новыми работами ЯКласса, выполняет работы по команде пользователя из приложения.
Не зависит от GUI: события уходят через emit(name, payload)."""
from __future__ import annotations

import logging
import random
import threading
import time
from collections.abc import Callable
from datetime import datetime

from yaklass_bot.autorun import STATUS_NAMES
from yaklass_bot.guard import SiteBlocked, SiteChallenge
from yaklass_bot.control import RunControl
from yaklass_bot.solver import FatalSolveError, SolveError
from yaklass_bot.stealth import RunStyle, fast_pace, stealth_pace
from yaklass_bot.storage import works_table

from . import __version__, solvers, updater
from .backend import Backend, BackendError, NotLoggedIn, friendly_error
from .history import History
from .settings import Store, data_dir

Emit = Callable[[str, dict], None]
BLOCK_PAUSE_S = 6 * 3600           # пауза автоматических опросов после блокировки IP


def _fmt_deadline(ms: int | None) -> str:
    return datetime.fromtimestamp(ms / 1000).strftime("%d.%m %H:%M") if ms else ""


class Agent:
    def __init__(self, store: Store, backend: Backend, emit: Emit | None = None, directory=None):
        self.store, self.backend = store, backend
        self._emit = emit or (lambda name, payload: None)
        self.dir = directory or data_dir()
        self.state = "idle"                    # idle | running | paused
        self.current_work: str | None = None
        self.min_interval = 0
        self.works: list[dict] = []
        self.login_ok: bool | None = None      # None — ещё не проверяли
        self._control: RunControl | None = None
        self._works_lock = threading.Lock()
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._threads: list[threading.Thread] = []
        self._last_logged = ""
        self.update_api = updater.API          # адрес API релизов (в тестах подменяется)
        self.update_plan = updater.detect_plan()   # как это приложение можно обновить (AppImage / exe / только вручную)
        self.release = None                    # последний найденный более новый релиз
        self.history = History(self.dir)       # история запусков (history.json)
        self.update_ready = False              # файл обновления уже скачан и проверен
        self._prefetch_thread: threading.Thread | None = None
        self.restart_fn = updater.restart      # в тестах подменяется
        self._blocked_until = 0.0              # сайт отклонил запросы: до этого времени автоматических опросов нет
        self._block_reported = False
        self._model_test_stop: threading.Event | None = None     # идёт тест модели (см. modeltest.py)

    # ------------------------------------------------------------ служебное
    def emit(self, name: str, **payload) -> None:
        self._emit(name, payload)

    def log(self, text: str) -> None:
        """В журнал; одинаковое подряд идущее сообщение (например, ошибка при каждом опросе) — один раз."""
        if text == self._last_logged:
            return
        self._last_logged = text
        logging.getLogger("yaklass").info(text.replace("\n", " | "))
        self.emit("log", text=text)

    def work_title(self, work_id: str | None) -> str:
        """Название работы из списка работ (его мы уже знаем — без запросов к сайту)."""
        if not work_id:
            return ""
        try:
            row = works_table(self.dir).get(str(work_id))
        except Exception:  # noqa: BLE001
            row = None
        return (row or {}).get("title", "") or ""

    def _set_state(self, state: str, work: str | None = None) -> None:
        self.state, self.current_work = state, work if state != "idle" else None
        title = self.work_title(self.current_work)
        self.emit("state", state=self.state, work_id=self.current_work, title=title)

    # ------------------------------------------------------------ жизненный цикл
    def start(self) -> None:
        for target in (self._poll_loop, self._update_loop):
            t = threading.Thread(target=target, daemon=True, name=target.__name__)
            t.start()
            self._threads.append(t)

    def shutdown(self) -> None:
        self._stop.set()
        self._wake.set()
        if self._control:
            self._control.stop()
        for t in self._threads:
            t.join(timeout=5)
        self.backend.close()

    # ------------------------------------------------------------ опрос новых работ
    def refresh_works(self) -> list[dict]:
        with self._works_lock:
            try:
                works = self.backend.list_works()
            except NotLoggedIn as e:
                self.login_ok = False
                msg = str(e) or "Не выполнен вход в ЯКласс"
                self.emit("login_required", message=msg)       # GUI показывает при каждой проверке, не только в первый раз
                self.log(msg)
                return []
            except (SiteBlocked, SiteChallenge) as e:
                msg = str(e)
                if isinstance(e, SiteBlocked):
                    self._blocked_until = time.time() + BLOCK_PAUSE_S      # не заходим на сайт автоматически, пока он отклоняет запросы
                    if not self._block_reported:
                        self._block_reported = True
                        self.log("ЯКласс отклонил запросы приложения (403): автоматические проверки приостановлены")
                self.log(f"ЯКласс: {msg}")
                self.emit("login_status", ok=None, message=msg)
                return []
            except Exception as e:  # noqa: BLE001 — нет браузера, куки не читаются, сайт недоступен...
                msg = str(e) if isinstance(e, BackendError) else friendly_error(e)
                self.log(f"Не удалось получить список работ: {msg}")
                self.emit("login_status", ok=None, message=msg)
                return []
            self.login_ok = True
            self._blocked_until, self._block_reported = 0.0, False
            self._last_logged = ""            # успех закрывает серию ошибок: такая же ошибка потом — снова в журнал
            self.emit("login_status", ok=True, message="")
            items = [{"id": w.work_id, "subject": w.subject, "title": w.title, "deadline": _fmt_deadline(w.deadline_utc_ms)}
                     for w in works]
            table = works_table(self.dir)
            known = {r["work_id"] for r in table.read()}
            new = [i for i in items if i["id"] not in known]
            for i in new:
                table.upsert({"work_id": i["id"], "subject": i["subject"], "title": i["title"], "status": "new",
                              "first_seen": datetime.now().isoformat(timespec="seconds")})
            self.works = items
            self.emit("works", works=items, new_ids=[i["id"] for i in new])
            return items

    def should_poll(self) -> bool:
        """Можно ли сейчас заходить на сайт автоматически: приложение простаивает и сайт не отклонял запросы недавно."""
        return self.state == "idle" and time.time() >= self._blocked_until

    def poll_due(self) -> bool:
        """Автоматический опрос включён пользователем и сейчас допустим."""
        return self.store.load().auto_poll and self.should_poll()

    def _poll_loop(self) -> None:
        delay = 90.0                          # не сразу при запуске: лишний автоматический заход на сайт ни к чему
        while not self._stop.wait(delay):
            base = max(300.0, self.store.load().poll_minutes * 60.0)
            delay = base * random.uniform(0.8, 1.25)       # без строгой периодичности
            if self.poll_due():
                self.refresh_works()

    # ------------------------------------------------------------ новые версии (только уведомление)
    def check_updates(self, manual: bool = False) -> None:
        """Проверка GitHub Releases. Ничего не скачивает: сообщает о версии, ссылку открывает пользователь.
        Автоматическая проверка молчит об ошибках (приватный репозиторий, нет сети); ручная — отвечает всегда."""
        s = self.store.load()
        try:
            rel, newer = updater.check(s.update_repo, updater.update_token(), api=self.update_api)
        except updater.UpdateError as e:
            if manual:
                self.emit("update_status", ok=False, message=str(e))
            return
        if newer:
            self.release = rel
            can = self.update_plan.mode != "none" and updater.pick_asset(rel, self.update_plan.mode) is not None
            ready = can and updater.is_staged(rel, self.update_plan, self.dir / "updates")
            self.update_ready = ready
            fetch = bool(can and not ready and s.auto_download_updates)
            self.emit("update_available", version=rel.version, current=__version__, notes=rel.notes, url=rel.url,
                      can_install=can, ready=ready, prefetch=fetch)
            if fetch:
                self._start_prefetch(rel)
        elif manual:
            self.emit("update_status", ok=True, message=f"У вас последняя версия ({__version__}).")

    def _start_prefetch(self, rel) -> None:
        """Скачивание обновления в фоне (когда нет выполнения работы, чтобы не занимать канал). Ставится по кнопке."""
        t = self._prefetch_thread
        if t is not None and t.is_alive():
            return

        def job():
            try:
                while self.state != "idle":                       # не мешаем выполняющейся работе
                    if self._stop.wait(20):
                        return
                updater.prefetch(rel, self.update_plan, self.dir / "updates", updater.update_token(),
                                 progress=lambda done, total: self.emit("update_progress", done=done, total=total,
                                                                         background=True))
                self.update_ready = True
                self.emit("update_ready", version=rel.version)
                self.log(f"Обновление {rel.version} скачано и проверено — установится по кнопке «Обновить»")
            except updater.UpdateError as e:
                self.log(f"Не удалось скачать обновление в фоне: {e}")
            except Exception as e:  # noqa: BLE001
                self.log(f"Не удалось скачать обновление в фоне: {e.__class__.__name__}")

        self._prefetch_thread = threading.Thread(target=job, daemon=True, name="update-prefetch")
        self._prefetch_thread.start()

    def install_update(self) -> None:
        """Заменить файл приложения (если обновление не скачано заранее — сначала скачать), закрыть всё и
        перезапуститься. Бросает UpdateError с понятной причиной."""
        if self.state != "idle":
            raise updater.UpdateError("Идёт выполнение работы: обновитесь после её окончания.")
        if self.release is None:
            raise updater.UpdateError("Сначала проверьте обновления.")
        t = self._prefetch_thread
        if t is not None and t.is_alive():
            t.join(timeout=600)                                   # докачиваем уже идущую загрузку, а не начинаем вторую
        plan = self.update_plan
        updater.install(self.release, plan, self.dir / "updates", updater.update_token(),
                        progress=lambda done, total: self.emit("update_progress", done=done, total=total))
        self.log(f"Установлена версия {self.release.version}, перезапускаюсь…")
        self.shutdown()                        # закрыть связь, потоки и браузер до замены процесса
        self.restart_fn(plan.target, plan.mode)

    def _update_loop(self) -> None:
        delay = 20.0                          # через 20 с после запуска и далее раз в 12 часов
        while not self._stop.wait(delay):
            delay = 12 * 3600.0
            if self.store.load().check_updates:
                self.check_updates()

    def start_work(self, work_id: str, mode: str = "auto", style: RunStyle | None = None) -> tuple[bool, str]:
        s = self.store.load()
        if not work_id.isdigit():
            return False, "Некорректный номер работы"
        if mode not in ("auto", "dry"):
            return False, "Некорректный режим"
        style = style or RunStyle()
        if (why := style.problems()):
            return False, f"Некорректный режим выполнения: {why}"
        if self.state != "idle":
            return False, "Уже выполняется другая работа"
        try:
            solver = solvers.make_solver(s, self.store.own_api_key, self.store.own_stt_key)
        except (FatalSolveError, SolveError) as e:
            return False, str(e)
        except Exception as e:  # noqa: BLE001
            return False, f"Не удалось подготовить решатель: {e}"
        self._control = RunControl()
        self._set_state("running", work_id)
        threading.Thread(target=self._run_work, args=(work_id, mode, solver, self._control, style), daemon=True,
                         name="run-work").start()
        return True, ""

    def _run_work(self, work_id: str, mode: str, solver, control: RunControl, style: RunStyle | None = None) -> None:
        s = self.store.load()
        style = style or RunStyle()
        base = fast_pace() if style.kind == "fast" else (
            stealth_pace(s.pace_obj()) if style.stealth and mode == "auto" else s.pace_obj())
        pace = base.with_min_between(self.min_interval)
        if style.kind != "normal":
            self.log(f"Режим выполнения: {style.label()}")

        def on_progress(done: int, total: int, note: str) -> None:
            self.emit("progress", work_id=work_id, done=done, total=total, note=note)

        started = time.time()
        base_entry = {"work_id": work_id, "title": self.work_title(work_id), "mode": mode,
                      "style": style.kind, "style_label": style.label() if mode == "auto" else "без отправки"}
        # номер попытки по истории запусков этой работы (ЯКласс его не показывает)
        attempt_no = sum(1 for h in self.history.items() if h.get("work_id") == work_id) + 1

        try:
            res = self.backend.run_work(work_id, mode, lambda task, lg: solver.solve(task, lg), pace, control,
                                        self.log, on_progress, style=style, attempt_no=attempt_no)
            summary = {STATUS_NAMES.get(k, k): v for k, v in res.summary().items()}
            title = res.title or self.work_title(work_id)
            payload = {"work_id": work_id, "mode": mode, "title": title, "completed": res.completed, "summary": summary,
                       "note": res.note, "stopped": res.stopped, "fatal": res.fatal, "est_percent": res.est_percent,
                       "earned": res.earned, "total": res.total, "percent": res.percent}
            self.emit("finished", **payload)
            self._record_history({**base_entry, "title": title, "elapsed_s": int(time.time() - started),
                                  "completed": bool(res.completed), "stopped": bool(res.stopped), "fatal": res.fatal,
                                  "percent": res.percent, "earned": res.earned, "total": res.total,
                                  "est_percent": res.est_percent, "summary": summary, "note": res.note,
                                  "problems": [{"position": o.position, "status": STATUS_NAMES.get(o.status, o.status),
                                                "note": o.note[:200]} for o in res.pending][:20]})
        except Exception as e:  # noqa: BLE001
            self.log(f"Ошибка выполнения: {e}")
            self._record_history({**base_entry, "elapsed_s": int(time.time() - started), "completed": False,
                                  "stopped": False, "fatal": "", "percent": None, "earned": None, "total": None,
                                  "summary": {}, "note": f"Ошибка: {e}"[:300], "problems": []})
            self.emit("error", message=str(e))
        finally:
            self._control = None
            self._set_state("idle")

    # ------------------------------------------------------------ тест модели
    @property
    def model_test_running(self) -> bool:
        return self._model_test_stop is not None

    def start_model_test(self) -> tuple[bool, str]:
        """Тест модели по всем предметам: запросы к вашей модели идут с этого ПК."""
        s = self.store.load()
        model = str(s.own_api.get("model") or "")
        if not model:
            return False, "Укажите модель в настройках (Настройки → Свой API → Модель)"
        if self.model_test_running:
            return False, "Тест уже идёт"
        try:
            solver = solvers.make_solver(s, self.store.own_api_key, self.store.own_stt_key)
        except Exception as e:  # noqa: BLE001
            return False, f"Не удалось подготовить решатель: {e}"
        stop = threading.Event()
        self._model_test_stop = stop
        threading.Thread(target=self._run_model_test, args=(solver, model, stop), daemon=True,
                         name="model-test").start()
        return True, ""

    def stop_model_test(self) -> None:
        if self._model_test_stop is not None:
            self._model_test_stop.set()

    def _run_model_test(self, solver, model: str, stop: threading.Event) -> None:
        from . import modeltest
        self.log(f"Тест модели {model or ''}: {len(modeltest.ITEMS)} заданий по {len(modeltest.SUBJECTS)} предметам")
        self.emit("model_test_started", total=len(modeltest.ITEMS), model=model)

        def on_item(done: int, total: int, r) -> None:
            mark = "✓" if r.correct else "✗"
            self.log(f"  {mark} {r.subject} ({modeltest.LEVELS[r.level]}): ответ «{r.answer}», верно «{r.expected}»"
                     + (f", уверенность {r.confidence:.2f}" if r.confidence is not None else "")
                     + (f" — ошибка: {r.error}" if r.error else ""))
            self.emit("model_test_item", done=done, total=total, item=modeltest.asdict(r))

        try:
            rep = modeltest.run(lambda task, lg: solver.solve(task, lg), model=model, stop=stop, on_item=on_item)
            try:
                modeltest.save(rep, self.dir)
            except OSError:
                pass
            self.log(f"Тест модели: верно {rep.correct} из {len(rep.items)} ({rep.percent:.0f}%)"
                     + (" — остановлен" if rep.stopped else ""))
            self.emit("model_test_done", report=rep.to_dict())
        except Exception as e:  # noqa: BLE001 — нет ключа, баланс, недоступен API
            self.log(f"Тест модели прерван: {e}")
            self.emit("model_test_done", report=None, error=str(e))
        finally:
            self._model_test_stop = None

    def last_model_test(self):
        from . import modeltest
        return modeltest.load(self.dir)

    def _record_history(self, entry: dict) -> None:
        try:
            self.history.add(entry)
            self.emit("history")
        except Exception as e:  # noqa: BLE001 — история не должна ломать выполнение работы
            logging.getLogger("yaklass").warning("не удалось записать историю: %s", e)

    def pause(self) -> None:
        if self._control and self.state == "running":
            self._control.pause()
            self._set_state("paused", self.current_work)

    def resume(self) -> None:
        if self._control and self.state == "paused":
            self._control.resume()
            self._set_state("running", self.current_work)

    def stop_run(self) -> None:
        if self._control:
            self._control.stop()

    # ------------------------------------------------------------ действия GUI
    def check_login(self) -> None:
        """Проверить вход в ЯКласс (режим «куки браузера»: окно входа не нужно)."""
        def job():
            self.emit("login_status", ok=None, checking=True, message="Проверяю вход…")
            self.refresh_works()
        threading.Thread(target=job, daemon=True, name="check-login").start()

    def login_yaklass(self) -> None:
        """Профиль приложения: открыть окно для входа. Режим кук: просто проверить вход."""
        if self.store.load().browser_mode == "cookies":
            return self.check_login()

        def job():
            try:
                self.emit("login_status", ok=None, checking=True, message="Войдите в ЯКласс в открывшемся окне и закройте его")
                self.backend.login()
            except Exception as e:  # noqa: BLE001
                msg = f"Не удалось открыть окно входа: {friendly_error(e)}"
                self.log(msg)
                self.emit("login_status", ok=None, message=msg)
                return
            self.refresh_works()
        threading.Thread(target=job, daemon=True, name="login").start()
