import subprocess

import pytest

from opencode_voice_console import profiles
from opencode_voice_console.profiles import Profile, Step


def test_switch_stops_other_plans_then_loads_model_then_starts_target():
    running = {"loki-plan-b-tts.service", "loki-plan-b-web.service",
               "loki-plan-b-desktop.service", "loki-web.service"}
    calls = []

    def act(action, unit):
        calls.append((action, unit))
        return ""

    target = profiles.BY_ID["d"]
    results = profiles.switch(target, active=running.__contains__, act=act)
    assert all(r.ok for r in results)
    actions = [call[0] for call in calls]
    assert actions.index("start") > actions.index("stop"), "stops must come first"
    assert ("stop", "loki-plan-b-tts.service") in calls
    assert ("stop", "loki-plan-b-desktop.service") in calls
    assert ("start", profiles.MODEL_UNIT) in calls
    assert ("start", "loki-plan-d-web.service") in calls
    assert calls[-1] == ("start", "loki-plan-d-desktop.service")


def test_switch_reports_each_step_and_stops_at_a_failed_unload():
    running = {"loki-plan-c-web.service", "loki-plan-c-desktop.service", "loki-web.service"}
    calls = []

    def act(action, unit):
        calls.append((action, unit))
        if unit == "loki-plan-c-web.service":
            return "Job for loki-plan-c-web.service failed: port 8793 in use"
        return ""

    results = profiles.switch(profiles.BY_ID["d"], active=running.__contains__, act=act)
    assert results[0].step.unit == "loki-plan-c-web.service"
    failed = [step for step in results if not step.ok]
    assert failed, "a failed unload must be reported"
    assert "port 8793 in use" in failed[0].detail
    assert ("start", profiles.MODEL_UNIT) not in calls, "must not load on top of a failed stop"
    assert "port 8793 in use" in profiles.summary(results)


def test_load_replaces_the_previous_plan_and_opens_the_new_window():
    running = {"loki-plan-b-desktop.service", "loki-plan-b-tts.service", profiles.PRIVATE_CHAT_UNIT}
    steps = profiles.plan_steps(profiles.BY_ID["c"], active=running.__contains__)
    units = [(step.action, step.unit) for step in steps]
    assert ("stop", "loki-plan-b-tts.service") in units
    assert ("stop", "loki-plan-b-desktop.service") in units
    assert all(unit != profiles.PRIVATE_CHAT_UNIT for _, unit in units)
    assert units[-1] == ("start", "loki-plan-c-desktop.service")


def test_load_job_runs_in_its_own_systemd_service(monkeypatch):
    commands = []

    def run(command, **kwargs):
        commands.append(command)
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(profiles.subprocess, "run", run)
    assert profiles.launch_job("load", profiles.BY_ID["b"]) == ""
    command, = commands
    assert command[:4] == ["systemd-run", "--user", f"--unit={profiles.SWITCH_UNIT}", "--collect"]
    assert command[-2:] == ["load", "b"]


def test_steps_can_be_run_one_at_a_time():
    running = set()
    seen = []
    steps = profiles.plan_steps(profiles.BY_ID["c"], active=running.__contains__,
                                others=[profiles.BY_ID["c"]])
    assert steps == [
        Step("Start loki-plan-b-chat.service", profiles.PRIVATE_CHAT_UNIT, "start"),
        Step("Start loki-plan-c-web.service", "loki-plan-c-web.service", "start"),
        Step("Start shared audio service", "loki-web.service", "start"),
        Step("Open Plan C window", "loki-plan-c-desktop.service", "start"),
    ]
    for step in steps[:1]:
        seen.append(step.label)
    assert seen == ["Start loki-plan-b-chat.service"]


def test_current_profile_follows_the_window_environment(monkeypatch):
    monkeypatch.delenv("LOKI_PROFILE", raising=False)
    monkeypatch.delenv("LOKI_SHARED_QWEN", raising=False)
    monkeypatch.delenv("LOKI_KOKORO_URL", raising=False)
    monkeypatch.delenv("LOKI_LFM3_TTS", raising=False)
    assert profiles.current_profile() == ""
    monkeypatch.setenv("LOKI_SHARED_QWEN", "1")
    assert profiles.current_profile() == "d"
    monkeypatch.setenv("LOKI_PROFILE", " " if False else "c")
    assert profiles.current_profile() == "c"


def test_systemctl_error_text_is_kept_verbatim(monkeypatch):
    monkeypatch.setattr(profiles.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(
        a[0], 1, "", "Failed to start loki-plan-d-web.service: Unit not found."))
    detail = profiles.run_systemctl("start", "loki-plan-d-web.service")
    assert "Unit not found." in detail


def test_shared_audio_starts_only_for_plans_that_use_it():
    steps = profiles.plan_steps(profiles.BY_ID["b"], active=lambda unit: False)
    assert not any(step.unit == profiles.AUDIO_UNIT for step in steps)
    steps = profiles.plan_steps(profiles.BY_ID["c"], active=lambda unit: False)
    audio = next(step for step in steps if step.unit == profiles.AUDIO_UNIT)
    assert audio.action == "start" and not audio.optional
