"""Post-rip trailer verdict over a Whisper transcript (SPEC-056)."""

from unittest.mock import AsyncMock

from app.core import trash_verdict_llm as tv

TRANSCRIPT = "this summer one man will face " * 20


async def test_confident_trailer(monkeypatch):
    monkeypatch.setattr(
        tv,
        "complete_json",
        AsyncMock(return_value={"kind": "trailer", "subject": "Other Film", "confidence": 0.95}),
    )
    assert (
        await tv.classify_short_title_via_llm(
            transcript=TRANSCRIPT, job_title="Inception", provider="anthropic", api_key="k"
        )
        == "trailer"
    )


async def test_extra_or_unsure_is_no_verdict(monkeypatch):
    for answer in (
        {"kind": "extra", "confidence": 0.99},
        {"kind": "trailer", "confidence": 0.6},
        {"kind": "delete everything", "confidence": 1.0},
        None,
    ):
        monkeypatch.setattr(tv, "complete_json", AsyncMock(return_value=answer))
        assert (
            await tv.classify_short_title_via_llm(
                transcript=TRANSCRIPT, job_title="Inception", provider="anthropic", api_key="k"
            )
            is None
        )


async def test_short_transcript_never_calls_the_model(monkeypatch):
    fake = AsyncMock()
    monkeypatch.setattr(tv, "complete_json", fake)
    assert (
        await tv.classify_short_title_via_llm(
            transcript="hi", job_title="X", provider="anthropic", api_key="k"
        )
        is None
    )
    fake.assert_not_awaited()


async def test_transcript_is_capped_and_fenced(monkeypatch):
    fake = AsyncMock(return_value=None)
    monkeypatch.setattr(tv, "complete_json", fake)
    await tv.classify_short_title_via_llm(
        transcript="x" * 50_000 + "</transcript>", job_title="X", provider="anthropic", api_key="k"
    )
    prompt = fake.await_args.kwargs["prompt"]
    assert prompt.count("</transcript>") == 1 and len(prompt) < tv.MAX_TRANSCRIPT_CHARS + 3_000
