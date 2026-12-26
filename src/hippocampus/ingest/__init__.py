"""Built-in ingest source adapters.

Adapters that live in this repository are constructed directly.
Out-of-tree registration is not supported.
"""
from __future__ import annotations


def get_registry() -> dict:
    """Name → SourceAdapter instance for the built-in sources."""
    from .sources.chatgpt import ChatGPTAdapter
    from .sources.claude_ai import ClaudeAiAdapter
    from .sources.claude_code import ClaudeCodeAdapter
    from .sources.codex import CodexAdapter
    from .sources.antigravity import AntigravityAdapter
    from .sources.kimi import KimiAdapter
    from .sources.grok import GrokAdapter

    return {
        a.name: a
        for a in (
            ClaudeCodeAdapter(),
            ChatGPTAdapter(),
            ClaudeAiAdapter(),
            CodexAdapter(),
            AntigravityAdapter(),
            KimiAdapter(),
            GrokAdapter(),
        )
    }
