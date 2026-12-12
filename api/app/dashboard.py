"""Le tableau de bord : des agrégats calculés par PostgreSQL, jamais les mesures brutes.

Toutes les fonctions reçoivent les mêmes filtres (services.Filters) : tous les jeux,
un jeu, un dépôt, une salle, une période. Le navigateur ne reçoit que des résultats
déjà regroupés (quelques dizaines de lignes), même s'il y a des milliers de mesures.
"""
from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from app.models import Dataset, Ingestion, Measurement
from app.services import Filters, measurement_conditions

# Heure locale du campus : les heures et les jours des graphiques sont ceux de Paris.
TIMEZONE = "Europe/Paris"
CO2_THRESHOLD = 1000  # ppm : au-delà, la salle doit être aérée

# Grandeurs autorisées pour l'histogramme et la carte de chaleur, et largeur des tranches.
METRICS = {
    "co2_ppm": (Measurement.co2_ppm, 100),
    "temperature_c": (Measurement.temperature_c, 0.5),
    "humidity_pct": (Measurement.humidity_pct, 2),
}


def _share_above_threshold():
    """Pourcentage de mesures au-dessus du seuil de CO2, à 1 décimale."""
    # Entiers 1/0 : la moyenne d'entiers est un numeric, que round(…, 1) accepte.
    above = case((Measurement.co2_ppm > CO2_THRESHOLD, 1), else_=0)
    return func.round(func.avg(above) * 100, 1)


def _number(value):
    """Decimal (renvoyé par PostgreSQL) → float pour le JSON ; None reste None."""
    return None if value is None else float(value)


def summary(session: Session, filters: Filters) -> dict:
    """Chiffres clés de tout le périmètre, puis une ligne par salle (graphique en barres)."""
    conditions = measurement_conditions(session, filters)
    indicators = (
        func.count().label("measurements"),
        func.round(func.avg(Measurement.co2_ppm), 1).label("co2_avg"),
        func.max(Measurement.co2_ppm).label("co2_max"),
        func.round(func.avg(Measurement.temperature_c), 1).label("temperature_avg"),
        func.min(Measurement.temperature_c).label("temperature_min"),
        func.max(Measurement.temperature_c).label("temperature_max"),
        func.round(func.avg(Measurement.humidity_pct), 1).label("humidity_avg"),
        _share_above_threshold().label("co2_above_threshold_pct"),
    )
    totals = session.execute(
        select(
            *indicators,
            func.count(func.distinct(Measurement.room)).label("rooms_count"),
            func.min(Measurement.measured_at).label("first_measured_at"),
            func.max(Measurement.measured_at).label("last_measured_at"),
        ).where(*conditions)
    ).one()
    rooms = session.execute(
        select(Measurement.room, *indicators)
        .where(*conditions)
        .group_by(Measurement.room)
        .order_by(Measurement.room)
    )
    numbers = ("co2_avg", "temperature_avg", "temperature_min", "temperature_max", "humidity_avg",
               "co2_above_threshold_pct")

    def clean(row) -> dict:
        data = dict(row._mapping)
        return {key: _number(value) if key in numbers else value for key, value in data.items()}

    return {"co2_threshold": CO2_THRESHOLD, **clean(totals), "rooms": [clean(row) for row in rooms]}


def timeseries(session: Session, filters: Filters, bucket: str) -> dict:
    """Moyennes par salle et par heure (ou par jour), à l'heure de Paris : les courbes."""
    conditions = measurement_conditions(session, filters)
    start = func.date_trunc(bucket, Measurement.measured_at, TIMEZONE).label("start")
    rows = session.execute(
        select(
            start,
            Measurement.room,
            func.count().label("measurements"),
            func.round(func.avg(Measurement.co2_ppm), 1).label("co2_avg"),
            func.round(func.avg(Measurement.temperature_c), 1).label("temperature_avg"),
            func.round(func.avg(Measurement.humidity_pct), 1).label("humidity_avg"),
        )
        .where(*conditions)
        .group_by(start, Measurement.room)
        .order_by(start, Measurement.room)
    )
    points = [
        {
            "start": row.start,
            "room": row.room,
            "measurements": row.measurements,
            "co2_avg": _number(row.co2_avg),
            "temperature_avg": _number(row.temperature_avg),
            "humidity_avg": _number(row.humidity_avg),
        }
        for row in rows
    ]
    return {"bucket": bucket, "timezone": TIMEZONE, "points": points}


def histogram(session: Session, filters: Filters, metric: str) -> dict:
    """Répartition des valeurs par tranches de largeur fixe (ex. 100 ppm) : l'histogramme."""
    conditions = measurement_conditions(session, filters)
    column, width = METRICS[metric]
    # floor(valeur / largeur) : numéro de la tranche. 612 ppm → tranche 6 → [600 ; 700[.
    index = func.floor(column / width).label("index")
    counts = {
        int(row.index): row.count
        for row in session.execute(
            select(index, func.count().label("count")).where(*conditions).group_by(index)
        )
    }
    # Ajouter les tranches vides entre la plus basse et la plus haute : l'axe reste continu.
    bins = [
        {"start": round(i * width, 1), "end": round((i + 1) * width, 1), "count": counts.get(i, 0)}
        for i in (range(min(counts), max(counts) + 1) if counts else [])
    ]
    return {"metric": metric, "width": width, "total": sum(counts.values()), "bins": bins}


def heatmap(session: Session, filters: Filters, metric: str) -> dict:
    """Moyenne par jour de la semaine (1 = lundi) et par heure, à l'heure de Paris."""
    conditions = measurement_conditions(session, filters)
    column, _ = METRICS[metric]
    local = func.timezone(TIMEZONE, Measurement.measured_at)  # heure de Paris, sans fuseau
    weekday = func.extract("isodow", local).label("weekday")
    hour = func.extract("hour", local).label("hour")
    rows = session.execute(
        select(weekday, hour, func.count().label("measurements"), func.round(func.avg(column), 1).label("avg"))
        .where(*conditions)
        .group_by(weekday, hour)
        .order_by(weekday, hour)
    )
    cells = [
        {"weekday": int(row.weekday), "hour": int(row.hour), "measurements": row.measurements,
         "avg": _number(row.avg)}
        for row in rows
    ]
    return {"metric": metric, "timezone": TIMEZONE, "cells": cells}


def quality(session: Session, filters: Filters) -> dict:
    """Bilan de chaque dépôt terminé : acceptées, rejetées, doublons (qualité des données).

    Les compteurs portent sur un dépôt entier : seuls les filtres jeu et dépôt s'appliquent.
    """
    measurement_conditions(session, Filters(filters.dataset_id, filters.ingestion_id))  # 404 éventuel
    query = (
        select(
            Ingestion.id,
            Ingestion.filename,
            Dataset.name.label("dataset_name"),
            Ingestion.rows_total,
            Ingestion.rows_accepted,
            Ingestion.rows_rejected,
            Ingestion.rows_duplicate,
            Ingestion.created_at,
        )
        .join(Dataset, Dataset.id == Ingestion.dataset_id)
        .where(Ingestion.status == "succeeded")
        .order_by(Ingestion.created_at)
    )
    if filters.dataset_id is not None:
        query = query.where(Ingestion.dataset_id == filters.dataset_id)
    if filters.ingestion_id is not None:
        query = query.where(Ingestion.id == filters.ingestion_id)
    ingestions = [dict(row._mapping) for row in session.execute(query)]
    totals = {
        key: sum(item[key] or 0 for item in ingestions)
        for key in ("rows_total", "rows_accepted", "rows_rejected", "rows_duplicate")
    }
    return {**totals, "ingestions": ingestions}
