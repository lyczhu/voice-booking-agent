# voice-booking-agent

An AI phone receptionist for appointment-based businesses. A business that misses a call loses the
customer to whoever answers next, so this agent is built to finish the call: it checks availability,
books, reschedules, cancels and takes a message — and stops guessing when it cannot. An emergency is
answered with a 911 prompt plus a callback capture; the demo number cannot place outbound calls, so
no transfer is mounted. The tenant is resolved from the dialled Vapi number, so the service model is
vertical-neutral; the first tenant is an HVAC / home-services company.

## architecture

```mermaid
flowchart LR
  P["Caller dials business number"] --> V["Vapi assistant STT LLM TTS"]
  V --> F["Five Function tools"]
  F --> B["Booking domain services"]
  B --> R[("PostgreSQL appointment and reservation")]
  B --> G["Google Calendar"]
  V --> E["Emergency: 911 prompt + callback capture"]
  V --> W["FastAPI webhook"]
  W --> O[("Durable outbox")]
  O --> S["Post-call summary"]
  S --> H["HubSpot contact and note"]
  S --> M["SMS confirmation (client Twilio, optional)"]
  W --> D[("PostgreSQL calls events alerts callbacks")]
  D --> A["Metrics API"]
  A --> U["Minimal read-only dashboard"]
```

A booking completes only when the database and the calendar agree; conflicts are compensated.

## Tools the agent is specified to call

| Tool | Type | Responsibility |
| --- | --- | --- |
| `check_availability` | Function | Reports whether the business is open now and which slots are bookable |
| `book_appointment` | Function | Reserves a slot, writes the calendar and confirms the appointment |
| `reschedule_appointment` | Function | Moves an existing calendar event |
| `cancel_appointment` | Function | Cancels in the calendar and the database, then confirms |
| `take_message` | Function | Creates a callback task for the call |
| `transfer_to_human` | Vapi `transferCall` | Not mounted in the demo: the Vapi number has no outbound route, so emergencies get a 911 prompt and a callback task |

Request and response schemas live next to the prompts in `prompts/tools/`.

## Stack

- **Vapi** — voice orchestration and Function tools; `transferCall` stays unmounted until an
  outbound-capable number exists.
- **Python 3.15** + **FastAPI** — tool endpoints, webhook handling, booking transactions, tenant
  configuration and dashboard API.
- **PostgreSQL 17** — durable storage for calls, appointments, tool invocations, callback tasks and
  post-call jobs.
- **SQLAlchemy 2 + Alembic** — async database access (asyncpg) and schema migrations.
- **Google Calendar, OpenAI, HubSpot, Twilio (optional)** — appointment source of truth, post-call
  structured summary, contact notes, and SMS confirmation supplied by the client.
- **Static HTML + vanilla JS** — read-only dashboard served by FastAPI, no build step and no CDN.
- **Docker / Docker Compose** — delivery target.

## Run

The backend is the only runnable piece today:

```bash
cd backend
uv sync --all-extras
uv run uvicorn voice_booking.main:app --port 8000   # GET /health
uv run pytest
```

PostgreSQL and the app container through Compose. `deploy/.env.example` is the variable list:

```bash
cp deploy/.env.example deploy/.env
docker compose -f deploy/docker-compose.yml up -d postgres
docker compose -f deploy/docker-compose.yml --profile app up -d --build
```

The `migrate` service runs `alembic upgrade head` (schema plus tenant seed) and the `app` container
waits for it to exit successfully. Re-run it on its own after pulling new migrations:
`docker compose -f deploy/docker-compose.yml --profile app run --rm migrate`.

The Google service-account key belongs in `secrets/` on the host that runs the container; that
directory is never committed. Vapi calls server messages and Function tools over public HTTPS, so the
tool endpoints stay unreachable until the service is exposed.

## Repository layout

```text
.
├── backend/
│   ├── alembic/
│   ├── src/
│   │   └── voice_booking/
│   ├── tests/
│   ├── alembic.ini
│   ├── pyproject.toml
│   └── uv.lock
├── deploy/
│   ├── docker-compose.yml
│   ├── Dockerfile
│   ├── prepare-secrets.sh
│   └── .env.example
├── evals/
│   └── calls.yaml
├── prompts/
│   ├── receptionist.system.md
│   └── tools/
│       ├── book_appointment.json
│       ├── cancel_appointment.json
│       ├── check_availability.json
│       ├── reschedule_appointment.json
│       ├── take_message.json
│       └── transfer_to_human.json
├── LICENSE
└── README.md
```

## Acceptance

`evals/calls.yaml` defines the scripted call suite: a fixed clock, synthetic identities and three
repetitions per scenario. It is the only source for completion rate, latency and cost per call, so
the project makes no performance claim before it passes. The real transport is the Vapi Chat API,
which needs a payment method on the org; until then `pytest -m eval` fails as a configuration error
and an offline run (`pytest tests/evals/test_suite_offline.py`) exercises the same judging, gating,
reporting and cleanup paths without a model.
