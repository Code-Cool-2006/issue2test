import os
import sys

import pytest


@pytest.fixture(autouse=True)
def _python_on_path(monkeypatch):
    """Make `python -m pytest` inside run_command use this interpreter (works without activating a venv)."""
    monkeypatch.setenv("PATH", os.path.dirname(sys.executable) + os.pathsep + os.environ.get("PATH", ""))
    # Allow git commands on exFAT/USB drives (e.g. E:\) during tests
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "safe.directory")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "*")
