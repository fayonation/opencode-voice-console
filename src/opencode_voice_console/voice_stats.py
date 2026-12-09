"""Voice LLM telemetry for the console status badge.

A daemon thread samples the llama-server that serves the voice model
(`/props`, `/slots`, `/metrics`) plus systemd memory accounting for the
voice model unit, and publishes plain dicts on a queue that the UI drains
on a timer tick — the same idiom as `HexMicWatcher`.

All parsing and formatting helpers are pure functions so they can be
unit-tested without a running server.
"""

from __future__ import annotations

import html
import json
import subprocess
import threading
import time
import urllib.request
from queue import Queue
from typing import Any

# /props carries the full chat template (tens of KB), so it is refreshed
# lazily on a TTL instead of on every poll.
PROPS_TTL_S = 60.0

METRIC_PROCESSING = "llamacpp:requests_processing"
METRIC_DECODE_TPS = "llamacpp:predicted_tokens_seconds"
METRIC_PREFILL_TPS = "llamacpp:prompt_tokens_seconds"
METRIC_CACHED_TOTAL = "llamacpp:prompt_tokens_cached_total"
METRIC_PREDICTED_TOTAL = "llamacpp:tokens_predicted_total"


def parse_metrics(text: str) -> dict[str, float]:
    """Extract ``name value`` pairs from Prometheus exposition text.

    Labelled series keep only the metric name; comment lines and anything
    unparsable are skipped.
    """
    out: dict[str, float] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        name, _, raw = line.rpartition(" ")
        if not name:
            continue
        name = name.split("{", 1)[0]
        try:
            out[name] = float(raw)
        except ValueError:
            continue
    return out


def fmt_bytes(value: float | int | None) -> str:
    if not value or value <= 0:
        return "–"
    gib = value / 1024**3
    if gib >= 1:
        return f"{gib:.1f} GiB"
    return f"{value / 1024 ** 2:.0f} MiB"


def fmt_tokens(value: float | int | None) -> str:
    if value is None:
        return "–"
    value = float(value)
    if value >= 1000:
        return f"{value / 1000:.1f}K"
    return str(int(value))


def delta_tps(
    prev: tuple[float, float] | None, cur: tuple[float, float]
) -> float | None:
    """Decode speed between two (tokens, decode-seconds) counter snapshots.

    Returns None when no tokens were decoded between the snapshots.
    """
    if prev is None:
        return None
    d_tok = cur[0] - prev[0]
    d_sec = cur[1] - prev[1]
    if d_sec > 0.05 and d_tok > 0:
        return d_tok / d_sec
    return None


def badge_stylesheet(*, background: str, color: str, border: str) -> str:
    """Build the circular badge's QSS for the compact card.

    Kept as a pure function so tests can guard against malformed
    stylesheet strings (a stray ``}}`` once silently killed the whole
    rule, leaving the badge invisible in dark mode).
    """
    return (
        "QLabel {"
        f" background: {background}; color: {color};"
        f" border: 1px solid {border}; border-radius: 12px;"
        " font-size: 9px; font-weight: 700; }"
    )


def stats_tooltip(stats: dict[str, Any], *, unit: str = "") -> str:
    """Render a stats dict as a small HTML tooltip."""
    title = "Loki voice model"
    model = str(stats.get("model") or "")
    ftype = str(stats.get("ftype") or "")
    if model:
        title += f" — {html.escape(model)}"
        if ftype:
            title += f" ({html.escape(ftype)})"
    rows = [f"<b>{title}</b>"]
    if not stats.get("ok"):
        rows.append(html.escape(str(stats.get("error") or "unreachable")))
        return "<br>".join(rows)
    decode = stats.get("decode_tps")
    if decode:
        state = "now" if stats.get("generating") else "last turn"
        rows.append(f"Speed: <b>{decode:.1f} tok/s</b> ({state})")
    else:
        rows.append("Speed: – (no generation yet)")
    prefill = stats.get("prefill_tps")
    if prefill:
        rows.append(f"Prefill: {prefill:.0f} tok/s")
    ctx = int(stats.get("ctx_tokens") or 0)
    ctx_max = int(stats.get("ctx_max") or 0)
    if ctx_max:
        rows.append(
            f"Context: {fmt_tokens(ctx)} / {fmt_tokens(ctx_max)} tokens "
            f"({100.0 * ctx / ctx_max:.0f}%)"
        )
    cached = int(stats.get("cached_total") or 0)
    if cached:
        rows.append(f"Prompt cache reuse: {fmt_tokens(cached)} tokens")
    ram = stats.get("ram_bytes")
    if ram:
        line = f"RAM: {fmt_bytes(ram)}"
        peak = stats.get("ram_peak_bytes")
        if peak:
            line += f" (peak {fmt_bytes(peak)})"
        rows.append(line)
    if unit:
        state = "active" if stats.get("service_active") else "NOT active"
        rows.append(f"Service: {html.escape(unit)} — {state}")
    return "<br>".join(rows)


class VoiceStatsPoller(threading.Thread):
    """Poll the voice LLM server and its systemd unit; emit stats dicts.

    Each emitted dict has ``type == "voice_stats"`` plus an ``ok`` flag.
    On success it carries model, speed, context and memory fields; on
    failure it carries ``error``.
    """

    def __init__(
        self,
        events: "Queue[dict[str, Any]]",
        stop_event: threading.Event,
        *,
        llm_url: str,
        unit: str,
        interval: float = 2.0,
    ) -> None:
        super().__init__(name="voice-stats-poller", daemon=True)
        self.events = events
        self.stop_event = stop_event
        self.interval = interval
        self.llm_url = (llm_url or "").rstrip("/")
        self.unit = unit or ""
        self._props: dict[str, Any] | None = None
        self._props_at = 0.0
        self._last_pred: tuple[float, float] | None = None
        self._last_decode_tps: float | None = None
        self._last_prefill_tps: float | None = None

    # -- transport ----------------------------------------------------

    def _get_json(self, path: str) -> Any:
        with urllib.request.urlopen(self.llm_url + path, timeout=3) as resp:
            return json.loads(resp.read().decode("utf-8", "replace"))

    def _get_text(self, path: str) -> str:
        with urllib.request.urlopen(self.llm_url + path, timeout=3) as resp:
            return resp.read().decode("utf-8", "replace")

    @staticmethod
    def _systemctl(*args: str) -> str:
        try:
            result = subprocess.run(
                ["systemctl", "--user", *args],
                capture_output=True,
                text=True,
                timeout=4,
            )
        except (OSError, subprocess.SubprocessError):
            return ""
        if result.returncode != 0:
            return ""
        return result.stdout.strip()

    def _props_cached(self) -> dict[str, Any]:
        now = time.monotonic()
        if self._props is None or (now - self._props_at) > PROPS_TTL_S:
            try:
                payload = self._get_json("/props")
            except Exception:
                if self._props is None:
                    raise
            else:
                if isinstance(payload, dict):
                    self._props = payload
                    self._props_at = now
        return self._props or {}

    # -- sampling -----------------------------------------------------

    def sample(self) -> dict[str, Any]:
        stats: dict[str, Any] = {"type": "voice_stats", "ok": False}
        if not self.llm_url:
            stats["error"] = "VOICE_LLM_URL is not configured"
            return stats
        props = self._props_cached()
        stats["model"] = str(props.get("model_alias") or "")
        stats["ftype"] = str(props.get("model_ftype") or "")
        if self.unit:
            stats["service_active"] = (
                self._systemctl("is-active", self.unit) == "active"
            )
            mem = self._systemctl(
                "show", self.unit, "-p", "MemoryCurrent", "-p", "MemoryPeak",
            )
            for line in mem.splitlines():
                key, _, raw = line.partition("=")
                try:
                    value = int(raw)
                except ValueError:
                    value = 0
                if key == "MemoryCurrent":
                    stats["ram_bytes"] = value or None
                elif key == "MemoryPeak":
                    stats["ram_peak_bytes"] = value or None
        try:
            slots = self._get_json("/slots")
            metrics = parse_metrics(self._get_text("/metrics"))
        except Exception as exc:
            stats["error"] = f"{type(exc).__name__}: {exc}"
            return stats
        ctx_tokens = 0
        ctx_max = 0
        if isinstance(slots, list):
            for slot in slots:
                if not isinstance(slot, dict):
                    continue
                ctx_max = max(ctx_max, int(slot.get("n_ctx") or 0))
                ctx_tokens = max(ctx_tokens, int(slot.get("n_prompt_tokens") or 0))
        stats["ctx_tokens"] = ctx_tokens
        stats["ctx_max"] = ctx_max
        stats["generating"] = metrics.get(METRIC_PROCESSING, 0.0) > 0
        # The gauge only reflects the current/last request, so the durable
        # speed comes from deltas of the monotonic counters.
        pred_total = metrics.get("llamacpp:tokens_predicted_total", 0.0)
        pred_secs = metrics.get("llamacpp:tokens_predicted_seconds_total", 0.0)
        live = delta_tps(self._last_pred, (pred_total, pred_secs))
        self._last_pred = (pred_total, pred_secs)
        gauge = metrics.get(METRIC_DECODE_TPS, 0.0)
        if live is not None:
            self._last_decode_tps = live
        elif gauge > 0:
            self._last_decode_tps = gauge
        prefill = metrics.get(METRIC_PREFILL_TPS, 0.0)
        if prefill > 0:
            self._last_prefill_tps = prefill
        stats["decode_tps"] = self._last_decode_tps
        stats["live_tps"] = live
        stats["prefill_tps"] = self._last_prefill_tps
        stats["cached_total"] = int(metrics.get(METRIC_CACHED_TOTAL, 0))
        stats["predicted_total"] = int(metrics.get(METRIC_PREDICTED_TOTAL, 0))
        stats["ok"] = True
        return stats

    def run(self) -> None:
        while not self.stop_event.is_set():
            try:
                self.events.put(self.sample())
            except Exception as exc:  # the poller must never die
                self.events.put(
                    {
                        "type": "voice_stats",
                        "ok": False,
                        "error": f"{type(exc).__name__}: {exc}",
                    }
                )
            self.stop_event.wait(self.interval)