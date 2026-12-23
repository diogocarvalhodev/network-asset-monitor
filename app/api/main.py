from fastapi import FastAPI
from pydantic import BaseModel

from app.settings import allowed_private_networks

# Refuse to start with an invalid network policy.
allowed_private_networks()

app = FastAPI(title="Network Asset Monitor")


class Health(BaseModel):
    status: str


@app.get("/health")
def health() -> Health:
    return Health(status="ok")
