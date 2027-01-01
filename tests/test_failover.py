"""
The free provider chain has to survive a provider dying mid-question.

These tests use fake providers, so they say nothing about whether Groq, Google
or OpenRouter are up. What they pin down is the part the app owns: a 429, a
timeout or a dead key moves the same question to the next provider, the answer
is stamped with the provider that actually ran, and a bug in our own code is
still raised instead of being retried three times.
"""
from __future__ import annotations

import asyncio

import pytest

import app as app_module
from app import FailoverLlm, RATE_LIMIT_ATTEMPTS, REPROBE_SECONDS, worth_another_provider


@pytest.fixture(autouse=True)
def no_backoff(monkeypatch):
    """A rate limit waits a couple of seconds in production; not in tests."""
    monkeypatch.setattr(app_module, "RATE_LIMIT_BACKOFF", 0.0)


class RateLimited(Exception):
    """What a free tier raises when the day's requests are gone."""

    status_code = 429


class FakeProvider:
    """A stand-in for one provider: it answers, or it raises."""

    def __init__(self, model: str, error: BaseException | None = None,
                 chunks: tuple[str, ...] = (), fail_after: int | None = None):
        self.model = model
        self.model_kwargs = {"default": {"model": model}}
        self._resolved_model = model
        self.error = error
        self.chunks = chunks or (f"{model} answer",)
        self.fail_after = fail_after
        self.calls = 0

    async def invoke(self, messages, **kwargs):
        self.calls += 1
        if self.error is not None:
            raise self.error
        return f"{self.model} answer"

    async def stream(self, messages, **kwargs):
        self.calls += 1
        for position, chunk in enumerate(self.chunks):
            if self.fail_after is not None and position == self.fail_after:
                raise self.error or TimeoutError("stream died")
            yield chunk


def chain(*providers, probes=None):
    probes = probes or [(lambda: True)] * len(providers)
    return FailoverLlm([
        (f"provider:{provider.model_kwargs['default']['model']}", provider, probe)
        for provider, probe in zip(providers, probes)
    ])


def ask(llm, text="what should I do on Monday?"):
    return asyncio.run(llm.invoke([{"role": "user", "content": text}]))


def stream(llm, text="plan this"):
    async def collect():
        return [chunk async for chunk in llm.stream([{"role": "user", "content": text}])]

    return asyncio.run(collect())


# --------------------------------------------------------------------------- #
# invoke
# --------------------------------------------------------------------------- #
def test_a_rate_limited_provider_does_not_end_the_question():
    groq = FakeProvider("gpt-oss-20b", error=RateLimited("429 rate limit"))
    google = FakeProvider("gemini-3.8-flash")

    assert ask(chain(groq, google)) == "gemini-3.8-flash answer"
    # A rate limit gets one short wait and one more try before the next provider.
    assert groq.calls == RATE_LIMIT_ATTEMPTS
    assert google.calls == 1


def test_the_stamp_names_the_provider_that_answered():
    groq = FakeProvider("gpt-oss-20b", error=RateLimited("429"))
    google = FakeProvider("gemini-3.8-flash")
    llm = chain(groq, google)

    ask(llm)

    assert llm._resolved_model == "provider:gemini-3.8-flash"
    assert llm.model_kwargs["default"]["model"] == "gemini-3.8-flash"


def test_a_timeout_fails_over_like_a_rate_limit():
    groq = FakeProvider("gpt-oss-20b", error=TimeoutError("read timed out"))
    google = FakeProvider("gemini-3.8-flash")

    assert ask(chain(groq, google)) == "gemini-3.8-flash answer"


def test_a_rejected_key_fails_over():
    groq = FakeProvider("gpt-oss-20b", error=PermissionError("401 invalid api key"))
    google = FakeProvider("gemini-3.8-flash")

    assert ask(chain(groq, google)) == "gemini-3.8-flash answer"


def test_the_provider_that_answered_is_tried_first_next_time():
    groq = FakeProvider("gpt-oss-20b", error=RateLimited("429"))
    google = FakeProvider("gemini-3.8-flash")
    llm = chain(groq, google)

    ask(llm)
    ask(llm)

    # Groq is tried, demoted, and then left alone; the working provider carries both.
    assert groq.calls == RATE_LIMIT_ATTEMPTS
    assert google.calls == 2


def test_a_bug_in_our_own_code_is_not_retried_elsewhere():
    broken = FakeProvider("gpt-oss-20b", error=TypeError("bad argument"))
    backup = FakeProvider("gemini-3.8-flash")

    with pytest.raises(TypeError):
        ask(chain(broken, backup))

    assert backup.calls == 0


def test_every_provider_down_says_so_and_keeps_the_last_error():
    groq = FakeProvider("gpt-oss-20b", error=RateLimited("429"))
    google = FakeProvider("gemini-3.8-flash", error=TimeoutError("timed out"))

    with pytest.raises(RuntimeError) as caught:
        ask(chain(groq, google))

    assert "Every free provider failed" in str(caught.value)
    assert "gpt-oss-20b" in str(caught.value) and "gemini-3.8-flash" in str(caught.value)


def test_a_recovered_provider_goes_back_in_front():
    groq = FakeProvider("gpt-oss-20b", error=RateLimited("429"))
    google = FakeProvider("gemini-3.8-flash")
    llm = chain(groq, google, probes=[lambda: True, lambda: True])

    ask(llm)                      # Groq is demoted
    assert llm._resolved_model == "provider:gemini-3.8-flash"

    # Pretend ten minutes have passed and Groq's cap has reset.
    llm._failed_at = {index: llm._failed_at[index] - REPROBE_SECONDS - 1 for index in llm._failed_at}
    groq.error = None

    ask(llm)
    assert llm._resolved_model == "provider:gpt-oss-20b"


def test_a_provider_that_still_fails_its_probe_stays_at_the_back():
    groq = FakeProvider("gpt-oss-20b", error=RateLimited("429"))
    google = FakeProvider("gemini-3.8-flash")
    llm = chain(groq, google, probes=[lambda: False, lambda: True])

    ask(llm)
    llm._failed_at = {index: llm._failed_at[index] - REPROBE_SECONDS - 1 for index in llm._failed_at}
    groq.error = None
    ask(llm)

    assert llm._resolved_model == "provider:gemini-3.8-flash"
    assert groq.calls == RATE_LIMIT_ATTEMPTS


# --------------------------------------------------------------------------- #
# stream
# --------------------------------------------------------------------------- #
def test_a_stream_that_dies_halfway_is_not_mixed_with_the_next_provider():
    groq = FakeProvider("gpt-oss-20b", chunks=("Groq half a ", "plan"), error=RateLimited("429"),
                        fail_after=1)
    google = FakeProvider("gemini-3.8-flash", chunks=("Google ", "whole plan"))

    chunks = stream(chain(groq, google))

    assert chunks == ["Google ", "whole plan"]
    assert not any("Groq" in chunk for chunk in chunks)


def test_a_stream_from_the_first_provider_is_passed_through_in_order():
    groq = FakeProvider("gpt-oss-20b", chunks=("one ", "two ", "three"))
    google = FakeProvider("gemini-3.8-flash")

    assert stream(chain(groq, google)) == ["one ", "two ", "three"]
    assert google.calls == 0


def test_a_stream_keeps_the_stamp_of_the_provider_that_finished_it():
    groq = FakeProvider("gpt-oss-20b", error=TimeoutError("died"), chunks=("x",), fail_after=0)
    google = FakeProvider("gemini-3.8-flash", chunks=("done",))
    llm = chain(groq, google)

    stream(llm)

    assert llm._resolved_model == "provider:gemini-3.8-flash"


# --------------------------------------------------------------------------- #
# what counts as retryable
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("error", [
    RateLimited("429"),
    TimeoutError("timed out"),
    ConnectionError("connection reset"),
    PermissionError("401"),
    ValueError("LLM failed to return valid output."),
    RuntimeError("500 internal server error"),
])
def test_provider_trouble_is_worth_another_provider(error):
    assert worth_another_provider(error) is True


@pytest.mark.parametrize("error", [
    TypeError("bad argument"),
    KeyError("missing"),
    AttributeError("no such attribute"),
])
def test_our_own_bugs_are_not_worth_another_provider(error):
    assert worth_another_provider(error) is False


def test_a_provider_that_never_failed_is_not_probed_on_every_question():
    """Regression: a machine up for over ten minutes must not re-probe everyone.

    The probe timestamp for a provider that never failed used to default to
    zero, so ``monotonic()`` (seconds since boot) made every provider look
    overdue and the chain was re-ordered behind the caller's back.
    """
    probes = []

    def counted(name):
        def probe():
            probes.append(name)
            return True

        return probe

    groq = FakeProvider("gpt-oss-20b")
    google = FakeProvider("gemini-3.8-flash")
    llm = chain(groq, google, probes=[counted("groq"), counted("google")])

    ask(llm)
    ask(llm)

    assert probes == []
    assert llm._order == [0, 1]
