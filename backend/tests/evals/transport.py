"""Vapi Chat API transport for the acceptance suite.

Each turn is one chat POST chained by ``previousChatId``; judging still reads the database. The
first chat id replaces the seeded ``vapi_call_id`` so the tool calls issued while the assistant
answers land on the seeded call. That mapping is untested while the org has no payment method for
the Chat API.
"""

from typing import Any

import httpx
from sqlalchemy import update

from tests.evals.loader import Scenario
from tests.evals.runner import ChatTransport
from voice_booking.db import Database
from voice_booking.models import Call

CHAT_URL = "https://api.vapi.ai/chat"
TIMEOUT_SECONDS = 120


class VapiChatTransport(ChatTransport):
    def __init__(
        self,
        database: Database,
        *,
        api_key: str,
        assistant_id: str,
        tenant_slug: str,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._database = database
        self._api_key = api_key
        self._assistant_id = assistant_id
        self._tenant_slug = tenant_slug
        self._client = client

    async def run(self, scenario: Scenario, *, vapi_call_id: str) -> None:
        client = self._client or httpx.AsyncClient(timeout=TIMEOUT_SECONDS)
        try:
            previous: str | None = None
            for turn in scenario.turns:
                chat = await self._post(client, turn, previous)
                if previous is None:
                    await self._adopt(vapi_call_id, str(chat["id"]))
                previous = str(chat["id"])
        finally:
            if self._client is None:
                await client.aclose()

    async def _post(
        self, client: httpx.AsyncClient, turn: str, previous: str | None
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "assistantId": self._assistant_id,
            "input": turn,
            "assistantOverrides": {"metadata": {"tenant_slug": self._tenant_slug}},
        }
        if previous:
            body["previousChatId"] = previous
        response = await client.post(
            CHAT_URL,
            json=body,
            headers={"Authorization": f"Bearer {self._api_key}"},
        )
        if response.status_code == 402:
            raise RuntimeError(f"the Vapi Chat API needs a payment method: {response.text}")
        response.raise_for_status()
        return response.json()

    async def _adopt(self, seeded: str, chat_id: str) -> None:
        async with self._database.session() as session:
            await session.execute(
                update(Call).where(Call.vapi_call_id == seeded).values(vapi_call_id=chat_id)
            )
            await session.commit()
