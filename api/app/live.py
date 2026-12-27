"""Temps réel : transmettre aux navigateurs ce qui vient d'être enregistré en base.

    app.stream / app.worker --NOTIFY--> PostgreSQL --LISTEN--> API --SSE--> navigateur

PostgreSQL n'émet une notification qu'APRÈS le COMMIT : une mesure annulée n'est jamais
annoncée. Chaque réplica de l'API écoute la base, donc tous reçoivent tous les événements.

Une notification n'est pas conservée : si l'API ou le navigateur était déconnecté, elle est
perdue. L'événement « ready » dit donc au navigateur de relire les mesures récentes
(GET /api/measurements) à chaque connexion ou reconnexion.
"""
import asyncio
import json
import logging
import threading
from collections.abc import AsyncIterator

import psycopg
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.database import engine

CHANNEL = "campus_live"
HEARTBEAT_SECONDS = 15  # inférieur au délai de lecture de Nginx (60 s)
RETRY_SECONDS = 2
QUEUE_SIZE = 500  # événements en attente pour un navigateur lent, avant de le déconnecter

log = logging.getLogger("uvicorn.error")  # journal déjà configuré par Uvicorn


def notify(session: Session, event: dict) -> None:
    """Annoncer un événement, dans la transaction en cours (émis seulement si elle réussit)."""
    # Limite de PostgreSQL : 8000 octets par notification. Nos événements en font moins de 1000.
    session.execute(select(func.pg_notify(CHANNEL, json.dumps(event))))


def sse(event: dict) -> str:
    """Écrire un événement au format Server-Sent Events."""
    return f"event: {event['type']}\ndata: {json.dumps(event)}\n\n"


class Hub:
    """Une seule connexion LISTEN par processus, partagée par tous les navigateurs."""

    def __init__(self) -> None:
        self._subscribers: dict[asyncio.Queue, asyncio.AbstractEventLoop] = {}
        self._lock = threading.Lock()  # le thread d'écoute et les requêtes partagent l'état
        self._stopping = threading.Event()
        self._thread: threading.Thread | None = None
        self._listening = False

    def start(self) -> None:
        self._stopping.clear()
        self._thread = threading.Thread(target=self._run, name="live-listener", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stopping.set()
        if self._thread is not None:
            self._thread.join(timeout=5)

    def _state(self) -> dict:
        return {"type": "ready" if self._listening else "unavailable"}

    def _set_listening(self, value: bool) -> None:
        with self._lock:
            changed = self._listening != value
            self._listening = value
            if changed:
                self._publish(self._state())

    def _publish(self, event: dict) -> None:
        """Distribuer un événement à tous les navigateurs. Appeler avec le verrou."""
        for queue, loop in self._subscribers.items():
            # asyncio n'est pas utilisable depuis un autre thread, sauf par cette méthode.
            loop.call_soon_threadsafe(self._put, queue, event)

    @staticmethod
    def _put(queue: asyncio.Queue, event: dict) -> None:
        if queue.full():
            # Navigateur trop lent : on ferme son flux (None). Il se reconnectera seul
            # et relira les mesures récentes ; la mémoire de l'API reste bornée.
            while not queue.empty():
                queue.get_nowait()
            queue.put_nowait(None)
        else:
            queue.put_nowait(event)

    def _run(self) -> None:
        """Thread d'écoute : se reconnecte tout seul après une panne de la base."""
        dsn = engine.url.set(drivername="postgresql").render_as_string(hide_password=False)
        while not self._stopping.is_set():
            try:
                with psycopg.connect(
                    dsn,
                    autocommit=True,
                    connect_timeout=3,
                    # Détecter une coupure réseau même quand aucune mesure n'arrive.
                    keepalives_idle=10,
                    keepalives_interval=5,
                    keepalives_count=3,
                ) as connection:
                    connection.execute(f"LISTEN {CHANNEL}")
                    log.info("temps réel : écoute du canal %s", CHANNEL)
                    self._set_listening(True)
                    while not self._stopping.is_set():
                        for notification in connection.notifies(timeout=1):
                            with self._lock:
                                self._publish(json.loads(notification.payload))
            except psycopg.Error as error:
                # Type d'erreur seulement : le message peut contenir l'adresse de la base.
                log.warning("temps réel : base indisponible (%s)", type(error).__name__)
            finally:
                self._set_listening(False)
            self._stopping.wait(RETRY_SECONDS)

    async def events(self) -> AsyncIterator[str]:
        """Le flux d'un navigateur : son état initial, puis chaque événement."""
        queue: asyncio.Queue = asyncio.Queue(maxsize=QUEUE_SIZE)
        with self._lock:  # état initial et inscription ensemble : aucun événement entre les deux
            queue.put_nowait(self._state())
            self._subscribers[queue] = asyncio.get_running_loop()
        try:
            while True:
                try:
                    event = await asyncio.wait_for(queue.get(), HEARTBEAT_SECONDS)
                except TimeoutError:
                    yield ": ping\n\n"  # commentaire SSE : garde la connexion ouverte
                    continue
                if event is None:
                    return
                yield sse(event)
        finally:  # onglet fermé : ne plus rien lui envoyer
            with self._lock:
                self._subscribers.pop(queue, None)


hub = Hub()
