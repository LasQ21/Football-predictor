"""What git would commit: all code, and none of the secrets, data or run output."""

from __future__ import annotations

import shutil
import subprocess

import pytest

from football_predictor.config import ROOT

pytestmark = pytest.mark.skipif(
    shutil.which("git") is None or not (ROOT / ".git").exists(), reason="not a git checkout"
)


def _ignored(paths: list[str]) -> set[str]:
    out = subprocess.run(
        ["git", "check-ignore", "--no-index", "--stdin"],
        cwd=ROOT, input="\n".join(paths), capture_output=True, text=True, timeout=30,
    )  # fmt: skip
    assert out.returncode in (0, 1), out.stderr  # 1 = nothing ignored
    return set(out.stdout.split())


def test_code_is_not_ignored():
    code = [
        str(p.relative_to(ROOT))
        for d in ("src", "tests", "scripts", "webapp/api", "deploy", "config")
        for p in (ROOT / d).rglob("*")
        if p.is_file() and "__pycache__" not in p.parts
    ]
    assert "src/football_predictor/data/football_data.py" in code
    assert _ignored(code) == set()


def test_secrets_data_and_output_are_ignored():
    private = [
        ".env",
        "data/raw/E0/2627.csv",
        "data/paper_ledger.json",
        "data_demo/raw/E0/1819.csv",
        "webapp/data/state.json",
        "logs/bot.err.log",
        "reports/backtest_x.md",
    ]
    assert _ignored(private) == set(private)
    assert _ignored(["reports/.gitkeep", ".env.example"]) == set()
