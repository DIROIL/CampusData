"""Les cas d'utilisation : chaque fonction reçoit une session et applique une règle métier."""
import uuid
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models import Dataset, Ingestion, Measurement


class NotFound(Exception):
    """La ressource demandée n'existe pas (404)."""


class Conflict(Exception):
    """La demande viole une règle métier (409)."""


def _count_measurements(session: Session, dataset_id: uuid.UUID) -> int:
    return session.scalar(
        select(func.count()).select_from(Measurement).where(Measurement.dataset_id == dataset_id)
    )


def _dataset_read(session: Session, dataset: Dataset) -> dict:
    return {
        "id": dataset.id,
        "name": dataset.name,
        "description": dataset.description,
        "owner": dataset.owner,
        "created_at": dataset.created_at,
        "measurement_count": _count_measurements(session, dataset.id),
    }


def create_dataset(session: Session, name: str, description: str | None, owner: str) -> dict:
    dataset = Dataset(name=name, description=description, owner=owner)
    session.add(dataset)
    try:
        session.commit()
    except IntegrityError:
        # La contrainte UNIQUE sur name a refusé l'insertion : nom déjà utilisé.
        session.rollback()
        raise Conflict("Dataset name already exists") from None
    return _dataset_read(session, dataset)


def list_datasets(session: Session) -> list[dict]:
    counts = (
        select(Measurement.dataset_id, func.count().label("n"))
        .group_by(Measurement.dataset_id)
        .subquery()
    )
    query = (
        select(Dataset, func.coalesce(counts.c.n, 0))
        .outerjoin(counts, counts.c.dataset_id == Dataset.id)
        .order_by(Dataset.created_at.desc(), Dataset.id)
    )
    return [
        {
            "id": d.id,
            "name": d.name,
            "description": d.description,
            "owner": d.owner,
            "created_at": d.created_at,
            "measurement_count": n,
        }
        for d, n in session.execute(query)
    ]


def get_dataset(session: Session, dataset_id: uuid.UUID) -> dict:
    dataset = session.get(Dataset, dataset_id)
    if dataset is None:
        raise NotFound("Dataset not found")
    return _dataset_read(session, dataset)


def delete_dataset(session: Session, dataset_id: uuid.UUID) -> None:
    dataset = session.get(Dataset, dataset_id)
    if dataset is None:
        raise NotFound("Dataset not found")
    session.delete(dataset)  # ON DELETE CASCADE supprime dépôts et mesures
    session.commit()


def create_ingestion(session: Session, dataset_id: uuid.UUID, filename: str, content: bytes) -> Ingestion:
    if session.get(Dataset, dataset_id) is None:
        raise NotFound("Dataset not found")
    # Le contenu est gardé tel quel ; c'est le worker qui le lira plus tard.
    ingestion = Ingestion(dataset_id=dataset_id, filename=filename, content=content)
    session.add(ingestion)
    session.commit()
    return ingestion


def list_ingestions(session: Session, dataset_id: uuid.UUID, status: str | None) -> list[Ingestion]:
    """Dépôts d'un jeu, du plus récent au plus ancien, filtrés par statut si demandé."""
    # 404 si le jeu n'existe pas (et non une liste vide, qui voudrait dire « jeu sans dépôt »).
    if session.get(Dataset, dataset_id) is None:
        raise NotFound("Dataset not found")
    query = select(Ingestion).where(Ingestion.dataset_id == dataset_id)
    # Filtre facultatif. Un statut inconnu (?status=abc) est déjà refusé en 422
    # par l'énumération Status de routes.py : ici, status est forcément valide.
    if status is not None:
        query = query.where(Ingestion.status == status)
    # created_at décroissant : le plus récent en premier ; id départage deux dépôts
    # créés au même instant, pour que l'ordre soit toujours le même.
    return list(session.scalars(query.order_by(Ingestion.created_at.desc(), Ingestion.id)))


def get_ingestion(session: Session, ingestion_id: uuid.UUID) -> Ingestion:
    ingestion = session.get(Ingestion, ingestion_id)
    if ingestion is None:
        raise NotFound("Ingestion not found")
    return ingestion


def retry_ingestion(session: Session, ingestion_id: uuid.UUID) -> Ingestion:
    """Remettre un dépôt failed en pending. Tout autre statut : 409, rien n'est modifié."""
    # with_for_update : verrouiller la ligne pour que deux relances ne se croisent pas.
    # (SELECT … FOR UPDATE : la 2e relance attend la 1re, puis voit « pending » → 409.)
    ingestion = session.get(Ingestion, ingestion_id, with_for_update=True)
    if ingestion is None:
        session.rollback()  # libère le verrou avant de répondre
        raise NotFound("Ingestion not found")
    if ingestion.status != "failed":
        # pending, running ou succeeded : on ne relance pas, et on ne touche à rien.
        session.rollback()
        raise Conflict("Ingestion cannot be retried")
    # Retour à l'état d'un dépôt neuf. content n'est PAS effacé : le worker
    # relira le fichier brut gardé en base.
    ingestion.status = "pending"
    ingestion.rows_total = ingestion.rows_accepted = None
    ingestion.rows_rejected = ingestion.rows_duplicate = None
    ingestion.errors = []
    ingestion.error_message = None
    ingestion.started_at = ingestion.finished_at = None
    session.commit()  # valide la remise à zéro ET libère le verrou
    return ingestion


def dataset_stats(
    session: Session,
    dataset_id: uuid.UUID,
    room: str | None,
    date_from: datetime | None,
    date_to: datetime | None,
) -> dict:
    """Une ligne d'indicateurs par salle, calculée par PostgreSQL."""
    if session.get(Dataset, dataset_id) is None:
        raise NotFound("Dataset not found")
    # Une colonne par indicateur ; .label() donne le nom attendu par le contrat.
    # Le calcul est fait par PostgreSQL (GROUP BY), pas en chargeant les mesures
    # en Python : c'est beaucoup plus rapide.
    query = select(
        Measurement.room,
        func.count().label("measurements"),
        func.round(func.avg(Measurement.co2_ppm), 1).label("co2_avg"),  # moyenne à 1 décimale
        func.min(Measurement.co2_ppm).label("co2_min"),
        func.max(Measurement.co2_ppm).label("co2_max"),
        func.round(func.avg(Measurement.temperature_c), 1).label("temperature_avg"),
        func.round(func.avg(Measurement.humidity_pct), 1).label("humidity_avg"),
        func.max(Measurement.measured_at).label("last_measured_at"),  # mesure la plus récente
    ).where(Measurement.dataset_id == dataset_id)
    # Filtres facultatifs : chacun n'est ajouté que s'il est fourni.
    if room is not None:
        query = query.where(Measurement.room == room)  # égalité exacte
    if date_from is not None:
        query = query.where(Measurement.measured_at >= date_from)  # from : inclus
    if date_to is not None:
        query = query.where(Measurement.measured_at < date_to)  # to : exclu
    # Une ligne par salle, triées par nom de salle.
    query = query.group_by(Measurement.room).order_by(Measurement.room)
    # Chaque ligne SQL devient un dictionnaire {"room": ..., "measurements": ..., ...}.
    # Aucune mesure dans le filtre : rooms vaut [] (pas une erreur).
    rooms = [dict(row._mapping) for row in session.execute(query)]
    return {"dataset_id": dataset_id, "room": room, "from": date_from, "to": date_to, "rooms": rooms}


@dataclass
class Filters:
    """Les filtres communs aux mesures et au tableau de bord ; None = pas de filtre."""

    dataset_id: uuid.UUID | None = None
    ingestion_id: uuid.UUID | None = None
    room: str | None = None
    date_from: datetime | None = None  # inclus
    date_to: datetime | None = None  # exclu


def measurement_conditions(session: Session, filters: Filters) -> list:
    """Traduire les filtres en conditions SQL ; jeu ou dépôt inconnu → NotFound."""
    if filters.dataset_id is not None and session.get(Dataset, filters.dataset_id) is None:
        raise NotFound("Dataset not found")
    if filters.ingestion_id is not None and session.get(Ingestion, filters.ingestion_id) is None:
        raise NotFound("Ingestion not found")
    # Chaque filtre n'est ajouté que s'il est fourni.
    conditions = []
    if filters.dataset_id is not None:
        conditions.append(Measurement.dataset_id == filters.dataset_id)
    if filters.ingestion_id is not None:
        conditions.append(Measurement.ingestion_id == filters.ingestion_id)
    if filters.room is not None:
        conditions.append(Measurement.room == filters.room)
    if filters.date_from is not None:
        conditions.append(Measurement.measured_at >= filters.date_from)
    if filters.date_to is not None:
        conditions.append(Measurement.measured_at < filters.date_to)
    return conditions


def list_measurements(session: Session, filters: Filters, page: int, page_size: int) -> dict:
    """Une page de mesures, les plus récentes d'abord ; PostgreSQL compte et découpe."""
    conditions = measurement_conditions(session, filters)
    total = session.scalar(select(func.count()).select_from(Measurement).where(*conditions))
    # Tri complet (date, salle, id) : deux pages ne montrent jamais la même mesure.
    query = (
        select(Measurement)
        .where(*conditions)
        .order_by(Measurement.measured_at.desc(), Measurement.room, Measurement.id.desc())
        .offset((page - 1) * page_size)  # sauter les pages précédentes
        .limit(page_size)  # seulement les lignes de cette page
    )
    return {
        "items": session.scalars(query).all(),
        "page": page,
        "page_size": page_size,
        "total": total,
        "pages": (total + page_size - 1) // page_size,  # arrondi au-dessus ; 0 si aucune mesure
    }
