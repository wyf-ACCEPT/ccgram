from ccgram.handlers.provider_display import (
    provider_topic_name,
    strip_provider_prefix,
)
from ccgram.handlers.status.topic_emoji import strip_emoji_prefix


def test_every_provider_is_labelled_by_default(monkeypatch) -> None:
    monkeypatch.delenv("CCGRAM_UNLABELLED_PROVIDERS", raising=False)
    monkeypatch.delenv("CCGRAM_TOPIC_PROVIDER_LABELS", raising=False)
    assert provider_topic_name("chore", "claude") == "Claude · chore"
    assert provider_topic_name("review", "codex") == "Codex · review"


def test_unlabelled_providers_drop_the_label(monkeypatch) -> None:
    monkeypatch.delenv("CCGRAM_TOPIC_PROVIDER_LABELS", raising=False)
    monkeypatch.setenv("CCGRAM_UNLABELLED_PROVIDERS", "claude")
    assert provider_topic_name("chore", "claude") == "chore"
    # An existing label is stripped rather than kept.
    assert provider_topic_name("Claude · chore", "claude") == "chore"
    assert provider_topic_name("review", "codex") == "Codex · review"


def test_emoji_topic_provider_labels_use_compact_separator(monkeypatch) -> None:
    monkeypatch.delenv("CCGRAM_UNLABELLED_PROVIDERS", raising=False)
    monkeypatch.setenv(
        "CCGRAM_TOPIC_PROVIDER_LABELS",
        "claude=✴️,antigravity=✨,gemini=✨,codex=🌀",
    )
    assert provider_topic_name("chore", "claude") == "✴️·chore"
    assert provider_topic_name("chore-2", "antigravity") == "✨·chore-2"
    assert provider_topic_name("chore-2", "gemini") == "✨·chore-2"
    assert provider_topic_name("aivideo", "codex") == "🌀·aivideo"

    # Existing text or emoji prefixes are replaced cleanly without stacking.
    assert provider_topic_name("Antigravity · chore-2", "antigravity") == "✨·chore-2"
    assert provider_topic_name("✨·chore-2", "antigravity") == "✨·chore-2"
    assert provider_topic_name("✴·chore", "claude") == "✴️·chore"
    assert provider_topic_name("Codex ▸ aivideo", "codex") == "🌀·aivideo"


def test_strip_emoji_and_provider_prefix_round_trip(monkeypatch) -> None:
    monkeypatch.setenv(
        "CCGRAM_TOPIC_PROVIDER_LABELS",
        "claude=✴️,antigravity=✨,gemini=✨,codex=🌀",
    )
    assert strip_emoji_prefix("🟢 ✨·chore-2") == "chore-2"
    assert strip_emoji_prefix("🟡 ✴️·chore") == "chore"
    assert strip_emoji_prefix("🟡 ✴·chore") == "chore"
    assert strip_emoji_prefix("🔴 🌀·aivideo") == "aivideo"
    assert strip_provider_prefix("✨·chore-2") == "chore-2"
