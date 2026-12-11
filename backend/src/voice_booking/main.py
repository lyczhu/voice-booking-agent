from fastapi import Depends, FastAPI

from voice_booking.config import get_settings
from voice_booking.db import database_scope
from voice_booking.observability import CorrelationIdMiddleware
from voice_booking.routes.webhooks import router as webhooks_router


def create_app() -> FastAPI:
    app = FastAPI(
        title="voice-booking-agent",
        # Application-scope dependencies resolved once at startup, so a mis-configured
        # deployment fails before it can serve any traffic.
        dependencies=[
            Depends(get_settings, scope="lifespan"),
            Depends(database_scope, scope="lifespan"),
        ],
    )
    app.add_middleware(CorrelationIdMiddleware)
    app.include_router(webhooks_router)

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    return app


app = create_app()