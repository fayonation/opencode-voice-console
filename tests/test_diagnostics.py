import time
from pathlib import Path

from opencode_voice_console import diagnostics


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def stamp(seconds_ago: float) -> str:
    return time.strftime("%H:%M:%S", time.localtime(time.time() - seconds_ago))


def test_only_real_problems_are_reported(tmp_path):
    now = time.time()
    stamp = time.strftime("%H:%M:%S", time.localtime(now))
    write(tmp_path / "transcripts.log",
          f"{stamp}\theard\tGive me a status report.\t/x.wav\n{stamp}\tsent\tGive me a status report.\n")
    write(tmp_path / "voice-debug.log",
          f"{stamp} playback gap 0.20s\n"
          f"{stamp} turn=t speech_end_to_submit=14.858s release_to_submit=4.810s\n")
    report = diagnostics.snapshot(tmp_path, [], {"audio service": True, "voice model": True})
    assert report["ok"] and report["alerts"] == []
    assert report["digest"]["heard"] == 1 and report["digest"]["sent"] == 1
    assert report["digest"]["playback"]["worst_submit"] == 4.81


def test_stutter_dropped_utterance_and_dead_engine_are_reported(tmp_path):
    now = time.time()
    stamp = time.strftime("%H:%M:%S", time.localtime(now))
    older = time.strftime("%H:%M:%S", time.localtime(now - 120))
    write(tmp_path / "transcripts.log", f"{older}\theard\tWhat is the last task?\t/x.wav\n")
    write(tmp_path / "voice-debug.log",
          f"{stamp} playback gap 1.40s\n{stamp} playback gap 0.90s\n"
          f"{stamp} playback device underruns: 3\n{stamp} turn=t speech_end_to_submit=7.500s\n")
    rows = [{"state": "error", "text": "Hello", "result": "HTTP 400", "route": "chat",
             "created_at": str(now), "updated_at": str(now)}]
    report = diagnostics.snapshot(tmp_path, rows, {"audio service": False, "voice model": True})
    assert not report["ok"]
    joined = " | ".join(report["alerts"])
    assert "heard but not sent" in joined
    assert "underruns" in joined
    assert "waited 7.5s" in joined
    assert "audio service is down" in joined
    assert 'error: "Hello"' in joined
    assert len(report["alerts"]) <= 6


def test_old_turns_and_old_log_lines_are_ignored(tmp_path):
    write(tmp_path / "voice-debug.log", "00:00:01 playback gap 4.00s\n")
    old = time.time() - 5 * 86400
    rows = [{"state": "error", "text": "Old failure", "result": "x", "route": "chat",
             "created_at": str(old), "updated_at": str(old)}]
    report = diagnostics.snapshot(tmp_path, [_ for _ in rows], {"audio service": True})
    # "00:00:01" can be recent if the test runs just after midnight; only the turn is
    # guaranteed old, so assert on that.
    assert not any("Old failure" in alert for alert in report["alerts"])


def test_merged_continuation_is_not_a_lost_utterance(tmp_path):
    now = time.time()
    first = time.strftime("%H:%M:%S", time.localtime(now - 90))
    second = time.strftime("%H:%M:%S", time.localtime(now - 85))
    write(tmp_path / "transcripts.log",
          f"{first}\theard\tOkay, so we were talking about the paddle being able to\t/a.wav\n"
          f"{second}\theard\tTake power ups as well right you implement that\t/b.wav\n"
          f"{second}\tcombined\tTake power ups as well right you implement that\t/b.wav\n"
          f"{second}\tsent\tOkay, so we were talking about the paddle being able to Take power ups as well\t/a.wav\n")
    report = diagnostics.snapshot(tmp_path, [], {"audio service": True})
    assert report["ok"], report["alerts"]
    assert report["digest"]["heard"] == 2 and report["digest"]["sent"] == 1


def test_a_handled_fragment_is_not_reported_but_a_stuck_turn_is(tmp_path):
    write(tmp_path / "transcripts.log",
          f"{stamp(120)}\theard\tYes, but what is the last\t/a.wav\n"
          f"{stamp(115)}\theard\tYes, but what is the last thing we finished?\t/b.wav\n"
          f"{stamp(115)}\tsent\tYes, but what is the last thing we finished?\t/b.wav\n")
    assert diagnostics.snapshot(tmp_path, [], {"audio service": True})["ok"]

    write(tmp_path / "transcripts.log",
          f"{stamp(120)}\tsent\tGive me a status report.\n"
          f"{stamp(90)}\theard\tWhat is the last task that we did?\t/c.wav\n")
    report = diagnostics.snapshot(tmp_path, [], {"audio service": True})
    assert report["alerts"] == ['heard but not sent: "What is the last task that we did?"']
