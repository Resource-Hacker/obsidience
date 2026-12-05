"""ADK-owned Executive conversations (the model route is ``model.py``).

One ``SqliteSessionService`` (aiosqlite, its own file under ``state/``) owns
every Executive conversation log; SQLite ``conversation_turns`` stays the
public Chat projection and receipt ledger.
Session events carry Obsidience source kinds in ``Part.part_metadata`` so the
shared native projection (``execution/native.py``) can rebuild the same
provider window, settled commands and current runtime context from them.
"""
from __future__ import annotations

import asyncio
import json
import sqlite3
from contextvars import ContextVar

from google.adk.events import Event
from google.genai import types

from ..native import (
    conversation_text, measure_view, message_producer, prefill_messages as native_prefill_messages,
    rebase_window as native_rebase_window, reconcile_outcomes, window_anchor,
)

BACKEND = 'adk'
APP = 'obsidience'
USER = 'owner'
AGENT = 'executive'
STORE = 'adk-sessions.sqlite3'
REQUEST_STATE = 'obsidience_request'
_TURN_KINDS = {'user', 'plugin:obsidience.continuation', 'plugin:obsidience.command'}
_LIVE_KINDS = {'plugin:obsidience.context', 'plugin:obsidience.memory'}
DEFAULT_UNANCHORED_EVENTS = 200

_service = None
# (conversation, user_id, window anchor) -> timestamp of the anchor's first log event.
_floors: dict[tuple[str, str, str], float] = {}
# Set only by the trusted named-Agent ingress wrapper, never by model params.
CONVERSATION_BINDING: ContextVar[object | None] = ContextVar('obsidience_conversation_binding', default=None)


def binding(conversation_id):
    value = CONVERSATION_BINDING.get()
    return value if value is not None and value.conversation_id == conversation_id else None


def user_id(conversation_id):
    value = binding(conversation_id)
    return value.user_id if value is not None else USER


def agent_id(conversation_id):
    value = binding(conversation_id)
    return value.agent_name if value is not None else AGENT


_views: dict[str, dict] = {}


def service():
    if _service is None:
        raise RuntimeError('The ADK conversation store is not running in this Harness lifetime')
    return _service


async def window_floor(conversation_id: str, *, uid: str | None = None) -> float | None:
    """When the conversation's provider window begins in its log, if it has an anchor there."""
    anchor = window_anchor(conversation_id)
    if not anchor:
        return None
    owner = uid if uid is not None else user_id(conversation_id)
    key = (conversation_id, owner, anchor)
    if key not in _floors:
        from ...config import CONFIG

        def find():
            with sqlite3.connect(f'file:{CONFIG.runtime_dir / STORE}?mode=ro', uri=True) as db:
                # Check the recent tail first for the unescaped turn-id metadata so
                # active anchored logs avoid scanning thousands of historical blobs.
                recent = db.execute(
                    'SELECT MIN(timestamp) FROM ('
                    'SELECT timestamp, event_data FROM events '
                    'WHERE app_name=? AND user_id=? AND session_id=? '
                    'ORDER BY timestamp DESC LIMIT ?'
                    ') WHERE instr(event_data, ?) > 0',
                    (APP, owner, conversation_id, DEFAULT_UNANCHORED_EVENTS, f'"id":"{anchor}"'),
                ).fetchone()[0]
                if recent is not None:
                    return recent
                return db.execute(
                    'SELECT MIN(timestamp) FROM events WHERE app_name=? AND user_id=? AND session_id=? '
                    'AND instr(event_data, ?) > 0', (APP, owner, conversation_id, anchor)).fetchone()[0]
        floor = await asyncio.to_thread(find)
        if floor is None:
            return None  # The anchor is not in this log yet: load a bounded recent tail.
        for existing in [k for k in _floors if k[0] == conversation_id]:
            del _floors[existing]
        if len(_floors) >= 64:
            _floors.pop(next(iter(_floors)))
        _floors[key] = floor
    return _floors[key]


def _windowed_store(path: str):
    from google.adk.sessions.base_session_service import GetSessionConfig
    from google.adk.sessions.sqlite_session_service import SqliteSessionService

    class WindowedStore(SqliteSessionService):
        """The conversation log, loaded from its provider window's anchor onward.

        ADK reloads the session and rebuilds model input from every loaded event on
        each invocation (measured 180-560 ms at 1,817-5,800 events against 11-20 ms
        at 100-200), yet only the window after the anchor reaches the model. Earlier
        events stay in the log; a conversation without an explicit anchor loads a
        bounded recent tail (DEFAULT_UNANCHORED_EVENTS) trimmed to a turn boundary.
        """

        async def get_session(self, *, app_name, user_id, session_id, config=None):
            bounded = False
            if config is None:
                floor = await window_floor(session_id, uid=user_id)
                if floor is not None:
                    config = GetSessionConfig(after_timestamp=floor)
                else:
                    config = GetSessionConfig(num_recent_events=DEFAULT_UNANCHORED_EVENTS)
                    bounded = True
            session = await super().get_session(
                app_name=app_name, user_id=user_id, session_id=session_id, config=config)
            if bounded and session is not None and len(session.events) >= DEFAULT_UNANCHORED_EVENTS:
                start = next(
                    (i for i, event in enumerate(session.events)
                     if event.author == 'user' and event.content and event.content.parts
                     and any(_meta(p).get('source') in _TURN_KINDS for p in event.content.parts)),
                    0,
                )
                if start:
                    session.events = session.events[start:]
            return session

        async def append_event(self, session, event):
            result = await super().append_event(session, event)
            _invalidate_view(session.id)
            return result

        async def create_session(self, *args, **kwargs):
            session = await super().create_session(*args, **kwargs)
            _invalidate_view(session.id)
            return session

        async def delete_session(self, *, app_name, user_id, session_id):
            await super().delete_session(app_name=app_name, user_id=user_id, session_id=session_id)
            _invalidate_view(session_id)

    return WindowedStore(path)


_view_stamps: dict[str, tuple] = {}
_write_gen: int = 0


def _invalidate_view(conversation_id: str | None = None) -> None:
    global _write_gen
    _write_gen += 1
    if conversation_id is None:
        _view_stamps.clear()
    else:
        _view_stamps.pop(conversation_id, None)


def _store_stamp(conversation_id: str) -> tuple:
    from ...config import CONFIG
    base = CONFIG.runtime_dir / STORE
    stats = []
    for candidate in (base, base.with_name(base.name + '-wal')):
        try:
            st = candidate.stat()
            stats.append((st.st_mtime_ns, st.st_size))
        except OSError:
            stats.append(None)
    return (tuple(stats), window_anchor(conversation_id), _write_gen)


async def start() -> None:
    """Open the conversation store before the API accepts turns."""
    global _service
    if _service is not None:
        return
    from ...config import CONFIG
    store_path = CONFIG.runtime_dir / STORE
    if store_path.exists():
        def ensure_index():
            with sqlite3.connect(str(store_path)) as db:
                has_events = db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='events'"
                ).fetchone()
                if has_events:
                    db.execute(
                        "CREATE INDEX IF NOT EXISTS idx_events_session_ts "
                        "ON events(app_name, user_id, session_id, timestamp)"
                    )
        await asyncio.to_thread(ensure_index)
    _service = _windowed_store(str(store_path))


async def stop() -> None:
    global _service
    _service = None
    _floors.clear()
    _views.clear()
    _view_stamps.clear()


async def close(conversation_id: str) -> None:
    """New Conversation: drop the cached view; the store keeps the rotated log."""
    _views.pop(conversation_id, None)
    _view_stamps.pop(conversation_id, None)


def part(text: str, source: str, **meta) -> types.Part:
    """One text part with its Obsidience producer (``user`` for owner requests)."""
    return types.Part(text=text, part_metadata={'obsidience': {'source': source, **meta}})


def _meta(value: types.Part) -> dict:
    return ((value.part_metadata or {}).get('obsidience') or {}) if value.part_metadata else {}


def _blocks(response) -> list[dict]:
    if isinstance(response, dict) and isinstance(response.get('content'), list):
        return response['content']
    return [{'type': 'text', 'text': response if isinstance(response, str)
             else json.dumps(response, ensure_ascii=False, default=str)}]


def native_messages(contents) -> list[dict]:
    """ADK contents (session events or a built request) in the native message vocabulary.

    Runtime context and recall belong to the latest owner turn; earlier ones
    are marked superseded.
    """
    messages = []
    for content in contents:
        if content is None or not content.parts:
            continue
        for value in content.parts:
            if value.function_response is not None:
                response = value.function_response
                messages.append({'role': 'tool', 'toolCallId': response.id or '',
                                 'content': _blocks(response.response)})
        if content.role == 'model':
            blocks = [{'type': 'text', 'text': value.text} for value in content.parts
                      if value.text and not value.thought]
            blocks += [{'type': 'tool-call', 'id': value.function_call.id or '', 'name': value.function_call.name,
                        'arguments': json.dumps(value.function_call.args or {}, ensure_ascii=False,
                                                separators=(',', ':'))}
                       for value in content.parts if value.function_call is not None]
            if blocks:
                messages.append({'role': 'assistant', 'source': {'provider': 'obsidience'}, 'content': blocks})
            continue
        for value in content.parts:
            if value.text is None:
                continue
            meta = _meta(value)
            message = {'role': 'user', 'source': {'kind': meta.get('source', 'user')},
                       'content': [{'type': 'text', 'text': value.text}], '_run': meta.get('run')}
            if meta.get('id'):
                message['id'] = meta['id']
            messages.append(message)
    current = next((message['_run'] for message in reversed(messages)
                    if message.get('source', {}).get('kind') in _TURN_KINDS), None)
    for message in messages:
        if message.get('source', {}).get('kind') in _LIVE_KINDS and message.pop('_run', None) != current:
            message['source'] = {'kind': 'plugin:obsidience.expired-context'}
        message.pop('_run', None)
    return messages


def known_turns(session) -> set[str]:
    """Public owner turn ids this log already holds, as requests or clarifications."""
    ids = set()
    for event in session.events:
        for value in (event.content.parts if event.content and event.content.parts else []):
            meta = _meta(value)
            if meta.get('id'):
                ids.add(meta['id'])
            ids.update(meta.get('turns') or [])
    return ids


def publish(session) -> dict:
    messages = native_messages(event.content for event in session.events)
    request = session.state.get(REQUEST_STATE) or {}
    system = ([{'role': 'system', 'content': [{'type': 'text', 'text': request['system']}]}]
              if request.get('system') else [])
    outcomes = []
    for message in messages:
        if message_producer(message) in {'obsidience.outcome', 'obsidience.command-outcome'}:
            try:
                outcomes.append(json.loads(message['content'][0]['text']))
            except ValueError:
                pass
    value = {'id': session.id, 'revision': len(session.events), 'messages': system + messages,
             'tools': request.get('tools', []), 'reasoning_effort': request.get('effort', 'none'),
             'outcomes': outcomes[-80:]}
    _views[session.id] = value
    return value


async def refresh(conversation_id: str) -> dict | None:
    for _ in range(3):
        stamp = _store_stamp(conversation_id)
        if _view_stamps.get(conversation_id) == stamp and conversation_id in _views:
            return _views[conversation_id]
        session = await service().get_session(
            app_name=APP, user_id=user_id(conversation_id), session_id=conversation_id
        )
        if _store_stamp(conversation_id) != stamp:
            # A concurrent write or window rebase happened while get_session was
            # reading; never publish or stamp a stale snapshot as current.
            _view_stamps.pop(conversation_id, None)
            continue
        if session is None:
            _views.pop(conversation_id, None)
            _view_stamps.pop(conversation_id, None)
            return None
        published = publish(session)
        _view_stamps[conversation_id] = stamp
        return published
    session = await service().get_session(
        app_name=APP, user_id=user_id(conversation_id), session_id=conversation_id
    )
    if session is None:
        _views.pop(conversation_id, None)
        _view_stamps.pop(conversation_id, None)
        return None
    _view_stamps.pop(conversation_id, None)
    return publish(session)


async def reconcile(conversation) -> None:
    """Finish a missing public projection after a completed run survived a crash."""
    await reconcile_outcomes(conversation, await refresh(conversation.conversation_id))


def view(conversation_id: str) -> dict | None:
    return _views.get(conversation_id)


async def measure_context(conversation_id: str, spec, *, before_sequence: int | None = None,
                          pending_text: str = ''):
    return await measure_view(view(conversation_id), conversation_id, spec,
                              before_sequence=before_sequence, pending_text=pending_text)


def context(conversation_id: str, before_sequence: int | None = None) -> str | None:
    return conversation_text(view(conversation_id), conversation_id, before_sequence)


def prefill_messages(conversation_id: str, compiled: list[dict], text: str, *,
                     memory: str = '', preparation_prefix: bool = False) -> list[dict]:
    return native_prefill_messages(view(conversation_id), conversation_id, compiled, text,
                                   memory=memory, preparation_prefix=preparation_prefix)


def rebase_window(conversation_id: str) -> str | None:
    value = view(conversation_id)
    anchor = native_rebase_window(conversation_id, value['messages'] if value else None)
    if anchor is not None:
        _invalidate_view(conversation_id)
    return anchor


async def open_session(conversation_id: str, turn_id: str | None):
    """The conversation's session, with public turns it lacks appended in order.

    A new or stale session (for example a conversation begun before this log
    existed) receives exact owner/reply pairs from the public ledger, so the
    dialogue is kept.
    """
    store = service()
    session = await store.get_session(app_name=APP, user_id=user_id(conversation_id), session_id=conversation_id)
    if session is None:
        session = await store.create_session(app_name=APP, user_id=user_id(conversation_id), session_id=conversation_id)
    if turn_id is None:
        return session
    from ...knowledge.index import INDEX
    external = binding(conversation_id)
    if external is not None:
        current = external.validate()
        if turn_id != external.turn_id:
            raise ValueError('Native named-Agent turn binding changed')
        turns = external.history()
    else:
        current = INDEX.conversation_turn(turn_id)
    if not current or current['conversation_id'] != conversation_id:
        raise ValueError('Native conversation requires an exact admitted owner turn')
    if external is None:
        turns = INDEX.conversation_turns(conversation_id, before_sequence=current['sequence'])
    if external is None and await window_floor(conversation_id) is not None:
        # The log was loaded from the window's anchor; earlier turns are already in it.
        # Without the anchor's ledger row nothing can be placed safely: seed nothing.
        first = INDEX.conversation_turn(window_anchor(conversation_id))
        floor_sequence = (first['sequence'] if first and first['conversation_id'] == conversation_id
                          else current['sequence'])
        turns = [turn for turn in turns if turn['sequence'] >= floor_sequence]
    if external is not None:
        await close_interrupted_calls(conversation_id, 'named-agent-recovery')
        session = await store.get_session(app_name=APP, user_id=user_id(conversation_id), session_id=conversation_id)
    known = known_turns(session)
    if known and await window_floor(conversation_id) is None:
        # When an unanchored log loaded only its bounded recent tail, earlier
        # ledger turns already exist before the cutoff and must not be re-seeded.
        first_known = next((i for i, turn in enumerate(turns)
                            if turn['role'] == 'user' and turn['id'] in known), None)
        if first_known:
            turns = turns[first_known:]
    replies = {turn['reply_to']: turn for turn in turns if turn['role'] == 'assistant'}
    for turn in turns:
        if turn['role'] != 'user' or turn['id'] in known:
            continue
        await store.append_event(session, Event(invocation_id='seed', author='user', content=types.Content(
            role='user', parts=[part(turn['text'], 'user', id=turn['id'])])))
        if (reply := replies.get(turn['id'])) is not None:
            await store.append_event(session, Event(invocation_id='seed', author=agent_id(conversation_id), content=types.Content(
                role='model', parts=[types.Part(text=reply['text'])])))
    return session


def _receipt_object(value):
    """Decode only structured native Tool/controller result text."""
    if isinstance(value, dict) and isinstance(value.get('content'), list):
        value = value['content']
    if isinstance(value, list):
        value = next((row.get('text') for row in value if isinstance(row, dict)
                      and row.get('type') == 'text'), None)
    if isinstance(value, str):
        value = value.removeprefix('Observation:\\n').removeprefix('Observation:\n')
        try:
            value = json.loads(value)
        except ValueError:
            return None
    return value if isinstance(value, dict) else None


async def close_interrupted_calls(conversation_id: str, invocation_id: str) -> None:
    """Record every unanswered native call as outcome unknown; it is never replayed."""
    from ..capability_core import INTERRUPTED, observation_text
    store = service()
    session = await store.get_session(app_name=APP, user_id=user_id(conversation_id), session_id=conversation_id)
    if session is None:
        return
    calls, answered = {}, set()
    for event in session.events:
        for value in (event.content.parts if event.content and event.content.parts else []):
            if value.function_call is not None:
                calls[value.function_call.id] = value.function_call.name
            if value.function_response is not None:
                answered.add(value.function_response.id)
    parts = [types.Part(function_response=types.FunctionResponse(id=identifier, name=name, response={
        'content': [{'type': 'text', 'text': observation_text(INTERRUPTED)}]}))
        for identifier, name in calls.items() if identifier not in answered]
    if parts:
        await store.append_event(session, Event(invocation_id=invocation_id, author=agent_id(conversation_id),
                                                content=types.Content(role='user', parts=parts)))


async def append(conversation_id: str, invocation_id: str, parts: list[types.Part]) -> None:
    """Append one controller-owned user event (settlement or command records)."""
    from google.adk.sessions.base_session_service import GetSessionConfig
    store = service()
    session = await store.get_session(app_name=APP, user_id=user_id(conversation_id), session_id=conversation_id,
                                      config=GetSessionConfig(num_recent_events=1))
    if session is None:
        raise RuntimeError('The ADK conversation disappeared during its activation')
    await store.append_event(session, Event(invocation_id=invocation_id, author='user',
                                            content=types.Content(role='user', parts=parts)))
