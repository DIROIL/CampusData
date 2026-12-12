"""Le JSON accepté et renvoyé par l'API."""
import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator


class DatasetCreate(BaseModel):
    # extra="forbid" : un champ inconnu (ex. "id") est refusé avec une erreur 422.
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=3, max_length=120)
    description: str | None = Field(default=None, max_length=2000)
    owner: str = Field(default="Équipe", min_length=2, max_length=60)

    @field_validator("name", "owner", mode="before")
    @classmethod
    def strip_spaces(cls, value):
        # Retirer les espaces AVANT de vérifier la longueur : "  ab  " devient "ab" (trop court).
        return value.strip() if isinstance(value, str) else value


class DatasetRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    description: str | None
    owner: str
    created_at: datetime
    measurement_count: int


class LineError(BaseModel):
    line: int
    reason: str


class IngestionRead(BaseModel):
    # Le champ content n'est pas déclaré : il n'est jamais renvoyé au client.
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    dataset_id: uuid.UUID
    filename: str
    status: str
    rows_total: int | None
    rows_accepted: int | None
    rows_rejected: int | None
    rows_duplicate: int | None
    errors: list[LineError]
    error_message: str | None
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None


class RoomStats(BaseModel):
    room: str
    measurements: int
    co2_avg: float
    co2_min: int
    co2_max: int
    temperature_avg: float
    humidity_avg: float
    last_measured_at: datetime


class StatsRead(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    dataset_id: uuid.UUID
    room: str | None
    from_: datetime | None = Field(alias="from")
    to: datetime | None
    rooms: list[RoomStats]

class MeasurementRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    dataset_id: uuid.UUID
    ingestion_id: uuid.UUID
    room: str
    measured_at: datetime
    co2_ppm: int
    temperature_c: float
    humidity_pct: float


class MeasurementPage(BaseModel):
    items: list[MeasurementRead]
    page: int
    page_size: int
    total: int  # nombre de mesures qui correspondent aux filtres, toutes pages confondues
    pages: int


# ---- Tableau de bord ----
class DashboardIndicators(BaseModel):
    measurements: int
    co2_avg: float | None  # None : aucune mesure dans le périmètre
    co2_max: int | None
    temperature_avg: float | None
    temperature_min: float | None
    temperature_max: float | None
    humidity_avg: float | None
    co2_above_threshold_pct: float | None  # % des mesures au-dessus du seuil de CO2


class DashboardRoom(DashboardIndicators):
    room: str


class DashboardSummary(DashboardIndicators):
    co2_threshold: int
    rooms_count: int
    first_measured_at: datetime | None
    last_measured_at: datetime | None
    rooms: list[DashboardRoom]


class TimePoint(BaseModel):
    start: datetime  # début de l'heure (ou du jour), heure de Paris
    room: str
    measurements: int
    co2_avg: float
    temperature_avg: float
    humidity_avg: float


class DashboardTimeseries(BaseModel):
    bucket: str
    timezone: str
    points: list[TimePoint]


class HistogramBin(BaseModel):
    start: float  # inclus
    end: float  # exclu
    count: int


class DashboardHistogram(BaseModel):
    metric: str
    width: float
    total: int
    bins: list[HistogramBin]


class HeatmapCell(BaseModel):
    weekday: int  # 1 = lundi … 7 = dimanche
    hour: int  # 0 à 23, heure de Paris
    measurements: int
    avg: float


class DashboardHeatmap(BaseModel):
    metric: str
    timezone: str
    cells: list[HeatmapCell]


class IngestionQuality(BaseModel):
    id: uuid.UUID
    filename: str
    dataset_name: str
    rows_total: int | None
    rows_accepted: int | None
    rows_rejected: int | None
    rows_duplicate: int | None
    created_at: datetime


class DashboardQuality(BaseModel):
    rows_total: int
    rows_accepted: int
    rows_rejected: int
    rows_duplicate: int
    ingestions: list[IngestionQuality]
