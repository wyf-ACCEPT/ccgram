"""Antigravity CLI approval, trust, and question overlays become verified menus.

Fixtures in ``fixtures/antigravity_prompts/`` are live herdr-core captures of
Antigravity CLI 1.5.20 with a multi-line custom statusLine enabled below the
prompt footer.
"""

from pathlib import Path

import pytest

from ccgram.multiplexer.hc import translate_key
from ccgram.providers.antigravity import AntigravityProvider
from ccgram.providers.antigravity_prompts import parse_antigravity_prompt
from ccgram.providers.base import TerminalControl

FIXTURES = Path(__file__).parent / "fixtures" / "antigravity_prompts"
ESC = TerminalControl("⎋ Esc", ("Escape",))


def _capture(name: str) -> str:
    return (FIXTURES / f"{name}.txt").read_text(encoding="utf-8")


@pytest.mark.parametrize("padded", [False, True])
def test_command_approval_becomes_digit_buttons(padded: bool) -> None:
    capture = _capture("command-approval")
    if padded:
        capture = "\n".join(line.ljust(220) for line in capture.splitlines())

    status = AntigravityProvider().parse_terminal_status(capture)

    assert status is not None
    assert status.is_interactive
    assert not status.ui_advisory
    assert status.ui_type == "AntigravityApproval"
    assert status.menu is not None
    assert not status.menu.text_input
    assert [c.label for c in status.menu.controls] == [
        "1. Yes, run command",
        "2. Yes, and always allow in this…",
        "3. Yes, and always allow for commands that…",
        "4. No, cancel",
        "⎋ Esc",
    ]
    for number, control in enumerate(status.menu.controls[:4], 1):
        assert control.keys == (str(number),)
    assert status.menu.controls[-1] == ESC
    assert "Requesting permission for:" in status.raw_text
    assert "Run this command?" in status.raw_text
    assert "Navigate" not in status.raw_text
    assert "Gemini 3.8 Flash" not in status.raw_text


def test_single_select_question_includes_options_and_next() -> None:
    status = AntigravityProvider().parse_terminal_status(_capture("question-single"))

    assert status is not None
    assert status.ui_type == "AntigravityQuestion"
    assert status.menu is not None
    assert not status.menu.text_input
    assert status.menu.controls == (
        TerminalControl("1. (Recommended) Red", ("1",)),
        TerminalControl("2. Blue", ("2",)),
        TerminalControl("3. Write-in...", ("3",)),
        TerminalControl("→ Next", ("Right",)),
        ESC,
    )
    assert status.raw_text.startswith("Question 1/2: What is your favorite color?")


def test_multi_select_question_toggles_checkboxes_and_submits_all() -> None:
    status = AntigravityProvider().parse_terminal_status(_capture("question-multi"))

    assert status is not None
    assert status.ui_type == "AntigravityQuestion"
    assert status.menu is not None
    assert not status.menu.text_input
    assert status.menu.controls == (
        TerminalControl("1. ☐ (Recommended) Small", ("Space",)),
        TerminalControl("2. ☐ Large", ("Down", "Space")),
        TerminalControl("3. Write-in...", ("Down", "Down", "Enter")),
        TerminalControl("⏎ Submit All", ("Enter",)),
        TerminalControl("← Back", ("Left",)),
        ESC,
    )


def test_focused_write_in_enables_text_reply_and_submit() -> None:
    capture = (
        "Question\n" + "─" * 80 + "\nQuestion 1/1: Name your branch\n\n"
        "  1. feat/prompts\n"
        "> 2. Write-in...\n"
        "     custom-branch\n\n"
        "  ↑/↓ Navigate · enter Select · esc Skip\n"
    )
    status = parse_antigravity_prompt(capture)

    assert status is not None
    assert status.ui_type == "AntigravityQuestion"
    assert status.menu is not None
    assert status.menu.text_input is True
    assert TerminalControl("⏎ Submit", ("Enter",)) in status.menu.controls


def test_workspace_trust_prompt_uses_relative_enter_controls() -> None:
    status = AntigravityProvider().parse_terminal_status(_capture("workspace-trust"))

    assert status is not None
    assert status.ui_type == "AntigravityTrust"
    assert status.menu is not None
    assert status.menu.controls == (
        TerminalControl("1. Yes, I trust this folder", ("Enter",)),
        TerminalControl("2. No, exit", ("Down", "Enter")),
        ESC,
    )
    assert status.raw_text.startswith("Accessing workspace:")


def test_statusline_refresh_does_not_change_prompt_fingerprint() -> None:
    first = _capture("command-approval")
    later = first.replace("↻3h54m", "↻3h53m").replace("$18.84", "$18.90")

    a = parse_antigravity_prompt(first)
    b = parse_antigravity_prompt(later)

    assert a is not None and b is not None
    assert a.raw_text == b.raw_text


def test_prompt_above_idle_composer_in_scrollback_is_ignored() -> None:
    capture = (
        _capture("command-approval")
        + "\n"
        + "─" * 80
        + "\n> \n"
        + "─" * 80
        + "\n▸▸ auto mode on\n"
    )
    assert parse_antigravity_prompt(capture) is None


def test_unrelated_selector_with_navigate_footer_stays_unverified() -> None:
    capture = (
        "Select Model\n"
        + "─" * 80
        + "\n> 1. Gemini 4 Carbon\n  2. Claude Sonnet 5.5\n\n"
        "  ↑/↓ Navigate · enter Confirm · esc Cancel\n"
    )
    assert parse_antigravity_prompt(capture) is None


def test_subagent_fast_approval_banner_exposes_ctrl_k_and_alt_j() -> None:
    capture = _capture("subagent-approval")

    status = AntigravityProvider().parse_terminal_status(capture)

    assert status is not None
    assert status.is_interactive
    assert not status.ui_advisory
    assert status.ui_type == "AntigravitySubagentApproval"
    assert status.menu is not None
    assert not status.menu.text_input
    assert status.menu.non_modal is True
    assert status.menu.controls == (
        TerminalControl("✓ Approve (Ctrl+K)", ("C-k",)),
        TerminalControl("↪ Inspect/Deny (Alt+J)", ("M-j",)),
    )
    assert translate_key(status.menu.controls[0].keys[0]) == "ctrl+k"
    assert translate_key(status.menu.controls[1].keys[0]) == "alt+j"
    assert status.raw_text.startswith("self needs approval for Bash")
    assert (
        "● Bash(python3 6y-AiDramaOverseas/pipeline/tabula.py render" in status.raw_text
    )
    assert "ctrl+k approve" not in status.raw_text
    assert "How's the CLI experience" not in status.raw_text
    assert "Gemini 4 Carbon" not in status.raw_text


def test_subagent_approval_fingerprint_ignores_main_turn_and_hud_updates() -> None:
    first = _capture("subagent-approval")
    later = (
        first.replace("● Editing 1 file", "● Edited 1 file")
        .replace("↻43m", "↻42m")
        .replace("$124.40", "$124.85")
    )

    a = parse_antigravity_prompt(first)
    b = parse_antigravity_prompt(later)

    assert a is not None and b is not None
    assert a.raw_text == b.raw_text


def test_subagent_approval_scrolled_above_new_turn_output_is_ignored() -> None:
    capture = _capture("subagent-approval") + "\n● Ran 1 background task\n"
    assert parse_antigravity_prompt(capture) is None


def test_subagent_approval_above_composer_and_running_subagents_tray() -> None:
    # Live agy 1.5.19 screen: card above the composer, then a tray of running
    # subagents ("● Agent(...)" rows) and the HUD status line below it.
    capture = _capture("subagent-approval-tray")

    status = parse_antigravity_prompt(capture)

    assert status is not None
    assert status.ui_type == "AntigravitySubagentApproval"
    assert status.menu is not None and status.menu.non_modal is True
    assert status.raw_text.startswith("self needs approval for Bash")
    assert "tabula.py push" in status.raw_text
    assert "Agent(self:" not in status.raw_text
    assert "ctrl+k approve" not in status.raw_text


def test_subagent_approval_fingerprint_ignores_tray_progress() -> None:
    first = _capture("subagent-approval-tray")
    later = first.replace("5m59s", "6m12s").replace("Reading file", "Running command")

    a = parse_antigravity_prompt(first)
    b = parse_antigravity_prompt(later)

    assert a is not None and b is not None
    assert a.raw_text == b.raw_text


def test_subagent_tray_card_with_output_before_composer_is_ignored() -> None:
    capture = _capture("subagent-approval-tray")
    lines = capture.splitlines()
    footer = next(i for i, row in enumerate(lines) if "ctrl+k approve" in row)
    lines.insert(footer + 1, "● Ran 1 command")

    assert parse_antigravity_prompt("\n".join(lines)) is None


def test_full_approval_modal_takes_precedence_over_subagent_card() -> None:
    combined = _capture("subagent-approval") + "\n" + _capture("command-approval")
    status = parse_antigravity_prompt(combined)

    assert status is not None
    assert status.ui_type == "AntigravityApproval"


def test_narrow_wrapped_command_approval_preserves_all_four_options() -> None:
    capture = (
        "Command\n" + "─" * 72 + "\nRequesting permission for:\n"
        "  /Users/dev/.nvm/versions/node/v22.21.1/bin/npx --yes wrangler deploy\n\n"
        "Run this command?\n"
        "> 1. Yes, run command\n"
        "  2. Yes, and always allow in this\n"
        "conversation for commands that\n"
        "start with\n"
        "'/Users/dev/.nvm/versions/\n"
        "node/v22.21.1/bin/npx --yes\n"
        "wrangler@4.175.0 depl...'\n"
        "  3. Yes, and always allow for\n"
        "commands that start with '/\n"
        "Users/dev/.nvm/versions/\n"
        "node/v22.21.1/bin/npx --yes\n"
        "wrangler@4.175.0 depl...' (Persist\n"
        "to settings.json)\n"
        "  4. No, cancel\n\n"
        "  ↑/↓ Navigate · tab Amend · ctrl+g edit/expand command\n"
    )
    status = parse_antigravity_prompt(capture)

    assert status is not None
    assert status.ui_type == "AntigravityApproval"
    assert status.menu is not None
    assert [c.label for c in status.menu.controls] == [
        "1. Yes, run command",
        "2. Yes, and always allow in this…",
        "3. Yes, and always allow for commands that…",
        "4. No, cancel",
        "⎋ Esc",
    ]
