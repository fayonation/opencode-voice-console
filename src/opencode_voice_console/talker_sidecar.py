"""ConvFill Talker sidecar — warm HF Qwen-0.6B-ConvFill + Kokoro on CPU.

Run with a Python that has torch + transformers + kokoro (the s2s venv):

    /home/fay/.venvs/s2s/bin/python talker_sidecar.py

Managed by ``convfill-talker.service`` (systemd user unit). The sidecar owns
the warm model and the warm Kokoro pipelines; the GUI console talks to it over
HTTP on :18090 and never loads torch itself.

Upstream protocol (verified against vysri/conversational-infill @ 64c20f8):

- boundary tokens ``<|im_start|>user|assistant|knowledge\\n`` /
  ``<|im_end|>\\n`` (config ``convfill_qwen3_0.6B_nd.json``)
- ``<sil>`` is an added special token fed as knowledge when playback is idle
  (added special token; embeddings resized on load; must survive as ONE token)
- greedy decoding, ``max_new_tokens=256``, stop at ``<|im_end|>``,
  sentence-split streaming via ``TextIteratorStreamer``
- per-session dialogue state (user turns / responses / thoughts), committed
  per turn with ``get_final_response_and_reset_turn_state`` semantics

Endpoints:

    GET  /health
    POST /session/reset   {session_id}
    POST /turn/start      {session_id, user_text}      -> {turn_id}
    POST /turn/thought    {turn_id, thought, voice, lang, speed}
                           -> chunked NDJSON: {"type":"fragment",...} per
                              sentence, then {"type":"done",...}
    POST /turn/commit     {turn_id} -> {user_turn, response, thoughts}
    POST /turn/cancel     {turn_id} -> {cancelled: true}

torch/transformers/kokoro are imported lazily inside functions so the module
also imports on machines (or in tests) without them.
"""

from __future__ import annotations

import base64
import json
import os
import re
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

MODEL_DIR = os.environ.get(
    "CONVFILL_MODEL_DIR",
    "/home/fay/Models/store/huggingface/hub/models--vysri--Qwen-0.6B-ConvFill"
    "/snapshots/9195fc16f0ba56743d956f0fab5eed2386665aff",
)
PORT = int(os.environ.get("CONVFILL_PORT", "18090"))
THREADS = int(os.environ.get("CONVFILL_THREADS", "6"))
# History pairs kept in the prompt (short context budget, REQ-5.3).
MAX_HISTORY_TURNS = 8

BOUNDARY = {
    "USER_START": "<|im_start|>user\n",
    "KNOWLEDGE_START": "<|im_start|>knowledge\n",
    "ASSN_START": "<|im_start|>assistant\n",
    "END": "<|im_end|>\n",
}
END_STR = BOUNDARY["END"].strip()


def _clean(text: str) -> str:
    """Strip whitespace and leftover boundary-token artifacts."""
    text = text.strip()
    for artifact in ("<|im_end|>", "<|im_start|>"):
        text = text.replace(artifact, "")
    return text.strip()
SENTENCE_SPLIT_RE = re.compile(r"(?:(?<=[.!?])|(?<=[.!?][\"')\]]))\s+")

# -- shared state ---------------------------------------------------------

MODEL = None
TOKENIZER = None
END_TOKEN_ID: int | None = None
WARMUP_MS: float | None = None
MODEL_DTYPE = ""

_PIPELINES: dict[str, object] = {}
_PIPE_LOCK = threading.Lock()

_SESSIONS: dict[str, "SessionDialogue"] = {}
_SESSION_LOCK = threading.Lock()
_TURNS: dict[str, "TurnState"] = {}
_TURN_LOCK = threading.Lock()


class SessionDialogue:
    """Per-session dialogue state (port of upstream DialogueStateManager)."""

    def __init__(self) -> None:
        self.user_turns: list[str] = []
        self.responses: list[str] = []
        self.thoughts: list[list[str]] = []
        self.transcript: list[str] = []
        self.lock = threading.Lock()

    def update_user_state(self, user_turn: str) -> None:
        with self.lock:
            if len(self.user_turns) == len(self.responses):
                self.transcript.append(f"User: {user_turn}")
                self.user_turns.append(user_turn)

    def update_response_state(self, response: str) -> None:
        with self.lock:
            self.transcript.append(f"You: {response}")
            self.responses.append(response)

    def update_thoughts_state(self, thoughts: list[str]) -> None:
        with self.lock:
            self.thoughts.append([t for t in thoughts if t != "<sil>"])

    def get_history(self) -> list[tuple[str, str]]:
        """Confirmed (user, response) pairs, oldest first, budget-capped."""
        with self.lock:
            n = min(len(self.user_turns), len(self.responses))
            pairs = list(zip(self.user_turns[:n], self.responses[:n]))
            return pairs[-MAX_HISTORY_TURNS:]

    def reset(self) -> None:
        with self.lock:
            self.user_turns.clear()
            self.responses.clear()
            self.thoughts.clear()
            self.transcript.clear()


class TurnState:
    """One voice turn inside one session."""

    def __init__(self, session_id: str, user_text: str) -> None:
        self.turn_id = uuid.uuid4().hex
        self.session_id = session_id
        self.user_turn = user_text
        self.responses: list[str] = []
        self.thoughts: list[str] = []
        self.cancel = threading.Event()
        self.created_at = time.monotonic()
        self.last_activity = self.created_at

    def touch(self) -> None:
        self.last_activity = time.monotonic()


# Turns that never see a commit or cancel (console restart, session switch
# before the watch thread reports) are reaped after this long.
TURN_TTL_S = float(os.environ.get("CONVFILL_TURN_TTL_S", "1800"))


def reap_turns() -> int:
    """Drop turns with no activity for ``TURN_TTL_S``; return how many went."""
    now = time.monotonic()
    stale = [tid for tid, turn in _TURNS.items() if now - turn.last_activity > TURN_TTL_S]
    for turn_id in stale:
        _TURNS.pop(turn_id, None)
    return len(stale)


# -- prompt building (upstream TurnStateManager.build_prompt) --------------


def build_prompt(
    history: list[tuple[str, str]],
    current_user_input: str,
    turn_responses: list[str],
    current_thought: str,
) -> str:
    prompt = ""
    for user, response in history:
        prompt += BOUNDARY["USER_START"] + user + BOUNDARY["END"]
        prompt += BOUNDARY["ASSN_START"] + response + BOUNDARY["END"]
    prompt += BOUNDARY["USER_START"] + current_user_input + BOUNDARY["END"]
    if turn_responses:
        prompt += BOUNDARY["ASSN_START"]
        for response in turn_responses:
            prompt += response + " "
        prompt += BOUNDARY["END"]
    prompt += BOUNDARY["KNOWLEDGE_START"] + current_thought + BOUNDARY["END"]
    prompt += BOUNDARY["ASSN_START"]
    return prompt


def flush_sentences(buf: str) -> tuple[list[str], str]:
    parts = SENTENCE_SPLIT_RE.split(buf)
    if len(parts) == 1:
        return [], buf
    return [p for p in parts[:-1] if p.strip()], parts[-1]


# -- model loading ---------------------------------------------------------


def load_model() -> float:
    """Load ConvFill + tokenizer once, resize for <sil>, warm up. Returns ms."""
    global MODEL, TOKENIZER, END_TOKEN_ID, WARMUP_MS, MODEL_DTYPE
    import torch
    from transformers import AutoModelForCausalLM, AutoTokenizer

    torch.set_num_threads(THREADS)
    t0 = time.perf_counter()
    TOKENIZER = AutoTokenizer.from_pretrained(MODEL_DIR)
    MODEL = AutoModelForCausalLM.from_pretrained(MODEL_DIR)

    dtype_name = os.environ.get("CONVFILL_DTYPE", "").strip().lower()
    if dtype_name in ("bf16", "bfloat16"):
        MODEL = MODEL.to(torch.bfloat16)
        MODEL_DTYPE = "bf16"
    elif dtype_name in ("fp32", "float32"):
        MODEL = MODEL.to(torch.float32)
        MODEL_DTYPE = "fp32"
    elif dtype_name in ("fp16", "float16"):
        MODEL = MODEL.to(torch.float16)
        MODEL_DTYPE = "fp16"
    else:
        MODEL_DTYPE = str(next(MODEL.parameters()).dtype)

    if TOKENIZER.pad_token is None:
        TOKENIZER.add_special_tokens({"pad_token": "<pad>"})
    TOKENIZER.add_special_tokens({"additional_special_tokens": ["<sil>"]})
    vocab = MODEL.get_input_embeddings().weight.shape[0]
    if len(TOKENIZER) != vocab:
        MODEL.resize_token_embeddings(len(TOKENIZER))
        MODEL.tie_weights()
    MODEL.to("cpu")
    MODEL.tie_weights()
    MODEL.eval()

    # <sil> must survive as a single token id (upstream asserts this for MLX;
    # the HF path must keep the same invariant).
    sil_ids = TOKENIZER.encode("<sil>", add_special_tokens=False)
    if len(sil_ids) != 1:
        raise RuntimeError(f"<sil> did not survive as a single token: {sil_ids}")

    end_ids = TOKENIZER.encode("<|im_end|>", add_special_tokens=False)
    END_TOKEN_ID = end_ids[0] if len(end_ids) == 1 else None

    # Upstream warmup: a tiny greedy generate.
    with torch.no_grad():
        ids = TOKENIZER("hello", return_tensors="pt")["input_ids"]
        MODEL.generate(
            input_ids=ids,
            max_new_tokens=8,
            do_sample=False,
            pad_token_id=TOKENIZER.pad_token_id,
        )
    WARMUP_MS = (time.perf_counter() - t0) * 1000
    return WARMUP_MS


def kokoro_pipeline(lang: str):
    with _PIPE_LOCK:
        if lang not in _PIPELINES:
            from kokoro import KPipeline

            _PIPELINES[lang] = KPipeline(lang_code=lang, device="cpu")
        return _PIPELINES[lang]


def synthesize(text: str, voice: str, lang: str, speed: float) -> bytes:
    """Kokoro PCM (24 kHz mono int16) for one sentence."""
    import numpy as np

    pipeline = kokoro_pipeline(lang or "b")
    chunks = []
    for _, _, audio in pipeline(text, voice=voice, speed=speed):
        arr = audio.detach().cpu().numpy() if hasattr(audio, "detach") else np.asarray(audio)
        chunks.append(np.asarray(arr, dtype="float32").flatten())
    if not chunks:
        return b""
    samples = np.concatenate(chunks)
    pcm = (np.clip(samples, -1.0, 1.0) * 32767).astype("<i2")
    return pcm.tobytes()


# -- generation -------------------------------------------------------------


def generate_sentences(prompt: str, cancel: threading.Event):
    """Yield sentences as they are generated; stop at <end> or on cancel."""
    import torch
    from transformers import TextIteratorStreamer

    encoded = TOKENIZER(prompt, return_tensors="pt", padding=False, truncation=False)
    input_ids = encoded["input_ids"]
    streamer = TextIteratorStreamer(TOKENIZER, skip_prompt=True, skip_special_tokens=False)
    gen_kwargs: dict = {
        "input_ids": input_ids,
        "max_new_tokens": 256,
        "do_sample": False,
        "top_p": None,
        "top_k": None,
        "pad_token_id": TOKENIZER.pad_token_id,
        "streamer": streamer,
    }
    if END_TOKEN_ID is not None:
        gen_kwargs["eos_token_id"] = END_TOKEN_ID

    gen_error: list[BaseException] = []

    def _run() -> None:
        try:
            with torch.no_grad():
                MODEL.generate(**gen_kwargs)
        except BaseException as exc:  # noqa: BLE001 - reported to the stream
            gen_error.append(exc)
        finally:
            try:
                streamer.end()
            except Exception:  # noqa: BLE001
                pass

    thread = threading.Thread(target=_run, daemon=True)
    thread.start()

    buf = ""
    hit_end = False
    try:
        for chunk in streamer:
            if not chunk:
                continue
            buf += chunk
            if END_STR in buf:
                buf = buf.split(END_STR, 1)[0]
                hit_end = True
            sentences, buf = flush_sentences(buf)
            for sentence in sentences:
                sentence = _clean(sentence)
                if sentence:
                    yield sentence
            if hit_end:
                break
            if cancel.is_set():
                break
    finally:
        thread.join()

    if gen_error:
        raise gen_error[0]

    tail = _clean(buf)
    if tail:
        yield tail


# -- session/turn bookkeeping ------------------------------------------------


def session_for(session_id: str) -> SessionDialogue:
    with _SESSION_LOCK:
        state = _SESSIONS.get(session_id)
        if state is None:
            state = SessionDialogue()
            _SESSIONS[session_id] = state
        return state


def health() -> dict:
    rss_kb = ""
    try:
        with open("/proc/self/status", encoding="utf-8") as handle:
            for line in handle:
                if line.startswith("VmRSS:"):
                    rss_kb = line.split()[1]
                    break
    except OSError:
        pass
    return {
        "ready": MODEL is not None,
        "model_dir": MODEL_DIR,
        "dtype": MODEL_DTYPE,
        "threads": THREADS,
        "warmup_ms": round(WARMUP_MS, 1) if WARMUP_MS is not None else None,
        "kokoro_langs": sorted(_PIPELINES.keys()),
        "sessions": len(_SESSIONS),
        "turns": len(_TURNS),
        "rss_kb": int(rss_kb) if rss_kb else None,
    }


# -- HTTP --------------------------------------------------------------------


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "convfill-talker/1.0"

    def log_message(self, fmt: str, *args) -> None:  # noqa: A003
        sys.stderr.write("[sidecar] " + (fmt % args) + "\n")

    def _send_json(self, obj: dict, code: int = 200) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        try:
            return json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            return {}

    def do_GET(self) -> None:  # noqa: N802
        if self.path.split("?", 1)[0] == "/health":
            self._send_json(health())
        else:
            self._send_json({"error": "not found"}, 404)

    def do_POST(self) -> None:  # noqa: N802
        payload = self._read_json()
        path = self.path.split("?", 1)[0]
        if path == "/session/reset":
            session_id = str(payload.get("session_id") or "")
            with _SESSION_LOCK:
                state = _SESSIONS.get(session_id)
            if state is not None:
                state.reset()
            self._send_json({"reset": True, "session_id": session_id})
        elif path == "/turn/start":
            self._turn_start(payload)
        elif path == "/turn/thought":
            self._turn_thought(payload)
        elif path == "/turn/commit":
            self._turn_commit(payload)
        elif path == "/turn/cancel":
            self._turn_cancel(payload)
        else:
            self._send_json({"error": "not found"}, 404)

    # -- endpoints -----------------------------------------------------

    def _turn_start(self, payload: dict) -> None:
        session_id = str(payload.get("session_id") or "")
        user_text = str(payload.get("user_text") or "").strip()
        if not session_id or not user_text:
            self._send_json({"error": "session_id and user_text are required"}, 400)
            return
        state = session_for(session_id)
        state.update_user_state(user_text)
        reap_turns()
        turn = TurnState(session_id, user_text)
        with _TURN_LOCK:
            _TURNS[turn.turn_id] = turn
        self._send_json({"turn_id": turn.turn_id, "user_turn": user_text})

    def _turn_thought(self, payload: dict) -> None:
        turn_id = str(payload.get("turn_id") or "")
        with _TURN_LOCK:
            turn = _TURNS.get(turn_id)
        if turn is None:
            self._send_json({"error": "unknown turn_id"}, 404)
            return
        thought = str(payload.get("thought") or "").strip() or "<sil>"
        voice = str(payload.get("voice") or "bm_george")
        lang = str(payload.get("lang") or "b")
        try:
            speed = float(payload.get("speed") or 1.0)
        except (TypeError, ValueError):
            speed = 1.0

        state = session_for(turn.session_id)
        turn.touch()
        prompt = build_prompt(state.get_history(), turn.user_turn, turn.responses, thought)

        # Chunked NDJSON: one line per sentence as it is generated+synthesized.
        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()

        def write_line(obj: dict) -> None:
            data = (json.dumps(obj, ensure_ascii=False) + "\n").encode()
            self.wfile.write(b"%X\r\n" % len(data) + data + b"\r\n")
            self.wfile.flush()

        t0 = time.perf_counter()
        first_sentence_ms: float | None = None
        sentences: list[str] = []
        cancelled = False
        try:
            for sentence in generate_sentences(prompt, turn.cancel):
                if first_sentence_ms is None:
                    first_sentence_ms = (time.perf_counter() - t0) * 1000
                pcm = synthesize(sentence, voice, lang, speed)
                write_line(
                    {
                        "type": "fragment",
                        "text": sentence,
                        "pcm_b64": base64.b64encode(pcm).decode() if pcm else "",
                    }
                )
                sentences.append(sentence)
        except (BrokenPipeError, ConnectionResetError):
            pass

        cancelled = turn.cancel.is_set()
        if sentences:
            turn.responses.append(" ".join(sentences).strip())
            turn.thoughts.append(thought)
        try:
            write_line(
                {
                    "type": "done",
                    "first_sentence_ms": round(first_sentence_ms, 1)
                    if first_sentence_ms is not None
                    else None,
                    "generate_ms": round((time.perf_counter() - t0) * 1000, 1),
                    "sentences": len(sentences),
                    "cancelled": cancelled,
                }
            )
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _turn_commit(self, payload: dict) -> None:
        turn_id = str(payload.get("turn_id") or "")
        with _TURN_LOCK:
            turn = _TURNS.pop(turn_id, None)
        if turn is None:
            self._send_json({"error": "unknown turn_id"}, 404)
            return
        state = session_for(turn.session_id)
        response = " ".join(turn.responses).strip()
        state.update_response_state(response)
        state.update_thoughts_state(turn.thoughts)
        self._send_json(
            {
                "user_turn": turn.user_turn,
                "response": response,
                "thoughts": turn.thoughts,
            }
        )

    def _turn_cancel(self, payload: dict) -> None:
        turn_id = str(payload.get("turn_id") or "")
        with _TURN_LOCK:
            turn = _TURNS.pop(turn_id, None)
        if turn is not None:
            turn.cancel.set()
        self._send_json({"cancelled": turn is not None, "turn_id": turn_id})


def main() -> int:
    print(f"[sidecar] loading ConvFill from {MODEL_DIR}", flush=True)
    warmup_ms = load_model()
    print(f"[sidecar] model ready in {warmup_ms:.0f} ms", flush=True)
    # Warm both voice families the console ships (b=British, f=French).
    for lang in ("b", "f"):
        kokoro_pipeline(lang)
    print(f"[sidecar] kokoro pipelines warm: {sorted(_PIPELINES)}", flush=True)

    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    server.daemon_threads = True
    print(f"[sidecar] serving on 127.0.0.1:{PORT}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())