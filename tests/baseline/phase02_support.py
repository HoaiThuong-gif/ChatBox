"""Isolated ASGI clients and scratch storage shared by Phase 02 runners."""

import os
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from fastapi.testclient import TestClient


ROOT = Path(__file__).resolve().parents[2]
CSRF = {"X-ChatBox-Request": "1"}


@contextmanager
def isolated_data(**overrides):
    directory = ROOT / (".phase02-test-" + uuid4().hex)
    directory.mkdir()
    print("Isolated test data:", directory, flush=True)
    with patch.dict(os.environ, {"CHATBOX_DATA_DIR": str(directory), "CHATBOX_SECURE_COOKIE": "1", **overrides}):
        yield directory


def client_for(app):
    return TestClient(app, base_url="https://localhost", headers=CSRF, client=("127.0.0.1", 50000))


def account(client, handle, password):
    registered = client.post("/api/auth/register", json={
        "username": handle, "email": f"{handle}@example.test", "password": password,
    })
    registered.raise_for_status()
    logged = client.post("/api/auth/login", json={"identity": handle, "password": password})
    logged.raise_for_status()
    return logged.json()
