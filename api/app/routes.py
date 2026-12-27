"""Les routes HTTP : lire la requête, appeler le service, choisir le code de réponse."""
import uuid
from datetime import datetime
from enum import Enum

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session

from app import dashboard as dashboard_queries
from app import services
from app.database import get_session
from app.live import hub
from app.schemas import (
    DashboardHeatmap,
    DashboardHistogram,
    DashboardQuality,
    DashboardSummary,
    DashboardTimeseries,
    DatasetCreate,
    DatasetRead,
    IngestionRead,
    MeasurementPage,
    StatsRead,
)

MAX_FILE_SIZE = 1_048_576  # 1 Mio

datasets = APIRouter(prefix="/api/datasets", tags=["datasets"])
ingestions = APIRouter(prefix="/api/ingestions", tags=["ingestions"])
measurements = APIRouter(prefix="/api/measurements", tags=["measurements"])
dashboard = APIRouter(prefix="/api/dashboard", tags=["dashboard"])
live = APIRouter(prefix="/api/live", tags=["live"])


class Status(str, Enum):
    pending = "pending"
    running = "running"
    succeeded = "succeeded"
    failed = "failed"


async def raw_body(request: Request) -> bytes:
    """Lire le corps brut de la requête (le fichier CSV)."""
    return await request.body()


@datasets.get("", response_model=list[DatasetRead])
def list_datasets(session: Session = Depends(get_session)):
    return services.list_datasets(session)


@datasets.post("", response_model=DatasetRead, status_code=201)
def create_dataset(data: DatasetCreate, session: Session = Depends(get_session)):
    try:
        return services.create_dataset(session, data.name, data.description, data.owner)
    except services.Conflict as error:
        raise HTTPException(status_code=409, detail=str(error)) from None


@datasets.get("/{dataset_id}", response_model=DatasetRead)
def get_dataset(dataset_id: uuid.UUID, session: Session = Depends(get_session)):
    try:
        return services.get_dataset(session, dataset_id)
    except services.NotFound as error:
        raise HTTPException(status_code=404, detail=str(error)) from None


@datasets.delete("/{dataset_id}", status_code=204)
def delete_dataset(dataset_id: uuid.UUID, session: Session = Depends(get_session)):
    try:
        services.delete_dataset(session, dataset_id)
    except services.NotFound as error:
        raise HTTPException(status_code=404, detail=str(error)) from None
    return Response(status_code=204)


@datasets.post("/{dataset_id}/ingestions", response_model=IngestionRead, status_code=202)
def create_ingestion(
    dataset_id: uuid.UUID,
    request: Request,
    response: Response,
    filename: str = Query(min_length=1, max_length=255, pattern=r"^[^/\\]+$"),
    content: bytes = Depends(raw_body),
    session: Session = Depends(get_session),
):
    # Ordre du contrat : type (415), taille (413), corps vide (422), puis jeu existant (404).
    if not request.headers.get("content-type", "").startswith("text/csv"):
        raise HTTPException(status_code=415, detail="Expected text/csv")
    if len(content) > MAX_FILE_SIZE:
        raise HTTPException(status_code=413, detail="File too large")
    if not content:
        raise HTTPException(status_code=422, detail="Empty file")
    try:
        ingestion = services.create_ingestion(session, dataset_id, filename, content)
    except services.NotFound as error:
        raise HTTPException(status_code=404, detail=str(error)) from None
    response.headers["Location"] = f"/api/ingestions/{ingestion.id}"
    return ingestion


@datasets.get("/{dataset_id}/ingestions", response_model=list[IngestionRead])
def list_ingestions(
    dataset_id: uuid.UUID, status: Status | None = None, session: Session = Depends(get_session)
):
    try:
        return services.list_ingestions(session, dataset_id, status.value if status else None)
    except services.NotFound as error:
        raise HTTPException(status_code=404, detail=str(error)) from None


@datasets.get("/{dataset_id}/stats", response_model=StatsRead, response_model_by_alias=True)
def dataset_stats(
    dataset_id: uuid.UUID,
    room: str | None = None,
    date_from: datetime | None = Query(default=None, alias="from"),
    date_to: datetime | None = Query(default=None, alias="to"),
    session: Session = Depends(get_session),
):
    if date_from and date_to and date_from >= date_to:
        raise HTTPException(status_code=422, detail="from must be before to")
    try:
        return services.dataset_stats(session, dataset_id, room, date_from, date_to)
    except services.NotFound as error:
        raise HTTPException(status_code=404, detail=str(error)) from None


@ingestions.get("/{ingestion_id}", response_model=IngestionRead)
def get_ingestion(ingestion_id: uuid.UUID, session: Session = Depends(get_session)):
    try:
        return services.get_ingestion(session, ingestion_id)
    except services.NotFound as error:
        raise HTTPException(status_code=404, detail=str(error)) from None


@ingestions.post("/{ingestion_id}/retry", response_model=IngestionRead)
def retry_ingestion(ingestion_id: uuid.UUID, session: Session = Depends(get_session)):
    try:
        return services.retry_ingestion(session, ingestion_id)
    except services.NotFound as error:
        raise HTTPException(status_code=404, detail=str(error)) from None
    except services.Conflict as error:
        raise HTTPException(status_code=409, detail=str(error)) from None


def measurement_filters(
    dataset_id: uuid.UUID | None = None,
    ingestion_id: uuid.UUID | None = None,
    room: str | None = None,
    date_from: datetime | None = Query(default=None, alias="from"),
    date_to: datetime | None = Query(default=None, alias="to"),
) -> services.Filters:
    """Filtres communs aux mesures et au tableau de bord (tous facultatifs).

    Sans dataset_id : tous les jeux. Utilisé avec Depends : FastAPI lit ces
    paramètres dans l'URL pour chaque route qui en a besoin.
    """
    if date_from and date_to and date_from >= date_to:
        raise HTTPException(status_code=422, detail="from must be before to")
    return services.Filters(dataset_id, ingestion_id, room, date_from, date_to)


class Bucket(str, Enum):
    hour = "hour"
    day = "day"


class Metric(str, Enum):
    co2_ppm = "co2_ppm"
    temperature_c = "temperature_c"
    humidity_pct = "humidity_pct"


def not_found(call):
    """Exécuter la requête du service ; ressource inconnue → 404."""
    try:
        return call()
    except services.NotFound as error:
        raise HTTPException(status_code=404, detail=str(error)) from None


@measurements.get("", response_model=MeasurementPage)
def list_measurements(
    filters: services.Filters = Depends(measurement_filters),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=10, ge=1, le=100),
    session: Session = Depends(get_session),
):
    return not_found(lambda: services.list_measurements(session, filters, page, page_size))


@dashboard.get("/summary", response_model=DashboardSummary)
def dashboard_summary(
    filters: services.Filters = Depends(measurement_filters), session: Session = Depends(get_session)
):
    return not_found(lambda: dashboard_queries.summary(session, filters))


@dashboard.get("/timeseries", response_model=DashboardTimeseries)
def dashboard_timeseries(
    bucket: Bucket = Bucket.hour,
    filters: services.Filters = Depends(measurement_filters),
    session: Session = Depends(get_session),
):
    return not_found(lambda: dashboard_queries.timeseries(session, filters, bucket.value))


@dashboard.get("/histogram", response_model=DashboardHistogram)
def dashboard_histogram(
    metric: Metric = Metric.co2_ppm,
    filters: services.Filters = Depends(measurement_filters),
    session: Session = Depends(get_session),
):
    return not_found(lambda: dashboard_queries.histogram(session, filters, metric.value))


@dashboard.get("/heatmap", response_model=DashboardHeatmap)
def dashboard_heatmap(
    metric: Metric = Metric.co2_ppm,
    filters: services.Filters = Depends(measurement_filters),
    session: Session = Depends(get_session),
):
    return not_found(lambda: dashboard_queries.heatmap(session, filters, metric.value))


@dashboard.get("/quality", response_model=DashboardQuality)
def dashboard_quality(
    filters: services.Filters = Depends(measurement_filters), session: Session = Depends(get_session)
):
    return not_found(lambda: dashboard_queries.quality(session, filters))


@live.get("", response_class=StreamingResponse)
async def live_events():
    """Flux SSE : ready, unavailable, measurement (flux Kafka) et ingestion (dépôt CSV terminé)."""
    return StreamingResponse(
        hub.events(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"}
    )
