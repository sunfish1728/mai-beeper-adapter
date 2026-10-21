from __future__ import annotations

import json
import os
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from mai_beeper_adapter.core import MaiBeeperAdapterPlugin
from mai_beeper_adapter.settings import MaiBeeperSettings

ROOT = Path(__file__).resolve().parents[1]


def test_manifest_targets_current_maibot_sdk() -> None:
    manifest = json.loads((ROOT / "_manifest.json").read_text(encoding="utf-8"))
    assert manifest["manifest_version"] == 2
    assert manifest["version"] == "0.4.7"
    assert manifest["plugin_type"] == "adapter"
    assert manifest["author"]["url"]
    assert manifest["urls"]["repository"]
    assert manifest["sdk"]["min_version"] == "2.8.0"
    assert manifest["host_application"] == {"min_version": "1.2.0", "max_version": "1.3.99"}
    assert manifest["dependencies"] == [
        {
            "type": "python_package",
            "name": "aiohttp",
            "version_spec": ">=3.12.14,<4.0.0",
        },
        {
            "type": "python_package",
            "name": "yarl",
            "version_spec": ">=1.17.0,<2.0.0",
        },
    ]


def test_runtime_dependencies_prevent_aiohttp_yarl_mismatch() -> None:
    requirements = {
        line.strip()
        for line in (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    }
    assert "aiohttp>=3.12.14,<4.0.0" in requirements
    assert "yarl>=1.17.0,<2.0.0" in requirements


def test_plugin_registers_duplex_gateway() -> None:
    plugin = MaiBeeperAdapterPlugin()
    components = plugin.get_components()
    assert len(components) == 1
    gateway = components[0]
    assert gateway["name"] == "beeper_gateway"
    assert gateway["type"] == "MESSAGE_GATEWAY"
    assert gateway["metadata"]["route_type"] == "duplex"
    assert gateway["metadata"]["platform"] == "beeper"


def test_windows_launcher_uses_ascii_and_crlf() -> None:
    launcher = (ROOT / "install.cmd").read_bytes()
    assert b"powershell.exe" in launcher
    assert b"\r\n" in launcher
    assert launcher.count(b"\n") == launcher.count(b"\r\n")
    assert launcher.isascii()


def test_windows_launcher_runs_through_cmd(tmp_path: Path) -> None:
    launcher = tmp_path / "install.cmd"
    launcher.write_bytes((ROOT / "install.cmd").read_bytes())
    (tmp_path / "install.ps1").write_text("exit 0\n", encoding="ascii")

    result = subprocess.run(
        ["cmd.exe", "/d", "/c", str(launcher)],
        input="\n",
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "rshell.exe" not in result.stdout + result.stderr


def test_windows_powershell_installer_has_utf8_bom() -> None:
    installer = (ROOT / "install.ps1").read_bytes()
    assert installer.startswith(b"\xef\xbb\xbf")
    assert b"Get-FileHash" not in installer


def test_release_installer_preserves_config_and_state(tmp_path: Path) -> None:
    archive_path = os.environ.get("MAI_BEEPER_RELEASE_ZIP")
    if not archive_path:
        pytest.skip("Set MAI_BEEPER_RELEASE_ZIP to verify the packaged Windows installer")
    with zipfile.ZipFile(archive_path) as archive:
        names = archive.namelist()
        assert "Mai-Beeper-Adapter/plugin.py" in names
        assert not any("__pycache__" in name or "/tests/" in name or "config.toml" in name for name in names)
        archive.extractall(tmp_path / "release")
    source = tmp_path / "release" / "Mai-Beeper-Adapter"
    data_root = tmp_path / "fake-onekey"
    python_env = data_root / "test-instance" / "python-env"
    subprocess.run([sys.executable, "-m", "venv", str(python_env)], check=True, timeout=60)
    plugins = data_root / "test-instance" / "modules" / "MaiBot" / "plugins"
    existing = plugins / "existing-folder"
    existing.mkdir(parents=True)
    old_manifest = json.loads((source / "_manifest.json").read_text(encoding="utf-8"))
    old_manifest["version"] = "0.4.3"
    (existing / "_manifest.json").write_text(json.dumps(old_manifest), encoding="utf-8")
    config_bytes = b'[plugin]\r\nconfig_version = "1.0.0"\r\n# keep user configuration\r\n'
    (existing / "config.toml").write_bytes(config_bytes)
    (source / "config.toml").write_text("# different default", encoding="utf-8")
    state = data_root / "test-instance" / "plugin-data" / "sync_state.json"
    state.parent.mkdir(parents=True)
    state.write_bytes(b'{"paired_chats":{"test":"chat-1"}}')
    command = ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(source / "install.ps1")]
    for _ in range(2):
        result = subprocess.run(
            [*command, "-DataRoot", str(data_root), "-InstanceId", "test-instance"],
            capture_output=True, timeout=120, check=False,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert (existing / "config.toml").read_bytes() == config_bytes
        assert state.read_bytes() == b'{"paired_chats":{"test":"chat-1"}}'
        assert (existing / "mai_beeper_adapter" / "core.py").read_bytes() == (
            source / "mai_beeper_adapter" / "core.py"
        ).read_bytes()
        assert json.loads((existing / "_manifest.json").read_text(encoding="utf-8"))["version"] == "0.4.7"
    compatibility = subprocess.run(
        [
            str(python_env / "Scripts" / "python.exe"),
            "-c",
            (
                "from aiohttp.client_reqrep import ClientRequest; "
                "from yarl import URL; "
                "ClientRequest('GET', URL('http://127.0.0.1:23373/v1/info'))"
            ),
        ],
        capture_output=True,
        timeout=30,
        check=False,
    )
    assert compatibility.returncode == 0, compatibility.stdout + compatibility.stderr
    wrong_instance = subprocess.run(
        [*command, "-DataRoot", str(data_root), "-InstanceId", "not-an-instance"],
        capture_output=True, timeout=30, check=False,
    )
    assert wrong_instance.returncode != 0


def test_settings_combine_chat_names_and_pairing_phrase_in_beeper_section() -> None:
    settings = MaiBeeperSettings.model_validate(
        {
            "beeper": {
                "base_url": "http://127.0.0.1:23373/",
                "chat_names": [" 家人群組 ", "家人群組", "FAMILY", "family", ""],
                "pairing_phrase": "  #MaiBot配對5827  ",
            }
        }
    )
    assert settings.plugin.enabled is False
    assert settings.beeper.base_url == "http://127.0.0.1:23373"
    assert settings.beeper.chat_names == ["家人群組", "FAMILY"]
    assert settings.beeper.pairing_phrase == "#MaiBot配對5827"
    assert "discovery" not in MaiBeeperSettings.model_fields
    assert "allowed_chat_ids" not in type(settings.beeper).model_fields
    assert "pairing_enabled" not in type(settings.beeper).model_fields
    assert "unpairing_phrase" not in type(settings.beeper).model_fields


def test_settings_are_safe_with_no_chat_names() -> None:
    settings = MaiBeeperSettings()
    assert settings.beeper.chat_names == []
    assert settings.beeper.pairing_phrase == "#MaiBot配對"
    assert settings.reliability.poll_interval_seconds == 10.0


def test_legacy_name_and_pairing_phrase_move_into_unified_section() -> None:
    settings = MaiBeeperSettings.model_validate(
        {
            "beeper": {"allowed_chat_ids": ["obsolete-id"]},
            "discovery": {
                "allowed_chat_names": ["舊版聊天室"],
                "pairing_phrase": "#舊版配對5827",
            },
        }
    )
    assert settings.beeper.chat_names == ["舊版聊天室"]
    assert settings.beeper.pairing_phrase == "#舊版配對5827"
    assert "allowed_chat_ids" not in settings.beeper.model_dump()
