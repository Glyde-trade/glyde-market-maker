"""GLYDE-335: Glyde's backend refusal codes decide whether a signed action may have committed."""

import socket

import httpx
import pytest
from test_quote_resilience import config as live_config

from glyde_mm.client import EngineUnavailable, OneApiClient, OneApiHTTPError, OutcomeUnknown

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
