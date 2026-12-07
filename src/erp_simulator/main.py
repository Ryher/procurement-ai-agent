"""Simulated ERP system (SPEC §8). M1: health endpoint only; the rest follows in M3."""

from fastapi import FastAPI

app = FastAPI(
    title="ERP Simulator",
    description="Deliberately unreliable stand-in for an ERP purchase-requisition API.",
    version="0.1.0",
)


@app.get("/health", tags=["system"])
def health() -> dict[str, str]:
    return {"status": "ok"}
