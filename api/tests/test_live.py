"""Tests du temps réel : ce qui est annoncé, et ce qui ne doit pas l'être."""
import asyncio
import json
from datetime import datetime, timezone

import psycopg
import pytest
from conftest import upload
from sqlalchemy import text

from app.database import SessionLocal, engine
from app.live import CHANNEL, QUEUE_SIZE, Hub, notify
from app.stream import handle
from app.worker import run_once

NOW = datetime(2026, 11, 16, 10, 0, tzinfo=timezone.utc)
VALID = {
    "room": "A101",
    "measured_at": "2026-11-16T10:00:00+00:00",
    "co2_ppm": 712,
    "temperature_c": 20.8,
    "humidity_pct": 46.3,
}


@pytest.fixture
def received():
    """Écouter le canal comme le fait l'API ; renvoie une fonction qui lit les événements."""
    dsn = engine.url.set(drivername="postgresql").render_as_string(hide_password=False)
    with psycopg.connect(dsn, autocommit=True) as connection:
        connection.execute(f"LISTEN {CHANNEL}")
        yield lambda: [json.loads(n.payload) for n in connection.notifies(timeout=0.5)]


# L1 - Une mesure acceptée est annoncée, avec ses valeurs.
def test_accepted_is_announced(received):
    assert handle(json.dumps(VALID).encode(), NOW) == "accepted"
    (event,) = received()
    assert event["type"] == "measurement"
    assert (event["room"], event["co2_ppm"]) == ("A101", 712)
    assert (event["temperature_c"], event["humidity_pct"]) == (20.8, 46.3)
    assert datetime.fromisoformat(event["measured_at"]) == NOW


# L2 - Un doublon ou un message invalide n'est pas annoncé.
def test_duplicate_and_rejected_are_silent(received):
    handle(json.dumps(VALID).encode(), NOW)
    assert len(received()) == 1
    assert handle(json.dumps(VALID).encode(), NOW) == "duplicate"
    assert handle(json.dumps({**VALID, "co2_ppm": 99999}).encode(), NOW) == "Invalid co2_ppm"
    assert handle(b"capteur en panne", NOW) == "Invalid message"
    assert received() == []


# L3 - Transaction annulée : rien n'est annoncé.
def test_rollback_is_silent(received):
    with SessionLocal() as session:
        notify(session, {"type": "measurement"})
        session.rollback()
    assert received() == []


# L4 - Un dépôt CSV annonce son bilan une seule fois, réussi ou échoué.
def test_ingestion_is_announced(client, dataset_id, received):
    upload(client, dataset_id, "mesures-avec-erreurs.csv")
    run_once(NOW)
    (event,) = received()
    assert (event["type"], event["status"]) == ("ingestion", "succeeded")
    counters = (event["rows_accepted"], event["rows_rejected"], event["rows_duplicate"])
    assert counters == (4, 7, 1)

    upload(client, dataset_id, "en-tete-invalide.csv")
    run_once(NOW)
    (event,) = received()
    assert (event["type"], event["status"]) == ("ingestion", "failed")


# L5 - De bout en bout : le navigateur reçoit la mesure, et l'écoute reprend après une coupure.
def test_hub_delivers_and_recovers():
    async def scenario():
        hub = Hub()
        hub.start()
        stream = hub.events()

        async def wait_for(kind):
            async with asyncio.timeout(10):
                async for message in stream:
                    if message.startswith(f"event: {kind}\n"):
                        return json.loads(message.split("data: ")[1])

        try:
            await wait_for("ready")
            await asyncio.to_thread(handle, json.dumps(VALID).encode(), NOW)
            assert (await wait_for("measurement"))["room"] == "A101"

            # Couper la connexion d'écoute, comme un redémarrage de PostgreSQL.
            with engine.begin() as connection:
                connection.execute(
                    text(
                        "SELECT pg_terminate_backend(pid) FROM pg_stat_activity"
                        " WHERE datname = current_database() AND query = :query"
                    ),
                    {"query": f"LISTEN {CHANNEL}"},
                )
            await wait_for("unavailable")
            await wait_for("ready")
            await asyncio.to_thread(handle, json.dumps({**VALID, "room": "B201"}).encode(), NOW)
            assert (await wait_for("measurement"))["room"] == "B201"
        finally:
            await stream.aclose()
            await asyncio.to_thread(hub.stop)
        assert not hub._subscribers  # navigateur parti : plus rien en mémoire

    asyncio.run(scenario())


# L6 - Navigateur trop lent : son flux est fermé, la file ne grossit pas.
def test_slow_browser_is_disconnected():
    async def scenario():
        queue = asyncio.Queue(maxsize=QUEUE_SIZE)
        for number in range(QUEUE_SIZE + 1):
            Hub._put(queue, {"type": "measurement", "number": number})
        assert queue.qsize() == 1
        assert queue.get_nowait() is None

    asyncio.run(scenario())
