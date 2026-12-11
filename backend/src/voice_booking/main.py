from fastapi import FastAPI

app = FastAPI(title="voice-booking-agent")


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}