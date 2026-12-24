"""Порог таймера в do_task: если времени осталось очень мало (< MIN_SECONDS_LEFT),
модель не вызываем — задание помечается «timeout» и цикл идёт к завершению.
Ноль/отрицательный остаток (устаревший таймер, например срок перенесли) — тоже пропуск."""
from __future__ import annotations

import pytest

from yaklass_bot import autorun
from yaklass_bot.models import Field, Task


class FakePage:
    """До полей ввода дело не доходит — важен только путь к вызову модели."""

    def content(self) -> str:
        return "<html><body>задание</body></html>"

    def locator(self, selector):
        return self

    def count(self) -> int:
        return 0


def patch_task(monkeypatch, seconds_left):
    task = Task(position=1, title="т", points=1.0, text="условие [[f|ta]]",
                fields=[Field("f|ta", "text")], images=[], time_left_s=seconds_left)
    monkeypatch.setattr(autorun, "page_kind", lambda html: "task")
    monkeypatch.setattr(autorun, "parse_exercise", lambda html: task)


@pytest.mark.parametrize("seconds_left", [0, 1, autorun.MIN_SECONDS_LEFT - 1])
def test_low_timer_skips_without_solving(monkeypatch, seconds_left):
    patch_task(monkeypatch, seconds_left)

    def solve(task, log):
        raise AssertionError("решать не должны")

    out = autorun.do_task(FakePage(), solve, {}, "1:2", lambda m: None)
    assert out.status == "timeout" and "осталось" in out.note


@pytest.mark.parametrize("seconds_left", [autorun.MIN_SECONDS_LEFT, autorun.MIN_SECONDS_LEFT + 1, None])
def test_sufficient_timer_solves(monkeypatch, seconds_left):
    patch_task(monkeypatch, seconds_left)
    reached = []

    def solve(task, log):
        reached.append(task.position)
        raise RuntimeError("до модели дошли")

    with pytest.raises(RuntimeError, match="до модели дошли"):
        autorun.do_task(FakePage(), solve, {}, "1:1", lambda m: None)
    assert reached == [1]
