"""Fake `httpx.post` shared by the tests of the HTTP based providers."""

from types import SimpleNamespace

import httpx

from src.modules.rag_chat import llm_provider


def install_fake_post(monkeypatch, respond):
    """Replace `httpx.post` as seen by `llm_provider`; return the recorded calls.

    `respond(call)` returns the payload of a 200 response, an `httpx.Response`
    or raises an `httpx.HTTPError`.
    """
    calls = []

    def fake_post(url, *, headers=None, json=None, timeout=None):
        call = SimpleNamespace(url=url, headers=headers or {}, json=json, timeout=timeout)
        calls.append(call)
        outcome = respond(call)
        if isinstance(outcome, httpx.Response):
            outcome.request = httpx.Request("POST", url)
            return outcome
        return httpx.Response(200, json=outcome, request=httpx.Request("POST", url))

    monkeypatch.setattr(llm_provider.httpx, "post", fake_post)
    return calls
