from fastapi import Depends, FastAPI

from voice_booking.config import get_settings
from voice_booking.observability import CorrelationIdMiddleware


def create_app() -> FastAPI:
    app = FastAPI(
        title="voice-booking-agent",
        # Application-scope dependency: settings are resolved once at startup, so a
        # mis-configured deployment fails before it can serve any traffic.
        dependencies=[Depends(get_settings, scope="lifespan")],
    )
    app.add_middleware(CorrelationIdMiddleware)

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    return app


app = create_app()