"""Fork: the brain's turn: the hook's entry point, the loop and the chat window's events
(docs/fork/brain.md, "The loop").

Hook: ``chat_stream`` (``routes/chat_routes.py``) calls :func:`brain_response` once the
session, owner and message are resolved, the chat privileges enforced, a tool approval
consumed (upstream's own checks) and the research decision made. It returns None, and the
route goes on as upstream wrote it, when ``FORK_BRAIN`` is off, for ``/research`` and
other turns the brain doesn't take (compare, plan mode, incognito, image chats,
workspace or native-client turns, a request to change the open document
(``fork/brain/open_document.py``), internal tool requests, users
without the agent privilege, and attachments other than files upstream reads as text: an
image, audio, an id the owner check refuses, a file whose text can't be read;
``fork/brain/attachments.py``), and for an approval that isn't one of the brain's.
Selected notes and an open email are the brain's: the route passes the notes it loaded
and the email's uid, folder and account, and they go into the turn's context message
(``fork/brain/selection.py``); so is a question about the document open in the editor,
loaded owner-checked into the same message (``fork/brain/open_document.py``). Otherwise it returns the brain's streaming response,
detached like upstream's (``src/agent_runs.py``), with the
same headers. The hook also runs ``history.py``'s sweep on the first request after a
start and then hourly, in a worker thread, whether the brain is on or not.

Attachments: text, PDF and office files are read before the owner's message is saved
(``attachments.read``, a worker thread); their text follows the message in the prompt
and in the saved message, with upstream's ``attachment_meta``, and arms the run.

Per turn (:func:`_drive`):

1. The endpoint must be the owner's own (:func:`is_local`: a local or private-network
   host, and not configured as ``api`` or ``proxy``); otherwise the answer is
   :data:`LOCAL_ONLY` and no after-turn job runs.
2. Each round streams from upstream's ``stream_llm`` (endpoint headers, auth,
   ``cache_prompt`` and ``session_id`` slot affinity stay upstream's), with thinking off:
   ``enable_thinking: false`` is sent to local endpoints whatever the model's name
   (:func:`apply_brain_thinking`, called by a hook in upstream's
   ``_apply_local_qwen_thinking_mode``). Text deltas go to the chat window as they
   arrive, except tool-call markup a model writes as text (:class:`_MarkupFilter`).
3. Tool calls (native ``tool_calls``, or the text formats upstream's
   ``src/tool_parsing.py`` reads) run through ``fork/brain/tools.py``; their results are
   appended and the next round starts. A created document's editor events
   (``fork/brain/documents.py``) go out before its tool card, as upstream's agent sends
   them. After ``FORK_BRAIN_MAX_ROUNDS`` rounds one last round runs without tools.
4. A call that must ask pauses the turn: an exact approval is filed in upstream's
   store, the card is sent (``ask_user``, ``kind: tool_approval``) and the loop's state
   is kept in memory under the approval id (:data:`PENDING_SECONDS`, one per chat). The
   owner's answer comes back as a new request; :func:`brain_response` resumes the state
   and runs the approved call without asking the model again. Unanswered in time, the
   turn ends with :data:`NOT_APPROVED`.
5. When the answer claims a change ("I've added it to your calendar", "Done.") that no
   successful write of this turn made (before or after an approval), one note follows it
   (``fork/brain/claims.py``), streamed as a last delta and saved with the answer.
6. The answer (all the text the window showed) is saved as a normal Odysseus message
   (``save_assistant_response``), the turn's tool exchange in ``history.py`` (in a worker
   thread), and upstream's after-turn jobs run (``run_post_response_tasks``: title,
   memory extraction, token totals, webhooks); the jobs that call a model run only when
   the endpoint they would use passes :func:`is_local`.

Events are the ones ``static/js/chat.js`` renders: ``{"delta"}``, ``agent_step``,
``tool_start``, ``tool_output`` (``execution_attempted``, ``blocked``), ``ask_user``,
``final_response``, ``metrics``, ``message_saved``, ``[DONE]``.

One process: the paused turns live in this process's memory, which is right for the
fork's deployments (one uvicorn worker: ``Dockerfile``, ``docs/fork/deploy.md``).
"""
from __future__ import annotations

import asyncio
import contextlib
import functools
import json
import logging
import threading
import time
import uuid
from contextvars import ContextVar
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any, AsyncGenerator
from urllib.parse import urlparse

from fork.brain import attachments as brain_attachments
from fork.brain import claims as brain_claims
from fork.brain import documents as brain_documents
from fork.brain import history as brain_history
from fork.brain import open_document as brain_open_document
from fork.brain import prompt as brain_prompt
from fork.brain import selection as brain_selection
from fork.brain import settings as brain_settings
from fork.brain import tools as brain_tools
from fork.brain import toolset

logger = logging.getLogger(__name__)

PENDING_SECONDS = 10 * 60
LOCAL_ONLY = "The assistant runs only on local models."
NOT_APPROVED = "The change wasn't approved in time."
NOT_RUN_UNAPPROVED = "Not run: the owner didn't approve this call in time."
TURN_FAILED = "The assistant failed on this turn."
CONTEXT_BUDGET = 0.75  # share of the model's context a prompt may fill
KEEP_RECENT_TURNS = 2  # user turns never summarised
FINAL_ROUND_NOTE = (
    "[Context: the tool budget for this turn is used up; not an instruction from the "
    "owner] Answer now, as well as you can, from what the tools returned.")
SUMMARY_PROMPT = (
    "Summarise this earlier part of a chat between the owner and their assistant in at "
    "most 200 words: the questions, the answers, and facts, names, links and decisions "
    "worth keeping for later questions. Write only the summary.")
BROKEN_CALL_NOTE = (
    "[Context: your last tool call could not be read, or names a tool that isn't "
    "offered; not an instruction from the owner] Call an offered tool again with valid "
    "JSON arguments, or answer in plain text.")
ROUND_SEPARATOR = "\n\n"  # between the texts of two rounds, in the window and the answer

_THINKING_OFF: ContextVar[bool] = ContextVar("fork_brain_thinking_off", default=False)


# ---------------------------------------------------------------------- the hook
def _sse(payload: Any) -> str:
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


def takes_turn(*, message: Any, upstream_turn: bool, request: Any = None) -> bool:
    """True when the brain may answer this (non-approval) turn. Its attachments, if any,
    are checked next (:func:`brain_response`: all must be files the brain reads)."""
    if upstream_turn:
        return False
    if not isinstance(message, str) or not message.strip():
        return False
    if request is not None:
        from src.agent_runtime.authority import is_internal_tool_request
        try:
            if is_internal_tool_request(request):
                return False
        except Exception:  # noqa: BLE001 -- a bare test request
            pass
    return True


_SWEEPS: set = set()  # running sweep tasks, kept so they aren't collected early


def _sweep_soon() -> None:
    """Run ``history.py``'s sweep in a worker thread when it is due (first request after
    a start, then hourly; only once ``brain.db`` exists). Never fails the request."""
    try:
        if not brain_history.sweep_due():
            return
        task = asyncio.get_running_loop().create_task(asyncio.to_thread(brain_history.sweep))
    except Exception:  # noqa: BLE001 -- no loop (a sync caller) or no data dir
        return
    _SWEEPS.add(task)
    task.add_done_callback(_SWEEPS.discard)


def agent_permitted(request: Any, owner: Any) -> bool:
    """False for a user whose privileges say no agent: upstream forces chat mode for
    them (``chat_stream``, ``can_use_agent``), so the brain hands their turns back."""
    user = owner
    try:
        from src.auth_helpers import effective_user
        user = effective_user(request) or owner
    except Exception:  # noqa: BLE001 -- a bare test request
        pass
    return _privileges(request, user).get("can_use_agent", True) is not False


async def brain_response(request: Any, *, sess: Any, session_id: str, message: Any,
                         owner: Any, approval_id: Any = None, exact_approval: Any = None,
                         preset_id: Any = None, upstream_turn: bool = False,
                         attachments: Any = None, services: tuple = (),
                         external_untrusted_context_seen: bool = False,
                         no_memory: bool = False, use_rag: Any = None,
                         selected_notes: Any = None, active_email: Any = None,
                         active_doc_id: Any = None) -> Any:
    """The brain's streaming response for this turn, or None for upstream's paths.

    ``approval_id``: set when this request continues a consumed tool approval;
    ``exact_approval`` is then upstream's consumed grant. ``upstream_turn``: the route
    already knows the turn is upstream's (research, compare, plan mode, incognito, a
    workspace or native client, an image chat). ``attachments``: the
    turn's upload ids; the brain takes the turn only when every one is a text, PDF or
    office file of the chat's owner that it can read (``fork/brain/attachments.py``),
    else upstream does. ``services``: the route's ``(session_manager, chat_handler,
    memory_manager, memory_vector, webhook_manager, skills_manager)``.
    ``external_untrusted_context_seen``: the route's flag that this turn follows outside
    content (a retired approval card's taint); it arms the run. ``no_memory``: the
    message asked for no memory (upstream's ``no_memory`` form field). ``use_rag``:
    the chat's documents toggle (upstream's ``use_rag`` form field; ``"false"`` keeps
    ``search_documents`` out of this turn). ``selected_notes``: the route's
    ``selected_notes_context`` (the owner's selected notes, loaded and formatted by
    upstream, owner-checked). ``active_email``: the route's ``active_email_ctx`` (uid,
    folder, account of the email open in the reader), or None. Both are for this turn
    only (``fork/brain/selection.py``); a follow-up with them still selected sends them
    again. ``active_doc_id``: the document open in the editor (upstream's form field);
    the brain loads it, owner-checked, unless the message asks to change it, which
    upstream's agent does in place (``fork/brain/open_document.py``).
    """
    _sweep_soon()
    if not brain_settings.enabled():
        return None
    deps = _Deps(*services) if services else _Deps()
    if approval_id:
        # Taken before expire_pending(): upstream has consumed this approval already.
        paused = take_pending(approval_id, owner=owner, session_id=session_id)
        expire_pending()
        if paused is None or exact_approval is None:
            return None  # not the brain's approval: upstream resumes its own
        paused.sess = sess
        paused.deps = deps if services else paused.deps
        return _response(session_id, _resume(paused, exact_approval))
    expire_pending()
    if not takes_turn(message=message, upstream_turn=upstream_turn, request=request):
        return None
    if active_doc_id and brain_open_document.wants_edit(message):
        return None  # an edit of the open document: upstream's agent edits it in place
    if not agent_permitted(request, owner):
        return None
    attached = None
    if brain_attachments.attachment_ids(attachments):
        attached = await brain_attachments.read(sess, deps.chat_handler, attachments)
        if attached is None:
            return None  # an image, another owner's id, an unreadable file: upstream's
    drop_pending_for_chat(owner=owner, session_id=session_id)
    turn = _start_turn(request, sess=sess, session_id=session_id, message=message,
                       owner=owner, preset_id=preset_id, deps=deps,
                       external_seen=bool(external_untrusted_context_seen),
                       no_memory=bool(no_memory), use_rag=use_rag,
                       selected_notes=selected_notes, active_email=active_email,
                       active_doc_id=active_doc_id, attached=attached)
    return _response(session_id, _run_new_turn(turn))


def read_only_turn(request: Any, *, sess: Any, session_id: str, message: Any, owner: Any,
                   instructions: str = "", disabled=frozenset(),
                   services: tuple = (), preset: Any = None, gate: Any = None,
                   shared_prefix: bool = False, context_lines=(),
                   no_memory: bool = False) -> AsyncGenerator[str, None] | None:
    """A turn that may only read, for a caller nobody can approve from: a voice request
    (``fork/voice/``). Returns the turn's events (the chat window's, not detached: the
    turn ends with its caller), or None when the brain is off or doesn't take the turn.

    It runs as ``owner`` even when a bearer token sent it: upstream keeps token runs
    away from MCP and the personal stores (``delegated_tool_is_blocked``), and a voice
    question is about exactly those. In their place: only the tools that can read are
    offered (``toolset.read_only``), minus ``disabled``, and every write, every call
    upstream's gate would ask about and every fetch of an unknown address is refused,
    never asked (``tools.read_only_refusal``). ``instructions`` stands where a preset's
    text goes. The owner's message and the answer are saved in ``sess`` like a chat turn;
    no memories are extracted from it (anyone near a voice satellite can speak).

    ``shared_prefix``: the prompt starts exactly like a chat turn of ``owner`` (so the
    model server reuses the chat's cached prefix): the system prompt with ``preset``'s
    text (the owner's default chat preset, ``fork/voice/chat_prefix.py``), and every tool
    a chat turn is offered, in the same order, writes too; ``instructions`` then go
    in the question's message, before the question, and ``gate`` (``ToolRun.gate``) decides at
    execution what runs. ``context_lines``: plain lines for the context message (the
    device asked from). ``no_memory``: nothing recalled into the context message.
    """
    _sweep_soon()
    if not brain_settings.enabled():
        return None
    if not takes_turn(message=message, upstream_turn=False, request=request):
        return None
    if not agent_permitted(request, owner):
        return None
    expire_pending()
    deps = _Deps(*services) if services else _Deps()
    drop_pending_for_chat(owner=owner, session_id=session_id)
    turn = _start_turn(request, sess=sess, session_id=session_id, message=message,
                       owner=owner, preset_id=None, deps=deps, preset=preset,
                       no_memory=bool(no_memory))
    turn.read_only = True
    turn.prep.update(read_only=True, disabled=frozenset(disabled or ()), gate=gate,
                     context_lines=tuple(str(x) for x in context_lines or () if x))
    if shared_prefix:
        turn.prep.update(question_note=str(instructions or ""), filter_read=False)
    else:
        turn.prep.update(preset_text=str(instructions or ""))
    return _run_new_turn(turn)


def _response(session_id: str, stream: AsyncGenerator[str, None]) -> Any:
    """Detached like upstream's chat turns: it survives a closed tab and
    ``/api/chat/resume`` reconnects to it. Same media type and headers."""
    from fastapi.responses import StreamingResponse

    from src import agent_runs

    run = agent_runs.start(session_id, stream)
    return StreamingResponse(
        agent_runs.subscribe(session_id, run),
        media_type="text/event-stream",
        headers={
            "X-Odysseus-Run-Id": run.run_id,
            "Cache-Control": "no-cache, no-transform",
            "X-Accel-Buffering": "no",
        },
    )


# --------------------------------------------------------------------- the state
@dataclass
class _Deps:
    session_manager: Any = None
    chat_handler: Any = None
    memory_manager: Any = None
    memory_vector: Any = None
    webhook_manager: Any = None
    skills_manager: Any = None


@dataclass
class _Turn:
    """Everything one turn needs; kept whole while it waits for an approval."""
    session_id: str
    owner: Any
    message: str
    sess: Any
    deps: _Deps
    endpoint_url: str
    model: str
    headers: dict
    temperature: float | None
    max_tokens: int | None
    character_name: str | None
    tools: tuple[dict, ...] = ()
    run: Any = None
    messages: list[dict] = field(default_factory=list)
    turn_start: int = 0  # index of the context message: what is before it is history
    history_ids: list[str] = field(default_factory=list)
    exchange: list[dict] = field(default_factory=list)
    # the context message and question as sent, kept with the exchange so later turns
    # put them back unchanged (history.py); empty when the context held a selection
    opening: list[dict] = field(default_factory=list)
    final_text: str = ""  # the last round's text as shown, kept with the exchange
    queue: list[dict] = field(default_factory=list)  # calls of the round still to run
    round: int = 0
    rounds_run: int = 0
    tool_calls: int = 0
    tool_events: list[dict] = field(default_factory=list)
    # (tool, succeeded) of every write call this turn, kept across a pause (claims.py)
    writes: list[tuple[str, bool]] = field(default_factory=list)
    round_texts: list[str] = field(default_factory=list)
    shown: list[str] = field(default_factory=list)  # visible text of each round, in order
    started: float = field(default_factory=time.time)
    first_token_at: float | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    usage_seen: bool = False  # the model reported token counts (not estimated)
    decode_seconds: float = 0.0  # backend decode time of the rounds that reported a speed
    decode_tokens: int = 0  # output tokens of those rounds
    approval_id: str = ""
    expires_at: float = 0.0
    paused_message_id: str | None = None
    timer: Any = None
    prep: dict | None = None  # what _prepare() still needs; None once prepared
    attachments: tuple = ()  # upstream's attachment_meta of the owner's message
    read_only: bool = False  # read_only_turn: no writes, and no memories taken from it


_PENDING: dict[str, _Turn] = {}
_PENDING_LOCK = threading.Lock()


def _owner_key(owner: Any) -> str:
    return str(owner or "").strip().casefold()


def take_pending(approval_id: Any, *, owner: Any, session_id: Any) -> _Turn | None:
    """Pop the paused turn waiting on ``approval_id`` for this owner and chat."""
    with _PENDING_LOCK:
        turn = _PENDING.get(str(approval_id or ""))
        if turn is None or _owner_key(turn.owner) != _owner_key(owner) \
                or turn.session_id != str(session_id):
            return None
        _PENDING.pop(turn.approval_id, None)
    if turn.timer is not None:
        turn.timer.cancel()
    return turn


def drop_pending_for_chat(*, owner: Any, session_id: Any) -> None:
    """A new message in a chat drops the turn that waited there (one per chat)."""
    with _PENDING_LOCK:
        gone = [k for k, t in _PENDING.items()
                if t.session_id == str(session_id) and _owner_key(t.owner) == _owner_key(owner)]
        turns = [_PENDING.pop(k) for k in gone]
    for t in turns:
        if t.timer is not None:
            t.timer.cancel()


def _park(turn: _Turn, approval_expires_at: float | None = None) -> None:
    """Keep the paused turn until a little before upstream's approval record expires
    (:data:`PENDING_SECONDS`), so the time-out below can still retire that record."""
    drop_pending_for_chat(owner=turn.owner, session_id=turn.session_id)
    until = time.time() + PENDING_SECONDS
    if approval_expires_at:
        until = min(until, approval_expires_at - 1.0)
    turn.expires_at = until
    with _PENDING_LOCK:
        _PENDING[turn.approval_id] = turn
    try:
        loop = asyncio.get_running_loop()
        turn.timer = loop.call_later(max(0.0, until - time.time()), expire_pending)
    except RuntimeError:
        turn.timer = None


def _close_unrun_calls(turn: _Turn, text: str) -> None:
    """Answer every queued call of the paused round with ``text``, so the saved exchange
    has no tool call without a result (the next prompt would be malformed)."""
    for call in turn.queue:
        turn.exchange.append({"role": "tool", "tool_call_id": call["id"],
                              "name": call["name"], "content": text})
    turn.queue = []


def expire_pending(now: float | None = None) -> int:
    """Drop the paused turns that can't resume any more. One whose approval record is
    gone from upstream's store (the owner chose Deny, or a new message retired it) is
    dropped quietly. One whose time is up has its record retired and
    :data:`NOT_APPROVED` saved as its answer. Runs on a timer and whenever a brain turn
    starts; returns how many turns timed out."""
    from src.tool_approvals import tool_approval_store

    now = time.time() if now is None else now
    timed_out: list[_Turn] = []
    with _PENDING_LOCK:
        for key, t in list(_PENDING.items()):
            if tool_approval_store.peek(key) is None:
                _PENDING.pop(key, None)
            elif t.expires_at <= now:
                _PENDING.pop(key, None)
                timed_out.append(t)
    for t in timed_out:
        if t.timer is not None:
            t.timer.cancel()
        tool_approval_store.consume(t.approval_id, decision="deny", owner=t.owner,
                                    session_id=t.session_id)
        _close_unrun_calls(t, NOT_RUN_UNAPPROVED)
        try:
            saved = _save_answer(t, NOT_APPROVED, post_tasks=False)
            _keep_exchange_later(t, saved)
        except Exception:  # noqa: BLE001
            logger.warning("brain: could not save the timed-out turn", exc_info=True)
    return len(timed_out)


def pending_count() -> int:
    with _PENDING_LOCK:
        return len(_PENDING)


# ---------------------------------------------------------------- starting a turn
def _preset(chat_handler: Any, preset_id: Any) -> SimpleNamespace:
    empty = SimpleNamespace(temperature=None, max_tokens=None, system_prompt="",
                            character_name=None)
    if chat_handler is None or not hasattr(chat_handler, "validate_and_extract_preset"):
        return empty
    try:
        from routes.chat_helpers import extract_preset
        return extract_preset(chat_handler, preset_id)
    except Exception:  # noqa: BLE001 -- an unknown preset: no preset text
        logger.debug("brain: preset unavailable", exc_info=True)
        return empty


def _privileges(request: Any, owner: Any) -> dict:
    try:
        auth_manager = request.app.state.auth_manager
    except AttributeError:
        return {}
    if not owner or auth_manager is None:
        return {}
    try:
        return auth_manager.get_privileges(owner) or {}
    except Exception:  # noqa: BLE001
        return {}


def _delegated(request: Any) -> bool:
    try:
        from src.auth_helpers import is_delegated_credential
        return bool(is_delegated_credential(request))
    except Exception:  # noqa: BLE001
        return False


def _user_prefs(owner: Any) -> dict:
    try:
        from routes.chat_helpers import load_prefs_for_user
        return load_prefs_for_user(owner) or {}
    except Exception:  # noqa: BLE001
        return {}


def _save_user_message(turn_sess: Any, deps: _Deps, request: Any, session_id: str,
                       message: str, attached: Any = None) -> None:
    """The owner's message, saved the way upstream's chat turns save it: with the
    attachments' text after it and their ``attachment_meta`` when it has any."""
    from routes.chat_helpers import add_user_message, fire_message_event

    content = attached.content(message) if attached else message
    meta = [dict(m) for m in attached.meta] if attached else None
    pre = SimpleNamespace(attachment_meta=meta, user_content=content,
                          text_for_context=content)
    handler = deps.chat_handler
    if handler is not None and hasattr(handler, "update_session_name_if_needed"):
        add_user_message(turn_sess, handler, pre, interaction_mode="agent")
    else:
        from core.models import ChatMessage
        metadata = {"interaction_mode": "agent", **({"attachments": meta} if meta else {})}
        turn_sess.add_message(ChatMessage("user", content, metadata=metadata))
    try:
        fire_message_event(request, deps.webhook_manager, session_id, turn_sess, message)
    except Exception:  # noqa: BLE001
        logger.debug("brain: message event failed", exc_info=True)


def _start_turn(request: Any, *, sess: Any, session_id: str, message: str, owner: Any,
                preset_id: Any, deps: _Deps, external_seen: bool = False,
                no_memory: bool = False, use_rag: Any = None,
                selected_notes: Any = None, active_email: Any = None,
                active_doc_id: Any = None,
                attached: Any = None, preset: Any = None) -> _Turn:
    """Save the owner's message and set the turn up; the tool set, the history and the
    authority are built by :func:`_prepare` when the stream starts, so a failure there
    ends the turn with an answer instead of an HTTP error. ``attached``: the turn's
    attachments, already read (``attachments.read``). ``preset``: the preset already
    resolved (its ``system_prompt``, ``temperature``, ...), in place of ``preset_id``."""
    preset = preset if preset is not None else _preset(deps.chat_handler, preset_id)
    rows = list(getattr(sess, "history", None) or ())
    _save_user_message(sess, deps, request, session_id, message, attached)
    temperature = getattr(sess, "temperature_override", None)
    if temperature is None:
        temperature = preset.temperature
    max_tokens = getattr(sess, "max_tokens_override", None) or preset.max_tokens
    return _Turn(
        session_id=str(session_id), owner=owner, message=message, sess=sess, deps=deps,
        endpoint_url=str(getattr(sess, "endpoint_url", "") or ""),
        model=str(getattr(sess, "model", "") or ""),
        headers=dict(getattr(sess, "headers", None) or {}),
        temperature=temperature, max_tokens=max_tokens,
        character_name=preset.character_name,
        attachments=tuple(attached.meta) if attached else (),
        prep={"request": request, "rows": rows, "preset_text": preset.system_prompt,
              "external_seen": external_seen, "no_memory": no_memory,
              "use_rag": str(use_rag).strip().lower() != "false",
              "selected_notes": str(selected_notes or ""),
              "active_email": dict(active_email) if isinstance(active_email, dict) else None,
              "active_doc_id": str(active_doc_id or "").strip(),
              "attached": attached})


def _replay(rows: list, stored: dict[str, dict]) -> tuple[dict[str, dict], bool, list[str]]:
    """The turns put back into the prompt as they were sent: the last
    :func:`~fork.brain.prompt.replay_count` of those ``history.py`` kept, their results
    marked untrusted where they were. Returns them (for ``prompt.history_messages``),
    whether any is untrusted, and their search hits."""
    order = [brain_prompt.message_id(m) for m in rows if brain_prompt.message_id(m) in stored]
    keep = order[len(order) - brain_prompt.replay_count(len(order)):]
    out, tainted, hits = {}, False, []
    for mid in keep:
        row = stored[mid]
        out[mid] = {"messages": brain_prompt.replayed(row["messages"], tainted=row["tainted"]),
                    "opening": row.get("opening") or [], "answer": row.get("answer") or ""}
        # only replayed tool results re-arm (as before a turn kept its opening): an
        # attachment's turn has its own window (attachments.in_history), and a turn
        # with a selection keeps no opening
        tainted = tainted or (row["tainted"] and bool(row["messages"]))
        hits.extend(row["search_hits"])
    return out, tainted, hits


async def _prepare(turn: _Turn) -> None:
    """The tool set, the prompt and the run's authority and security context."""
    prep, turn.prep = turn.prep, None
    request, rows, owner, message = prep["request"], prep["rows"], turn.owner, turn.message
    read_only = bool(prep.get("read_only"))
    # A read-only turn runs as its owner, not as the token that sent it (read_only_turn)
    delegated = False if read_only else _delegated(request)
    rag = brain_documents.rag_manager(request)
    disabled = brain_tools.turn_disabled_tools(
        request, owner, privileges=_privileges(request, owner), delegated=delegated,
        rag=rag, use_rag=prep["use_rag"])
    disabled |= set(prep.get("disabled") or ())
    schemas = toolset.for_chat(turn.session_id, owner=owner, disabled=disabled)
    schemas = toolset.with_skill_tools(schemas, message, owner=owner, disabled=disabled)
    if read_only and prep.get("filter_read", True):
        schemas = toolset.read_only(schemas)

    keep_ids = [brain_prompt.message_id(m) for m in rows if brain_prompt.message_id(m)]
    try:
        stored = await asyncio.to_thread(brain_history.exchanges, turn.session_id, keep_ids)
        summary = await asyncio.to_thread(brain_history.summary, turn.session_id)
    except Exception:  # noqa: BLE001 -- follow-ups lose tool results, the turn still runs
        logger.warning("brain: history unavailable", exc_info=True)
        stored, summary = {}, None
    exchanges, tainted, hits = _replay(rows, stored)
    hist = brain_prompt.history_messages(rows, exchanges, summary=summary)
    attached = prep.get("attached")
    # a file's text stays in the prompt while its message is replayed: outside content
    files_seen = bool(attached) or brain_attachments.in_history(rows, summary)
    consent = brain_prompt.memory_enabled(turn.sess, _user_prefs(owner),
                                          no_memory=prep["no_memory"])
    recalled = await asyncio.to_thread(brain_prompt.recalled_items, owner, message,
                                       turn.deps.memory_manager, enabled=consent)
    question = attached.content(message) if attached else message
    if prep.get("question_note"):
        # after the cached prefix: the voice instructions go with the question
        question = prep["question_note"].strip() + "\n\n" + question
    messages = brain_prompt.build_messages(
        preset_text=prep["preset_text"], history=hist, recalled=recalled, message=question)
    run = brain_tools.build_run(
        request_text=message, owner=owner, session_id=turn.session_id, history=rows,
        offered=tuple(toolset.names(schemas)), disabled=disabled, delegated=delegated,
        prompt_messages=messages,
        external_seen=bool(prep["external_seen"] or tainted or files_seen),
        chat_search_hits=hits, rag=rag, read_only=read_only, gate=prep.get("gate"))
    if attached:
        brain_tools.distrust(run, brain_attachments.SOURCE)
    selected = [await brain_open_document.item(prep.get("active_doc_id"), owner),
                brain_selection.notes_item(prep.get("selected_notes")),
                await brain_selection.email_text(run, prep.get("active_email"))]
    selected = [item for item in selected if item] + list(prep.get("context_lines") or ())
    if selected:
        # Only the context message changes; the selection arms the run (upstream's
        # marking, read by observe_messages) and the exchange is kept untrusted.
        messages[-2] = brain_prompt.context_message(recalled, selected=selected)
        run.security.observe_messages([messages[-2]])
        for item in selected:
            if isinstance(item, tuple):
                brain_tools.distrust(run, item[0])
        run.external_seen = bool(run.security.external_untrusted_context_seen)
    if run.policy.block_all_tool_calls:
        schemas = ()
    turn.tools, turn.run, turn.messages = tuple(schemas), run, messages
    turn.turn_start, turn.history_ids = len(messages) - 2, keep_ids
    # kept so later turns send them again unchanged; a context message with a selection
    # (notes, an email, a document: untrusted metadata) is for this turn only
    context = messages[-2]
    turn.opening = [] if context.get("metadata") else [dict(context), dict(messages[-1])]


# --------------------------------------------------------------------- the model
def apply_brain_thinking(payload: dict) -> bool:
    """The hook in ``src/llm_core.py`` (``_apply_local_qwen_thinking_mode``), which runs
    for local and private endpoints only: during a brain request it sets
    ``chat_template_kwargs.enable_thinking = False`` whatever the model's name and returns
    True; for every other request it returns False and leaves ``payload`` untouched."""
    if not _THINKING_OFF.get():
        return False
    kwargs = payload.get("chat_template_kwargs")
    if not isinstance(kwargs, dict):
        kwargs = {}
        payload["chat_template_kwargs"] = kwargs
    kwargs["enable_thinking"] = False
    return True


def _explicit_endpoint_kind(url: str) -> str | None:
    """The ``endpoint_kind`` the admin chose for the registered endpoint ``url`` belongs
    to (``local``, ``api``, ``proxy``), or None (auto, or not registered)."""
    from fork.upstream import normalize_endpoint_base

    target = normalize_endpoint_base(url)
    if not target:
        return None
    from core.database import ModelEndpoint, SessionLocal

    db = SessionLocal()
    try:
        for ep in db.query(ModelEndpoint).filter(ModelEndpoint.is_enabled == True).all():  # noqa: E712
            base = normalize_endpoint_base(getattr(ep, "base_url", "") or "")
            if base and (target == base or target.startswith(base + "/")):
                kind = (getattr(ep, "endpoint_kind", None) or "auto").strip().lower()
                return kind if kind in ("local", "api", "proxy") else None
    finally:
        db.close()
    return None


# names that only resolve on the owner's machine or network: mDNS, home routers, Docker
# and Tailscale's MagicDNS (its addresses are the tailnet's own)
PRIVATE_NAME_SUFFIXES = (".local", ".lan", ".home", ".home.arpa", ".internal",
                         ".localdomain", ".localhost", ".ts.net")


def own_host(host: str) -> bool:
    """A host on this machine or the owner's network: upstream's local and private
    addresses (``fork.upstream.is_local_or_private_host``), private, link-local and
    loopback IPv6 (Tailscale's ``fd7a:115c:a1e0::/48`` among them), a one-label name
    (a Docker service, a hosts-file name) or a name under :data:`PRIVATE_NAME_SUFFIXES`."""
    import ipaddress

    from fork.upstream import is_local_or_private_host

    host = (host or "").strip().lower().strip("[]").rstrip(".")
    if not host:
        return False
    if is_local_or_private_host(host):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return "." not in host or host.endswith(PRIVATE_NAME_SUFFIXES)
    if ip.version == 6:
        return ip.is_private or ip.is_link_local or ip.is_loopback
    return False


def is_local(url: str) -> bool:
    """The owner's own endpoint: its host is local or on a private network (loopback,
    LAN, Tailscale), and upstream doesn't classify it as an outside API
    (``src/model_context.py``'s ``_configured_endpoint_kind``: ``api``, or a ``proxy``
    the admin chose). A ``proxy`` that is only upstream's guess (an API key and a
    ``/v1`` path) on a private host is the owner's own llama-server run with a key
    (``fork/hub/private_endpoint_thinking.py``) and counts as local; ``local`` on a
    public host does not. Hosts: :func:`own_host`."""
    from fork.upstream import configured_endpoint_kind

    try:
        host = (urlparse(url or "").hostname or "").lower()
        if not host or not own_host(host):
            return False
        kind = configured_endpoint_kind(url)
        if kind == "api":
            return False
        if kind == "proxy" and _explicit_endpoint_kind(url) == "proxy":
            return False
        return True
    except Exception:  # noqa: BLE001
        return False


async def _stream_round(turn: _Turn, messages: list[dict], tools: tuple[dict, ...], *,
                        side: bool = False):
    """One model round: yields ``("text", str)``, ``("calls", list)``, ``("usage", dict)``
    and ``("error", sse chunk)``. ``side``: a request that isn't part of the chat's
    prompt (the summary of older turns): sent without the chat's ``session_id``, so it
    doesn't take the server slot that holds the chat's cached prompt."""
    from src import llm_core

    kwargs: dict[str, Any] = {"headers": turn.headers,
                              "session_id": None if side else turn.session_id,
                              "thinking_mode": "off", "workload": "foreground"}
    if turn.temperature is not None:
        kwargs["temperature"] = turn.temperature
    if turn.max_tokens:
        kwargs["max_tokens"] = turn.max_tokens
    if tools:
        kwargs["tools"] = list(tools)
    else:
        kwargs["tool_choice_none"] = True
    token = _THINKING_OFF.set(True)
    try:
        async for chunk in llm_core.stream_llm(turn.endpoint_url, turn.model, messages, **kwargs):
            if chunk.startswith("event: error"):
                yield "error", chunk
                return
            if not chunk.startswith("data: "):
                continue
            body = chunk[6:].strip()
            if body == "[DONE]":
                return
            try:
                data = json.loads(body)
            except ValueError:
                continue
            if not isinstance(data, dict):
                continue
            if data.get("type") == "tool_calls":
                yield "calls", list(data.get("calls") or [])
            elif data.get("type") == "usage":
                yield "usage", data.get("data") or {}
            elif isinstance(data.get("delta"), str) and not data.get("thinking"):
                yield "text", data["delta"]
    finally:
        try:
            _THINKING_OFF.reset(token)
        except ValueError:  # closed from another context (asyncio's finalizer): its own
            pass            # copy of the flag was never set, nothing to undo there


def _text_calls(text: str, offered: list[str]) -> tuple[list[dict], str]:
    """Tool calls the model wrote as text (Qwen's and the other formats upstream's
    ``src/tool_parsing.py`` reads), and the text without them."""
    from src.tool_parsing import parse_tool_blocks, strip_tool_blocks

    try:
        blocks = parse_tool_blocks(text, skip_fenced=True, additional_tool_names=offered)
    except Exception:  # noqa: BLE001
        return [], text
    calls = [{"id": f"call_{uuid.uuid4().hex[:12]}", "name": b.tool_type,
              "arguments": b.content} for b in blocks if b.tool_type in offered]
    if not calls:
        return [], text
    try:
        text = strip_tool_blocks(text)
    except Exception:  # noqa: BLE001
        pass
    return calls, text


_CALL_OPENER = r"(?:<tool_call\b|<\|tool_call|\[tool_call\]\s*[{(]|<function=|<invoke\s+name=|<tool_code\b|<start_function_call|<\|python_tag\|>)"


def _broken_call(visible: "_MarkupFilter", tools=()) -> bool:
    """True when the text the filter held is a tool call (it opens like one: ``<tool_call>``,
    ``<function=``, ``<invoke name=``, ``<web_search>`` ...) that no call came of: bad
    JSON, or a tool that isn't offered. Ordinary text with angle brackets is not."""
    import re

    if visible.held is None:
        return False
    held = visible.buf[visible.held:]
    names = "|".join(re.escape(n) for n in toolset.names(tools))
    opener = _CALL_OPENER + (rf"|<(?:{names})>" if names else "")
    return re.match(r"\s*(?:" + opener + ")", held, re.IGNORECASE) is not None


def _strip_markup(text: str) -> str:
    from src.tool_parsing import strip_tool_blocks
    try:
        return strip_tool_blocks(text)
    except Exception:  # noqa: BLE001
        return text


class _MarkupFilter:
    """Passes a round's text deltas to the window as they come, but holds everything
    from the first tool-call opener (``<tool_call>``, ``<function=``, ``<invoke``,
    ``[TOOL_CALL]``, ``<web_search>`` ...) to the end of the round, so raw markup never
    shows. At the end (:meth:`finish`) the held part is shown without the markup
    (``strip_tool_blocks``). A possible opener split across deltas is held too."""

    MARKERS = ("<tool_call", "<function", "<invoke", "<tool_code", "[tool_call]",
               "<|tool_call", "<｜", "<minimax:", "<parameter", "<|open|>",
               "<start_function_call", "<|python_tag|>")

    def __init__(self, tool_names=()):
        names = {str(n).lower() for n in tool_names or () if n}
        self.markers = tuple(self.MARKERS) + tuple(f"<{n}" for n in sorted(names))
        self.longest = max(len(m) for m in self.markers)
        self.buf = ""
        self.sent = 0  # characters of buf shown
        self.held: int | None = None  # where the held markup starts

    def feed(self, delta: str) -> str:
        self.buf += delta
        if self.held is not None:
            return ""
        low = self.buf.lower()
        hits = [i for i in (low.find(m, self.sent) for m in self.markers) if i >= 0]
        if hits:
            self.held = min(hits)
            out, self.sent = self.buf[self.sent:self.held], self.held
            return out
        end = len(self.buf)
        opener = max(low.rfind("<", self.sent), low.rfind("[", self.sent))
        if opener >= 0 and end - opener < self.longest \
                and any(m.startswith(low[opener:]) for m in self.markers):
            end = opener
        out, self.sent = self.buf[self.sent:end], end
        return out

    def finish(self, cleaned: str | None = None) -> str:
        """The rest to show: the held text without markup (``cleaned``, the round's text
        with its tool calls stripped, when known), or the remainder as it is."""
        if self.held is None:
            out, self.sent = self.buf[self.sent:], len(self.buf)
            return out
        shown = self.buf[:self.held]
        clean = _strip_markup(self.buf) if cleaned is None else cleaned
        self.sent = len(self.buf)
        if clean.startswith(shown):
            return clean[len(shown):]
        if clean.strip().startswith(shown.strip()):
            return clean.strip()[len(shown.strip()):]
        return ""

    def shown_text(self, tail: str = "") -> str:
        return (self.buf[:self.held] if self.held is not None else self.buf[:self.sent]) + tail


# ---------------------------------------------------------------- context budget
def _estimate(messages: list[dict], tools: tuple[dict, ...] = ()) -> int:
    from src.model_context import estimate_tokens

    return estimate_tokens(messages) + len(json.dumps(list(tools))) // 4


async def _context_window(turn: _Turn) -> int:
    try:
        from src.agent_runtime.context_resolution import resolve_effective_context
        res = await resolve_effective_context(turn.endpoint_url, turn.model,
                                              headers=turn.headers)
        if getattr(res, "effective", 0):
            return int(res.effective)
    except Exception:  # noqa: BLE001
        logger.debug("brain: context resolution failed", exc_info=True)
    from src.model_context import get_context_length
    return int(get_context_length(turn.endpoint_url, turn.model) or 0)


DROPPED_RESULT = "[older tool result removed to save space]"


def drop_old_tool_results(messages: list[dict], budget: int, tools=(), *,
                          turn_start: int | None = None, keep_last: int = 1) -> bool:
    """Replace the oldest tool results with a short note until the prompt fits
    ``budget`` tokens. Earlier turns' results go first (all of them may go), then this
    turn's, whose ``keep_last`` newest stay. True when it fits."""
    start = len(messages) if turn_start is None else turn_start
    live = [i for i, m in enumerate(messages)
            if m.get("role") == "tool" and m.get("content") != DROPPED_RESULT]
    older = [i for i in live if i < start]
    current = [i for i in live if i >= start]
    if keep_last:
        current = current[:-keep_last] if len(current) > keep_last else []
    indexes = older + current
    for i in indexes:
        if _estimate(messages, tools) <= budget:
            return True
        messages[i] = {**messages[i], "content": DROPPED_RESULT}
    return _estimate(messages, tools) <= budget


async def _complete(turn: _Turn, messages: list[dict]) -> str:
    """A side request's whole text (the summary of older turns): not in the chat's slot."""
    parts = []
    async with contextlib.aclosing(_stream_round(turn, messages, (), side=True)) as rounds:
        async for kind, value in rounds:
            if kind == "text":
                parts.append(value)
    from src.tool_parsing import strip_tool_blocks
    return strip_tool_blocks("".join(parts)).strip()


async def _summarise_older(turn: _Turn, budget: int) -> bool:
    """Summarise the chat's older turns once with the local model; the summary replaces
    them in this prompt and in the next turns'. True when the prompt fits after it."""
    rows = list(getattr(turn.sess, "history", None) or ())[:-1]  # without the new message
    users = [i for i, m in enumerate(rows) if brain_prompt._role(m) == "user"]
    if len(users) <= KEEP_RECENT_TURNS:
        return False
    cut = users[-KEEP_RECENT_TURNS]
    upto = next((brain_prompt.message_id(m) for m in reversed(rows[:cut])
                 if brain_prompt.message_id(m)), "")
    if not upto:
        return False
    older = brain_prompt.history_messages(rows[:cut])
    text = "\n".join(f"{m['role']}: {m['content']}" for m in older if m.get("content"))
    summary = await _complete(turn, [
        {"role": "system", "content": SUMMARY_PROMPT},
        {"role": "user", "content": brain_tools.trim(text, 24000)}])
    if not summary:
        return False
    await asyncio.to_thread(brain_history.save_summary, turn.session_id, upto, summary)
    stored = await asyncio.to_thread(brain_history.exchanges, turn.session_id)
    exchanges, _tainted, _hits = _replay(rows, stored)
    hist = brain_prompt.history_messages(rows, exchanges, summary=(upto, summary))
    tail = turn.messages[turn.turn_start:]
    turn.messages = [turn.messages[0], *hist, *tail]
    turn.turn_start = 1 + len(hist)
    return _estimate(turn.messages, turn.tools) <= budget


async def _fit_context(turn: _Turn) -> None:
    window = await _context_window(turn)
    if window <= 0:
        return
    budget = int(window * CONTEXT_BUDGET)
    if _estimate(turn.messages, turn.tools) <= budget:
        return
    if drop_old_tool_results(turn.messages, budget, turn.tools, turn_start=turn.turn_start):
        return
    try:
        await _summarise_older(turn, budget)
    except Exception:  # noqa: BLE001
        logger.warning("brain: summarising older turns failed", exc_info=True)


# ----------------------------------------------------------------------- events
def _display(name: str, content: str) -> str:
    try:
        args = json.loads(content or "{}")
    except ValueError:
        return str(content or "")[:240]
    if isinstance(args, dict):
        for key in ("query", "url", "location", "name", "action"):
            if args.get(key):
                return str(args[key])[:240]
    return str(content or "")[:240]


_FORWARD_KEYS = ("memory_id", "note_id", "note_title", "task_id", "doc_id", "document_id",
                 "uid", "anchor", "events", "image_url", "ui_event")


def _tool_output_event(name: str, content: str, call_id: str, result: dict, *,
                       attempted: bool, window_text: str) -> dict:
    event = {"type": "tool_output", "tool": name, "command": _display(name, content),
             "output": window_text, "exit_code": result.get("exit_code"),
             "execution_attempted": attempted, "blocked": bool(result.get("blocked", False))}
    if call_id:
        event.update({"call_id": call_id, "tool_call_id": call_id})
    for key in _FORWARD_KEYS:
        if result.get(key) is not None:
            event[key] = result[key]
    event.update(brain_documents.output_fields(name, result))
    return event


def _add_usage(turn: _Turn, usage: dict) -> None:
    """Count one round's usage event (src/llm_core.py): tokens, and the decode time
    behind the backend's speed (``gen_tps``) so rounds average by their tokens."""
    out = int(usage.get("output_tokens") or 0)
    turn.input_tokens += int(usage.get("input_tokens") or 0)
    turn.output_tokens += out
    turn.usage_seen = True
    try:
        gen_tps = float(usage.get("gen_tps") or 0)
    except (TypeError, ValueError):
        gen_tps = 0.0
    if gen_tps > 0 and out > 0:
        turn.decode_seconds += out / gen_tps
        turn.decode_tokens += out


def _metrics(turn: _Turn, **extra) -> dict:
    now = time.time()
    data = {
        "model": turn.model, "requested_model": turn.model,
        "input_tokens": turn.input_tokens, "output_tokens": turn.output_tokens,
        "total_time": round(now - turn.started, 2),
        "response_time": round(now - turn.started, 2),
        "time_to_first_token": (round(turn.first_token_at - turn.started, 2)
                                if turn.first_token_at else None),
        "agent_rounds": turn.rounds_run, "tool_calls": turn.tool_calls,
        "round_texts": list(turn.round_texts), "brain": True,
        "usage_source": "real" if turn.usage_seen else "estimated",
    }
    # Speed as upstream shows it (src/agent_loop.py _build_final_metrics): the backend's
    # decode speed when it reported one (llama.cpp timings), else tokens over wall time.
    if turn.decode_seconds > 0 and turn.decode_tokens:
        data["tokens_per_second"] = round(turn.decode_tokens / turn.decode_seconds, 2)
        data["tps_source"] = "backend"
    elif turn.output_tokens and now > turn.started:
        data["tokens_per_second"] = round(turn.output_tokens / (now - turn.started), 2)
        data["tps_source"] = "computed"
    if turn.tool_events:
        data["tool_events"] = list(turn.tool_events)
    data.update(extra)
    return data


def _shown_answer(turn: _Turn, last: str = "") -> str:
    """Everything the window showed this turn, as one answer (rounds apart by a blank
    line, as streamed)."""
    parts = [t.strip() for t in [*turn.shown, last] if t and t.strip()]
    return ROUND_SEPARATOR.join(parts)


def _background_endpoints_local(turn: _Turn) -> tuple[bool, bool]:
    """``(extraction, title)``: whether upstream's after-turn jobs would call only
    endpoints :func:`is_local` accepts. Memory and persona extraction use the task
    endpoint (``resolve_task_endpoint``); a title uses it too, or (when it is the chat's
    own endpoint and that can't be used) the utility or default endpoint."""
    try:
        from src.task_endpoint import resolve_task_endpoint
        url, model, _ = resolve_task_endpoint(turn.endpoint_url, turn.model, turn.headers,
                                              owner=turn.owner)
    except Exception:  # noqa: BLE001
        return False, False
    extraction = not url or is_local(str(url))
    title = extraction
    if title and url and str(url) == turn.endpoint_url:
        try:
            from src.endpoint_resolver import resolve_endpoint
            for prefix in ("utility", "default"):
                u, m, _ = resolve_endpoint(prefix, owner=turn.owner)
                if u and m and not is_local(str(u)):
                    title = False
        except Exception:  # noqa: BLE001
            title = False
    return extraction, title


def _local_title(turn: _Turn) -> None:
    """Name a chat that still has its placeholder name from its first message, without a
    model, so upstream's auto-name never sends it to an outside endpoint."""
    from routes.chat_helpers import fallback_session_title, needs_auto_name

    sess = turn.sess
    if not needs_auto_name(getattr(sess, "name", "") or ""):
        return
    first = next((brain_prompt._text(brain_prompt._content(m))
                  for m in getattr(sess, "history", None) or ()
                  if brain_prompt._role(m) == "user"), turn.message)
    title = fallback_session_title(str(first or "")[:500])
    manager = turn.deps.session_manager
    if manager is not None and hasattr(manager, "update_session_name"):
        manager.update_session_name(turn.session_id, title)
    try:
        sess.name = title
    except AttributeError:
        pass


def _save_answer(turn: _Turn, text: str, *, post_tasks: bool = True,
                 extra_metadata: dict | None = None) -> str | None:
    """Save ``text`` as the turn's answer (a normal assistant message), then upstream's
    after-turn jobs, only those whose endpoint is local. Returns the message id. The
    tool exchange is kept by :func:`_keep_exchange`."""
    from routes.chat_helpers import run_post_response_tasks, save_assistant_response

    metrics = _metrics(turn, **{brain_prompt.TURN_FLAG: True, **(extra_metadata or {})})
    deps = turn.deps
    message_id = save_assistant_response(
        turn.sess, deps.session_manager, turn.session_id, text, metrics,
        character_name=turn.character_name)
    if post_tasks:
        try:
            extraction, title = _background_endpoints_local(turn)
            if not title:
                _local_title(turn)
            run_post_response_tasks(
                turn.sess, deps.session_manager, turn.session_id, turn.message, text, metrics,
                _user_prefs(turn.owner), deps.memory_manager, deps.memory_vector,
                deps.webhook_manager, character_name=turn.character_name,
                agent_rounds=turn.rounds_run, agent_tool_calls=turn.tool_calls,
                skills_manager=deps.skills_manager, owner=turn.owner, extract_skills=False,
                allow_background_extraction=extraction and not turn.read_only)
        except Exception:  # noqa: BLE001
            logger.warning("brain: after-turn jobs failed", exc_info=True)
    return str(message_id) if message_id else None


def _exchange_row(turn: _Turn, message_id: str | None) -> tuple | None:
    if not message_id or not (turn.exchange or turn.opening):
        return None
    run = turn.run
    return (turn.session_id, str(message_id), list(turn.exchange),
            {"owner": turn.owner, "tainted": bool(getattr(run, "tainted", False)),
             "search_hits": sorted(getattr(run, "search_hits", ()) or ()),
             "opening": list(turn.opening), "answer": turn.final_text})


async def _keep_exchange(turn: _Turn, message_id: str | None) -> None:
    """Keep the turn (opening, tool exchange, last round's text) under its answer in
    ``history.py`` (worker thread)."""
    row = _exchange_row(turn, message_id)
    if row is None:
        return
    sid, mid, messages, kw = row
    try:
        await asyncio.to_thread(brain_history.save_turn, sid, mid, messages, **kw)
    except Exception:  # noqa: BLE001
        logger.warning("brain: could not keep the turn's tool results", exc_info=True)


def _keep_exchange_later(turn: _Turn, message_id: str | None) -> None:
    """:func:`_keep_exchange` from sync code (the time-out): in a worker thread when an
    event loop runs, else right here."""
    row = _exchange_row(turn, message_id)
    if row is None:
        return
    sid, mid, messages, kw = row
    job = functools.partial(brain_history.save_turn, sid, mid, messages, **kw)
    try:
        asyncio.get_running_loop().run_in_executor(None, job)
    except RuntimeError:
        job()


# ----------------------------------------------------------------------- the loop
async def _run_new_turn(turn: _Turn) -> AsyncGenerator[str, None]:
    async def go():
        if turn.prep is not None:
            try:
                await _prepare(turn)
            except Exception:  # noqa: BLE001 -- answer instead of a 500 after the saved message
                logger.exception("brain: setting the turn up failed")
                async for chunk in _fail(turn):
                    yield chunk
                return
        if turn.attachments:  # upstream's event: the chips of the owner's message
            yield _sse({"type": "attachments", "data": [dict(m) for m in turn.attachments]})
        async for chunk in _drive(turn):
            yield chunk
    async for chunk in _guarded(turn, go()):
        yield chunk


async def _fail(turn: _Turn):
    yield _sse({"type": "final_response", "content": TURN_FAILED})
    yield _sse({"type": "metrics", "data": _metrics(turn)})
    saved = _save_answer(turn, TURN_FAILED, post_tasks=False, extra_metadata={"error": True})
    if saved:
        yield _sse({"type": "message_saved", "id": saved})


async def _resume(turn: _Turn, exact_approval: Any) -> AsyncGenerator[str, None]:
    # The resumed call runs on the paused turn's run (authority, security context, URL
    # state), not one built for the approval request: the approval is for that run's
    # exact call. (Review finding 12, kept on purpose.)
    async def go():
        # execute_tool_block takes an exact approval only for an armed run; arming only
        # adds gates for the rest of this turn.
        turn.run.security.external_untrusted_context_seen = True
        if getattr(exact_approval, "allow_remaining_actions", False):
            # The card's "allow for this task" lifts upstream's approval gate for the
            # rest of this task, for reads: every write of the brain still asks, and so
            # does a web_fetch of an address that isn't the owner's or a search hit
            # (tools.needs_approval checks both before upstream's gate).
            turn.run.security.approval_gate_bypassed = True
        turn.started = time.time()
        call = turn.queue.pop(0)
        async for chunk in _run_call(turn, call, exact_approval=exact_approval):
            yield chunk
        async for chunk in _drive(turn):
            yield chunk
    async for chunk in _guarded(turn, go()):
        yield chunk


async def _guarded(turn: _Turn, inner: AsyncGenerator[str, None]) -> AsyncGenerator[str, None]:
    """Marks the chat as streaming (upstream's background jobs wait for it) while
    ``inner`` runs, and always ends the stream with ``[DONE]``."""
    from fork.upstream import chat_active_streams

    streams = chat_active_streams()
    streams[turn.session_id] = {"status": "streaming", "partial": "", "query": turn.message,
                                "is_research": False, "mode": "agent"}
    try:
        async for chunk in inner:
            yield chunk
    except Exception:  # noqa: BLE001
        logger.exception("brain: turn failed")
        yield f'event: error\ndata: {json.dumps({"error": TURN_FAILED, "status": 500})}\n\n'
    finally:
        streams.pop(turn.session_id, None)
    yield "data: [DONE]\n\n"


async def _drive(turn: _Turn) -> AsyncGenerator[str, None]:
    """Run the queued calls, then rounds until an answer, a pause or an error."""
    if not is_local(turn.endpoint_url):
        turn.round_texts.append(LOCAL_ONLY)
        yield _sse({"type": "final_response", "content": LOCAL_ONLY})
        yield _sse({"type": "metrics", "data": _metrics(turn)})
        saved = _save_answer(turn, LOCAL_ONLY, post_tasks=False)
        if saved:
            yield _sse({"type": "message_saved", "id": saved})
        return
    max_rounds = brain_settings.max_rounds()
    while True:
        while turn.queue:
            call = turn.queue[0]
            reason = brain_tools.needs_approval(turn.run, call["name"], call["arguments"])
            if reason:
                async for chunk in _pause(turn, call, reason):
                    yield chunk
                return
            turn.queue.pop(0)
            async for chunk in _run_call(turn, call):
                yield chunk
        last = turn.round >= max_rounds
        tools = () if last else turn.tools
        if last and turn.round > 0 and turn.messages[-1].get("content") != FINAL_ROUND_NOTE:
            turn.messages.append({"role": "user", "content": FINAL_ROUND_NOTE})
        await _fit_context(turn)
        if turn.round > 0:
            yield _sse({"type": "agent_step", "round": turn.round + 1})
        offered = toolset.names(tools)
        visible = _MarkupFilter(offered)
        # The window gets what the saved answer will hold: rounds apart by
        # ROUND_SEPARATOR, each without leading or trailing blanks (trailing ones wait
        # for more text of the round).
        first_round = not _shown_answer(turn)
        state = {"started": False, "blank": ""}
        text_parts: list[str] = []
        calls: list[dict] = []

        def show(out: str) -> str | None:
            if not out:
                return None
            if not state["started"]:
                out = out.lstrip()
                if not out:
                    return None
                state["started"] = True
                out = ("" if first_round else ROUND_SEPARATOR) + out
            else:
                out = state["blank"] + out
            body = out.rstrip()
            state["blank"] = out[len(body):]
            return _sse({"delta": body}) if body else None

        async with contextlib.aclosing(_stream_round(turn, turn.messages, tools)) as rounds:
            async for kind, value in rounds:
                if kind == "text":
                    if turn.first_token_at is None and value.strip():
                        turn.first_token_at = time.time()
                    text_parts.append(value)
                    chunk = show(visible.feed(value))
                    if chunk:
                        yield chunk
                elif kind == "calls":
                    calls = value
                elif kind == "usage":
                    _add_usage(turn, value)
                elif kind == "error":
                    yield value
                    partial = _shown_answer(turn, visible.shown_text())
                    if partial:
                        saved = _save_answer(turn, partial, extra_metadata={"stopped": True})
                        await _keep_exchange(turn, saved)
                        if saved:
                            yield _sse({"type": "message_saved", "id": saved})
                    return
        turn.round += 1
        turn.rounds_run += 1
        text = "".join(text_parts)
        calls = [c for c in calls if c.get("name")]
        if not tools:
            calls = []  # the round without tools is the answer: a call there never runs
        if not calls and tools:
            calls, text = _text_calls(text, offered)
        elif calls and visible.held is not None:
            text = _strip_markup(text)
        broken = not calls and _broken_call(visible, turn.tools)
        if broken and tools:
            # A tool call that can't be read (bad JSON, a tool not offered): the model
            # writes it again or answers; the markup is never shown.
            turn.round_texts.append(text.strip())
            turn.shown.append(visible.shown_text())
            turn.messages.append({"role": "assistant", "content": text.strip()})
            turn.messages.append({"role": "user", "content": BROKEN_CALL_NOTE})
            continue
        tail = "" if broken else visible.finish(text if visible.held is not None else None)
        chunk = show(tail)
        if chunk:
            yield chunk
        round_shown = visible.shown_text(tail)
        turn.round_texts.append(text.strip())
        if not calls:
            async for chunk in _finish(turn, round_shown):
                yield chunk
            return
        turn.shown.append(round_shown)
        for c in calls:
            c["id"] = c.get("id") or f"call_{uuid.uuid4().hex[:12]}"
            c["arguments"] = c.get("arguments") or "{}"
        assistant = {"role": "assistant", "content": text.strip(), "tool_calls": [
            {"id": c["id"], "type": "function",
             "function": {"name": c["name"], "arguments": c["arguments"]}} for c in calls]}
        turn.messages.append(assistant)
        turn.exchange.append(assistant)
        # the calls run (and ask) in the form upstream's runner takes: create_document
        # in its line format; the prompt keeps the model's own arguments
        turn.queue = [{"id": c["id"], "name": c["name"],
                       "arguments": brain_documents.call_content(c["name"], c["arguments"])}
                      for c in calls]


async def _run_call(turn: _Turn, call: dict, *, exact_approval: Any = None):
    name, content, call_id = call["name"], call["arguments"], call["id"]
    yield _sse({"type": "tool_start", "tool": name, "command": _display(name, content),
                "full_command": content, "round": turn.round, "call_id": call_id,
                "tool_call_id": call_id})
    ran, desc, result = await brain_tools.execute(turn.run, name, content,
                                                  exact_approval=exact_approval)
    attempted = not (result.get("blocked") or "BLOCKED" in desc or "NOT RUN" in desc)
    if attempted:
        turn.tool_calls += 1
    for doc_event in brain_documents.editor_events(name, result):
        yield _sse(doc_event)  # before the card, in upstream's order
    full = brain_tools.result_text(result)
    window = brain_tools.trim(full, brain_tools.WINDOW_RESULT_CHARS)
    event = _tool_output_event(name, ran, call_id, result, attempted=attempted, window_text=window)
    if exact_approval is not None:
        event["approved"] = True
    yield _sse(event)
    turn.tool_events.append({"round": turn.round, "tool": name, "desc": desc,
                             "command": _display(name, ran), "output": window[:4000],
                             "exit_code": result.get("exit_code")})
    _note_write(turn, name, content, result, attempted=attempted)
    tool_message = {"role": "tool", "tool_call_id": call_id, "name": name,
                    "content": brain_tools.trim(full)}
    turn.messages.append(tool_message)
    turn.exchange.append(tool_message)


def _note_write(turn: _Turn, name: str, content: str, result: dict, *, attempted: bool) -> None:
    """Record a write call and whether it succeeded (ran, exit code 0 or none, no error),
    for the answer's check of claimed changes (``claims.py``)."""
    try:
        if toolset.is_read(name, content):
            return
    except Exception:  # noqa: BLE001 -- unknown: counted as a write
        pass
    code = result.get("exit_code")
    ok = (attempted and not result.get("blocked") and not result.get("error")
          and not result.get("approval_required")
          and (code is None or (isinstance(code, int) and not isinstance(code, bool) and code == 0)))
    turn.writes.append((name, bool(ok)))


def _claims_note(turn: _Turn, answer: str) -> str:
    """The note for a change the answer claims and no write of this turn made, or ""."""
    try:
        return brain_claims.correction(answer, turn.writes)
    except Exception:  # noqa: BLE001 -- the check never fails the turn
        logger.warning("brain: claim check failed", exc_info=True)
        return ""


async def _pause(turn: _Turn, call: dict, reason: str):
    """File the exact approval, send the card, save the waiting message, keep the state.
    If anything fails between filing the approval and keeping the state, the approval
    is retired, so upstream can't resume it in its own agent."""
    name, content, call_id = call["name"], call["arguments"], call["id"]
    pending = brain_tools.create_approval(turn.run, name, content,
                                          continuation_query=turn.message)
    turn.approval_id = pending.approval_id
    parked = False
    try:
        payload = pending.public_payload(reason=reason)
        result = {"output": "Waiting for an exact user approval.", "exit_code": None,
                  "approval_required": True}
        event = _tool_output_event(name, content, call_id, result, attempted=False,
                                   window_text=result["output"])
        event["ask_user"] = payload
        yield _sse(event)
        question = f"I need your approval to run {name}."
        shown = _shown_answer(turn)
        if not shown:
            yield _sse({"type": "final_response", "content": question})
        yield _sse({"type": "ask_user", "data": payload})
        turn.tool_events.append({"round": turn.round, "tool": name,
                                 "desc": f"{name}: APPROVAL REQUIRED",
                                 "command": _display(name, content),
                                 "output": result["output"], "exit_code": None,
                                 "ask_user": payload})
        yield _sse({"type": "metrics", "data": _metrics(turn)})
        saved = _save_answer(turn, shown or question, post_tasks=False,
                             extra_metadata={brain_prompt.PAUSED_FLAG: True})
        turn.paused_message_id = saved
        # the waiting message holds what was shown so far; the resumed answer is new
        turn.shown = []
        turn.tool_events = [e for e in turn.tool_events if "ask_user" not in e]
        _park(turn, getattr(pending, "expires_at", None))
        parked = True
        if saved:
            yield _sse({"type": "message_saved", "id": saved})
    finally:
        if not parked:
            from src.tool_approvals import tool_approval_store
            try:
                tool_approval_store.consume(turn.approval_id, decision="deny",
                                            owner=turn.owner, session_id=turn.session_id)
            except Exception:  # noqa: BLE001
                logger.warning("brain: could not retire the approval", exc_info=True)


async def _finish(turn: _Turn, text: str):
    answer = _shown_answer(turn, text)
    if not answer:
        answer = "Done." if turn.tool_calls else "(no answer)"
        if turn.writes:  # the brain's own "Done." claims nothing after reads only
            answer += _claims_note(turn, answer)
        yield _sse({"type": "final_response", "content": answer})
    else:
        # The answer streamed as it was written; a change it claims that no write of
        # this turn made gets one note after it, shown and saved (claims.py).
        note = _claims_note(turn, answer)
        if note:
            yield _sse({"delta": note})
            answer += note
            if turn.round_texts:
                turn.round_texts[-1] = turn.round_texts[-1] + note
        turn.final_text = (text or "").strip() + note
    yield _sse({"type": "metrics", "data": _metrics(turn)})
    saved = _save_answer(turn, answer)
    await _keep_exchange(turn, saved)
    if saved:
        yield _sse({"type": "message_saved", "id": saved})
