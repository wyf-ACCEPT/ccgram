"""Antigravity CLI (agy) approval, trust, subagent, and question prompts as menus.

Antigravity CLI 1.5.x renders four kinds of interactive prompt:

* tool/permission confirmations (``Run this command?``, ``Accept this file edit?``,
  ``Allow access to this file?``, ``Allow access to this URL?``, ``Allow calling
  this tool?``, ``Grant requested permission?``, ``Do you want to proceed?``)
  beneath a full-width ``─`` divider;
* ``ask_question`` prompts beneath a ``Question`` header and ``─`` divider,
  supporting single-select, ``[ ]``/``[x]`` multi-select (``space Toggle`` +
  ``enter Submit All``), ``← Back`` / ``→ Next`` question navigation, and
  ``Write-in...`` free-text input;
* workspace trust confirmation on startup (``Do you trust the contents of this
  project?`` with ``> Yes, I trust this folder`` / ``No, exit``);
* non-modal background subagent fast-path approval cards (``│ <agent> needs
  approval for <Tool>`` … ``│ ctrl+k approve``) that accept ``Ctrl+K``
  (``subagent.approve_fast``) in place or ``Alt+J``
  (``subagent.jump_to_waiting``) to inspect/deny in the subagent modal, while
  leaving the main conversation composer open for normal text messages.
"""

from __future__ import annotations

import re

from .base import StatusUpdate, TerminalControl, TerminalMenu

_ANSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b\].*?(?:\x07|\x1b\\)", re.DOTALL)
_NAV_FOOTER_RE = re.compile(r"^\s*↑/↓\s+navigate\b", re.IGNORECASE)
_HINT_CONTINUATION_RE = re.compile(
    r"^\s*(?:←|→|tab\b|space\b|enter\b|esc\b|ctrl\+|shift\+)",
    re.IGNORECASE,
)
_RULE_RE = re.compile(r"^\s*─{8,}\s*$")
_MODAL_RULE_RE = re.compile(r"^\s*─{20,}\s*$")
_POST_PROMPT_ACTIVITY_RE = re.compile(r"^(?:>\s|[●▸]\s)")
_SUBAGENT_FOOTER_RE = re.compile(
    r"^(\s*)([│┃▏▎▍▌|])\s*ctrl\+k\s+approve\b",
    re.IGNORECASE,
)
_SUBAGENT_NEEDS_APPROVAL_RE = re.compile(
    r"^\S.*?\bneeds approval(?:\s+for\s+\S.*)?$",
    re.IGNORECASE,
)
_SUBAGENT_POST_OUTPUT_RE = re.compile(r"^\s*[●✦]\s")
_APPROVAL_QUESTION_RE = re.compile(
    r"^\s*(?:"
    r"Run this command\?|"
    r"Accept this file edit\?|"
    r"Allow [^\n?]+\?|"
    r"Grant requested permission\?|"
    r"Do you want to proceed\?|"
    r"Requesting permission for:"
    r")",
    re.IGNORECASE,
)
_QUESTION_HEADER_RE = re.compile(r"^\s*Question\s+\d+/\d+:")
_TRUST_TITLE_RE = re.compile(r"^\s*Do you trust the contents of this project\?\s*$")
_TRUST_CONTEXT_RE = re.compile(r"^\s*Accessing workspace:\s*$")
_NUMBERED_OPTION_RE = re.compile(r"^(\s*)(>\s+)?(\d+)\.\s+(\S.*?)\s*$")
_CHECKBOX_RE = re.compile(r"^\[([ xX✓✔])\]\s+(.*\S)\s*$")
_UNNUMBERED_CURSOR_RE = re.compile(r"^(\s*)>\s+(\S.*?)\s*$")
_UNNUMBERED_PEER_RE = re.compile(r"^(\s{2,})(\S.*?)\s*$")
_TIP_SPLIT_RE = re.compile(r"\s*·\s*")

_MAX_TAIL_SCAN = 10
_MAX_SUBAGENT_TAIL_SCAN = 45
_MAX_SUBAGENT_CARD_LINES = 30
_MAX_PROMPT_LINES = 60
_MAX_OPTIONS = 9
_MAX_LABEL = 40

_ESC = TerminalControl("⎋ Esc", ("Escape",))
_SUBMIT = TerminalControl("⏎ Submit", ("Enter",))
_SUBMIT_ALL = TerminalControl("⏎ Submit All", ("Enter",))
_BACK = TerminalControl("← Back", ("Left",))
_NEXT = TerminalControl("→ Next", ("Right",))
_SUBAGENT_APPROVE = TerminalControl("✓ Approve (Ctrl+K)", ("C-k",))
_SUBAGENT_JUMP = TerminalControl("↪ Inspect/Deny (Alt+J)", ("M-j",))


def parse_antigravity_prompt(pane_text: str) -> StatusUpdate | None:
    """Return the active Antigravity approval, trust, subagent, or question menu."""
    lines = [line.rstrip() for line in _ANSI_RE.sub("", pane_text).splitlines()]
    while lines and not lines[-1]:
        lines.pop()
    if not lines:
        return None

    footer = _find_footer(lines)
    if footer is not None:
        footer_idx, tips = footer
        modal = _extract_ruled_modal(lines, footer_idx)
        prompt = (
            _build_ruled_prompt(modal[0], modal[1], tips)
            if modal is not None
            else _build_trust_prompt(lines, footer_idx)
        )
        if prompt is not None:
            return prompt

    return _parse_subagent_approval(lines)


def _parse_subagent_approval(lines: list[str]) -> StatusUpdate | None:
    """Parse a non-modal ``│ <agent> needs approval … │ ctrl+k approve`` card."""
    found = _find_subagent_footer(lines)
    if found is None:
        return None
    footer_idx, indent, bar_char = found
    body = _extract_subagent_card(lines, footer_idx, indent, bar_char)
    if body is None:
        return None
    return StatusUpdate(
        raw_text="\n".join(body).strip(),
        display_label="AntigravitySubagentApproval",
        is_interactive=True,
        ui_type="AntigravitySubagentApproval",
        menu=TerminalMenu(
            controls=(_SUBAGENT_APPROVE, _SUBAGENT_JUMP),
            text_input=False,
            non_modal=True,
        ),
    )


def _find_subagent_footer(lines: list[str]) -> tuple[int, str, str] | None:
    """Locate ``│ ctrl+k approve`` near the bottom with no new turn output below.

    The card sits right above the composer. Everything from the composer's
    full-width rule down (prompt, the active-items tray listing running
    subagents as ``● Agent(...)`` rows, cron rows, the status line) is chrome,
    so only rows between the footer and that rule can mark the card as stale.
    """
    scan_start = max(0, len(lines) - _MAX_SUBAGENT_TAIL_SCAN)
    for idx in range(len(lines) - 1, scan_start - 1, -1):
        match = _SUBAGENT_FOOTER_RE.match(lines[idx])
        if match is None:
            continue
        for row in lines[idx + 1 :]:
            if _MODAL_RULE_RE.match(row):
                break
            if _SUBAGENT_POST_OUTPUT_RE.match(row):
                return None
        return idx, match.group(1), match.group(2)
    return None


def _strip_bar_prefix(row: str, bar_prefix: str) -> str | None:
    if not row.startswith(bar_prefix):
        return None
    rest = row[len(bar_prefix) :]
    return rest[1:] if rest.startswith(" ") else rest


def _extract_subagent_card(
    lines: list[str], footer_idx: int, indent: str, bar_char: str
) -> list[str] | None:
    """Collect card lines upward from ``footer_idx`` to ``needs approval``."""
    bar_prefix = f"{indent}{bar_char}"
    lower = max(0, footer_idx - _MAX_SUBAGENT_CARD_LINES)
    collected: list[str] = []
    found_header = False
    for idx in range(footer_idx - 1, lower - 1, -1):
        row = lines[idx]
        inner = _strip_bar_prefix(row, bar_prefix)
        if inner is not None:
            stripped = inner.strip()
            collected.append(inner.rstrip())
            if _SUBAGENT_NEEDS_APPROVAL_RE.match(stripped):
                found_header = True
                break
            continue
        if not row.strip() or _RULE_RE.match(row):
            break
        collected.append(row.strip())
    if not found_header:
        return None
    collected.reverse()
    while collected and not collected[-1].strip():
        collected.pop()
    return collected if collected else None


def _find_footer(lines: list[str]) -> tuple[int, list[str]] | None:
    """Locate the ``↑/↓ Navigate`` footer near the screen bottom."""
    scan_start = max(0, len(lines) - _MAX_TAIL_SCAN)
    footer_idx: int | None = None
    for idx in range(len(lines) - 1, scan_start - 1, -1):
        if _NAV_FOOTER_RE.match(lines[idx]):
            footer_idx = idx
            break
    if footer_idx is None:
        return None

    tail = lines[footer_idx + 1 :]
    for row in tail:
        stripped = row.strip()
        if not stripped:
            continue
        if _RULE_RE.match(row) or _POST_PROMPT_ACTIVITY_RE.match(stripped):
            return None

    hint_text = lines[footer_idx].strip()
    if footer_idx + 1 < len(lines) and _HINT_CONTINUATION_RE.match(
        lines[footer_idx + 1]
    ):
        hint_text = f"{hint_text} · {lines[footer_idx + 1].strip()}"
    tips = [tip.strip() for tip in _TIP_SPLIT_RE.split(hint_text) if tip.strip()]
    return footer_idx, tips


def _extract_ruled_modal(
    lines: list[str], footer_idx: int
) -> tuple[str, list[str]] | None:
    """Extract ``(section_label, body_lines)`` between ``─{20,}`` and the footer."""
    lower = max(0, footer_idx - _MAX_PROMPT_LINES)
    for idx in range(footer_idx - 1, lower - 1, -1):
        if _MODAL_RULE_RE.match(lines[idx]):
            section_label = lines[idx - 1].strip() if idx > 0 else ""
            body = lines[idx + 1 : footer_idx]
            while body and not body[0].strip():
                body.pop(0)
            while body and not body[-1].strip():
                body.pop()
            return (section_label, body) if body else None
    return None


def _build_ruled_prompt(
    section_label: str, body: list[str], tips: list[str]
) -> StatusUpdate | None:
    options = _numbered_options(body)
    if options is None:
        return None

    is_question = section_label == "Question" or any(
        _QUESTION_HEADER_RE.match(row) for row in body
    )
    if is_question:
        return _build_question_status(body, options, tips)

    is_approval = any(_APPROVAL_QUESTION_RE.match(row) for row in body)
    if not is_approval:
        return None

    controls = [
        TerminalControl(f"{num}. {_short_label(label)}", (str(num),))
        for num, _selected, label in options
    ]
    controls.append(_ESC)
    raw_text = "\n".join(_dedent(body)).strip()
    return StatusUpdate(
        raw_text=raw_text,
        display_label="AntigravityApproval",
        is_interactive=True,
        ui_type="AntigravityApproval",
        menu=TerminalMenu(tuple(controls), text_input=False),
    )


def _build_question_status(
    body: list[str],
    options: list[tuple[int, bool, str]],
    tips: list[str],
) -> StatusUpdate:
    lower_tips = [tip.lower() for tip in tips]
    is_multi = any("space toggle" in tip for tip in lower_tips) or any(
        _CHECKBOX_RE.match(label) is not None for _, _, label in options
    )
    cursor_num = next((num for num, sel, _ in options if sel), 1)
    cursor_label = next((label for _num, sel, label in options if sel), "")
    write_in_focused = cursor_label.lower().startswith("write-in")

    controls: list[TerminalControl] = []
    if is_multi:
        for num, _selected, label in options:
            nav = _vertical_keys(cursor_num, num)
            chk = _CHECKBOX_RE.match(label)
            if chk is not None:
                mark = "☑" if chk.group(1).strip() else "☐"
                item_text = chk.group(2)
                controls.append(
                    TerminalControl(
                        f"{num}. {mark} {_short_label(item_text)}",
                        (*nav, "Space"),
                    )
                )
            else:
                keys = (str(num),) if not nav else (*nav, "Enter")
                controls.append(TerminalControl(f"{num}. {_short_label(label)}", keys))
        controls.append(_SUBMIT_ALL)
    else:
        for num, _selected, label in options:
            controls.append(
                TerminalControl(f"{num}. {_short_label(label)}", (str(num),))
            )
        if write_in_focused:
            controls.append(_SUBMIT)

    if any(tip.startswith("←") and "back" in tip for tip in lower_tips):
        controls.append(_BACK)
    if any(tip.startswith("→") and "next" in tip for tip in lower_tips):
        controls.append(_NEXT)
    controls.append(_ESC)

    raw_text = "\n".join(_dedent(body)).strip()
    return StatusUpdate(
        raw_text=raw_text,
        display_label="AntigravityQuestion",
        is_interactive=True,
        ui_type="AntigravityQuestion",
        menu=TerminalMenu(tuple(controls), text_input=write_in_focused),
    )


def _build_trust_prompt(lines: list[str], footer_idx: int) -> StatusUpdate | None:
    lower = max(0, footer_idx - _MAX_PROMPT_LINES)
    trust_idx: int | None = None
    start_idx: int | None = None
    for idx in range(footer_idx - 1, lower - 1, -1):
        if _RULE_RE.match(lines[idx]):
            break
        if _TRUST_TITLE_RE.match(lines[idx]):
            trust_idx = idx
            start_idx = idx
        elif trust_idx is not None and _TRUST_CONTEXT_RE.match(lines[idx]):
            start_idx = idx
            break
    if trust_idx is None or start_idx is None:
        return None

    body = lines[start_idx:footer_idx]
    while body and not body[-1].strip():
        body.pop()
    options = _unnumbered_options(lines[trust_idx + 1 : footer_idx])
    if options is None:
        return None

    cursor_idx, labels = options
    controls = [
        TerminalControl(
            f"{idx + 1}. {_short_label(label)}",
            (*_vertical_keys(cursor_idx, idx), "Enter"),
        )
        for idx, label in enumerate(labels)
    ]
    controls.append(_ESC)
    raw_text = "\n".join(_dedent(body)).strip()
    return StatusUpdate(
        raw_text=raw_text,
        display_label="AntigravityTrust",
        is_interactive=True,
        ui_type="AntigravityTrust",
        menu=TerminalMenu(tuple(controls), text_input=False),
    )


def _append_continuation(
    run: list[tuple[int, bool, str]],
    line: str,
    option_indent: int,
    *,
    after_blank: bool,
) -> bool:
    """Handle a non-empty non-option line inside a numbered run; return True if kept."""
    indent = len(line) - len(line.lstrip())
    if indent > option_indent:
        return True
    if after_blank:
        return False
    prev_num, prev_sel, prev_text = run[-1]
    run[-1] = (prev_num, prev_sel, f"{prev_text} {line.strip()}")
    return True


def _numbered_options(body: list[str]) -> list[tuple[int, bool, str]] | None:
    """Return the last contiguous ``1..N`` option block holding the ``>`` cursor."""
    best: list[tuple[int, bool, str]] | None = None
    run: list[tuple[int, bool, str]] = []
    has_cursor = False
    option_indent = 0
    after_blank = False
    for line in body:
        match = _NUMBERED_OPTION_RE.match(line)
        if match is not None:
            number = int(match.group(3))
            is_selected = match.group(2) is not None
            if number == 1:
                run, has_cursor, after_blank = [], False, False
                option_indent = len(match.group(1)) + (
                    len(match.group(2)) if is_selected else 0
                )
            if number == len(run) + 1:
                run.append((number, is_selected, match.group(4)))
                has_cursor = has_cursor or is_selected
                after_blank = False
                if has_cursor and len(run) >= 2:  # noqa: PLR2004
                    best = list(run)
                continue
        elif not line.strip():
            after_blank = after_blank or bool(run)
            continue
        elif run and _append_continuation(
            run, line, option_indent, after_blank=after_blank
        ):
            if has_cursor and len(run) >= 2:  # noqa: PLR2004
                best = list(run)
            continue
        run, has_cursor, after_blank = [], False, False
    return best if best is not None and len(best) <= _MAX_OPTIONS else None


def _peer_label(row: str, peer_indent: int) -> str | None:
    peer = _UNNUMBERED_PEER_RE.match(row)
    if peer is not None and len(peer.group(1)) == peer_indent:
        return peer.group(2)
    return None


def _unnumbered_options(rows: list[str]) -> tuple[int, list[str]] | None:
    """Extract unnumbered ``> Selected`` + indented sibling choices."""
    cursor_hit = next(
        (
            (idx, cur)
            for idx, row in enumerate(rows)
            if (cur := _UNNUMBERED_CURSOR_RE.match(row)) is not None
        ),
        None,
    )
    if cursor_hit is None:
        return None
    cursor_row, cursor_match = cursor_hit
    peer_indent = len(cursor_match.group(1)) + 2

    start = cursor_row
    while start > 0 and _peer_label(rows[start - 1], peer_indent) is not None:
        start -= 1

    labels: list[str] = []
    cursor_idx = 0
    for idx in range(start, len(rows)):
        if idx == cursor_row:
            cursor_idx = len(labels)
            labels.append(cursor_match.group(2))
            continue
        sibling = _peer_label(rows[idx], peer_indent)
        if sibling is not None:
            labels.append(sibling)
            continue
        break

    if not (2 <= len(labels) <= _MAX_OPTIONS):  # noqa: PLR2004
        return None
    return cursor_idx, labels


def _vertical_keys(current: int, target: int) -> tuple[str, ...]:
    if target > current:
        return ("Down",) * (target - current)
    if target < current:
        return ("Up",) * (current - target)
    return ()


def _short_label(text: str) -> str:
    """Trim option label to fit inline Telegram buttons."""
    clean = " ".join(text.split())
    if len(clean) <= _MAX_LABEL:
        return clean
    cut = clean[:_MAX_LABEL]
    if " " in cut:
        cut = cut[: cut.rindex(" ")]
    return cut.rstrip(" ,.;:") + "…"


def _dedent(rows: list[str]) -> list[str]:
    indents = [len(row) - len(row.lstrip()) for row in rows if row.strip()]
    margin = min(indents, default=0)
    return [row[margin:] for row in rows]
