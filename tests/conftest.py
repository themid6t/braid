from types import SimpleNamespace

import pytest


@pytest.fixture
def fake_client():
    """Factory for a stand-in Anthropic client: reply texts are used in order, the last one repeats."""

    def make(texts=None, stop_reason="end_turn"):
        replies = texts if isinstance(texts, list) else [texts]
        calls = []

        def create(**kwargs):
            calls.append(kwargs)
            text = replies[min(len(calls), len(replies)) - 1]
            content = [] if text is None else [SimpleNamespace(type="text", text=text)]
            return SimpleNamespace(stop_reason=stop_reason, content=content)

        return SimpleNamespace(messages=SimpleNamespace(create=create)), calls

    return make
