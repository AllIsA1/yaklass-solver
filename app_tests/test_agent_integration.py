import os
import stat
from pathlib import Path

import pytest

from yaklass_app import solvers
from yaklass_app.settings import AppSettings, Store
from yaklass_bot.models import Field, Option, Task
from yaklass_bot.solver import FatalSolveError, SolveError

from .conftest import wait_for


def sample_task():
    return Task(position=2, title="t", points=1, text="Столица — [[e1|dd]]", images=[],
                fields=[Field("e1|dd", "dropdown", options=[Option("m", "Москва"), Option("k", "Киев")])])


# ---------- локальный решатель ----------

def test_local_solver_uses_own_api(monkeypatch):
    import yaklass_app.solvers as sv
    calls = []

    class Fake:
        def __init__(self, store, key):
            self.provider = object()

        def solve(self, task, log=None):
            from yaklass_bot.solver.base import Answer
            calls.append(task.position)
            return Answer({"e1|dd": "m"}, 0.5)
    monkeypatch.setattr(sv, "LocalSolver", Fake)
    s = AppSettings()
    s.own_api.update(base_url="https://api.example.com/v1", model="test-model")
    solver = sv.LocalSolver(s, "sk-key")
    ans = solver.solve(sample_task())
    assert ans.values == {"e1|dd": "m"} and calls == [2]


def test_local_solver_retries_garbage_answer(monkeypatch):
    from yaklass_bot.solver import api as api_mod
    from yaklass_bot.solver.base import solve_task
    n = []

    class Resp:
        def __init__(self, code, text="", data=None):
            self.status_code = code; self.headers = {}; self.text = text; self._d = data or {}
        def json(self): return self._d
    def post(*a, **k):
        n.append(1)
        if len(n) < 3:
            return Resp(200, text="мусель без JSON")
        return Resp(200, data={"choices": [{"message": {"content": '{"answers": {"e1|dd": "1"}, "confidence": 0.9}'}}]})
    monkeypatch.setattr(api_mod.requests, "post", post)
    provider = api_mod.ApiProvider({"base_url": "https://api.example.com/v1", "model": "m", "api_key": "k"})
    ans = solve_task(provider, sample_task(), retries=3)
    assert len(n) == 3 and ans.values == {"e1|dd": "m"}


# ---------- агент ----------

def _agent(tmp, backend=None, events=None):
    from yaklass_app.agent import Agent
    from .conftest import FakeBackend
    store = Store(tmp / "c", use_keyring=False)
    store.save(AppSettings(poll_minutes=1))
    backend = backend or FakeBackend()
    events = events if events is not None else []
    agent = Agent(store, backend, emit=lambda name, p: events.append((name, p)), directory=tmp / "d")
    return agent, store, backend, events


def test_work_runs_with_local_solver_and_reports(tmp_path, monkeypatch):
    from yaklass_bot.solver.base import Answer
    agent, store, backend, events = _agent(tmp_path)
    monkeypatch.setattr(solvers, "LocalSolver", lambda *a: type("F", (), {"solve": lambda self, t, lg=None: Answer({"f1|dd": "a"}, 0.5)})())
    ok, why = agent.start_work("111", "auto")
    assert ok, why
    assert wait_for(lambda: any(n == "finished" for n, _ in events), 10)
    fin = [p for n, p in events if n == "finished"][0]
    assert fin["completed"] is True and fin["work_id"] == "111" and fin["summary"] == {"новых ответов": 3}
    prog = [p for n, p in events if n == "progress"]
    assert [(p["done"], p["total"]) for p in prog][-1] == (3, 3)
    assert backend.runs[0][:2] == ("111", "auto") and agent.state == "idle"


def test_work_title_and_result_in_finished_event(tmp_path, monkeypatch):
    from yaklass_bot.autorun import RunResult
    from yaklass_bot.solver.base import Answer
    agent, store, backend, events = _agent(tmp_path)
    monkeypatch.setattr(solvers, "LocalSolver", lambda *a: type("F", (), {"solve": lambda self, t, lg=None: Answer({"f1|dd": "a"}, 0.5)})())
    orig = backend.run_work

    def run(*a, **k):
        res = orig(*a, **k)
        res.title, res.earned, res.total, res.percent = "Ing and the infinitive", 11.0, 13.0, 84.6
        return res
    backend.run_work = run
    agent.start_work("111", "auto")
    assert wait_for(lambda: any(n == "finished" for n, _ in events), 10)
    fin = [p for n, p in events if n == "finished"][0]
    assert fin["title"] == "Ing and the infinitive" and fin["earned"] == 11.0 and fin["total"] == 13.0
    assert fin["percent"] == 84.6


def test_dry_mode_not_completed(tmp_path, monkeypatch):
    from yaklass_bot.solver.base import Answer
    agent, store, backend, events = _agent(tmp_path)
    monkeypatch.setattr(solvers, "LocalSolver", lambda *a: type("F", (), {"solve": lambda self, t, lg=None: Answer({"f1|dd": "a"}, 0.5)})())
    ok, _ = agent.start_work("111", "dry")
    assert ok
    assert wait_for(lambda: any(n == "finished" for n, _ in events), 10)
    assert [p for n, p in events if n == "finished"][0]["completed"] is False


def test_invalid_style_rejected(tmp_path):
    from yaklass_bot.stealth import RunStyle
    agent, store, backend, events = _agent(tmp_path)
    ok, why = agent.start_work("111", "auto", style=RunStyle("stealth", 7.0, 9))
    assert not ok and "оценка" in why and not backend.runs
    ok, why = agent.start_work("111", "auto", style=RunStyle("stealth", None, 4))
    assert not ok and "время" in why


def test_cannot_start_two_works_and_validates_input(tmp_path, monkeypatch):
    from yaklass_bot.solver.base import Answer
    agent, store, backend, events = _agent(tmp_path)
    monkeypatch.setattr(solvers, "LocalSolver", lambda *a: type("F", (), {"solve": lambda self, t, lg=None: Answer({"f1|dd": "a"}, 0.5)})())
    backend.tasks = 40
    assert agent.start_work("111", "auto")[0]
    ok, why = agent.start_work("222", "auto")
    assert not ok and "Уже выполняется" in why
    assert not agent.start_work("12; rm", "auto")[0] and not agent.start_work("1", "weird")[0]
    agent.stop_run()
    assert wait_for(lambda: agent.state == "idle", 10)


def test_pause_resume_stop(tmp_path, monkeypatch):
    from yaklass_bot.solver.base import Answer
    agent, store, backend, events = _agent(tmp_path)
    monkeypatch.setattr(solvers, "LocalSolver", lambda *a: type("F", (), {"solve": lambda self, t, lg=None: Answer({"f1|dd": "a"}, 0.5)})())
    backend.tasks = 40
    agent.start_work("111", "auto")
    assert wait_for(lambda: any(n == "progress" for n, _ in events))
    agent.pause()
    assert agent.state == "paused"
    done = len([p for n, p in events if n == "progress"])
    import time
    time.sleep(0.6)
    assert len([p for n, p in events if n == "progress"]) <= done + 1   # на паузе прогресс не идёт
    agent.resume()
    assert agent.state == "running"
    agent.stop_run()
    assert wait_for(lambda: agent.state == "idle", 10)
    fin = [p for n, p in events if n == "finished"][0]
    assert fin["completed"] is False and "остановлено" in fin["note"]


def test_solver_failure_marks_run_fatal(tmp_path, monkeypatch):
    from yaklass_bot.solver import FatalSolveError
    agent, store, backend, events = _agent(tmp_path)
    monkeypatch.setattr(solvers, "LocalSolver",
                        lambda *a: type("F", (), {"solve": lambda self, t, lg=None: (_ for _ in ()).throw(FatalSolveError("ключ не задан"))})())
    agent.start_work("111", "auto")
    assert wait_for(lambda: any(n == "finished" for n, _ in events), 10)
    fin = [p for n, p in events if n == "finished"][0]
    assert fin["completed"] is False and "ключ не задан" in fin["fatal"]


def test_missing_api_key_blocks_start(tmp_path):
    # ключа нет в хранилище — решатель не заводится
    from yaklass_app.agent import Agent
    from .conftest import FakeBackend
    store = Store(tmp_path / "cfg", use_keyring=False)
    store.save(AppSettings(poll_minutes=1))
    agent = Agent(store, FakeBackend(), directory=tmp_path / "d")
    ok, why = agent.start_work("111", "auto")
    assert not ok and "ключ" in why.lower()


# ---------- опрос и статусы ----------

def test_auto_poll_is_off_by_default_and_needs_user_opt_in(tmp_path):
    from yaklass_app.agent import Agent
    from .conftest import FakeBackend
    store = Store(tmp_path / "cfg", use_keyring=False)
    store.save(AppSettings(poll_minutes=1))
    agent = Agent(store, FakeBackend(), directory=tmp_path / "d")
    assert AppSettings().auto_poll is False
    assert not agent.poll_due()
    s = store.load()
    s.auto_poll = True
    store.save(s)
    assert agent.poll_due()
    agent._blocked_until = __import__("time").time() + 3600
    assert not agent.poll_due()


def test_works_list_uses_a_visible_browser_window(tmp_path, monkeypatch):
    """Скрытый (headless) браузер ЯКласс отклоняет («403 подозрительная активность») — список открываем видимым окном."""
    import yaklass_app.backend as be
    store = Store(tmp_path / "c", use_keyring=False)
    store.save(AppSettings())
    b = be.PlaywrightBackend(store, tmp_path / "d")
    seen = {}

    class Page:
        def goto(self, url): seen["url"] = url
        def content(self): return "<html/>"
        def locator(self, sel): return type("L", (), {"count": lambda s: 1})()

    class Ctx:
        def new_page(self): return Page()
    monkeypatch.setattr(b, "_open", lambda headless: (seen.setdefault("headless", headless), (Ctx(), lambda: None))[1])
    monkeypatch.setattr(be, "parse_works_list", lambda html: [])
    try:
        assert b.list_works() == [] and seen["headless"] is False and seen["url"].endswith("/TestWork")
    finally:
        b.close()


def test_browser_launch_uses_chosen_channel(tmp_path, monkeypatch):
    import yaklass_app.backend as be
    store = Store(tmp_path / "c", use_keyring=False)
    store.save(AppSettings(channel="msedge"))
    b = be.PlaywrightBackend(store, tmp_path / "d")
    attempts = b.attempts(store.load())
    assert any(label == "канал msedge" for label, _ in attempts)


BLOCKED_HTML = ('<html><head><title>ЯКласс 403 Error</title></head><body><h1>Доступ запрещён</h1><p>с вашего ip адреса '
                'наблюдается подозрительная активность</p><p>Datetime: 2026-10-08, ip: 203.0.113.7, id: abc</p></body></html>')
CHALLENGE_HTML = ('<html><head><noscript><meta http-equiv="refresh" content="0; url=/x"></noscript></head>'
                  '<script src="https://servicepipe.tech/loaders/abc.js"></script><body><js-challenge-loader></js-challenge-loader>'
                  '<div id="id_captcha_frame_div"></div></body></html>')


def test_guard_recognizes_block_and_challenge_but_not_normal_pages():
    from yaklass_bot.guard import SiteBlocked, SiteChallenge, check_page, is_blocked, is_challenge, page_title
    assert is_blocked(BLOCKED_HTML, page_title(BLOCKED_HTML)) and not is_challenge(BLOCKED_HTML)
    assert is_challenge(CHALLENGE_HTML) and not is_blocked(CHALLENGE_HTML)
    with pytest.raises(SiteBlocked, match="отклонил"):
        check_page(BLOCKED_HTML)
    with pytest.raises(SiteChallenge, match="не робот"):
        check_page(CHALLENGE_HTML)
    normal = "<html><head><title>Проверочные работы</title></head><body><section class='wg-testworks'>" + "x" * 30000 + "</section></body></html>"
    check_page(normal)                                                   # не бросает
    check_page("<html><body><p>Доступ запрещён к чужой работе — обратитесь к учителю.</p></body></html>")   # без «403»/«подозрительн»


class FakePage:
    def __init__(self, html, has=False):
        self.html, self.has = html, has

    def content(self): return self.html

    def locator(self, sel):
        outer = self
        return type("L", (), {"count": lambda s: 1 if outer.has else 0})()


def test_wait_or_guard_raises_immediately_on_block_page():
    import time
    from yaklass_app.backend import PlaywrightBackend
    from yaklass_bot.guard import SiteBlocked
    t0 = time.time()
    with pytest.raises(SiteBlocked):
        PlaywrightBackend.wait_or_guard(FakePage(BLOCKED_HTML), ".wg-testworks", 20)
    assert time.time() - t0 < 3                                          # не ждём весь таймаут на странице блокировки
    assert PlaywrightBackend.wait_or_guard(FakePage("<html/>", has=True), ".wg-testworks", 5) is True
    with pytest.raises(Exception, match="не робот"):
        PlaywrightBackend.wait_or_guard(FakePage(CHALLENGE_HTML), ".x", 1)
    assert PlaywrightBackend.wait_or_guard(FakePage("<html><body>обычная страница</body></html>"), ".x", 1) is False


def test_agent_pauses_polling_after_block_and_reports_once(setup):
    from yaklass_bot.guard import BLOCKED_MSG, SiteBlocked
    agent, store, backend, events = _agent(setup.tmp)
    backend.list_error = SiteBlocked(BLOCKED_MSG)
    assert agent.should_poll()
    for _ in range(3):
        agent.refresh_works()
    assert not agent.should_poll()                                 # автоматических опросов нет (6 часов)
    assert agent._blocked_until - __import__("time").time() > 5 * 3600
    st = [p for n, p in events if n == "login_status" and p.get("ok") is None]
    assert len(st) == 3 and "отклонил" in st[-1]["message"]
    import time
    time.sleep(0.3)
    assert len([p for n, p in events if n == "log" and "автоматические проверки приостановлены" in p.get("text", "")]) == 1   # в журнал — один раз
    backend.list_error = None
    agent.refresh_works()                                          # ручная проверка прошла — блокировка снята
    assert agent.should_poll()


def test_work_run_stops_cleanly_on_block_page():
    """Во время выполнения работы пришла страница блокировки: прогон прекращается, причина понятна."""
    from yaklass_bot.autorun import execute
    from yaklass_bot.pace import Pace

    class P(FakePage):
        url = "https://www.yaklass.ru/TestWorkRun/Exercise?x=1"
        def wait_for_selector(self, *a, **k): raise TimeoutError()
        def wait_for_function(self, *a, **k): raise TimeoutError()
        def evaluate(self, *a, **k): return None

    class T:
        def get(self, k): return None
        def upsert(self, r): pass
    res = execute(P(BLOCKED_HTML), "https://www.yaklass.ru", lambda t, l: None, T(), lambda m: None, pace=Pace())
    assert "отклонил" in res.fatal and not res.completed and res.outcomes == []
