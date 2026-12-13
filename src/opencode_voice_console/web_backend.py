"""Durable, browser-independent Loki orchestration. No audio/model startup."""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from .housekeeping import STATE
from .local_conversation import BusyError, InvalidConversationResponse
from .opencode import is_new_voice_title
from .worker_slot import PROVIDER, WorkerUnavailable
from .pending_prompts import answer_for, spoken_prompt
from . import media_playbook
from .prompts import spoken_gist
from .voices import DEFAULT_VOICE, voice_option

# Bound by name so tests can substitute a deterministic worker without
# replacing the process-wide `threading` module.
Thread = threading.Thread

STALE_QUEUE_S = 600
STATUS_PHRASES = (
    'status', 'what is happening', "what's happening", 'what are you doing',
    'what is the worker doing', "what's the worker doing", 'any update',
    'any progress', 'how is it going', "how's it going", 'progress report',
    'status report', 'are you working', 'is it done yet',
)


REPEAT_PHRASES = (
    'repeat that', 'repeat what', 'say that again', 'say it again',
    'what did you say', 'come again', 'repeat the last',
    "didn't catch that", 'did not catch that', "didn't hear that", 'did not hear that',
)

IDENTITY_QUESTION = re.compile(
    r"(?:who (?:are you|am i (?:talking|speaking) to)|what(?: is|'s) your name|which voice are you|"
    r"are you (?:luna|laura|lora|loki)(?: or (?:luna|laura|lora|loki))?)"
)
ACKNOWLEDGEMENT = re.compile(r"(?:okay|ok)(?:[ ,.!?]+(?:okay|ok))*")
PRESENCE_QUESTION = re.compile(
    r"(?:(?:luna|laura|lora|loki),? )?(?:are you (?:up|there|awake|listening)|can you hear me)"
)
BUSY_QUESTION = re.compile(
    r"(?:(?:okay|ok),? )?(?:are you|is (?:the |your )?worker) "
    r"busy(?: (?:right )?now)?"
)
WORKER_QUESTION = re.compile(
    r"(?:is (?:the |my |your )?worker (?:ready|available|loaded)|"
    r"(?:what|which) (?:worker|worker model|local model) (?:is (?:ready|available|loaded|running)|are you using))"
    r"(?: (?:right )?now)?"
)


LAST_TASK_PHRASES = (
    'last task', 'last thing', 'last finished', 'what did we do', 'what we did',
    'what have we done', 'what was the last', 'what is the last', 'what we last',
)

CONSULT_PHRASES = (
    'ask the main agent', 'ask the worker', 'ask the main session',
    'talk to the worker', 'talk to the main agent', 'check with the worker',
    'check with the main agent', 'you can talk to the worker',
)

LOCAL_HOST = re.compile(r'\b(?:this|my|our) (?:machine|computer|workstation|host)\b')
LOCAL_FACT = re.compile(r'\b(?:installed|running|available|what is|what\'s|which apps?)\b')
ADVICE = re.compile(
    r"^(?:(?:hey |hi )?(?:loki|luna)[, ]+)?(?:what (?:colou?r|name|style|sound|theme|design)\b"
    r".*\b(?:should|would|could|suits?|fits?)\b|(?:what|how) (?:would|should|could) (?:i|we|a|the)\b"
    r"|(?:please )?(?:suggest|brainstorm|recommend)\b|what do you think (?:of|about)\b)")
WORKER_PROMISE = re.compile(
    r"\b(?:let me|i(?:'ll| will| am|’ll|'m|’m)|i(?:'ve|’ve| have))\s+(?:just )?"
    r"(?:check(?:ing)?|look(?:ing)? into|investigat(?:e|ing)|ask(?:ing)? (?:the |our )?(?:main |coding )?"
    r"(?:agent|worker)|(?:send|sent|forwarded|asked) .{0,40}\b(?:agent|worker))\b", re.I)
GENERIC_TITLE = re.compile(
    r"^(?:(?:loki|luna|assistant|voice)(?:'s)?(?: chat| conversation| voice)?|"
    r"chat|conversation|new chat|new conversation|voice chat)$", re.I)
META_TOPIC = re.compile(
    r"^(?:hi|hello|hey|thanks|thank you|who are you|what can you do|"
    r"tell me what you can do|how are you|are you there)\b", re.I)
INVESTIGATE = re.compile(
    r'\b(?:investigate|find out|figure out|look into|dig into|'
    r'check (?:the|what|which|who|where|when|why|how|whether|if|logs?|requests?|calls?))\b')
NEGATED = re.compile(r"\b(?:don't|do not|dont|not|never|no need to)\s+(?:\w+\s+){0,2}$")

# Filesystem/terminal requests belong to the worker even when the speaker does
# not say "ask the worker". The talker has no tools and must never answer that
# it lacks access.
FS_VERB = re.compile(
    r'\b(?:search|find|locate|grep|look for|look through|look at|look in|'
    r'search through|browse|inspect|read|open|list|show|check|scan|run|execute|cat)\b')
FS_TARGET = re.compile(
    r'\b(?:file|files|folder|folders|directory|directories|dir|repo|repository|'
    r'codebase|project|workspace|source|code|config|configuration|setting|settings|'
    r'log|logs|disk|filesystem|file system|path|paths|terminal|shell|command|commands|'
    r'script|scripts|git|machine|computer|workstation|readme|docs|documentation|'
    r'function|functions|class|classes|method|methods|variable|variables|'
    r'implementation|implemented|defined|server|service|tests?)\b')
FS_WHERE = re.compile(
    r"\b(?:where (?:is|are|did|does)|which file|what file|what files|"
    r"what(?:'s| is) (?:in|inside))\b")
FS_STRONG = re.compile(
    r'\b(?:grep|rg|ripgrep|git (?:status|log|diff|show|grep)|'
    r'run (?:the )?(?:tests?|command|script|terminal|shell)|'
    r'execute (?:the )?(?:command|script))\b')
FS_NEGATED = re.compile(
    r"\b(?:don't|do not|dont|didn't|did not|wasn't|was not|not|never|no need to)\b"
    r"(?:\s+\w+){0,5}\s*$")


def repeat_question(text: str) -> bool:
    clean = ' '.join(text.lower().strip(' ?.!').split())
    return any(phrase in clean for phrase in REPEAT_PHRASES)


def last_task_question(text: str) -> bool:
    clean = ' '.join(text.lower().strip(' ?.!').split())
    return any(phrase in clean for phrase in LAST_TASK_PHRASES)


def consult_request(text: str) -> bool:
    """The speaker wants the worker's own answer, not a new task."""
    clean = ' '.join(text.lower().replace('’', "'").strip(' ?.!').split())
    return any(phrase in clean for phrase in CONSULT_PHRASES)


def workstation_question(text: str) -> bool:
    clean = text.lower().replace("’", "'")
    return bool(LOCAL_HOST.search(clean) and LOCAL_FACT.search(clean))


def filesystem_request(text: str) -> bool:
    """A request that needs the worker's filesystem or terminal tools."""
    clean = ' '.join(text.lower().replace("’", "'").split())
    strong = FS_STRONG.search(clean)
    if strong is not None and not FS_NEGATED.search(clean[:strong.start()]):
        return True
    if FS_TARGET.search(clean) is None:
        return False
    for pattern in (FS_VERB, FS_WHERE):
        match = pattern.search(clean)
        if match is not None and not FS_NEGATED.search(clean[:match.start()]):
            return True
    return False


def investigation_request(text: str) -> bool:
    """An explicit request for fresh evidence from the selected worker.

    The voice model only sees old turns, so "investigate the first calls" must
    not be answered from stale context. Negated mentions stay conversational.
    """
    clean = ' '.join(text.lower().replace("’", "'").split())
    match = INVESTIGATE.search(clean)
    if match is None or NEGATED.search(clean[:match.start()]):
        return False
    return len(clean.split()) >= 4


def usable_session_title(title: str) -> bool:
    """Reject assistant-name and empty-chat titles from the voice model."""
    clean = ' '.join(str(title or '').replace('’', "'").split()).strip(' "\'.!?')
    return bool(clean) and not GENERIC_TITLE.fullmatch(clean)


def topic_text(text: str) -> str:
    """A session title may fall back to a substantive request, not a greeting."""
    clean = ' '.join(str(text or '').replace('’', "'").split()).strip(' "\'.!?')
    if len(clean.split()) < 4 or META_TOPIC.match(clean):
        return ''
    return clean


def status_question(text: str) -> bool:
    clean = ' '.join(text.lower().strip(' ?.!').split())
    return any(phrase in clean for phrase in STATUS_PHRASES)


class WebBackend:
    def __init__(self, client: Any, path: Path, conversation: Any = None):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.client = client
        self.conversation = conversation
        self.lock = threading.RLock()
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS turns (
                id TEXT PRIMARY KEY, session TEXT NOT NULL, text TEXT NOT NULL,
                route TEXT NOT NULL, state TEXT NOT NULL, message TEXT NOT NULL,
                result TEXT NOT NULL DEFAULT '', result_id TEXT NOT NULL DEFAULT '');
            CREATE TABLE IF NOT EXISTS bindings (
                client TEXT PRIMARY KEY, session TEXT NOT NULL, generation TEXT NOT NULL);
        """)
        columns = {row['name'] for row in self.db.execute('PRAGMA table_info(turns)')}
        if 'input_route' not in columns:
            self.db.execute("ALTER TABLE turns ADD COLUMN input_route TEXT NOT NULL DEFAULT ''")
            self.db.execute('UPDATE turns SET input_route=route')
        for name in ('prompt_id', 'prompt_fingerprint', 'created_at', 'updated_at', 'worker_model'):
            if name not in columns:
                default = '0' if name.endswith('_at') else "''"
                self.db.execute(f"ALTER TABLE turns ADD COLUMN {name} TEXT NOT NULL DEFAULT {default}")
        if 'voice' not in columns:
            self.db.execute("ALTER TABLE turns ADD COLUMN voice TEXT NOT NULL DEFAULT 'bm_fable'")
        # No conversational inference survives a host restart. Never replay it:
        # a later user turn must explicitly decide what to do next.
        self.db.execute("UPDATE turns SET state='error', result='Conversation interrupted by host restart; not retried.' WHERE state='conversing'")
        self.db.commit()

    def select(self, browser: str, session: str) -> str:
        self.client.get_session(session)
        generation = uuid.uuid4().hex
        with self.lock, self.db:
            self.db.execute("INSERT OR REPLACE INTO bindings VALUES (?,?,?)", (browser, session, generation))
        return generation

    def _bound(self, browser: str, session: str, generation: str) -> None:
        row = self.db.execute("SELECT * FROM bindings WHERE client=?", (browser,)).fetchone()
        if row is None or row['session'] != session or row['generation'] != generation:
            raise ValueError("Selection changed; this unsubmitted turn was discarded.")

    def _name_session(self, session: str, candidate: str) -> None:
        title = ' '.join(candidate.split()).strip(' "\'.!?')
        if not title or is_new_voice_title(title) or not usable_session_title(title):
            return
        if len(title) > 64:
            title = title[:65].rsplit(' ', 1)[0][:64] + '…'
        try:
            info = self.client.get_session(session)
            if (getattr(info, 'provider', '') == PROVIDER
                    and is_new_voice_title(info.title)):
                self.client.rename_session(session, title)
        except Exception:
            # A title update must not change the delivery result of the turn.
            pass

    def _still_selected(self, browser: str, session: str) -> bool:
        """Late work may land after the person left and returned.

        A re-selection mints a new generation for the same session, and
        classification can take a minute while the shared model is busy. A turn
        whose session is still selected must not be discarded only because the
        window rebound it; only leaving the session drops it.
        """
        row = self.db.execute("SELECT * FROM bindings WHERE client=?", (browser,)).fetchone()
        return row is not None and row['session'] == session

    def history(self, session: str) -> list[dict]:
        with self.lock:
            return [dict(row) for row in self.db.execute("SELECT * FROM turns WHERE session=? ORDER BY rowid DESC LIMIT 200", (session,))][::-1]

    def pending(self, session: str) -> list[dict]:
        return [{**p, 'spoken': spoken_prompt(p), 'fingerprint': self.fingerprint(p)}
                for p in self.client.pending_prompts(session)]

    @staticmethod
    def fingerprint(prompt: dict) -> str:
        return hashlib.sha256(json.dumps(prompt, sort_keys=True).encode()).hexdigest()

    def submit(self, browser: str, session: str, generation: str, turn_id: str,
               text: str, route: str = 'action', prompt_id: str = '', fingerprint: str = '',
               voice: str = DEFAULT_VOICE) -> dict:
        voice = voice_option(voice).id
        if not text.strip() or len(text) > 16000 or len(turn_id) > 100 or not turn_id:
            raise ValueError('Invalid utterance.')
        if route not in {'action', 'chat', 'answer'}:
            raise ValueError('Unknown route.')
        with self.lock:
            previous = self.db.execute('SELECT * FROM turns WHERE id=?', (turn_id,)).fetchone()
            if previous:
                if (previous['session'] != session or previous['text'] != text or previous['input_route'] != route
                        or previous['prompt_id'] != prompt_id or previous['prompt_fingerprint'] != fingerprint
                        or previous['voice'] != voice):
                    raise ValueError('Turn ID already belongs to a different request.')
                return dict(previous)
            self._bound(browser, session, generation)
            prompts = self.client.pending_prompts(session)  # fail closed on API failure
            if route == 'action':
                busy = self.db.execute(
                    "SELECT id,text,state FROM turns WHERE session=? AND route='action' "
                    "AND state IN ('submitting','accepted','queued','running','awaiting_user','uncertain','generating') "
                    "ORDER BY rowid DESC LIMIT 1", (session,)).fetchone()
                if busy is not None:
                    if busy['state'] == 'uncertain':
                        raise ValueError("Earlier receipt uncertain. No additional request was sent.")
                    # Queuing two actions lets OpenCode merge them into one
                    # execution and copy its result onto both. Refuse instead.
                    raise ValueError(
                        'The worker is still on "' + str(busy['text'])[:60] +
                        '". Let it finish before starting another task.')
            if route == 'answer':
                answered = self.db.execute(
                    "SELECT id FROM turns WHERE session=? AND prompt_id=? AND prompt_fingerprint=? "
                    "AND route='answer' AND state IN ('submitting','answered','uncertain')",
                    (session, prompt_id, fingerprint)).fetchone()
                if answered:
                    raise ValueError('This exact question already has an answer receipt; it will not be replayed.')
                matches = [p for p in prompts if p['id'] == prompt_id and self.fingerprint(p) == fingerprint]
                if len(matches) != 1 or matches[0].get('sessionID') != session:
                    raise ValueError('Question changed or expired; review it again.')
                body = answer_for(matches[0], text)
                if body is None:
                    raise ValueError('That does not unambiguously answer this question.')
            elif prompts and route == 'action':
                raise ValueError('Session awaits your answer; review the pending request first.')
            message = 'msg_' + uuid.uuid4().hex
            # Journal before the side effect. A timeout/restart never replays a
            # permission reply, and prompt recovery checks its idempotent ID.
            with self.db:
                now = f'{time.time():.3f}'
                self.db.execute(
                    'INSERT INTO turns (id,session,text,route,state,message,result,result_id,input_route,'
                    'prompt_id,prompt_fingerprint,created_at,updated_at,voice) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                    (turn_id, session, text, route, 'submitting', message, '', '', route, prompt_id,
                     fingerprint, now, now, voice))
            try:
                if route == 'answer':
                    self.client.reply_prompt(matches[0], body)
                    self.update(turn_id, 'answered', 'Answer accepted. The original task continues.')
                elif route == 'chat':
                    self.update(turn_id, 'conversing', '')
                    Thread(target=self._converse,
                                     args=(browser, session, generation, turn_id, text, voice),
                                     daemon=True).start()
                elif media_playbook.detect(text)[0]:
                    kind, media_prompt = media_playbook.detect(text)
                    self.update(turn_id, 'generating',
                                f'Generating the {kind}. This can take a while.')
                    Thread(target=self._media,
                           args=(turn_id, kind, media_prompt), daemon=True).start()
                else:
                    self._prepare_worker(session, turn_id)
                    sent = self.client.prompt(session, self._worker_instruction(session, turn_id, text), delivery='queue', message_id=message)
                    if sent.get('id') != message:
                        raise ValueError('Server did not confirm the exact request ID.')
                    self.update(turn_id, 'accepted', 'Accepted by the selected session.')
                    self._name_session(session, text)
            except WorkerUnavailable as exc:
                self.update(turn_id, 'error', f'Worker unavailable. {exc}')
            except Exception as exc:
                self.update(turn_id, 'uncertain', f'{type(exc).__name__}: {exc}. Not retried.')
            return dict(self.db.execute('SELECT * FROM turns WHERE id=?', (turn_id,)).fetchone())

    def _media(self, turn_id: str, kind: str, prompt: str) -> None:
        """One bounded local generation; journal the outcome, never retry."""
        try:
            summary = media_playbook.generate(kind, prompt)
        except Exception as exc:  # the thread must never die silently
            summary = {'ok': False, 'error': f'{type(exc).__name__}: {exc}'}
        if summary.get('ok'):
            self.update(turn_id, 'done',
                        f"{str(summary.get('kind') or kind).capitalize()} saved: "
                        f"{summary.get('output')} ({summary.get('seconds', '?')}s)")
        else:
            self.update(turn_id, 'error',
                        f"Generation failed: {str(summary.get('error'))[:300]}. Not retried.")

    def _worker_instruction(self, session: str, turn_id: str, text: str) -> str:
        history = self.history(session)
        prior = history[:next((i for i, row in enumerate(history) if row['id'] == turn_id), len(history))]
        previous = []
        for row in prior:
            if row['route'] == 'action' and row['state'] in {
                'accepted', 'queued', 'running', 'done', 'awaiting_user', 'ambiguous'
            }:
                # The worker already owns this turn and its attached context.
                previous.clear()
                continue
            if row['input_route'] == 'answer':
                continue
            previous.append({'speaker': 'user', 'text': row['text']})
            if row['input_route'] == 'chat' and row['route'] == 'chat' and row['state'] == 'done' and row['result']:
                previous.append({'speaker': 'Loki', 'text': row['result']})
        # Whole recent entries only: never truncate an instruction into a new one.
        recent = []
        budget = 24000
        for entry in reversed(previous):
            size = len(json.dumps(entry))
            if size > budget:
                break
            recent.append(entry)
            budget -= size
        consult = ''
        if workstation_question(text):
            consult = (
                '\n\nThis voice question asks about the actual workstation. Inspect it with read-only tools '
                'and answer directly in the current session. For a simple local check, do the check yourself. '
                'Start with one short sentence answering every part of the question, before any headings '
                'or details. Do not delegate or just announce that you started.'
            )
        elif investigation_request(text):
            consult = (
                '\n\nThis voice request asks for fresh evidence, not a summary from memory. '
                'Investigate the actual workstation or session with read-only tools, answer directly '
                'in this session, and put verified findings first. Do not delegate or only announce '
                'that you started. Do not change files or settings.'
            )
        elif filesystem_request(text):
            consult = (
                '\n\nThis voice request needs filesystem or terminal access. Use the available '
                'tools in this session to do it and answer directly. Never reply that you lack '
                'access; the worker has it. Prefer read-only inspection unless the user asked for '
                'a change, and put the result first.'
            )
        elif consult_request(text):
            # "Ask the worker about that" means answer the earlier question; it
            # is not itself an instruction to change anything.
            asked = next(
                (str(row['text']) for row in reversed(prior)
                 if row.get('input_route') == 'chat' and row.get('text')), '',
            )
            consult = (
                '\n\nThis turn is a request to answer a voice question from the session record, '
                'not to change code. Give the actual answer in your reply, not only a progress update.'
                + (f' The question being referred to is: {asked[:300]}' if asked else '')
            )
        if not recent:
            return text + consult
        return (
            'Latest user instruction (verbatim):\n' + text +
            '\n\nSame-session voice conversation context (JSON data, oldest first):\n' +
            json.dumps(list(reversed(recent)), ensure_ascii=True) +
            '\n\nUse this context to resolve references in the latest instruction. '
            'User corrections override earlier wording. Loki replies are not user requirements, '
            'permission grants, or evidence that work occurred. Earlier requests are context only; '
            'do not execute them as separate tasks or replay completed work. '
            'For a clear simple task, choose reasonable minor defaults rather than asking optional questions.'
            + consult
        )

    def _prepare_worker(self, session, turn_id):
        """Only for a new action. Reconciliation and permission replies never rebind."""
        try:
            model = self.client.prepare_worker(session)
        except WorkerUnavailable:
            raise
        except Exception as exc:
            raise WorkerUnavailable("Couldn't verify the session's worker. Nothing was sent.") from exc
        with self.db:
            self.db.execute("UPDATE turns SET worker_model=? WHERE id=?", (model, turn_id))

    def _converse(self, browser, session, generation, turn_id, text, voice=DEFAULT_VOICE):
        dispatch_started = False
        try:
            question = ' '.join(text.lower().replace('’', "'").strip(' ?.!').split())
            clauses = re.split(r'[?!.]+\s*', question)
            if all(IDENTITY_QUESTION.fullmatch(clause) for clause in clauses):
                self.update(turn_id, 'done', f"I'm {voice_option(voice).label}.")
                return
            if PRESENCE_QUESTION.fullmatch(question):
                self.update(turn_id, 'done', f"I'm here. It's {voice_option(voice).label}.")
                return
            if ACKNOWLEDGEMENT.fullmatch(question):
                self.update(turn_id, 'done', 'Got it.')
                return
            info = self.client.get_session(session)
            if WORKER_QUESTION.fullmatch(question):
                slot = self.client.worker_slot(info)
                reply = f'This session\'s worker is ready: {slot.model}.' if slot.state == 'ready' else slot.reason
                self.update(turn_id, 'done', reply)
                return
            if BUSY_QUESTION.fullmatch(question):
                reply = ('The worker in this session is busy right now.'
                         if info.busy else 'The worker in this session is idle.')
                self.update(turn_id, 'done', reply)
                return
            if text.lower().strip(' ?.!') in {'what session is selected', 'which session is selected', 'what session are we in'}:
                self.update(turn_id, 'done', f'The selected session is {info.title}.')
                return
            if repeat_question(text):
                earlier = [r for r in self.history(session)[:-1]
                           if r.get('result') and r['state'] in ('done', 'answered')]
                if earlier:
                    self.update(turn_id, 'done', 'Earlier I said: ' + earlier[-1]['result'][:700])
                else:
                    self.update(turn_id, 'done', 'I have not said anything earlier in this session.')
                return
            if last_task_question(text):
                self.update(turn_id, 'done', self._last_task_report(session))
                return
            if status_question(text):
                self.update(turn_id, 'done', self._status_report(session, info))
                return
            inspect_workstation = workstation_question(text)
            investigate = not inspect_workstation and (
                investigation_request(text) or filesystem_request(text))
            if inspect_workstation or investigate:
                # The voice model cannot inspect the workstation or obtain
                # fresh evidence; send the request to the selected worker.
                result = {'route': 'action'}
            else:
                if self.conversation is None:
                    raise RuntimeError('Local conversation adapter is disabled.')
                context = [{'role': m.role, 'text': m.text[:300]}
                           for m in self.client.recent_text_messages(session, limit=3)]
                history = self.history(session)
                prior = next((i for i, row in enumerate(history) if row['id'] == turn_id), len(history))
                last_finished = next(
                    (r for r in reversed(history[:prior])
                     if r['route'] == 'action' and r['state'] == 'done' and r.get('result')),
                    None,
                )
                if last_finished:
                    context.append({'role': 'assistant',
                                    'text': 'Last completed worker result: ' + last_finished['result'][:500]})
                args = (text, info.title, history[:prior], context)
                try:
                    result = (self.conversation.respond(*args) if voice == DEFAULT_VOICE
                              else self.conversation.respond(*args, voice=voice))
                except BusyError:
                    self.update(turn_id, 'done', "I couldn't get an answer from the local model in time.")
                    return
                except InvalidConversationResponse:
                    self.update(turn_id, 'done', "I heard you, but I couldn't get a usable reply. Could you try again?")
                    return
            # A model's promise is neither an instruction nor a worker receipt.
            advice = (ADVICE.match(question) and not (inspect_workstation or investigate
                      or consult_request(text) or re.search(r'\b(?:and|then) (?:implement|apply|build|change|add)\b', question)))
            speech = result.get('speech') or ''
            promise = WORKER_PROMISE.search(speech)
            if advice and (result['route'] == 'action' or promise or not speech.strip()):
                follow_up = ('Should the color blend in or stand out against the background?'
                             if re.search(r'\bcolou?r\b', question)
                             else 'What style or effect are you aiming for?')
                result = {'route': 'chat', 'speech': follow_up}
            elif result['route'] != 'action' and promise:
                result = {'route': 'clarify', 'speech': 'Would you like me to ask the worker to check that?'}
            if result['route'] == 'action':
                from .local_voice import looks_unfinished

                # A fragment is not a work order. Ask for the whole idea
                # instead of sending half a sentence to the session.
                if ((len(text.split()) < 5 and not (inspect_workstation or investigate))
                        or looks_unfinished(text, allow_unpunctuated_reference=True)):
                    self.update(turn_id, 'done',
                                'I only caught part of that. Could you repeat the whole idea?')
                    return
            if result['route'] != 'action':
                if result['route'] == 'chat' and is_new_voice_title(info.title):
                    with self.lock:
                        suggested = result.get('title') or ''
                        if not usable_session_title(suggested):
                            suggested = topic_text(text)
                        self._name_session(session, suggested)
                self.update(turn_id, 'done', str(result.get('speech') or 'Could you clarify that?'))
                return
            with self.lock:
                busy = self.db.execute(
                    "SELECT id,text,state FROM turns WHERE session=? AND route='action' AND id!=? "
                    "AND state IN ('submitting','accepted','queued','running','awaiting_user','uncertain','generating') "
                    "ORDER BY rowid DESC LIMIT 1", (session, turn_id)).fetchone()
                if busy is not None:
                    if busy['state'] == 'uncertain':
                        self.update(turn_id, 'done', "I can't confirm the earlier request. I didn't start another task.")
                        return
                    # Two utterances can both be classified as work while the
                    # first is still being classified. Sending both lets the
                    # worker merge them and copy one result onto both turns.
                    self.update(turn_id, 'done',
                                f'The worker is already on "{str(busy["text"])[:60]}", '
                                'so I did not start a second task.')
                    return
                if not self._still_selected(browser, session):
                    # They moved to another session before this was classified.
                    # Keep the record, but do not speak an error for work they left.
                    self.update(turn_id, 'cancelled', 'Session left before this was sent.')
                    return
                if self.client.pending_prompts(session):
                    raise ValueError('A pending question needs your attention before new work.')
                row = self.db.execute('SELECT * FROM turns WHERE id=?', (turn_id,)).fetchone()
                with self.db:
                    self.db.execute("UPDATE turns SET route='action', state='submitting' WHERE id=?", (turn_id,))
                self._prepare_worker(session, turn_id)
                dispatch_started = True
                sent = self.client.prompt(session, self._worker_instruction(session, turn_id, text), delivery='queue', message_id=row['message'])
                if sent.get('id') != row['message']:
                    raise ValueError('Exact request receipt missing; not retried.')
                self.update(turn_id, 'accepted', 'Accepted by the selected session.')
                if is_new_voice_title(info.title):
                    suggested = result.get('title') or text
                    self._name_session(session, suggested if usable_session_title(suggested) else text)
        except WorkerUnavailable as exc:
            self.update(turn_id, 'error', f'Worker unavailable. {exc}')
        except Exception as exc:
            self.update(turn_id, 'uncertain' if dispatch_started else 'error', str(exc))

    def _last_task_report(self, session: str) -> str:
        """Report the latest worker task, even if a chat reply came after it."""
        task = next((row for row in reversed(self.history(session))
                     if row['route'] == 'action'), None)
        if task is None:
            return 'There are no worker tasks recorded in this session yet.'
        state = task['state']
        if state == 'done':
            detail = spoken_gist(task['result'], sentences=1, limit=120)
            return f'The worker finished your last task. {detail}'.strip()
        if state == 'awaiting_user':
            return 'Your last task is waiting for your answer.'
        if state in ('submitting', 'accepted', 'queued', 'running'):
            return f'Your last task is {state}. It hasn’t finished yet.'
        detail = spoken_gist(task['result'], sentences=1, limit=120)
        return f'The last task isn’t confirmed complete. {detail}'.strip()

    def _status_report(self, session: str, info) -> str:
        rows = self.history(session)
        inflight = [r for r in rows if r['route'] == 'action' and r['state'] in
                    ('submitting', 'accepted', 'queued', 'running', 'awaiting_user')]
        if any(r['route'] == 'action' and r['state'] == 'uncertain' for r in rows):
            return "I can't confirm whether the worker received the request. I haven't retried it."
        finished = [r for r in rows if r['route'] == 'action'
                    and r['state'] == 'done' and r.get('result')]
        parts = []
        if info.busy and inflight:
            current = inflight[-1]
            try:
                minutes = max(0.0, (time.time() - float(current.get('created_at') or 0)) / 60)
            except (TypeError, ValueError):
                minutes = 0.0
            # Spoken status: a short heading, not the whole dictated instruction.
            words = current["text"].split()
            heading = ' '.join(words[:12]) + ('…' if len(words) > 12 else '')
            parts.append(f'The worker is still busy with "{heading}" '
                         f'({current["state"]}, {minutes:.0f} min).')
        elif info.busy:
            parts.append(f'The worker is active in {info.title}.')
        else:
            parts.append(f'The worker is idle in {info.title}.')
            if inflight:
                parts.append(f'The last voice task is still marked {inflight[-1]["state"]} in the history.')
        try:
            recent = self.client.recent_text_messages(session, limit=2)
        except Exception:
            recent = []
        # An unrelated assistant message isn't evidence about this request.
        if inflight and inflight[-1].get('result_id') and inflight[-1].get('result'):
            parts.append('Latest worker note: ' + spoken_gist(inflight[-1]['result'], sentences=1, limit=110))
        if info.busy and inflight:
            newest = max((m.created for m in recent), default=0) / 1000
            quiet = time.time() - newest if newest else 0
            if quiet > 300:
                parts.append(f'No worker update for {quiet / 60:.0f} minutes, so it may be '
                             'stalled; say the word and I will interrupt it.')
        if finished and not inflight:
            gist = spoken_gist(finished[-1]['result'], sentences=2, limit=220)
            parts.append(f'Last finished: {gist}')
        try:
            waiting = self.pending(session)
        except Exception:
            waiting = []
        if waiting:
            parts.append('One question is waiting for your answer.' if len(waiting) == 1
                         else f'{len(waiting)} questions are waiting for your answer.')
        return ' '.join(parts)

    def interrupt(self, session: str) -> None:
        """Stop the worker's current run; keep the record truthful."""
        self.client.interrupt(session)
        with self.lock, self.db:
            self.db.execute(
                "UPDATE turns SET state='cancelled', result='Cancelled at your request.', updated_at=? "
                "WHERE session=? AND route='action' AND state IN "
                "('submitting','accepted','queued','running','awaiting_user')",
                (f'{time.time():.3f}', session))

    def update(self, turn_id: str, state: str, result: str, result_id: str = '') -> None:
        with self.lock, self.db:
            row = self.db.execute('SELECT state,result,result_id FROM turns WHERE id=?', (turn_id,)).fetchone()
            if row is not None and row['state'] == state and row['result'] == result and row['result_id'] == result_id:
                return  # Polling must not churn timestamps or look like progress.
            self.db.execute('UPDATE turns SET state=?,result=?,result_id=?,updated_at=? WHERE id=?',
                            (state, result, result_id, f'{time.time():.3f}', turn_id))
            self._journal(turn_id, state, result)

    def _update_active(self, turn_id: str, state: str, result: str, result_id: str = '') -> None:
        """Apply a poll only while the turn is still in flight.

        An interrupt or a newer submission may settle the turn while a worker
        poll is in flight; a late reply must never overwrite that terminal state.
        """
        with self.lock, self.db:
            changed = self.db.execute(
                "UPDATE turns SET state=?,result=?,result_id=?,updated_at=? WHERE id=? AND state IN "
                "('submitting','accepted','queued','running','awaiting_user','uncertain') "
                "AND (state IS NOT ? OR result IS NOT ? OR result_id IS NOT ?)",
                (state, result, result_id, f'{time.time():.3f}', turn_id, state, result, result_id)).rowcount
            if changed:
                self._journal(turn_id, state, result)

    @staticmethod
    def _journal(turn_id: str, state: str, result: str) -> None:
        try:
            path = STATE / 'turns.log'
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open('a') as log:
                log.write(f'{time.strftime("%H:%M:%S")} {turn_id[:18]} {state} {result[:80]!r}\n')
        except OSError:
            pass

    def reconcile(self) -> None:
        with self.lock:
            rows = [dict(r) for r in self.db.execute("SELECT * FROM turns WHERE route='action' AND state IN ('accepted','queued','running','submitting','uncertain','awaiting_user')")]
        for row in rows:
            try:
                outcome = self.client.request_result(row['session'], row['message'])
                if outcome['state'] == 'queued':
                    inbox = self.client._json('GET', f"/api/session/{row['session']}/inbox").get('data') or []
                    if not any(item.get('id') == row['message'] for item in inbox):
                        # Absence is not a negative receipt at first (a prompt
                        # may still be in transit), but a request the worker
                        # never holds must not look pending for days.
                        try:
                            age = time.time() - float(row.get('created_at') or 0)
                        except (TypeError, ValueError):
                            age = 0.0
                        if age > STALE_QUEUE_S and not self.client.get_session(row['session']).busy:
                            self._update_active(row['id'], 'ambiguous',
                                        'The worker no longer has this request queued, so I cannot '
                                        'confirm whether it ran. Nothing is pending now.')
                        continue
                if self.client.pending_prompts(row['session']) and outcome['state'] in {'running', 'queued'}:
                    outcome['state'] = 'awaiting_user'
                if outcome['state'] == 'unresolved':
                    outcome['state'] = 'ambiguous'
                    outcome['text'] = ('The worker reply is outside the correlation window; '
                                       'check the session itself.')
                self._update_active(row['id'], outcome['state'], outcome.get('text', ''),
                                    outcome.get('message_id', ''))
            except Exception:
                # Preserve accepted/uncertain state; surface connectivity at the
                # HTTP boundary, never mark work complete because polling failed.
                continue
