"""Установка встроенного Chromium: разбор вывода установщика, остановка зависшей установки."""
import sys

import pytest

from yaklass_app import backend

OUTPUT = """\
Downloading Chrome for Testing 1.2 (playwright chromium v1) from https://cdn.example/chrome.zip
|\u25a0\u25a0\u25a0\u25a0        |  50% of 200 MiB
|\u25a0\u25a0\u25a0\u25a0\u25a0\u25a0\u25a0\u25a0| 100% of 200 MiB
Chrome for Testing 1.2 (playwright chromium v1) downloaded to /cache/chromium-1
"""


def fake_installer(monkeypatch, tmp_path, code: str):
    """Вместо node + cli.js — интерпретатор Python со сценарием (аргументы install chromium он игнорирует)."""
    script = tmp_path / "cli.py"
    script.write_text(code, encoding="utf-8")
    monkeypatch.setattr("playwright._impl._driver.compute_driver_executable", lambda: (sys.executable, str(script)))
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(tmp_path))


def test_progress_is_reported_per_component(monkeypatch, tmp_path):
    fake_installer(monkeypatch, tmp_path, f"import sys\nsys.stdout.buffer.write({OUTPUT.encode()!r})\n")
    logged, steps = [], []
    assert backend.install_chromium(logged.append, lambda *a: steps.append(a)) is True
    name = "Chrome for Testing 1.2"
    assert steps == [("download", name, 0, 0), ("download", name, 50, 210), ("download", name, 100, 210),
                     ("done", name, 100, 0)]
    assert len(logged) == 2 and not any("%" in m for m in logged)        # полоса загрузки в журнал не попадает


def test_failed_installer_returns_false(monkeypatch, tmp_path):
    fake_installer(monkeypatch, tmp_path, "raise SystemExit(1)\n")
    assert backend.install_chromium(lambda m: None) is False


def test_stalled_installer_is_stopped(monkeypatch, tmp_path):
    fake_installer(monkeypatch, tmp_path, "import time\nprint('Downloading X from u', flush=True)\ntime.sleep(60)\n")
    with pytest.raises(backend.BackendError, match="не продвигалась"):
        backend.install_chromium(lambda m: None, stall_timeout=1)
