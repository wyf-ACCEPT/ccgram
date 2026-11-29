"""Small, searchable provider labels for Telegram's constrained topic headers."""

import os

PROVIDER_LABELS = {
    "claude": "Claude",
    "codex": "Codex",
    "gemini": "Gemini",
    "pi": "Pi",
    "antigravity": "Antigravity",
    "shell": "Terminal",
}
PROVIDER_SEPARATOR = " · "
COMPACT_PROVIDER_SEPARATOR = "·"
_KNOWN_BADGES = ("✴️", "✴", "✨", "🌀")

# Comma-separated "provider=label" overrides for topic titles (e.g.
# "claude=✴️,antigravity=✨,gemini=✨,codex=🌀"). Non-ASCII labels join with
# "·" (no spaces, e.g. "✨·chore-2") so narrow mobile topic headers still show
# the full session name; unset preserves the upstream "<Provider> · <name>" default.
TOPIC_PROVIDER_LABELS_ENV = "CCGRAM_TOPIC_PROVIDER_LABELS"

# Comma-separated providers whose topics go without a label (e.g. "claude"), so a
# setup that mostly runs one agent keeps the narrow header for the session name.
# Unset: every provider is labelled.
UNLABELLED_PROVIDERS_ENV = "CCGRAM_UNLABELLED_PROVIDERS"


def provider_label(name: str, *, compact: bool = False) -> str:
    if compact and name == "shell":
        return "Term"
    return PROVIDER_LABELS.get(name, name.capitalize())


def _topic_provider_labels() -> dict[str, str]:
    raw = os.environ.get(TOPIC_PROVIDER_LABELS_ENV, "")
    mapping: dict[str, str] = {}
    for entry in raw.split(","):
        if "=" not in entry:
            continue
        key, val = entry.split("=", 1)
        key_norm, val_norm = key.strip().lower(), val.strip()
        if key_norm and val_norm:
            mapping[key_norm] = val_norm
    return mapping


def _strip_candidates() -> list[str]:
    labels: list[str] = [
        *PROVIDER_LABELS.values(),
        "Term",
        "Shell",
        *_KNOWN_BADGES,
    ]
    for custom in _topic_provider_labels().values():
        if custom not in labels:
            labels.append(custom)
        bare = custom.rstrip("\ufe0f")
        if bare and bare not in labels:
            labels.append(bare)
    return labels


def strip_provider_prefix(name: str, *, legacy: bool = False) -> str:
    """Strip only our delimited labels, including emoji and legacy Herdr formats."""
    separators = (
        (PROVIDER_SEPARATOR, COMPACT_PROVIDER_SEPARATOR, " ▸ ")
        if legacy
        else (PROVIDER_SEPARATOR, COMPACT_PROVIDER_SEPARATOR)
    )
    for label in _strip_candidates():
        for separator in separators:
            prefix = label + separator
            if name.startswith(prefix):
                return name[len(prefix) :]
    return name


def _unlabelled_providers() -> set[str]:
    raw = os.environ.get(UNLABELLED_PROVIDERS_ENV, "")
    return {part.strip().lower() for part in raw.split(",") if part.strip()}


def provider_topic_name(name: str, provider: str) -> str:
    key = provider.strip().lower() if provider else ""
    custom = _topic_provider_labels()
    if key and key in custom:
        badge = custom[key]
        sep = PROVIDER_SEPARATOR if badge.isascii() else COMPACT_PROVIDER_SEPARATOR
        return badge + sep + strip_provider_prefix(name, legacy=True)
    if key and key in _unlabelled_providers():
        return strip_provider_prefix(name, legacy=True)
    if not provider:
        return name
    return (
        provider_label(provider, compact=True)
        + PROVIDER_SEPARATOR
        + strip_provider_prefix(name, legacy=True)
    )
