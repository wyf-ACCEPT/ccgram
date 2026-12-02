"""Desk/away presence: decides whether Telegram delivery should be quiet.

Two modes per user. ``away`` (the default, also after a restart) is today's
real-time delivery. ``desk`` means the user is working in the terminal, so
Telegram only gets a periodic digest (see ``digest.py``).

- away -> desk: a prompt typed in the terminal reaches the transcript
  (``note_desk_prompt``), unless its text was sent from Telegram in the last
  ten minutes, arrived within a few seconds of a manual Herdr switch to
  ``away``, or the computer has been idle for more than two minutes; or an
  explicit toggle from Herdr (``presence-request.json``).
- desk -> away: any Telegram update from the user
  (``note_telegram_activity``), the computer idle for
  ``config.away_idle_minutes`` (``refresh_idle``), or clicking the CCGram
  sync button in Herdr.

Keyboard activity alone never means "desk": the user may be typing in
Telegram Desktop on the same computer.

Current state is mirrored to ``~/.ccgram/presence.json`` so desktop surfaces
(Herdr) can render and toggle real-time Telegram sync without dummy messages.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import sys
import time
from collections import deque
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path

import structlog

from ...config import config
from ...pasted_content import unwrap_pasted_content
from ...utils import atomic_write_json

logger = structlog.get_logger()

DESK = "desk"
AWAY = "away"

# A Telegram message can reach the transcript late when an agent queues input
# while busy; remember sent texts this long so a late echo is never mistaken for
# terminal input.
_TELEGRAM_TEXT_MEMORY_S = 600.0
_TELEGRAM_TEXT_MAX = 50
# A terminal prompt is only believed while the computer was touched recently.
_DESK_PROMPT_MAX_IDLE_S = 120.0
# Ignore an in-flight terminal prompt flushed right after clicking Herdr's
# "CCGram sync ON" button before walking away.
_MANUAL_AWAY_GRACE_S = 5.0
_IDLE_CACHE_S = 15.0
_IDLE_COMMAND = ("ioreg", "-c", "IOHIDSystem", "-r", "-d", "1", "-k", "HIDIdleTime")
_IDLE_TIMEOUT_S = 3.0
# Transcript user messages the agent writes itself, not the user's prompts.
_SYNTHETIC_PREFIXES = ("[Request interrupted",)

IdleReader = Callable[[], Awaitable[float | None]]


@dataclass(slots=True)
class _UserPresence:
    mode: str = AWAY
    changed_at: float = 0.0
    manual_away_at: float = 0.0
    last_reason: str = "startup"
    telegram_texts: deque[tuple[str, float]] = field(
        default_factory=lambda: deque(maxlen=_TELEGRAM_TEXT_MAX)
    )


_users: dict[int, _UserPresence] = {}
_idle_cache: tuple[float, float | None] | None = None
_last_request_id: int = 0


def _clock() -> float:
    return time.monotonic()


def presence_state_file() -> Path:
    return config.config_dir / "presence.json"


def presence_request_file() -> Path:
    return config.config_dir / "presence-request.json"


def _normalize(text: str) -> str:
    return unwrap_pasted_content(text.replace("\r\n", "\n")).strip()


def _state(user_id: int) -> _UserPresence:
    state = _users.get(user_id)
    if state is None:
        state = _UserPresence()
        _users[user_id] = state
    return state


def _effective_snapshot() -> tuple[str, str]:
    tracked = [
        _users[uid] for uid in sorted(config.allowed_users) if uid in _users
    ] or list(_users.values())
    if not config.desk_mode or not tracked:
        return AWAY, "startup"
    desk_entry = next((s for s in tracked if s.mode == DESK), None)
    chosen = desk_entry or tracked[0]
    return chosen.mode, chosen.last_reason


def write_presence_state() -> None:
    """Persist live desk/away status for Herdr's top-bar toggle."""
    effective_mode, reason = _effective_snapshot()
    payload = {
        "desk_mode_enabled": config.desk_mode,
        "mode": effective_mode,
        "sync_active": effective_mode == AWAY,
        "reason": reason,
        "request_id": _last_request_id,
        "updated_at": time.time(),
    }
    try:
        atomic_write_json(presence_state_file(), payload)
    except OSError as exc:
        logger.debug("Presence state write failed", error=str(exc))


async def _read_mac_idle_seconds() -> float | None:
    """Seconds since the last keyboard/mouse input, or None if unknown."""
    if sys.platform != "darwin":
        return None
    try:
        proc = await asyncio.create_subprocess_exec(
            *_IDLE_COMMAND,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), _IDLE_TIMEOUT_S)
    except (OSError, asyncio.TimeoutError) as exc:
        logger.debug("Idle time read failed", error=str(exc))
        return None
    for line in stdout.decode(errors="replace").splitlines():
        if '"HIDIdleTime"' in line:
            try:
                return int(line.rsplit("=", 1)[1].strip()) / 1e9
            except ValueError, IndexError:
                return None
    return None


_idle_reader: IdleReader = _read_mac_idle_seconds


async def idle_seconds() -> float | None:
    """Computer idle time, cached briefly (one subprocess per ~15 s)."""
    global _idle_cache
    now = _clock()
    if _idle_cache is not None and now - _idle_cache[0] < _IDLE_CACHE_S:
        cached = _idle_cache[1]
        return None if cached is None else cached + (now - _idle_cache[0])
    value = await _idle_reader()
    _idle_cache = (now, value)
    return value


def enabled() -> bool:
    return config.desk_mode


def is_quiet(user_id: int, chat_id: int | None = None) -> bool:
    """True while Telegram delivery for this user should be held back.

    A guest chat (``CCGRAM_GUEST_CHATS``) is never held back: the guest is not
    at the owner's desk and expects real-time replies.
    """
    if not config.desk_mode:
        return False
    if chat_id is not None and chat_id in config.guest_chats:
        return False
    state = _users.get(user_id)
    return state is not None and state.mode == DESK


def mode(user_id: int) -> str:
    state = _users.get(user_id)
    return state.mode if state is not None else AWAY


def _set_mode(
    user_id: int, new_mode: str, reason: str, *, persist: bool = True
) -> bool:
    global _idle_cache
    _idle_cache = None
    now = _clock()
    state = _state(user_id)
    if new_mode == AWAY and reason == "herdr":
        state.manual_away_at = now
    if state.mode == new_mode:
        return False
    state.mode = new_mode
    state.changed_at = now
    state.last_reason = reason
    logger.info("Presence changed", user_id=user_id, mode=new_mode, reason=reason)
    if persist:
        write_presence_state()
    return True


def set_manual_mode(new_mode: str, user_ids: Iterable[int] | None = None) -> list[int]:
    """Apply an explicit ``away`` or ``desk`` toggle from Herdr."""
    if not config.desk_mode or new_mode not in (AWAY, DESK):
        write_presence_state()
        return []
    targets = (
        sorted(set(user_ids))
        if user_ids is not None
        else sorted(set(config.allowed_users) | set(_users.keys()))
    )
    changed = [
        uid for uid in targets if _set_mode(uid, new_mode, "herdr", persist=False)
    ]
    write_presence_state()
    return changed


def consume_presence_request() -> tuple[str, list[int]] | None:
    """Consume a pending ``presence-request.json`` written by Herdr, if any."""
    global _last_request_id
    req_path = presence_request_file()
    if not req_path.exists():
        return None
    try:
        raw = json.loads(req_path.read_text(encoding="utf-8"))
    except OSError, ValueError:
        return None
    with contextlib.suppress(OSError):
        req_path.unlink(missing_ok=True)
    if not isinstance(raw, dict):
        return None
    req_id = raw.get("request_id")
    if isinstance(req_id, int) and not isinstance(req_id, bool):
        _last_request_id = req_id
    requested = str(raw.get("mode", "")).strip().lower()
    if requested == "toggle":
        current_mode, _ = _effective_snapshot()
        target = AWAY if current_mode == DESK else DESK
    elif requested in (AWAY, DESK):
        target = requested
    else:
        write_presence_state()
        return None
    return target, set_manual_mode(target)


def remember_telegram_text(user_id: int, text: str) -> None:
    """Record text typed into a session from Telegram."""
    normalized = _normalize(text)
    if normalized:
        _state(user_id).telegram_texts.append((normalized, _clock()))


def _sent_from_telegram(state: _UserPresence, text: str) -> bool:
    now = _clock()
    while state.telegram_texts and (
        now - state.telegram_texts[0][1] > _TELEGRAM_TEXT_MEMORY_S
    ):
        state.telegram_texts.popleft()
    return any(sent == text for sent, _ in state.telegram_texts)


def note_telegram_activity(user_id: int) -> bool:
    """Any Telegram update from the user: away. True if the mode changed."""
    if not config.desk_mode:
        return False
    return _set_mode(user_id, AWAY, "telegram")


async def note_desk_prompt(user_id: int, text: str) -> bool:
    """A transcript user message that did not come from Telegram.

    Returns True if the user switched to desk mode.
    """
    if not config.desk_mode:
        return False
    normalized = _normalize(text)
    if not normalized or normalized.startswith(_SYNTHETIC_PREFIXES):
        return False
    state = _state(user_id)
    if state.mode == DESK:
        return False
    if state.manual_away_at and _clock() - state.manual_away_at < _MANUAL_AWAY_GRACE_S:
        return False
    if _sent_from_telegram(state, normalized):
        return False
    idle = await idle_seconds()
    if idle is not None and idle > _DESK_PROMPT_MAX_IDLE_S:
        logger.debug("Terminal prompt ignored: computer idle", idle_s=round(idle))
        return False
    return _set_mode(user_id, DESK, "terminal prompt")


async def refresh_idle() -> list[int]:
    """Switch desk users to away once the computer has sat idle long enough.

    Returns the users that switched.
    """
    if not config.desk_mode or config.away_idle_minutes <= 0:
        return []
    desk_users = [uid for uid, state in _users.items() if state.mode == DESK]
    if not desk_users:
        return []
    idle = await idle_seconds()
    if idle is None or idle < config.away_idle_minutes * 60:
        return []
    return [uid for uid in desk_users if _set_mode(uid, AWAY, "idle")]


def _reset_idle_cache_for_testing() -> None:
    global _idle_cache
    _idle_cache = None


def _reset_presence_for_testing(idle_reader: IdleReader | None = None) -> None:
    global _idle_cache, _idle_reader, _last_request_id
    _users.clear()
    _idle_cache = None
    _last_request_id = 0
    _idle_reader = idle_reader or _read_mac_idle_seconds
