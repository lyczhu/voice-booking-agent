"""The chat transport only speaks turns: request chain, metadata and call rekeying."""

import asyncio
import json
from pathlib import Path

import httpx
import pytest
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from tests.evals.fixtures import reset_database, seed_case, seed_tenant
from tests.evals.loader import load_suite
from tests.evals.transport import VapiChatTransport
from voice_booking.db import Database
from voice_booking.models import Call

SUITE_PATH = Path(__file__).resolve().parents[3] / "evals" / "calls.yaml"


@pytest.fixture(scope="module")
def suite():
    return load_suite(SUITE_PATH)


def test_the_chat_transport_chains_turns_and_rekeys_the_call(seeded_database: str, suite):
    requests: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        return httpx.Response(201, json={"id": f"chat-{len(requests)}"})

    async def run() -> str:
        database = Database(create_async_engine(seeded_database, poolclass=NullPool))
        try:
            await reset_database(database)
            await seed_tenant(database, suite)
            scenario = suite.scenario("c001")
            async with database.session() as session:
                seeded = await seed_case(session, suite, scenario, repetition=1)
                await session.commit()
            client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
            transport = VapiChatTransport(
                database,
                api_key="key",
                assistant_id="assistant",
                tenant_slug=suite.tenant,
                client=client,
            )
            await transport.run(scenario, vapi_call_id=seeded.vapi_call_id)
            await client.aclose()
            async with database.session() as session:
                call = await session.get(Call, seeded.call_id)
                return call.vapi_call_id
        finally:
            await reset_database(database)
            await database.dispose()

    rekeyed = asyncio.run(run())

    assert [request.get("previousChatId") for request in requests] == [None, "chat-1", "chat-2"]
    assert requests[0]["assistantOverrides"] == {"metadata": {"tenant_slug": "hvac"}}
    assert requests[0]["input"] == suite.scenario("c001").turns[0]
    assert rekeyed == "chat-1"


def test_the_transport_reports_a_missing_payment_method(seeded_database: str, suite):
    async def run() -> None:
        database = Database(create_async_engine(seeded_database, poolclass=NullPool))
        try:
            client = httpx.AsyncClient(
                transport=httpx.MockTransport(
                    lambda request: httpx.Response(
                        402, json={"reason": "payment_method_missing"}
                    )
                )
            )
            transport = VapiChatTransport(
                database,
                api_key="key",
                assistant_id="assistant",
                tenant_slug=suite.tenant,
                client=client,
            )
            with pytest.raises(RuntimeError, match="needs a payment method"):
                await transport.run(suite.scenario("c001"), vapi_call_id="eval-c001-r1")
            await client.aclose()
        finally:
            await reset_database(database)
            await database.dispose()

    asyncio.run(run())
