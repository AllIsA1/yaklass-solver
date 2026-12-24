"""Автономное выполнение работы: старт -> задания с первого по последнее: решить, заполнить и ОТПРАВИТЬ
(или ПЕРЕПИСАТЬ уже данный ответ кнопкой «Сохранить») -> завершить работу.

Это единственное место, где что-то отправляется. Из консоли запускается флагом `run --auto`, из приложения —
командой пользователя. Режим `submit=False` только заполняет ответы (для проверки).
Шаг завершения написан по сэмплам страницы «Завершение работы» (форма /TestWorkRun/CompleteTest);
на живом сайте он не проверялся: если что-то не находится, работа остаётся открытой для ручного завершения.
"""
from __future__ import annotations

import json
import random
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import parse_qs, urljoin, urlparse

from .config import Config
from .control import RunControl, Stopped
from .filler import fill_task
from .guard import SiteBlocked, SiteChallenge, check_page
from .models import Task
from .pace import Pace
from .parser import (page_kind, parse_exercise, parse_nav, parse_overview, parse_preview, parse_result,
                     parse_work_title)
from .pipeline import solve
from .presence import Presence, current_call
from .presence import install as install_presence
from .runner import choose_work, handle_preview, resolve_url, wait_page_ready
from .session import DEFAULT_UA, load_cookies, to_playwright_cookies
from .solver import FatalSolveError, SolveError, make_provider
from .solver.audio import AudioUnsupported
from .solver.base import Answer
from .stealth import RunStyle, Stealth, corrupt
from .useragent import build_user_agent
from .storage import tasks_table

NEW_BTN = "#submitAnswerBtn"          # «Ответить» — на задание ещё нет ответа
REWRITE_BTN = "#correctAnswerBtn"     # «Сохранить» — ответ уже дан, переписываем (активна, только если ответ изменён)
SUBMIT_BTN = f"{NEW_BTN}, {REWRITE_BTN}"
COMPLETE_BTN = ('form[action*="/TestWorkRun/CompleteTest"] button[type=submit], '
                'form[action*="/TestWorkRun/CompleteTest"] input[type=submit]')
READ_RX = re.compile(r"^\s*(прочитан|я прочитал|ознакомил)", re.I)   # кнопка на странице теории
CONFIRM_RX = re.compile(r"^\s*(да|заверш|подтверд|ок\b|ok\b|сдать)", re.I)
MIN_SECONDS_LEFT = 45         # меньше — уже не решаем, сразу к завершению
SUBMIT_WAIT_S = 12

SolveFn = Callable[[Task, Callable[[str], None]], Answer]       # (задание, log) -> ответ
Log = Callable[[str], None]


@dataclass
class Outcome:
    position: int
    title: str
    # answered | rewritten | unchanged | skipped_done | filled (без отправки) | theory | unsupported | failed | timeout
    # | left (скрытный режим: задание намеренно оставлено без ответа)
    status: str
    note: str = ""
    confidence: float | None = None


STATUS_NAMES = {"answered": "новых ответов", "rewritten": "переписано", "unchanged": "без изменений",
                "skipped_done": "пропущено", "theory": "теория", "unsupported": "без поддержки",
                "failed": "ошибки", "timeout": "не успели", "filled": "заполнено", "left": "оставлено"}
SENT = ("answered", "rewritten", "unchanged", "skipped_done")
PENDING = ("failed", "unsupported", "timeout")


@dataclass
class RunResult:
    outcomes: list[Outcome] = field(default_factory=list)
    completed: bool = False          # работа завершена на сайте
    stopped: bool = False            # остановлено пользователем
    fatal: str = ""                  # причина аварийной остановки (лимит, сервер недоступен)
    note: str = ""
    est_percent: float | None = None  # скрытный режим: ожидаемый процент выполнения (в предположении верных ответов)
    title: str = ""                  # название работы (со страницы выполнения)
    earned: float | None = None      # набрано баллов (со страницы после завершения)
    total: float | None = None       # максимум баллов
    percent: float | None = None     # реальный процент = набрано / максимум
    stealth: "Stealth | None" = None  # состояние скрытного прохода (для итогов)

    @property
    def pending(self) -> list[Outcome]:
        return [o for o in self.outcomes if o.status in PENDING]

    def summary(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for o in self.outcomes:
            out[o.status] = out.get(o.status, 0) + 1
        return out


def attempt_id(url: str, html: str = "") -> str:
    q = parse_qs(urlparse(url).query)
    found = q.get("testResultId") or q.get("twId")
    if found:
        return found[0]
    m = re.search(r"""(?:name=["']testResultId["'][^>]*value=["'](\d+)["']"""
                  r"""|value=["'](\d+)["'][^>]*name=["']testResultId["'])""", html or "")
    return m.group(1) or m.group(2) if m else "unknown"


def _pw_error():
    from playwright.sync_api import Error
    return Error


def submit_answer(page) -> tuple[bool, str, str]:
    """Нажимает «Ответить» (новый ответ) или «Сохранить» (переписывание).
    Возвращает (успех, заметка, вид: answered | rewritten | unchanged)."""
    rewrite = page.locator(REWRITE_BTN).count() > 0
    btn = page.locator(REWRITE_BTN if rewrite else NEW_BTN).first
    btn.scroll_into_view_if_needed()
    if rewrite:
        # кнопка «Сохранить» активируется страницей при изменении ответа; не активна = ответ тот же
        end = time.time() + 3
        while time.time() < end and btn.is_disabled():
            time.sleep(0.2)
        if btn.is_disabled():
            return True, "ответ совпадает с сохранённым — менять нечего", "unchanged"
    ok, note = _click_and_wait(page, btn)
    return ok, note, "rewritten" if rewrite else "answered"


def _click_and_wait(page, btn) -> tuple[bool, str]:
    """Клик и ожидание реакции страницы: переход/перезагрузка — успех, текст в #errorSummary — отказ."""
    PwError = _pw_error()
    before = page.url
    page.evaluate("window.__yk_marker = 1")
    btn.click()
    end = time.time() + SUBMIT_WAIT_S
    while time.time() < end:
        time.sleep(0.4)
        try:
            if page.url != before or page.evaluate("window.__yk_marker === undefined"):
                return True, ""
            err = page.locator("#errorSummary").inner_text().strip()
            if err:
                return False, err
        except PwError:
            return True, ""              # контекст уничтожен — страница уходит на другой адрес
    return True, "явного подтверждения отправки нет (возможно, ответ принят без перезагрузки)"


def _read_button(page, theory: bool = True):
    """Кнопка «Прочитано» (или None). Разметка не сверена с живым сайтом: ищем по подписи среди кнопок
    и ссылок; на странице, опознанной как теория, ещё и обычную кнопку отправки (отвечать там нечего)."""
    cands = [page.get_by_role("button", name=READ_RX), page.get_by_role("link", name=READ_RX)]
    if theory:
        cands.append(page.locator(NEW_BTN))
    for loc in cands:
        if _visible(loc):
            return loc.first
    return None


def mark_theory_read(page, theory: bool = True) -> tuple[bool, str]:
    """-> (нажато, заметка). Уже прочитанная теория (кнопки нет) — не ошибка."""
    btn = _read_button(page, theory)
    if btn is None:
        return False, "кнопки «Прочитано» нет — вероятно, уже отмечено"
    try:
        if btn.is_disabled():
            return False, "кнопка «Прочитано» неактивна — вероятно, уже отмечено"
    except Exception:  # noqa: BLE001
        pass
    btn.scroll_into_view_if_needed()
    ok, note = _click_and_wait(page, btn)
    return ok, ("отмечено «Прочитано»" if ok and not note else note)


def _wait_task_page(page) -> None:
    try:
        wait_page_ready(page)
    except Exception:  # noqa: BLE001
        pass


def do_task(page, solve_fn: SolveFn, table, key: str, log: Log, *, submit: bool = True,
            pace: Pace | None = None, control: RunControl | None = None,
            stealth: Stealth | None = None) -> Outcome:
    pace = pace or Pace()
    html = page.content()
    if page_kind(html) == "other":
        check_page(html)                       # блокировка IP / проверка «не робот» -> SiteBlocked/SiteChallenge
        return Outcome(0, "", "failed", f"неожиданная страница: {page.url}")
    task = parse_exercise(html)
    base = dict(position=task.position, title=task.title)
    # теория; или страница без полей с кнопкой «Прочитано» (заголовок блока мог быть не «Теория»)
    if task.is_theory or (not task.fields and _read_button(page, theory=False) is not None):
        if not submit:
            return Outcome(**base, status="theory", note="без отправки — «Прочитано» не нажато")
        if stealth:
            stealth.sleep(stealth.theory_slice(task), control)     # «читает» теорию (быстрее, чем решает задания)
        else:
            pace.wait(pace.before_submit, control)
        ok, note = mark_theory_read(page, task.is_theory)
        if not ok and "уже отмечено" not in note:
            return Outcome(**base, status="failed", note=f"не удалось отметить теорию: {note}")
        return Outcome(**base, status="theory", note=note)
    if not task.supported:
        if stealth:
            stealth.planner.observe(task)
        return Outcome(**base, status="unsupported", note="нет полей ответа")
    if task.time_left_s is not None and task.time_left_s < MIN_SECONDS_LEFT:
        return Outcome(**base, status="timeout", note=f"осталось {task.time_left_s} с")
    if page.locator(REWRITE_BTN).count():
        log("  задание уже выполнено — перезаписываю ответ")
    t0 = time.time()
    if control:
        control.checkpoint()
    plan = None
    slice_s = 0.0
    if stealth:
        slice_s = stealth.slice_for(task)
        plan = stealth.planner.decide(task, stealth.after)
        if plan.kind == "skip":
            stealth.sleep(slice_s * random.uniform(0.35, 0.6), control)    # «посмотрел» и пошёл дальше
            stealth.planner.commit(plan, None)
            return Outcome(**base, status="left", note="оставлено без ответа по плану скрытного режима")
    try:
        answer = current_call(lambda: solve_fn(task, log))     # курсор «на задании», пока модель думает
    except FatalSolveError:
        raise
    except AudioUnsupported as e:
        if stealth:
            stealth.planner.commit(plan, None)
        return Outcome(**base, status="unsupported", note=f"аудирование: {e}")
    except SolveError as e:
        if stealth:
            stealth.planner.commit(plan, None)
        return Outcome(**base, status="failed", note=f"нет ответа модели: {e}")
    wrong: set[str] = set()
    if plan is not None and plan.wrong:
        values = dict(answer.values)
        wrong = corrupt(task, values, plan.wrong, stealth.rng)
        answer = Answer(values=values, confidence=answer.confidence, raw=answer.raw, evidence=answer.evidence)
        log(f"  скрытный режим: намеренно неверно {len(wrong)} из {len(task.fields)} полей")
    if stealth:
        spare = slice_s - (time.time() - t0) - stealth.fill_estimate(task, answer.values, pace)
        stealth.sleep(max(0.0, spare) * random.uniform(0.45, 0.65), control)     # «читает условие»
    results = fill_task(page, task, answer, pace, control)
    if not all(r.ok for r in results):
        time.sleep(1.0)
        results = fill_task(page, task, answer, pace, control)         # одна повторная попытка
    bad = [r for r in results if not r.ok]
    if bad:
        if stealth:
            stealth.planner.commit(plan, None)
        return Outcome(**base, status="failed", confidence=answer.confidence,
                       note="не удалось заполнить: " + "; ".join(f"{r.field} ({r.note or 'не встало'})" for r in bad))
    if not submit:
        return Outcome(**base, status="filled", confidence=answer.confidence)
    if stealth:
        stealth.sleep(max(0.3, slice_s - (time.time() - t0)), control)
    else:
        pace.wait(pace.before_submit, control)
    ok, note, kind = submit_answer(page)
    if not ok:
        if stealth:
            stealth.planner.commit(plan, None)
        return Outcome(**base, status="failed", confidence=answer.confidence, note=f"сайт не принял ответ: {note}")
    if stealth:
        stealth.planner.commit(plan, wrong)
    table.upsert({"task_key": key, "work_id": key.split(":")[0], "position": task.position, "status": kind,
                  "answer_json": json.dumps(answer.values, ensure_ascii=False), "confidence": f"{answer.confidence:.2f}",
                  "spent_s": int(time.time() - t0)})
    return Outcome(**base, status=kind, confidence=answer.confidence, note=note)


def _visible(loc) -> bool:
    try:
        return loc.count() > 0 and loc.first.is_visible()
    except Exception:  # noqa: BLE001
        return False


FINISH_BTN = "#finishTestBtn"        # «Завершить» на странице «Список заданий»: открывает окно подтверждения
CANCEL_RX = re.compile(r"^\s*(отмен|закры|нет\b|назад|cancel|no\b|close)", re.I)
_DIALOGS = ("[role=dialog]", ".ui-dialog", ".ui-dialog-buttonpane", ".yk-dialog", ".dialog-container", ".modal",
            "#popupDialog")
_CLICKABLE = ("button", "a", "[role=button]", "input[type=button]", "input[type=submit]", ".ui-button", ".btn")
DIALOG_BUTTONS = ", ".join(f"{d} {c}" for d in _DIALOGS for c in _CLICKABLE)
FINISH_URL_RX = re.compile(r"""finishTestUrl\s*=\s*["']([^"']*/TestWorkRun/CompleteTest[^"']*)["']""")


def _press_confirm(page, wait_s: float = 8.0) -> str:
    """Ждёт окно подтверждения и нажимает в нём кнопку согласия («Завершить», «Да»...). Отказные кнопки
    («Отмена», «Закрыть») не трогает. -> подпись нажатой кнопки или ''."""
    end = time.time() + wait_s
    while time.time() < end:
        try:
            loc = page.locator(DIALOG_BUTTONS)
            for i in range(loc.count()):
                b = loc.nth(i)
                if not b.is_visible():
                    continue
                if (b.get_attribute("id") or "") == FINISH_BTN.lstrip("#"):
                    continue                             # сама кнопка «Завершить» под окном
                text = (b.inner_text() or b.get_attribute("value") or "").strip()
                if text and CONFIRM_RX.match(text) and not CANCEL_RX.match(text):
                    b.click()
                    return text
        except Exception:  # noqa: BLE001 — окно перерисовывается / страница уходит
            pass
        time.sleep(0.4)
    return ""


def _wait_left(page, before: str, timeout_s: float = 20.0) -> bool:
    """Страница ушла с «Списка заданий» (другой адрес) или кнопки завершения больше нет."""
    end = time.time() + timeout_s
    while time.time() < end:
        try:
            if page.url != before or not page.locator(FINISH_BTN).count():
                return True
        except Exception:  # noqa: BLE001 — контекст уничтожен: страница сменилась
            return True
        time.sleep(0.4)
    return False


def _complete_by_form(page, log: Log) -> bool:
    """Старая разметка: на странице есть форма CompleteTest с кнопкой отправки (иногда — ещё окно подтверждения)."""
    PwError = _pw_error()
    ctl = page.locator(COMPLETE_BTN).first
    end = time.time() + 8                                # кнопка появляется после загрузки скриптов страницы
    while not _visible(ctl) and time.time() < end:
        time.sleep(0.3)
    if not _visible(ctl):
        log("  кнопка завершения не появилась")
        return False
    page.once("dialog", lambda d: d.accept())            # на случай нативного confirm()
    before = page.url
    ctl.click()
    time.sleep(1.5)
    try:
        modal = page.locator(DIALOG_BUTTONS).filter(has_text=CONFIRM_RX)
        if _visible(modal):
            modal.first.click()
        page.wait_for_url(lambda u: u != before, timeout=20_000)
    except PwError:
        pass
    return True


def _complete_by_button(page, log: Log) -> bool:
    """Новая разметка: кнопка «Завершить» (#finishTestBtn) открывает окно «Ты уверен, что хочешь завершить…» —
    в нём нужно нажать вторую кнопку завершения."""
    handler = lambda d: d.accept()  # noqa: E731 — нативный confirm()
    page.on("dialog", handler)
    try:
        before = page.url
        btn = page.locator(FINISH_BTN).first
        btn.scroll_into_view_if_needed()
        btn.click()
        pressed = _press_confirm(page)
        if pressed:
            log(f"  подтверждение завершения: «{pressed}»")
        elif page.locator(COMPLETE_BTN).count():         # вместо окна появилась форма завершения
            return _complete_by_form(page, log)
        else:
            log("  окно подтверждения не появилось (возможно, подтверждение нативным окном браузера)")
        if _wait_left(page, before):
            return True
        log("  страница не сменилась после подтверждения — завершение не подтверждено")
        return False
    finally:
        try:
            page.remove_listener("dialog", handler)
        except Exception:  # noqa: BLE001
            pass


def _complete_by_url(page, log: Log) -> bool:
    """Запасной путь: окно подтверждения не нашлось или не сработало. Страница сама знает адрес завершения
    (Yk.exerciseJsSettings.Url.finishTestUrl) — отправляем на него ту же форму, что в старой разметке
    (POST с токеном защиты от подделки, если он есть на странице)."""
    try:
        m = FINISH_URL_RX.search(page.content())
    except Exception:  # noqa: BLE001
        return False
    if not m:
        return False
    url = urljoin(page.url, m.group(1).replace("&amp;", "&"))
    if urlparse(url).hostname != urlparse(page.url).hostname:
        return False
    log("  завершаю через адрес завершения со страницы")
    before = page.url
    try:
        page.evaluate("""(url) => {
            const f = document.createElement('form');
            f.method = 'post'; f.action = url; f.style.display = 'none';
            const t = document.querySelector('input[name=__RequestVerificationToken]');
            if (t) { const i = document.createElement('input'); i.type = 'hidden'; i.name = t.name; i.value = t.value; f.appendChild(i); }
            document.body.appendChild(f); f.submit();
        }""", url)
    except Exception:  # noqa: BLE001 — страница уже уходит
        pass
    return _wait_left(page, before)


def finish_work(page, base_url: str, log: Log, finish_anyway: bool = False, handled: set[int] | None = None,
                why: list[str] | None = None) -> bool:
    """Открывает «Список заданий» и завершает работу: через форму CompleteTest, кнопкой «Завершить» с окном
    подтверждения (вторая кнопка завершения), а если окно не сработало — через адрес завершения со страницы.
    Без ответа на все задания работа завершается только при finish_anyway. handled — позиции, с которыми проход
    уже разобрался (ответ отправлен, теория отмечена): их статус на странице не мешает завершению.
    why — сюда дописывается причина неудачи (для итогового сообщения)."""
    why = why if why is not None else []

    def fail(reason: str) -> bool:
        log(f"  {reason} — работа не завершена")
        why.append(reason)
        return False

    link = page.locator("a.test-ex-nav-v2__overview").first
    if link.count():
        page.goto(urljoin(page.url, link.get_attribute("href")))
        page.wait_for_load_state("load")
    ov = parse_overview(page.content())
    open_rows = [r for r in ov.unanswered if not handled or r.position not in handled]
    if ov.unanswered:
        log("  на странице завершения без ответа: "
            + ", ".join(f"{r.title} ({r.status or 'без статуса'})" for r in ov.unanswered))
    if ov.can_complete:
        return _complete_by_form(page, log) or fail("форма завершения не сработала")
    if not page.locator(FINISH_BTN).count():
        if _complete_by_url(page, log):
            return True
        return fail("на странице «Список заданий» нет кнопки «Завершить»")
    if open_rows and not finish_anyway:
        return fail("есть задания без ответа: " + ", ".join(str(r.position) for r in open_rows))
    if _complete_by_button(page, log):
        return True
    if _complete_by_url(page, log):
        return True
    return fail("кнопка «Завершить» нажата, но сайт не подтвердил завершение")


def read_result(page, res: "RunResult", log: Log) -> None:
    """Реальные баллы и процент — с той страницы, на которую сайт перешёл после завершения (без новых запросов).
    Если баллов на ней нет, один раз открывается «Список заданий»."""
    try:
        try:
            page.wait_for_load_state("load", timeout=15_000)
        except Exception:  # noqa: BLE001
            pass
        html = page.content()
        if not res.title:
            res.title = parse_work_title(html)
        r = parse_result(html)
        if not r.known:
            link = page.locator("a.test-ex-nav-v2__overview").first
            if link.count():
                page.goto(urljoin(page.url, link.get_attribute("href")))
                page.wait_for_load_state("load")
                r = parse_result(page.content())
        if r.known:
            res.earned, res.total, res.percent = r.earned, r.total, r.percent
            log(f"  результат: {r.earned:g} из {r.total:g} баллов — {r.percent:g}%")
        else:
            log("  результат: на странице нет итоговых баллов" + (f" (не проверено заданий: {r.pending})" if r.pending else ""))
    except Exception as e:  # noqa: BLE001 — итог не должен ломать завершённую работу
        log(f"  результат прочитать не удалось: {e}")


def _work_loop(page, solve_fn: SolveFn, table, log: Log, outcomes: list[Outcome], *, resume: bool = False,
               submit: bool = True, pace: Pace | None = None, control: RunControl | None = None,
               on_progress: Callable[[int, int, str], None] | None = None, style: RunStyle | None = None,
               max_points: float | None = None, time_limit_s: float | None = None,
               result: "RunResult | None" = None, attempt_no: int | None = None) -> list[Outcome]:
    """Добавляет результаты в `outcomes` по мере выполнения (чтобы при остановке они не терялись)."""
    pace = pace or Pace()
    _wait_task_page(page)
    html0 = page.content()
    if page_kind(html0) == "other":
        check_page(html0)                       # блокировка / проверка «не робот» -> понятная причина
        raise ValueError(f"неожиданная страница вместо задания: {page.url}")
    first = parse_exercise(html0)
    if result is not None and not result.title:
        result.title = parse_work_title(html0)
    aid = attempt_id(page.url, html0)
    if aid == "unknown":
        aid = attempt_id(first.form_action, html0)   # адрес мог не содержать id попытки — он есть в action формы или на странице
    nav = parse_nav(page.content())
    hrefs = {n.position: n.href for n in nav if n.href}
    positions = sorted(n.position for n in nav) or [first.position]
    total = len(positions)
    parts = ([f"№{attempt_no}"] if attempt_no else []) + ([f"«{result.title}»"] if result is not None and result.title else [])
    label = (" " + " ".join(parts)) if parts else ""
    log(f"\nПопытка{label}: заданий {total}; прохожу с первого по последнее (id {aid})")
    stealth = None
    if style is not None and style.stealth and submit:
        left = first.time_left_s if first.time_left_s is not None else time_limit_s
        stealth = Stealth(style, positions=total, total_points=max_points, time_left_s=left)
        log(f"Скрытный режим: {style.label().split(': ', 1)[1]}; ожидаемый результат ≈ "
            f"{stealth.planner.target_percent:.0f}%; на выполнение отведено {int(stealth.target_s // 60)} мин "
            f"{int(stealth.target_s % 60)} с")
        if stealth.time_note:
            log("  " + stealth.time_note)
        if result is not None:
            result.stealth = stealth
    for idx, pos in enumerate(positions):
        if control:
            control.checkpoint()
        key = f"{aid}:{pos}"
        prev = table.get(key)
        if resume and prev and prev["status"] in SENT:
            outcomes.append(Outcome(pos, "", "skipped_done", "уже отправлено в этой попытке (--resume)"))
            continue
        html = page.content()
        here = parse_exercise(html).position if page_kind(html) != "other" else -1
        if here != pos:
            if pos not in hrefs:
                outcomes.append(Outcome(pos, "", "failed", "нет ссылки на задание"))
                continue
            page.goto(urljoin(page.url, hrefs[pos]))
            _wait_task_page(page)
        hrefs.update({n.position: n.href for n in parse_nav(page.content()) if n.href})
        hrefs[pos] = page.url
        log(f"\n── Задание {pos}/{total} ──")
        if on_progress:                         # сразу: «Выполнение» показывает текущее задание, а не прошлое
            on_progress(idx, total, f"задание {pos} из {total}: выполняется")
        if stealth:
            stealth.begin(idx)
        o = do_task(page, solve_fn, table, key, log, submit=submit, pace=pace, control=control, stealth=stealth)
        o.position = o.position or pos
        outcomes.append(o)
        log(f"  результат: {o.status}" + (f" ({o.note})" if o.note else "")
            + (f", уверенность {o.confidence:.2f}" if o.confidence is not None else ""))
        if on_progress:
            on_progress(idx + 1, total, f"задание {pos}: {o.status}")
        if o.status == "timeout":
            break
        if idx < total - 1:
            pace.wait(pace.between_tasks, control)
    return outcomes


def execute(page, base_url: str, solve_fn: SolveFn, table, log: Log, *, resume: bool = False,
            finish_anyway: bool = False, submit: bool = True, pace: Pace | None = None,
            control: RunControl | None = None, on_progress: Callable[[int, int, str], None] | None = None,
            screenshot_dir: Path | None = None, style: RunStyle | None = None,
            max_points: float | None = None, time_limit_s: float | None = None,
            attempt_no: int | None = None) -> RunResult:
    """Проход по работе с первого задания до последнего и (при полном успехе) завершение.
    Страница `page` уже должна быть на первом/текущем задании."""
    res = RunResult()
    with Presence(page):
        return _execute(page, base_url, solve_fn, table, log, res, resume=resume, finish_anyway=finish_anyway,
                        submit=submit, pace=pace, control=control, on_progress=on_progress,
                        screenshot_dir=screenshot_dir, style=style, max_points=max_points, time_limit_s=time_limit_s,
                        attempt_no=attempt_no)


def _execute(page, base_url: str, solve_fn: SolveFn, table, log: Log, res: RunResult, *, resume: bool,
             finish_anyway: bool, submit: bool, pace: Pace | None, control: RunControl | None,
             on_progress, screenshot_dir: Path | None, style: RunStyle | None,
             max_points: float | None, time_limit_s: float | None,
             attempt_no: int | None = None) -> RunResult:
    try:
        _work_loop(page, solve_fn, table, log, res.outcomes, resume=resume, submit=submit, pace=pace,
                   control=control, on_progress=on_progress, style=style, max_points=max_points,
                   time_limit_s=time_limit_s, result=res, attempt_no=attempt_no)
        if res.stealth is not None and submit and not any(o.status == "timeout" for o in res.outcomes):
            rest = res.stealth.review_s()
            if rest >= 5:
                log(f"\nСкрытный режим: проверка ответов перед завершением — {int(rest // 60)} мин {int(rest % 60)} с")
                res.stealth.sleep(rest, control)
    except Stopped:
        res.stopped = True
        res.note = "остановлено пользователем"
        return res
    except FatalSolveError as e:
        res.fatal = str(e)
        res.note = f"остановлено: {e}"
        return res
    except (SiteBlocked, SiteChallenge, ValueError) as e:
        res.fatal = str(e)
        res.note = f"остановлено: {e}"
        return res
    if res.stealth is not None:
        res.est_percent = round(res.stealth.planner.expected_percent, 1)
    if not submit:
        res.note = "режим без отправки: ответы выставлены, но не отправлены"
        return res
    if any(o.status == "left" for o in res.outcomes):
        finish_anyway = True               # скрытный режим оставил задания без ответа намеренно
    if res.pending and not finish_anyway:
        res.note = "остались задания без ответа — работа не завершена, доделайте вручную"
        return res
    handled = {o.position for o in res.outcomes if o.status in SENT or o.status in ("theory", "left")}
    why: list[str] = []
    res.completed = finish_work(page, base_url, log, finish_anyway, handled=handled, why=why)
    if res.completed:
        read_result(page, res, log)
    if res.completed and screenshot_dir is not None:
        screenshot_dir.mkdir(parents=True, exist_ok=True)
        path = screenshot_dir / f"{attempt_id(page.url)}-finished.png"
        page.screenshot(path=str(path), full_page=True)
        res.note = f"снимок итоговой страницы: {path}"
    elif not res.completed:
        res.note = "не удалось завершить работу автоматически" + (f": {why[-1]}" if why else "")
    return res


def run_auto(cfg: Config, url: str, *, assume_yes: bool = False, finish_anyway: bool = False,
             resume: bool = False, start_delay: int = 5) -> list[Outcome]:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as e:
        raise RuntimeError("Нужен Playwright: pip install playwright && playwright install chromium") from e
    if not assume_yes:
        print("АВТОНОМНЫЙ РЕЖИМ: скрипт сам нажмёт «Начать/Продолжить», ОТПРАВИТ ответы на все задания "
              "(уже выполненные — перезапишет) и завершит работу. Исправить после этого ничего нельзя.")
        if input("Продолжить? Введите «да»: ").strip().lower() not in ("да", "yes", "y"):
            print("Отменено.")
            return []

    start = resolve_url(cfg, url)
    host = urlparse(cfg.base_url).hostname or "yaklass.ru"
    domain = ".".join(host.split(".")[-2:])
    table = tasks_table(cfg.data_dir)
    log = lambda m: print(m, flush=True)  # noqa: E731
    provider = make_provider(cfg)
    solve_fn: SolveFn = lambda task, lg: solve(cfg, provider, task, log=lg)  # noqa: E731
    result = RunResult()
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=False, channel=cfg.run.get("channel") or None)
            ctx = browser.new_context(user_agent=cfg.run.get("user_agent")
                                      or build_user_agent(cfg.browser, getattr(browser, "version", "")) or DEFAULT_UA)
            ctx.add_cookies(to_playwright_cookies(load_cookies(cfg.browser, domain, cfg.cookie_file)))
            install_presence(ctx)
            page = ctx.new_page()
            page.goto(start)
            page.wait_for_selector("#taskhtml, #test-preview, .wg-testworks", timeout=30_000)
            if page.locator(".wg-testworks").count():
                if not choose_work(page, cfg):
                    return []
                page.wait_for_selector("#taskhtml, #test-preview", timeout=30_000)
            if page.locator("#test-preview").count():
                if not handle_preview(page, parse_preview(page.content()), True, start_delay):
                    return []
                page.wait_for_selector("#taskhtml", timeout=30_000)
            result = execute(page, cfg.base_url, solve_fn, table, log, resume=resume, finish_anyway=finish_anyway,
                             screenshot_dir=cfg.data_dir / "runs")
            _report(result, log)
            if not result.completed:
                print("Окно остаётся открытым — доделайте вручную. Закройте его для выхода.")
                while not page.is_closed():
                    time.sleep(1)
            browser.close()
    except KeyboardInterrupt:
        print("\nПрервано.")
    finally:
        provider.close()
    return result.outcomes


def _report(r: RunResult, log: Log) -> None:
    s = r.summary()
    log("\nИтоги: " + ", ".join(f"{STATUS_NAMES.get(k, k)} {v}" for k, v in s.items()))
    for o in r.pending:
        log(f"  ⚠ задание {o.position}: {o.status} — {o.note}")
    log(("\nРабота завершена. " if r.completed else "\nРабота НЕ завершена. ") + r.note)
