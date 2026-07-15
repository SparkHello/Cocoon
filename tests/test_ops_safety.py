from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]


def _env_values() -> dict[str, str]:
    values: dict[str, str] = {}
    for raw_line in (ROOT / ".env.example").read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key] = value
    return values


def test_committed_environment_example_contains_no_secrets() -> None:
    values = _env_values()

    assert values["BILILENS_BILI_COOKIE"] == ""
    assert values["BILILENS_DEEPSEEK_API_KEY"] == ""
    assert values["BILILENS_KIMI_API_KEY"] == ""
    assert values["BILILENS_BILI_PROVIDER_ENABLED"] == "false"
    assert values["BILILENS_DEEPSEEK_ENABLED"] == "false"
    assert values["BILILENS_KIMI_ENABLED"] == "false"
    assert values["BILILENS_OUTBOUND_ACTIONS_ENABLED"] == "false"
    assert values["BILILENS_DATABASE_PATH"].endswith("bililens.sqlite3")


def test_run_script_binds_only_to_loopback_and_does_not_invoke_tailscale() -> None:
    script = (ROOT / "scripts" / "run.ps1").read_text(encoding="utf-8")
    vite_config = (ROOT / "frontend" / "vite.config.ts").read_text(encoding="utf-8")
    package = json.loads((ROOT / "frontend" / "package.json").read_text(encoding="utf-8"))

    assert "--host 127.0.0.1" in script
    assert "--host 0.0.0.0" not in script
    assert "0.0.0.0" not in vite_config
    assert all("0.0.0.0" not in command for command in package["scripts"].values())
    assert "tailscale serve" in script.casefold()
    assert "& tailscale" not in script.casefold()
    assert "tailscale funnel" in script.casefold()  # warning text, never an invocation


def test_local_env_and_database_state_are_ignored() -> None:
    ignored = (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()

    assert ".env" in ignored
    assert "!.env.example" in ignored
    assert "*.db" in ignored
    assert "*.sqlite3" in ignored


def test_python_and_frontend_dependencies_are_locked() -> None:
    package = json.loads((ROOT / "frontend" / "package.json").read_text(encoding="utf-8"))
    requirements = [
        line.strip()
        for line in (ROOT / "requirements.lock").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]

    assert package["packageManager"] == "pnpm@10.13.1"
    assert package["engines"] == {"node": ">=22.12.0", "pnpm": ">=10.13.1"}
    assert requirements
    assert all("==" in requirement for requirement in requirements)
    assert not any(requirement.startswith(("-e ", "http://", "https://")) for requirement in requirements)


@pytest.mark.skipif(sys.platform != "win32", reason="PowerShell operator scripts are Windows-only")
def test_setup_validation_honors_skip_flags_without_system_python_node_or_pnpm() -> None:
    powershell = shutil.which("powershell.exe")
    if not powershell:
        pytest.skip("Windows PowerShell is unavailable")
    environment = os.environ.copy()
    windows = Path(environment.get("SystemRoot", r"C:\Windows"))
    environment["PATH"] = os.pathsep.join([str(windows / "System32"), str(windows)])

    result = subprocess.run(
        [
            powershell,
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(ROOT / "scripts" / "setup.ps1"),
            "-SkipToolInstall",
            "-SkipTailscale",
            "-SkipFrontend",
            "-ValidateOnly",
        ],
        cwd=ROOT,
        env=environment,
        capture_output=True,
        text=True,
        errors="replace",
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert "No dependencies were changed" in result.stdout


@pytest.mark.skipif(sys.platform != "win32", reason="PowerShell operator scripts are Windows-only")
def test_run_uses_env_port_in_whatif_mode_and_rejects_invalid_port() -> None:
    powershell = shutil.which("powershell.exe")
    if not powershell:
        pytest.skip("Windows PowerShell is unavailable")
    environment = os.environ.copy()
    environment["BILILENS_PORT"] = "8123"
    command = [
        powershell,
        "-NoProfile",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        str(ROOT / "scripts" / "run.ps1"),
        "-SkipFrontendBuild",
        "-WhatIf",
    ]

    valid = subprocess.run(
        command,
        cwd=ROOT,
        env=environment,
        capture_output=True,
        text=True,
        errors="replace",
        check=False,
    )
    assert valid.returncode == 0, valid.stderr
    assert "http://127.0.0.1:8123" in valid.stdout

    environment["BILILENS_PORT"] = "not-a-port"
    invalid = subprocess.run(
        command,
        cwd=ROOT,
        env=environment,
        capture_output=True,
        text=True,
        errors="replace",
        check=False,
    )
    assert invalid.returncode != 0
    assert "BILILENS_PORT must be an integer" in (invalid.stdout + invalid.stderr)
