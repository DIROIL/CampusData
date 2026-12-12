"""Les routes HTTP : lire la requête, appeler le service, choisir le code de réponse."""
import uuid
from datetime import datetime
from enum import Enum

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from sqlalchemy.orm import Session

from app import services
from app.database import get_session
from app.schemas import (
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

@measurements.get("", response_model=MeasurementPage)
def list_measurements(
    dataset_id: uuid.UUID | None = None,
    ingestion_id: uuid.UUID | None = None,
    room: str | None = None,
    date_from: datetime | None = Query(default=None, alias="from"),
    date_to: datetime | None = Query(default=None, alias="to"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=10, ge=1, le=100),
    session: Session = Depends(get_session),
):
    # Sans dataset_id : les mesures de tous les jeux (servira au tableau de bord).
    if date_from and date_to and date_from >= date_to:
        raise HTTPException(status_code=422, detail="from must be before to")
    try:
        return services.list_measurements(
            session, dataset_id, ingestion_id, room, date_from, date_to, page, page_size
        )
    except services.NotFound as error:
        raise HTTPException(status_code=404, detail=str(error)) from None
