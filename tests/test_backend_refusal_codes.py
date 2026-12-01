"""GLYDE-335: Glyde's backend refusal codes decide whether a signed action may have committed."""

import socket

import httpx
import pytest
from test_quote_resilience import config as live_config

from glyde_mm import cli
from glyde_mm.client import (
    ActionRefused,
    EngineUnavailable,
    OneApiClient,
    OneApiHTTPError,
    OutcomeUnknown,
    RateLimited,
    SigningRefused,
)

ORDER = {"type": "order", "orders": [], "grouping": "na"}


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def denied(*args, **kwargs):
        raise AssertionError("refusal-code tests cannot open network sockets")

    monkeypatch.setattr(socket.socket, "connect", denied)
    monkeypatch.setenv("GLYDE_API_PRIVATE_KEY", "0x" + "3" * 64)
    monkeypatch.setenv("GLYDE_READ_API_KEY", "read-fixture")


async def exchange_answered(response):
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: response)) as http:
        await OneApiClient(live_config(), http_client=http).exchange(ORDER)


def refusal(text, code):
    return {"status": "err", "response": text, "code": code}


async def test_coded_projection_refusal_is_definite_not_an_unknown_outcome():
    """A 503 PROJECTION_UNAVAILABLE means nothing was sent: pause, never latch the orders."""
    with pytest.raises(EngineUnavailable):
        await exchange_answered(
            httpx.Response(
                503, json=refusal("Glyde: projection unavailable", "PROJECTION_UNAVAILABLE")
            )
        )


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(
            500, json=refusal("Glyde: outcome unknown; do not resend", "OUTCOME_UNKNOWN")
        ),
        httpx.Response(503, json=refusal("Glyde: outcome unknown", "OUTCOME_UNKNOWN")),
        httpx.Response(503, text="<html>upstream unavailable</html>"),
        httpx.Response(503, json={"status": "err", "response": "Glyde: projection unavailable"}),
        httpx.Response(
            502, json=refusal("Glyde: projection unavailable", "PROJECTION_UNAVAILABLE")
        ),
    ],
)
async def test_outcome_unknown_and_uncoded_server_errors_still_reconcile(response):
    with pytest.raises(OutcomeUnknown):
        await exchange_answered(response)


def test_an_outcome_unknown_code_in_a_receipt_is_never_a_plain_refusal():
    with pytest.raises(OutcomeUnknown):
        OneApiClient._statuses(
            refusal("Glyde: outcome unknown; do not resend", "OUTCOME_UNKNOWN"), 1
        )


async def test_info_refusal_reads_the_backend_code_field():
    response = httpx.Response(
        503, json=refusal("Glyde: projection unavailable", "PROJECTION_UNAVAILABLE")
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: response)) as http:
        with pytest.raises(OneApiHTTPError) as refused:
            await OneApiClient(live_config(), http_client=http).open_orders()
    assert refused.value.reason_code == "PROJECTION_UNAVAILABLE"


# GLYDE-341 (live 1 Dec 17:30): a refused signed action names the check that failed.
@pytest.mark.parametrize("code", ["NONCE_REUSED", "NONCE_TOO_LOW", "ACTION_EXPIRED"])
def test_a_stale_signature_backs_off_and_signs_again(code):
    with pytest.raises(RateLimited) as refused:
        OneApiClient._statuses(refusal("Glyde: refused", code), 1)
    assert code in str(refusal_error := refused.value) and refusal_error.retry_after == 0


@pytest.mark.parametrize(
    "code",
    ["SIGNATURE_INVALID", "AGENT_UNKNOWN", "AGENT_EXPIRED", "AGENT_READ_ONLY", "VAULT_UNKNOWN"],
)
def test_a_key_or_approval_refusal_stops_with_a_plain_next_step(code):
    with pytest.raises(SigningRefused) as refused:
        OneApiClient._statuses(refusal("Glyde: refused", code), 1)
    assert not isinstance(refused.value, RateLimited) and code in str(refused.value)
    assert "API wallet" in cli.risk_stop_hint(refused.value)


def test_a_nonce_window_refusal_stops_and_points_at_the_clock():
    with pytest.raises(SigningRefused) as refused:
        OneApiClient._statuses(refusal("Glyde: refused", "NONCE_OUT_OF_WINDOW"), 1)
    assert "clock" in cli.risk_stop_hint(refused.value)


def test_other_signed_action_refusals_keep_their_code():
    with pytest.raises(ActionRefused) as refused:
        OneApiClient._statuses(refusal("Glyde: refused", "SIGNED_ACTION_REFUSED"), 1)
    assert "SIGNED_ACTION_REFUSED" in str(refused.value)
    assert not isinstance(refused.value, (RateLimited, SigningRefused))
