from __future__ import annotations

import re
import socket
import subprocess
import time
from pathlib import Path

from .voices import DEFAULT_SPEED, VOICE_BY_ID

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


def _running_arg(flag: str) -> str | None:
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
    return _arg_value(args, flag)


def running_voice() -> str | None:
    return _running_arg("--kokoro_voice")


def running_lang() -> str | None:
    return _running_arg("--kokoro_lang_code")


def running_speed() -> float | None:
    value = _running_arg("--kokoro_speed")
    if value is None:
        return None
    try:
        return float(value)
    except ValueError:
        return None


def _env_value(key: str, env_path: Path) -> str | None:
    try:
        for line in env_path.read_text(encoding="utf-8").splitlines():
            if line.startswith(key + "="):
                return line.split("=", 1)[1].strip()
    except OSError:
        pass
    return None


def unit_voice(unit_path: Path = UNIT_PATH, env_path: Path = ENV_PATH) -> str | None:
    """Read the configured voice without starting the service."""
    value = _env_value("S2S_KOKORO_VOICE", env_path)
    if value:
        return value
    try:
        text = unit_path.read_text(encoding="utf-8")
    except OSError:
        return None
    match = re.search(r"--kokoro_voice\s+(\S+)", text)
    return match.group(1) if match else None


def unit_speed(unit_path: Path = UNIT_PATH, env_path: Path = ENV_PATH) -> float | None:
    value = _env_value("S2S_KOKORO_SPEED", env_path)
    if value:
        try:
            return float(value)
        except ValueError:
            pass
    try:
        text = unit_path.read_text(encoding="utf-8")
    except OSError:
        return None
    match = re.search(r"--kokoro_speed\s+(\S+)", text)
    if not match:
        return None
    try:
        return float(match.group(1))
    except ValueError:
        return None


def write_voice_env(
    voice: str,
    lang: str,
    env_path: Path = ENV_PATH,
    *,
    speed: float = DEFAULT_SPEED,
) -> None:
    env_path.parent.mkdir(parents=True, exist_ok=True)
    env_path.write_text(
        f"S2S_KOKORO_VOICE={voice}\n"
        f"S2S_KOKORO_LANG={lang}\n"
        f"S2S_KOKORO_SPEED={speed:.2f}\n",
        encoding="utf-8",
    )
    env_path.chmod(0o600)


def ensure_unit_env(
    unit_path: Path = UNIT_PATH,
    env_path: Path = ENV_PATH,
    *,
    reload: bool = True,
) -> tuple[bool, str]:
    """Template the s2s unit for voice, language, and speed.

    The existing key file is left alone. Only the three Kokoro arguments are
    templated; a backup of the unit is kept next to it.
    """
    try:
        text = unit_path.read_text(encoding="utf-8")
    except OSError as exc:
        return False, f"Cannot read {unit_path}: {exc}"

    if (
        "${S2S_KOKORO_VOICE}" in text
        and "${S2S_KOKORO_LANG}" in text
        and "${S2S_KOKORO_SPEED}" in text
        and str(env_path) in text
    ):
        return True, "already templated"

    new_text, voice_count = re.subn(
        r"--kokoro_voice\s+\S+", "--kokoro_voice ${S2S_KOKORO_VOICE}", text
    )
    new_text, lang_count = re.subn(
        r"--kokoro_lang_code\s+\S+",
        "--kokoro_lang_code ${S2S_KOKORO_LANG}",
        new_text,
    )
    if not voice_count or not lang_count:
        return False, "The s2s unit does not contain Kokoro voice arguments."

    new_text, speed_count = re.subn(
        r"--kokoro_speed\s+\S+", "--kokoro_speed ${S2S_KOKORO_SPEED}", new_text
    )
    if not speed_count:
        marker = "--kokoro_lang_code ${S2S_KOKORO_LANG}"
        if marker not in new_text:
            return False, "The s2s unit does not contain a Kokoro language argument."
        new_text = new_text.replace(
            marker,
            f"{marker} --kokoro_speed ${{S2S_KOKORO_SPEED}}",
            1,
        )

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

    if new_text == text:
        return True, "already templated"

    try:
        backup = unit_path.with_name(unit_path.name + ".voice-backup")
        backup.write_text(text, encoding="utf-8")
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
    speed: float = DEFAULT_SPEED,
    unit_path: Path = UNIT_PATH,
    env_path: Path = ENV_PATH,
    restart: bool = True,
) -> tuple[bool, str]:
    option = VOICE_BY_ID.get(voice)
    if option is None or option.lang != lang:
        return False, f"Unknown voice/language: {voice}/{lang}"
    if not 0.5 <= speed <= 2.0:
        return False, f"Speed out of range: {speed}"

    ok, detail = ensure_unit_env(unit_path, env_path, reload=restart)
    if not ok:
        return False, detail
    try:
        write_voice_env(voice, lang, env_path, speed=speed)
    except OSError as exc:
        return False, f"Cannot write {env_path}: {exc}"

    if not restart:
        return True, f"configured {voice} at {speed:.2f}x"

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
