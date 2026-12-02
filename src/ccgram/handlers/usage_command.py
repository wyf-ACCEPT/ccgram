"""``/usage`` — the owner's Claude, Codex, and Antigravity plan limits, read from local files.

No source needs a credential:

- Claude: a snapshot of the ``rate_limits`` Claude Code hands its status line,
  written by claude-hud (``display.externalUsageWritePath``) to
  ``CCGRAM_CLAUDE_USAGE_FILE`` (default ``~/.ccgram/claude-usage.json``):
  ``{"updated_at": ISO, "five_hour": {"used_percentage", "resets_at"},
  "seven_day": {...}}``. Every Claude session's status line writes that one
  file with the limits from *its own* last API reply, so an idle session
  overwrites fresh numbers with stale ones (and drops the 5h window once its
  reset passes). ``ClaudeUsageTracker`` therefore merges every snapshot it
  sees, polled every few seconds: within one window (same reset time) usage
  only grows, so the higher reading wins; a later reset time is a newer
  window; an empty window never replaces a known one. The merge is kept in
  ``~/.ccgram/claude-usage-merged.json`` across restarts.
- Codex: the newest ``rate_limits`` record in a Codex rollout transcript
  (``primary`` / ``secondary`` windows with ``used_percent``,
  ``window_minutes`` and ``resets_at`` in epoch seconds).
- Antigravity: the ``quota`` map piped by ``agy`` to its ``statusLine`` script
  and saved to ``CCGRAM_ANTIGRAVITY_USAGE_FILE`` (default
  ``/tmp/agy-hud-last.json`` under ``CCGRAM_ANTIGRAVITY_HUD_DIR``), merged
  across sessions and restarts into ``~/.ccgram/antigravity-usage-merged.json``.

Owner only: a guest shares the owner's sessions, not the owner's account view.
"""

from __future__ import annotations

import asyncio
import json
import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING

import structlog
from telegram import Update

from ..config import config
from ..utils import atomic_write_json
from ..providers.codex import codex_session_roots
from .messaging_pipeline.message_sender import safe_reply

if TYPE_CHECKING:
    from telegram.ext import ContextTypes

logger = structlog.get_logger()

# Newest rollout files checked for a Codex rate_limits record, and how much of
# each file's tail is read (token_count events are frequent, so the newest
# record is near the end).
_CODEX_FILES_CHECKED = 12
_CODEX_TAIL_BYTES = 512 * 1024
_BAR_CELLS = 10
_EPOCH_YEAR = 1970


@dataclass(frozen=True)
class UsageWindow:
    label: str
    used_percent: float | None
    resets_at: datetime | None
    # When this reading was taken. A merged report keeps each window's own
    # time, since a kept higher reading can be older than the latest snapshot.
    seen_at: datetime | None = None


@dataclass(frozen=True)
class UsageReport:
    source: str
    as_of: datetime
    windows: tuple[UsageWindow, ...]


def claude_usage_file() -> Path:
    raw = os.getenv("CCGRAM_CLAUDE_USAGE_FILE", "").strip()
    return Path(raw).expanduser() if raw else config.config_dir / "claude-usage.json"


def antigravity_usage_file() -> Path:
    raw = os.getenv("CCGRAM_ANTIGRAVITY_USAGE_FILE", "").strip()
    if raw:
        return Path(raw).expanduser()
    hud_dir = os.getenv("CCGRAM_ANTIGRAVITY_HUD_DIR", "").strip()
    base = Path(hud_dir).expanduser() if hud_dir else Path("/tmp")
    return base / "agy-hud-last.json"


def _parse_time(value: object) -> datetime | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return datetime.fromtimestamp(value, tz=timezone.utc)
    if isinstance(value, str) and value:
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    return None


def _parse_reset_time(value: object) -> datetime | None:
    """Parse a reset timestamp, ignoring epoch-zero placeholders for unused windows."""
    parsed = _parse_time(value)
    if parsed is None or parsed.year <= _EPOCH_YEAR:
        return None
    return parsed


def _percent(value: object) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    return None


def parse_claude_snapshot(raw: object) -> UsageReport | None:
    """The claude-hud usage snapshot, or None when it is not one."""
    if not isinstance(raw, dict):
        return None
    as_of = _parse_time(raw.get("updated_at"))
    if as_of is None:
        return None
    windows = []
    for key, label in (("five_hour", "5h"), ("seven_day", "7d")):
        entry = raw.get(key)
        if isinstance(entry, dict):
            windows.append(
                UsageWindow(
                    label,
                    _percent(entry.get("used_percentage")),
                    _parse_time(entry.get("resets_at")),
                    _parse_time(entry.get("seen_at")) or as_of,
                )
            )
    return UsageReport("Claude", as_of, tuple(windows)) if windows else None


def _agy_bucket_sort_and_label(key: str) -> tuple[int, int, str, str]:
    if key.startswith("gemini-"):
        pool, pool_rank, suffix = "1p", 0, key.removeprefix("gemini-")
    elif key.startswith("3p-"):
        pool, pool_rank, suffix = "3p", 1, key.removeprefix("3p-")
    else:
        pool, pool_rank, suffix = "", 2, key
    short = "7d" if suffix == "weekly" else suffix.replace("-", " ")
    win_rank = {"5h": 0, "7d": 1}.get(short, 9)
    label = f"{pool} {short}" if pool else short
    return pool_rank, win_rank, key, label


def _parse_stored_windows(
    stored_windows: list[object], as_of: datetime
) -> tuple[UsageWindow, ...]:
    windows: list[UsageWindow] = []
    for item in stored_windows:
        if not isinstance(item, dict):
            continue
        label = item.get("label")
        if not isinstance(label, str) or not label:
            continue
        windows.append(
            UsageWindow(
                label,
                _percent(item.get("used_percentage")),
                _parse_reset_time(item.get("resets_at")),
                _parse_time(item.get("seen_at")) or as_of,
            )
        )
    return tuple(windows)


def _parse_agy_bucket(
    key: object, entry: object, as_of: datetime
) -> tuple[tuple[int, int, str], UsageWindow] | None:
    if not isinstance(key, str) or not isinstance(entry, dict):
        return None
    if entry.get("disabled") is True:
        return None
    rem = _percent(entry.get("remaining_fraction"))
    used = (
        min(max((1.0 - rem) * 100.0, 0.0), 100.0)
        if rem is not None
        else _percent(entry.get("used_percentage"))
    )
    if used is None:
        return None
    resets_at = _parse_reset_time(entry.get("reset_time"))
    reset_in = _percent(entry.get("reset_in_seconds")) if resets_at is None else None
    if reset_in is not None and reset_in > 0:
        resets_at = as_of + timedelta(seconds=reset_in)
    pool_rank, win_rank, raw_key, label = _agy_bucket_sort_and_label(key)
    window = UsageWindow(
        label, used, resets_at, _parse_time(entry.get("seen_at")) or as_of
    )
    return (pool_rank, win_rank, raw_key), window


def parse_antigravity_snapshot(
    raw: object, *, fallback_as_of: datetime | None = None
) -> UsageReport | None:
    """An Antigravity statusLine payload or merged store dict, or None."""
    if not isinstance(raw, dict):
        return None
    as_of = _parse_time(raw.get("updated_at")) or fallback_as_of
    if as_of is None:
        return None

    stored_windows = raw.get("windows")
    if isinstance(stored_windows, list):
        windows = _parse_stored_windows(stored_windows, as_of)
        return UsageReport("Antigravity", as_of, windows) if windows else None

    quota = raw.get("quota")
    if not isinstance(quota, dict) or not quota:
        return None
    ranked = [
        parsed
        for key, entry in quota.items()
        if (parsed := _parse_agy_bucket(key, entry, as_of)) is not None
    ]
    if not ranked:
        return None
    ranked.sort(key=lambda pair: pair[0])
    return UsageReport("Antigravity", as_of, tuple(w for _, w in ranked))


def _window_label(minutes: object) -> str:
    if not isinstance(minutes, int) or minutes <= 0:
        return "?"
    if minutes % 1440 == 0:
        return f"{minutes // 1440}d"
    if minutes % 60 == 0:
        return f"{minutes // 60}h"
    return f"{minutes}m"


def parse_codex_record(line: str) -> UsageReport | None:
    """A rollout line carrying ``rate_limits``, or None."""
    try:
        record = json.loads(line)
    except ValueError:
        return None
    if not isinstance(record, dict):
        return None
    payload = record.get("payload")
    limits = payload.get("rate_limits") if isinstance(payload, dict) else None
    as_of = _parse_time(record.get("timestamp"))
    if not isinstance(limits, dict) or as_of is None:
        return None
    windows = []
    for key in ("primary", "secondary"):
        entry = limits.get(key)
        if isinstance(entry, dict):
            windows.append(
                UsageWindow(
                    _window_label(entry.get("window_minutes")),
                    _percent(entry.get("used_percent")),
                    _parse_time(entry.get("resets_at")),
                    as_of,
                )
            )
    return UsageReport("Codex", as_of, tuple(windows)) if windows else None


def read_claude_usage(path: Path | None = None) -> UsageReport | None:
    try:
        raw = json.loads((path or claude_usage_file()).read_text())
    except OSError, ValueError:
        return None
    return parse_claude_snapshot(raw)


def read_antigravity_usage(path: Path | None = None) -> UsageReport | None:
    target = path or antigravity_usage_file()
    try:
        mtime = target.stat().st_mtime
        raw = json.loads(target.read_text(encoding="utf-8"))
    except OSError, ValueError:
        return None
    fallback = datetime.fromtimestamp(mtime, tz=timezone.utc)
    return parse_antigravity_snapshot(raw, fallback_as_of=fallback)


# Two readings of one window carry the same reset time; allow for rounding.
_SAME_WINDOW_SLACK_S = 60


def merge_window(
    old: UsageWindow | None, new: UsageWindow | None, now: datetime
) -> UsageWindow | None:
    """The better of two readings of the same window label (see module docs)."""
    if new is None or new.used_percent is None:
        return old
    if old is None or old.used_percent is None:
        return new
    if old.resets_at is not None and old.resets_at <= now:
        return new  # the old window is over; anything current beats it
    if new.resets_at is None and old.resets_at is None:
        return new if new.used_percent >= old.used_percent else old
    if new.resets_at is None or old.resets_at is None:
        return old if new.resets_at is None else new
    gap = (new.resets_at - old.resets_at).total_seconds()
    if gap > _SAME_WINDOW_SLACK_S:
        return new  # a newer window
    if gap < -_SAME_WINDOW_SLACK_S:
        return old  # a stale reading from the previous window
    return new if new.used_percent >= old.used_percent else old


def merge_reports(
    old: UsageReport | None, new: UsageReport | None, now: datetime
) -> UsageReport | None:
    if new is None:
        return old
    if old is None:
        return new
    labels = [w.label for w in old.windows]
    labels += [w.label for w in new.windows if w.label not in labels]
    windows = []
    for label in labels:
        merged = merge_window(
            next((w for w in old.windows if w.label == label), None),
            next((w for w in new.windows if w.label == label), None),
            now,
        )
        if merged is not None:
            windows.append(merged)
    return UsageReport(old.source, max(old.as_of, new.as_of), tuple(windows))


def _snapshot_dict(report: UsageReport) -> dict:
    keys = {"5h": "five_hour", "7d": "seven_day"}
    out: dict = {"updated_at": report.as_of.isoformat()}
    for window in report.windows:
        if window.label in keys:
            out[keys[window.label]] = {
                "used_percentage": window.used_percent,
                "resets_at": window.resets_at.isoformat() if window.resets_at else None,
                "seen_at": window.seen_at.isoformat() if window.seen_at else None,
            }
    return out


def _antigravity_store_dict(report: UsageReport) -> dict:
    return {
        "updated_at": report.as_of.isoformat(),
        "windows": [
            {
                "label": w.label,
                "used_percentage": w.used_percent,
                "resets_at": w.resets_at.isoformat() if w.resets_at else None,
                "seen_at": w.seen_at.isoformat() if w.seen_at else None,
            }
            for w in report.windows
        ],
    }


class ClaudeUsageTracker:
    """Merges the claude-hud snapshots seen over time (see module docs)."""

    def __init__(self, source: Path | None = None, store: Path | None = None) -> None:
        self._source = source
        self._store = store
        self._mtime: float | None = None
        self._merged: UsageReport | None = None
        self._loaded = False

    def _store_path(self) -> Path:
        return self._store or config.config_dir / "claude-usage-merged.json"

    def observe(self, now: datetime | None = None) -> UsageReport | None:
        """Fold in the snapshot if it changed since the last look; return the merge."""
        now = now or datetime.now(timezone.utc)
        if not self._loaded:
            self._loaded = True
            self._merged = read_claude_usage(self._store_path())
        source = self._source or claude_usage_file()
        try:
            mtime = source.stat().st_mtime
        except OSError:
            return self._merged
        if mtime == self._mtime:
            return self._merged
        self._mtime = mtime
        merged = merge_reports(self._merged, read_claude_usage(source), now)
        if merged is not None and merged != self._merged:
            self._merged = merged
            try:
                atomic_write_json(self._store_path(), _snapshot_dict(merged))
            except OSError as e:
                logger.warning("Could not save merged Claude usage", error=str(e))
        return self._merged


class AntigravityUsageTracker:
    """Merges Antigravity statusLine quota snapshots seen over time."""

    def __init__(self, source: Path | None = None, store: Path | None = None) -> None:
        self._source = source
        self._store = store
        self._mtime: float | None = None
        self._merged: UsageReport | None = None
        self._loaded = False

    def _store_path(self) -> Path:
        return self._store or config.config_dir / "antigravity-usage-merged.json"

    def observe(self, now: datetime | None = None) -> UsageReport | None:
        """Fold in the snapshot if it changed since the last look; return the merge."""
        now = now or datetime.now(timezone.utc)
        if not self._loaded:
            self._loaded = True
            self._merged = read_antigravity_usage(self._store_path())
        source = self._source or antigravity_usage_file()
        try:
            st = source.stat()
        except OSError:
            return self._merged
        if st.st_mtime == self._mtime:
            return self._merged
        try:
            raw = json.loads(source.read_text(encoding="utf-8"))
        except OSError, ValueError:
            # Non-atomic writer in hud.py may still be mid-write; retry next tick.
            return self._merged
        self._mtime = st.st_mtime
        fallback = datetime.fromtimestamp(st.st_mtime, tz=timezone.utc)
        parsed = parse_antigravity_snapshot(raw, fallback_as_of=fallback)
        merged = merge_reports(self._merged, parsed, now)
        if merged is not None and merged != self._merged:
            self._merged = merged
            try:
                atomic_write_json(self._store_path(), _antigravity_store_dict(merged))
            except OSError as e:
                logger.warning("Could not save merged Antigravity usage", error=str(e))
        return self._merged


claude_usage_tracker = ClaudeUsageTracker()
antigravity_usage_tracker = AntigravityUsageTracker()


def observe_claude_usage() -> None:
    """Periodic hook: keep the merge current between /usage calls."""
    claude_usage_tracker.observe()


def observe_antigravity_usage() -> None:
    """Periodic hook: keep the Antigravity quota merge current between /usage calls."""
    antigravity_usage_tracker.observe()


def _tail_lines(path: Path) -> list[str]:
    with path.open("rb") as f:
        size = f.seek(0, os.SEEK_END)
        f.seek(max(0, size - _CODEX_TAIL_BYTES))
        data = f.read()
    lines = data.decode("utf-8", errors="replace").splitlines()
    # The first line is likely cut by the seek unless the read began at 0.
    return lines if size <= _CODEX_TAIL_BYTES else lines[1:]


def read_codex_usage(roots: list[Path] | None = None) -> UsageReport | None:
    """The newest Codex rate_limits record across the newest rollout files."""
    files: list[tuple[float, Path]] = []
    for root in codex_session_roots() if roots is None else roots:
        for path in root.rglob("rollout-*.jsonl"):
            try:
                files.append((path.stat().st_mtime, path))
            except OSError:
                continue
    files.sort(reverse=True)
    best: UsageReport | None = None
    for _, path in files[:_CODEX_FILES_CHECKED]:
        try:
            lines = _tail_lines(path)
        except OSError:
            continue
        for line in reversed(lines):
            if '"rate_limits"' not in line:
                continue
            report = parse_codex_record(line)
            if report is not None:
                if best is None or report.as_of > best.as_of:
                    best = report
                break
    return best


# At or above this usage the exact minutes until a reset matter; below it
# "in 5h" reads better than "in 5h 10m".
_PRECISE_FROM_PERCENT = 80


def _duration(seconds: float, *, minutes_with_hours: bool = True) -> str:
    minutes = max(0, int(seconds // 60))
    days, rest = divmod(minutes, 1440)
    hours, mins = divmod(rest, 60)
    if days:
        return f"{days}d {hours}h"
    if hours:
        return f"{hours}h {mins}m" if minutes_with_hours else f"{hours}h"
    return f"{mins}m"


def _clock(moment: datetime, now: datetime) -> str:
    local, today = moment.astimezone(), now.astimezone()
    if local.date() == today.date():
        return local.strftime("%H:%M")
    return local.strftime("%a %m-%d %H:%M")


def _bar(percent: float) -> str:
    filled = round(min(max(percent, 0.0), 100.0) / 100 * _BAR_CELLS)
    return "▓" * filled + "░" * (_BAR_CELLS - filled)


# A window read this much earlier than the latest snapshot names its own time.
_OLDER_READING_S = 60


def _window_line(
    window: UsageWindow, now: datetime, snapshot_at: datetime | None = None
) -> str:
    line = _window_text(window, now)
    seen = window.seen_at
    if (
        seen is not None
        and snapshot_at is not None
        and (snapshot_at - seen).total_seconds() >= _OLDER_READING_S
    ):
        line += f" · read {_clock(seen, now)}"
    return line


def _window_text(window: UsageWindow, now: datetime) -> str:
    used = window.used_percent
    if used is None:
        return f"• {window.label}: not reported"
    shown = f"{used:.0f}%"
    if window.resets_at is not None and window.resets_at <= now:
        return (
            f"• {window.label}: reset at {_clock(window.resets_at, now)} (was {shown})"
        )
    line = f"• {window.label}: {_bar(used)} {shown}"
    if window.resets_at is not None:
        line += (
            f" · resets {_clock(window.resets_at, now)}"
            f" (in {_duration((window.resets_at - now).total_seconds(), minutes_with_hours=used >= _PRECISE_FROM_PERCENT)})"
        )
    return line


def format_usage(
    claude: UsageReport | None,
    codex: UsageReport | None,
    antigravity: UsageReport | None = None,
    now: datetime | None = None,
    claude_path: Path | None = None,
    antigravity_path: Path | None = None,
) -> str:
    now = now or datetime.now(timezone.utc)
    lines = ["📊 Usage"]
    sections = (
        ("Claude", claude),
        ("Codex", codex),
        ("Antigravity", antigravity),
    )
    for name, report in sections:
        lines.append("")
        if report is None:
            if name == "Claude":
                path = claude_path or claude_usage_file()
                lines.append(
                    f"Claude: no snapshot at {path}. claude-hud writes it "
                    "(display.externalUsageWritePath) after a Claude session replies."
                )
            elif name == "Codex":
                lines.append("Codex: no rate limits found in recent Codex sessions.")
            else:
                agy_path = antigravity_path or antigravity_usage_file()
                lines.append(
                    f"Antigravity: no snapshot at {agy_path}. agy statusLine "
                    "writes it when an Antigravity session renders."
                )
            continue
        age = _duration((now - report.as_of).total_seconds())
        # Merged sources track the latest snapshot time and annotate older windows.
        when = "last snapshot" if name in ("Claude", "Antigravity") else "as of"
        lines.append(f"{name} ({when} {_clock(report.as_of, now)}, {age} ago)")
        lines.extend(_window_line(w, now, report.as_of) for w in report.windows)
    return "\n".join(lines)


async def usage_command(update: Update, _context: ContextTypes.DEFAULT_TYPE) -> None:
    """Reply with the owner's Claude, Codex, and Antigravity plan limits."""
    user = update.effective_user
    message = update.message
    if not user or not message:
        return
    if not config.is_user_allowed(user.id):
        return
    # File reads (a walk of the Codex session tree) stay off the event loop.
    claude, codex, antigravity = await asyncio.gather(
        asyncio.to_thread(claude_usage_tracker.observe),
        asyncio.to_thread(read_codex_usage),
        asyncio.to_thread(antigravity_usage_tracker.observe),
    )
    text = format_usage(claude, codex, antigravity)
    await safe_reply(message, text)
