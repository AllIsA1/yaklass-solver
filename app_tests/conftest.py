import re
import time

import pytest

from yaklass_app.agent import Agent
from yaklass_app.backend import Backend
from yaklass_app.settings import AppSettings, Store
from yaklass_bot.models import Work
from yaklass_bot.solver.base import Provider


class FakeModel(Provider):
    supports_images = False

    def __init__(self):
        self.prompts = []

    def ask(self, prompt, images=()):
        self.prompts.append(prompt)
        names = re.findall(r"^- \[\[(.+?)\]\]", prompt, re.M)
        return '{"answers": {%s}, "confidence": 0.7}' % ", ".join(f'"{n}": 1' for n in names)


def wait_for(cond, timeout=8.0, step=0.02):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(step)
    return False


class FakeBackend(Backend):
    """Браузера нет: «выполняет работу», вызывая настоящий решатель на синтетических заданиях."""

    def __init__(self):
        self.logged_in = True
        self.runs: list[tuple] = []
        self.tasks = 3
        self.list_error: Exception | None = None
        self.login_error: Exception | None = None
        self.login_calls = 0

    def list_works(self):
        if self.list_error:
            raise self.list_error
        if not self.logged_in:
            from yaklass_app.backend import NotLoggedIn
            raise NotLoggedIn("нет входа")
        return [Work("111", "Алгебра", "Тема 1", 1_900_000_000_000, "/TestWorkRun/Preview/111"),
                Work("222", "Геометрия", "Тема 2", None, "/TestWorkRun/Preview/222")]

    def run_work(self, work_id, mode, solve_fn, pace, control, log, on_progress, style=None, attempt_no=None):
        from yaklass_bot.autorun import RunResult
        from yaklass_bot.control import Stopped
        from yaklass_bot.models import Field, Option, Task
        from yaklass_bot.solver import FatalSolveError
        self.runs.append((work_id, mode, pace))
        self.attempt_nos = getattr(self, "attempt_nos", []) + [attempt_no]
        self.styles = getattr(self, "styles", []) + [style]
        res = RunResult()
        try:
            for i in range(1, self.tasks + 1):
                control.checkpoint()
                t = Task(position=i, title="t", points=1, text=f"Вопрос {i}: [[f{i}|dd]]", images=[],
                         fields=[Field(f"f{i}|dd", "dropdown", options=[Option("a", "А"), Option("b", "Б")])])
                ans = solve_fn(t, log)
                from yaklass_bot.autorun import Outcome
                res.outcomes.append(Outcome(i, "t", "answered" if mode == "auto" else "filled", confidence=ans.confidence))
                on_progress(i, self.tasks, f"задание {i}")
                control.sleep(0.15)
            res.completed = mode == "auto"
        except Stopped:
            res.stopped, res.note = True, "остановлено пользователем"
        except FatalSolveError as e:
            res.fatal, res.note = str(e), str(e)
        return res

    def login(self):
        self.login_calls += 1
        if self.login_error:
            raise self.login_error
        self.logged_in = True


@pytest.fixture
def setup(tmp_path):
    store = Store(tmp_path / "cfg", use_keyring=False)
    store.save(AppSettings(poll_minutes=1))
    store.own_api_key = "sk-test"
    backend = FakeBackend()
    events = []
    agent = Agent(store, backend, emit=lambda n, p: events.append((n, p)), directory=tmp_path / "data")
    yield type("S", (), dict(store=store, backend=backend, agent=agent, events=events, tmp=tmp_path))
    agent.shutdown()
