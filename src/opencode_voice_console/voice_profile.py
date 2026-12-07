from __future__ import annotations

import re
import socket
import subprocess
import time
from pathlib import Path

from .voices import VOICE_BY_ID

SERVICE = "s2s-agent.service"
UNIT_PATH = Path.home() / ".config" / "systemd" / "user" / SERVICE
ENV_PATH = Path.home() / ".config" / "opencode-voice-console" / "voice.env"


def _systemctl(*args: str, timeout: float = 30) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["systemctl", "--user", *args],
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def _arg_value(args: list[str], flag: str) -> str | None:
    try:
        index = args.index(flag)
    except ValueError:
        return None
    if index + 1 < len(args):
        return args[index + 1]
    return None


def running_voice() -> str | None:
    """Return the Kokoro voice in the live service argv, if it is running."""
    try:
        result = _systemctl("show", "-p", "MainPID", "--value", SERVICE, timeout=5)
        pid = int(result.stdout.strip() or "0")
    except (ValueError, subprocess.SubprocessError):
        return None
    if pid <= 0:
        return None
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return None
    args = [part.decode(errors="replace") for part in raw.split(b"\0") if part]
    return _arg_value(args, "--kokoro_voice")


def running_lang() -> str | None:
    try:
        result = _systemctl("show", "-p", "MainPID", "--value", SERVICE, timeout=5)
        pid = int(result.stdout.strip() or "0")
    except (ValueError, subprocess.SubprocessError):
        return None
    if pid <= 0:
        return None
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return None
    args = [part.decode(errors="replace") for part in raw.split(b"\0") if part]
    return _arg_value(args, "--kokoro_lang_code")


def unit_voice(unit_path: Path = UNIT_PATH, env_path: Path = ENV_PATH) -> str | None:
    """Read the configured voice without starting the service."""
    try:
        for line in env_path.read_text(encoding="utf-8").splitlines():
            if line.startswith("S2S_KOKORO_VOICE="):
                return line.split("=", 1)[1].strip()
    except OSError:
        pass
    try:
        text = unit_path.read_text(encoding="utf-8")
    except OSError:
        return None
    match = re.search(r"--kokoro_voice\s+(\S+)", text)
    return match.group(1) if match else None


def write_voice_env(
    voice: str,
    lang: str,
    env_path: Path = ENV_PATH,
) -> None:
    env_path.parent.mkdir(parents=True, exist_ok=True)
    env_path.write_text(
        f"S2S_KOKORO_VOICE={voice}\nS2S_KOKORO_LANG={lang}\n",
        encoding="utf-8",
    )
    env_path.chmod(0o600)


def ensure_unit_env(
    unit_path: Path = UNIT_PATH,
    env_path: Path = ENV_PATH,
    *,
    reload: bool = True,
) -> tuple[bool, str]:
    """Make the s2s unit read the voice from our small env file.

    One-time edit: the existing key file is left alone, and only the two Kokoro
    arguments are templated. A backup is kept next to the unit.
    """
    try:
        text = unit_path.read_text(encoding="utf-8")
    except OSError as exc:
        return False, f"Cannot read {unit_path}: {exc}"

    if (
        "${S2S_KOKORO_VOICE}" in text
        and "${S2S_KOKORO_LANG}" in text
        and str(env_path) in text
    ):
        return True, "already templated"

    backup = unit_path.with_name(unit_path.name + ".voice-backup")
    try:
        backup.write_text(text, encoding="utf-8")
    except OSError as exc:
        return False, f"Cannot back up the unit: {exc}"

    new_text, voice_count = re.subn(
        r"--kokoro_voice\s+\S+", "--kokoro_voice ${S2S_KOKORO_VOICE}", text
    )
    new_text, lang_count = re.subn(
        r"--kokoro_lang_code\s+\S+", "--kokoro_lang_code ${S2S_KOKORO_LANG}", new_text
    )
    if not voice_count or not lang_count:
        return False, "The s2s unit does not contain Kokoro voice arguments."

    if str(env_path) not in new_text:
        env_line = f"EnvironmentFile=-{env_path}"
        lines = new_text.splitlines()
        inserted = False
        for index, line in enumerate(lines):
            if line.startswith("EnvironmentFile=") and line.rstrip().endswith(
                "s2s-agent.env"
            ):
                lines.insert(index + 1, env_line)
                inserted = True
                break
        if not inserted:
            try:
                service_index = lines.index("[Service]")
            except ValueError:
                service_index = 0
            lines.insert(service_index + 1, env_line)
        new_text = "\n".join(lines) + "\n"

    try:
        unit_path.write_text(new_text, encoding="utf-8")
    except OSError as exc:
        return False, f"Cannot write the unit: {exc}"

    if reload:
        try:
            result = _systemctl("daemon-reload", timeout=15)
        except subprocess.SubprocessError as exc:
            return False, f"systemctl daemon-reload failed: {exc}"
        if result.returncode != 0:
            return False, (result.stderr or result.stdout).strip()[-500:]
    return True, "templated"


def _port_open(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1):
            return True
    except OSError:
        return False


def apply_voice_profile(
    voice: str,
    lang: str,
    port: int = 8766,
    *,
    unit_path: Path = UNIT_PATH,
    env_path: Path = ENV_PATH,
    restart: bool = True,
) -> tuple[bool, str]:
    option = VOICE_BY_ID.get(voice)
    if option is None or option.lang != lang:
        return False, f"Unknown voice/language: {voice}/{lang}"

    ok, detail = ensure_unit_env(unit_path, env_path, reload=restart)
    if not ok:
        return False, detail
    try:
        write_voice_env(voice, lang, env_path)
    except OSError as exc:
        return False, f"Cannot write {env_path}: {exc}"

    if not restart:
        return True, f"configured {voice}"

    try:
        active = _systemctl("is-active", SERVICE, timeout=5).stdout.strip() == "active"
    except subprocess.SubprocessError:
        active = False
    if not active:
        return True, f"{option.label} configured"

    try:
        result = _systemctl("restart", SERVICE, timeout=45)
    except subprocess.SubprocessError as exc:
        return False, f"systemctl restart failed: {exc}"
    if result.returncode != 0:
        return False, (result.stderr or result.stdout).strip()[-500:]

    for _ in range(120):
        if _port_open(port):
            return True, f"{option.label} ready"
        time.sleep(0.5)
    return False, "The voice service did not bind its port in time."
