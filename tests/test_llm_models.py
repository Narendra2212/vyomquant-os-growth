"""Per-format Grok models: the right model and reasoning budget per format, and a safe fallback
when xAI refuses a model or a parameter."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from growth_api.app import llm


class _Refused(Exception):
    status_code = 400


def _fake(calls, refuse=lambda kw: False):
    def create(**kw):
        calls.append(kw)
        if refuse(kw):
            raise _Refused("model not found")
        return SimpleNamespace(output_text='{"ok": 1}', usage=None, output=[])

    return SimpleNamespace(responses=SimpleNamespace(create=create))


@pytest.fixture
def calls(monkeypatch):
    for task in ("TEXT", "CAROUSEL", "VIDEO"):
        monkeypatch.delenv(f"XAI_MODEL_{task}", raising=False)
        monkeypatch.delenv(f"XAI_EFFORT_{task}", raising=False)
    made: list[dict] = []
    monkeypatch.setattr(llm, "client", lambda: _fake(made))
    monkeypatch.setattr(llm, "_text_of", lambda r: r.output_text)
    return made


def test_each_format_gets_its_model_and_budget(calls):
    llm.complete("x", task="text")
    llm.complete("x", task="carousel")
    llm.complete("x", task="video")
    llm.complete("x", fast=True)
    llm.complete("x")
    assert [(c["model"], (c.get("reasoning") or {}).get("effort")) for c in calls] == [
        ("grok-4.7", "low"), ("grok-4.7", "low"), ("grok-4.7", "medium"),
        (llm.MODEL_FAST, None), (llm.MODEL_SMART, None)]


def test_setup_overrides_apply_on_the_next_call(calls, monkeypatch):
    monkeypatch.setenv("XAI_MODEL_VIDEO", "grok-4.6")
    monkeypatch.setenv("XAI_EFFORT_VIDEO", "none")
    llm.complete("x", task="video")
    assert calls[-1]["model"] == "grok-4.6" and "reasoning" not in calls[-1]


def test_a_refused_model_falls_back_to_the_proven_default(monkeypatch):
    made: list[dict] = []
    monkeypatch.setattr(llm, "client",
                        lambda: _fake(made, refuse=lambda kw: kw["model"] == "grok-4.7"))
    monkeypatch.setattr(llm, "_text_of", lambda r: r.output_text)
    assert llm.complete_json("x", task="carousel") == {"ok": 1}
    assert [c["model"] for c in made] == ["grok-4.7", llm.MODEL_SMART]
    assert "reasoning" not in made[-1]


def test_an_outage_is_not_retried_on_another_model(monkeypatch):
    class Down(Exception):
        status_code = 503

    def create(**kw):
        raise Down("unavailable")

    monkeypatch.setattr(llm, "client",
                        lambda: SimpleNamespace(responses=SimpleNamespace(create=create)))
    with pytest.raises(Down):
        llm.complete("x", task="video")


def test_video_script_channels_use_the_video_model(calls):
    llm.draft_content("fees", "youtube_short")
    llm.draft_content("fees", "linkedin")
    assert [(c.get("reasoning") or {}).get("effort") for c in calls] == ["medium", "low"]
