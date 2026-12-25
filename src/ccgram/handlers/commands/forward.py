"""Slash-command forward orchestration for the active provider.

Routes unknown Telegram /commands to the topic's provider session via
tmux. This is the single entry point that ``handlers/registry.py`` wires
into the PTB COMMAND fallback handler.

Pipeline:
  1. resolve user/topic/window/provider
  2. translate the Telegram-friendly /-name back to the provider-native
     name (via menu_sync._build_provider_command_metadata)
  3. capture transcript + pane probe context
  4. send via tmux — any /<token> is forwarded as-is; unknown commands
     are surfaced reactively by the failure probe, not pre-rejected
  5. spawn the failure probe + status snapshot fallbacks
  6. handle /clear post-send cleanup (clear session, reset polling)
"""

from __future__ import annotations


import contextlib
from typing import TYPE_CHECKING

import structlog
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Message, Update
from telegram.constants import ChatAction
from telegram.error import TelegramError

from ...config import config
from ...providers import (
    get_provider_for_window,
)
from ... import window_query
from ...window_state_ports import set_altm_submit, toggle_altm_submit
from ...telegram_client import PTBTelegramClient
from ...window_state_store import window_store
from ...thread_router import thread_router
from ...multiplexer import multiplexer as tmux_manager
from ...session_protocol.telegram import adapter_for
from ..callback_data import CB_ALTM_TOGGLE
from ..callback_helpers import (
    callback_user_id,
    get_thread_id as _get_thread_id,
    user_owns_window,
)
from ..callback_registry import register
from ..callback_tokens import compact_callback_data, resolve_callback_data
from ..guest.framing import frame_for_agent
from ..telegram_origin import (
    send_telegram_followup_to_window,
    send_telegram_to_window,
)
from ..command_history import record_command
from ..messaging_pipeline.message_queue import enqueue_status_update
from ..messaging_pipeline.message_sender import interactive_edit, safe_reply
from ..polling.polling_state import lifecycle_strategy, reset_window_polling_state
from .failure_probe import (
    _capture_command_probe_context,
    _spawn_command_failure_probe,
)
from .menu_sync import (
    _build_provider_command_metadata,
    sync_scoped_provider_menu,
)
from .status_snapshot import (
    _maybe_send_status_snapshot,
    _status_snapshot_probe_offset,
)

if TYPE_CHECKING:
    from telegram.ext import ContextTypes

logger = structlog.get_logger()


_NAV_KEYS = ("up", "down", "enter", "esc")
_PI_CLEAR_ALIAS_COMMAND = "clear"
_PI_FOLLOWUP_COMMAND = "followup"
_PI_NEW_COMMAND = "new"
_ANTIGRAVITY_ALTM_COMMANDS = frozenset({"altm", "m"})
_ALTM_MODE_FLAGS = frozenset({"--on", "--off", "--toggle"})


def _picker_hint(provider_name: str) -> str:
    """Return the picker-hint suffix for ``provider_name``.

    Inspects the resolved toolbar layout — if the user customised
    ``toolbar.toml`` and dropped the navigation keys, emit the degraded
    hint that just points at ``/toolbar`` rather than promising buttons
    that don't exist.
    """
    # Lazy: handlers.toolbar pulls in PTB Application machinery; keep it
    # out of forward's module-load path.
    from ..toolbar.toolbar_keyboard import get_toolbar_config

    try:
        layout = get_toolbar_config().for_provider(provider_name)
        present = {name for row in layout.buttons for name in row}
    except Exception:  # noqa: BLE001 — toolbar lookup must never break forwarding
        present = set()
    if all(k in present for k in _NAV_KEYS):
        return "\n💡 Open /toolbar to drive the picker — 🔼 🔽 Enter Esc."
    return "\n💡 Open /toolbar to drive the picker."


def _default_command_args(cc_name: str, args: str, display: str) -> str:
    """Fill provider command args that default to the current display name."""
    if args or cc_name not in ("remote-control", "rc"):
        return args
    return display


def _provider_command_name(provider_name: str, cc_name: str) -> str:
    """Apply provider-specific compatibility aliases before forwarding."""
    if provider_name == "pi" and cc_name.lower() == _PI_CLEAR_ALIAS_COMMAND:
        return _PI_NEW_COMMAND
    return cc_name


def _is_session_reset_command(provider_name: str, cc_slash: str) -> bool:
    """Return whether the forwarded command starts a fresh provider session."""
    parts = cc_slash.split(None, 1)
    command = parts[0].lstrip("/").lower()
    if len(parts) > 1:
        return False
    return command == _PI_CLEAR_ALIAS_COMMAND or (
        provider_name == "pi" and command == _PI_NEW_COMMAND
    )


async def _send_typing(message: Message, thread_id: int | None) -> None:
    """Best-effort typing indicator: a network error must not drop the command (#366)."""
    with contextlib.suppress(TelegramError):
        await message.get_bot().send_chat_action(
            chat_id=message.chat.id,
            message_thread_id=thread_id,
            action=ChatAction.TYPING,
        )


async def _send_confirmation(
    message: Message, text: str, command: str, window_id: str
) -> None:
    """Reply with the delivery confirmation without failing the handler.

    The command is already delivered: a failed reply must not skip the probes
    or the /clear session reset that follow. ``safe_reply`` only re-raises
    flood control (RetryAfter); the rate limiter has already logged its detail.
    """
    try:
        await safe_reply(message, text)
    except TelegramError as exc:
        logger.warning(
            "Command confirmation reply failed",
            command=command,
            window_id=window_id,
            error=str(exc),
        )


async def _handle_pi_followup_command(
    message: Message,
    user_id: int,
    window_id: str,
    display: str,
    args: str,
    cc_slash: str,
    thread_id: int | None,
    *,
    adapter,
) -> None:
    """Queue a Pi follow-up message via Alt+Enter."""
    if not args:
        await safe_reply(message, "Usage: `/followup <message>`")
        return
    logger.info("Forwarding Pi follow-up to window %s (user=%d)", display, user_id)
    await _send_typing(message, thread_id)
    success, error_msg = await send_telegram_followup_to_window(
        user_id, window_id, thread_id, args, message.chat.id, adapter=adapter
    )
    if not success:
        await safe_reply(message, f"❌ {error_msg}")
        return
    if thread_id is not None:
        record_command(user_id, thread_id, cc_slash)
    await safe_reply(message, f"⏭️ [{display}] Follow-up queued.")


def _build_altm_status_card(
    window_id: str, display: str, *, enabled: bool
) -> tuple[str, InlineKeyboardMarkup]:
    """Render status text and toggle button for Antigravity Alt+M mode."""
    mode_label = (
        "⏭ *Alt+M* (`prompt.submit_alternate`)"
        if enabled
        else "⏎ *Enter* (standard submit)"
    )
    button_label = (
        "🔀 Switch default to Enter" if enabled else "🔀 Switch default to Alt+M"
    )
    text = (
        f"✨ *[{display}] Antigravity Submit Mode*\n"
        f"Plain messages default: {mode_label}\n\n"
        "• One-shot Alt+M: `/m <message>` or `/altm <message>` (supports reply quotes)\n"
        "• Toggle topic default: tap below or use `/altm --on` / `/altm --off`"
    )
    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    button_label,
                    callback_data=compact_callback_data(
                        CB_ALTM_TOGGLE, f"{CB_ALTM_TOGGLE}{window_id}", window_id
                    ),
                )
            ]
        ]
    )
    return text, keyboard


async def _handle_antigravity_altm_command(
    message: Message,
    user_id: int,
    window_id: str,
    display: str,
    cc_name: str,
    args: str,
    cc_slash: str,
    thread_id: int | None,
    *,
    adapter,
) -> None:
    """Submit an Antigravity message via Alt+M or toggle topic default submit mode."""
    normalized_flag = args.strip().lower()
    is_flag = cc_name.lower() == "altm" and normalized_flag in _ALTM_MODE_FLAGS
    if not args or is_flag:
        if normalized_flag == "--on":
            set_altm_submit(window_id, True)
        elif normalized_flag == "--off":
            set_altm_submit(window_id, False)
        elif normalized_flag == "--toggle":
            toggle_altm_submit(window_id)
        enabled = window_query.is_altm_submit(window_id) is True
        card_text, keyboard = _build_altm_status_card(
            window_id, display, enabled=enabled
        )
        await safe_reply(message, card_text, reply_markup=keyboard)
        return

    # Lazy: handlers.text.__init__ imports handlers.commands, forming a cycle at load time.
    from ..text.reply_quote import compose_with_quote

    sender = message.from_user
    first_name = (
        sender.first_name
        if sender is not None and isinstance(getattr(sender, "first_name", None), str)
        else None
    )
    outgoing = frame_for_agent(
        compose_with_quote(args, message),
        chat_id=message.chat.id,
        user_id=user_id,
        first_name=first_name,
        is_guest=False,
    )
    logger.info(
        "Forwarding Antigravity Alt+M message to window %s (user=%d)",
        display,
        user_id,
    )
    await _send_typing(message, thread_id)
    if thread_id is not None:
        await enqueue_status_update(
            PTBTelegramClient(message.get_bot()),
            user_id,
            window_id,
            None,
            thread_id=thread_id,
        )
    action_id = (
        f"telegram-message:{message.chat.id}:{message.message_id}"
        if isinstance(getattr(message, "message_id", None), int)
        else None
    )
    success, error_msg = await send_telegram_followup_to_window(
        user_id,
        window_id,
        thread_id,
        outgoing,
        message.chat.id,
        adapter=adapter,
        action_id=action_id,
    )
    if not success:
        await safe_reply(message, f"❌ {error_msg}")
        return
    if thread_id is not None:
        record_command(user_id, thread_id, cc_slash)
    await safe_reply(message, f"⏭️ [{display}] Sent via Alt+M.")


@register(CB_ALTM_TOGGLE)
async def handle_altm_toggle_callback(
    update: Update, _context: ContextTypes.DEFAULT_TYPE
) -> None:
    """Toggle per-window Antigravity Alt+M default submit mode from inline button."""
    query = update.callback_query
    if query is None or not query.data:
        return
    user_id = callback_user_id(update)
    if user_id is None:
        return
    chat_id = query.message.chat.id if isinstance(query.message, Message) else None
    data = resolve_callback_data(
        query.data, user_id, lambda uid, wid: user_owns_window(uid, wid, chat_id)
    )
    if data is None or not data.startswith(CB_ALTM_TOGGLE):
        await query.answer("Button expired. Run /altm again.", show_alert=True)
        return
    window_id = data[len(CB_ALTM_TOGGLE) :]
    if not user_owns_window(user_id, window_id, chat_id):
        await query.answer("Not your session", show_alert=True)
        return
    provider = get_provider_for_window(
        window_id, provider_name=window_query.get_window_provider(window_id)
    )
    if provider.capabilities.name != "antigravity":
        await query.answer("Only supported for Antigravity sessions", show_alert=True)
        return
    enabled = toggle_altm_submit(window_id)
    display = thread_router.get_display_name(window_id)
    card_text, keyboard = _build_altm_status_card(window_id, display, enabled=enabled)
    await query.answer(
        "⏭ Default set to Alt+M" if enabled else "⏎ Default set to Enter"
    )
    await interactive_edit(query, card_text, reply_markup=keyboard)


async def _maybe_handle_special_provider_command(
    provider_name: str,
    message: Message,
    user_id: int,
    window_id: str,
    display: str,
    cc_name: str,
    args: str,
    cc_slash: str,
    thread_id: int | None,
    *,
    adapter,
) -> bool:
    """Dispatch provider-specific pseudo-commands handled by ccgram; True if handled."""
    lowered = cc_name.lower()
    if provider_name == "pi" and lowered == _PI_FOLLOWUP_COMMAND:
        await _handle_pi_followup_command(
            message,
            user_id,
            window_id,
            display,
            args,
            cc_slash,
            thread_id,
            adapter=adapter,
        )
        return True
    if provider_name == "antigravity" and lowered in _ANTIGRAVITY_ALTM_COMMANDS:
        await _handle_antigravity_altm_command(
            message,
            user_id,
            window_id,
            display,
            cc_name,
            args,
            cc_slash,
            thread_id,
            adapter=adapter,
        )
        return True
    return False


async def _handle_session_reset_command(
    update: Update,
    user_id: int,
    window_id: str,
    display: str,
    cc_slash: str,
    thread_id: int | None,
    provider_name: str,
) -> None:
    """Handle post-send cleanup when a provider starts a fresh session."""
    if not _is_session_reset_command(provider_name, cc_slash):
        return
    logger.info("Clearing session for window %s after %s", display, cc_slash)
    window_store.clear_window_session(window_id)

    await enqueue_status_update(
        PTBTelegramClient(update.get_bot()),
        user_id,
        window_id,
        None,
        thread_id=thread_id,
    )
    reset_window_polling_state(window_id)


def _arm_rc_probe_if_remote_control(
    update: Update, window_id: str, cc_name: str
) -> None:
    """Arm the RC outcome probe after a forwarded /remote-control.

    Claude-only: ``arm_rc_probe``'s capability gate no-ops for every
    other provider, so no per-provider branch is needed here.
    """
    if cc_name not in ("remote-control", "rc"):
        return
    # Lazy: rc_probe → providers/messaging_pipeline; keep it out of
    # forward's module-load path.
    from ..status.rc_probe import arm_rc_probe

    arm_rc_probe(window_id, PTBTelegramClient(update.get_bot()))


async def _capture_forward_probe_context(
    window_id: str,
    cc_slash: str,
    status_like: bool,
) -> tuple[str | None, int | None, str | None, int | None]:
    """Capture pre-send probe context, skipping /status-like commands."""
    if status_like:
        return None, None, None, _status_snapshot_probe_offset(window_id, cc_slash)
    (
        probe_transcript_path,
        probe_transcript_offset,
        probe_pane_before,
    ) = await _capture_command_probe_context(window_id)
    return probe_transcript_path, probe_transcript_offset, probe_pane_before, None


async def _send_forward_post_probes(
    message: Message,
    window_id: str,
    display: str,
    cc_slash: str,
    provider,
    status_like: bool,
    status_probe_offset: int | None,
    probe_transcript_path: str | None,
    probe_transcript_offset: int | None,
    probe_pane_before: str | None,
) -> None:
    """Send post-forward status/failure probes with one status-only fast path."""
    await _maybe_send_status_snapshot(
        message,
        window_id,
        display,
        cc_slash,
        since_offset=status_probe_offset,
    )
    if status_like:
        return
    _spawn_command_failure_probe(
        message,
        window_id,
        display,
        cc_slash,
        provider=provider,
        transcript_path=probe_transcript_path,
        since_offset=probe_transcript_offset,
        pane_before=probe_pane_before,
    )


def _command_update(update: Update, message: Message, command: str) -> Update:
    """Adapt the callback to existing handlers without impersonating the bot."""
    assert update.effective_user is not None
    data = message.to_dict()
    data.update({"text": command, "from": update.effective_user.to_dict()})
    data.pop("entities", None)
    data.pop("reply_markup", None)
    adapted = Message.de_json(data, message.get_bot())
    assert adapted is not None
    adapted_update = Update(update.update_id, message=adapted)
    adapted_update.set_bot(message.get_bot())
    return adapted_update


async def _sync_rename_if_requested(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    window_id: str,
    thread_id: int | None,
    cc_name: str,
    args: list[str],
    display: str,
) -> str:
    """Immediately repaint the Telegram topic header after ``/rename <name>``."""
    if (
        thread_id is None
        or cc_name.lower() != "/rename"
        or not args
        or not update.message
    ):
        return display
    new_clean = " ".join(args).strip()
    if not new_clean:
        return display
    from ..status.topic_emoji import sync_topic_name

    thread_router.set_display_name(window_id, new_clean, pin=False)
    with contextlib.suppress(Exception):
        await sync_topic_name(
            PTBTelegramClient(context.bot),
            update.message.chat.id,
            thread_id,
            new_clean,
        )
    return new_clean


async def forward_command_handler(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    *,
    native_command: str | None = None,
) -> None:
    """Forward typed aliases or an exact native command selected in a panel."""
    user = update.effective_user
    if not user or not config.is_user_allowed(user.id):
        return
    if not update.message:
        return

    chat = update.message.chat
    thread_id = _get_thread_id(update)
    if chat.type in ("group", "supergroup") and thread_id is not None:
        thread_router.set_group_chat_id(user.id, thread_id, chat.id)

    cmd_text = update.message.text or ""
    parts = cmd_text.split(None, 1)
    raw_cmd = parts[0].split("@")[0] if parts else ""
    tg_cmd = raw_cmd.lstrip("/").lower()
    requested_command = native_command or raw_cmd
    logger.info(
        "Provider command request received",
        command=requested_command,
        user_id=user.id,
        chat_id=chat.id,
        thread_id=thread_id,
    )
    # args is forwarded verbatim to the provider via tmux send-keys -l (literal mode).
    # Gated by config.is_user_allowed — authorised users can type anything into their own agent.
    args = parts[1] if len(parts) > 1 else ""
    window_id = thread_router.resolve_window_for_thread(user.id, thread_id, chat.id)
    if not window_id:
        logger.warning(
            "Provider command has no bound session",
            command=requested_command,
            user_id=user.id,
            chat_id=chat.id,
            thread_id=thread_id,
        )
        await safe_reply(update.message, "❌ No session bound to this topic.")
        return

    w = await tmux_manager.find_window_by_id(window_id)
    if not w:
        logger.warning(
            "Provider command target window is missing",
            command=requested_command,
            window_id=window_id,
        )
        display = thread_router.get_display_name(window_id)
        await safe_reply(update.message, f"❌ Window '{display}' no longer exists.")
        return

    display = thread_router.get_display_name(window_id)
    provider = get_provider_for_window(
        window_id, provider_name=window_query.get_window_provider(window_id)
    )
    provider_name = provider.capabilities.name
    await sync_scoped_provider_menu(update.message, user.id, provider)
    provider_map = _build_provider_command_metadata(provider)
    resolved_name = provider_map.get(tg_cmd, tg_cmd)
    cc_name = _provider_command_name(
        provider_name,
        native_command.lstrip("/")
        if native_command is not None
        else resolved_name.lstrip("/"),
    )
    args = _default_command_args(cc_name, args, display)
    cc_slash = f"/{cc_name} {args}".rstrip() if args else f"/{cc_name}"
    status_like = cc_name.lower() in {"status", "stats"}

    if await _maybe_handle_special_provider_command(
        provider_name,
        update.message,
        user.id,
        window_id,
        display,
        cc_name,
        args,
        cc_slash,
        thread_id,
        adapter=adapter_for(context.bot_data),
    ):
        return

    logger.info(
        "Forwarding command %s to window %s (user=%d)", cc_slash, display, user.id
    )
    await _send_typing(update.message, thread_id)
    (
        probe_transcript_path,
        probe_transcript_offset,
        probe_pane_before,
        status_probe_offset,
    ) = await _capture_forward_probe_context(window_id, cc_slash, status_like)

    lifecycle_strategy.clear_probe_failures(window_id)
    success, error_msg = await send_telegram_to_window(
        user.id,
        window_id,
        thread_id,
        cc_slash,
        update.message.chat.id,
        adapter=adapter_for(context.bot_data),
    )
    if not success:
        logger.warning(
            "Provider command delivery failed",
            command=cc_slash,
            window_id=window_id,
            error=error_msg,
        )
        await safe_reply(update.message, f"❌ {error_msg}")
        return

    logger.info(
        "Provider command delivered to terminal",
        command=cc_slash,
        window_id=window_id,
        user_id=user.id,
    )
    if thread_id is not None:
        record_command(user.id, thread_id, cc_slash)
    display = await _sync_rename_if_requested(
        update, context, window_id, thread_id, cc_name, args, display
    )
    confirmation = f"⚡ [{display}] Sent: {cc_slash}"
    # Picker hint only fires when no args were forwarded: picker commands that
    # accept a direct value (e.g. /model gpt-5) apply it without opening the
    # modal, so the "type /toolbar" guidance would mislead.
    if not args and cc_name.lower() in provider.capabilities.tui_picker_commands:
        confirmation += _picker_hint(provider_name)
    await _send_confirmation(update.message, confirmation, cc_slash, window_id)
    _arm_rc_probe_if_remote_control(update, window_id, cc_name)
    await _send_forward_post_probes(
        update.message,
        window_id,
        display,
        cc_slash,
        provider,
        status_like,
        status_probe_offset,
        probe_transcript_path,
        probe_transcript_offset,
        probe_pane_before,
    )
    await _handle_session_reset_command(
        update, user.id, window_id, display, cc_slash, thread_id, provider_name
    )
