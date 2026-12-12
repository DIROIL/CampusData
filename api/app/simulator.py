# CONTEXTE ÉTUDIANT : S2-S6 | fourni par le cours, puis rendu réaliste (climat, occupation, 24 h/24)
# À PRÉPARER / ADAPTER : Kafka démarré ; KAFKA_BOOTSTRAP_SERVERS = 127.0.0.1:9092 (poste) ou kafka:9092.
# CONTRÔLE ATTENDU : --count 30 envoie 30 messages ; le flux compte 24 acceptées, 3 rejetées, 3 doublons.
#
"""Simulateur de capteurs : publie des mesures réalistes dans le topic Kafka.

    python -m app.simulator                          en continu, une mesure par salle et par minute
    python -m app.simulator --count 30 --interval 1  30 messages, puis arrêt (S2, preuves)

Chaque message est un objet JSON qui contient une mesure d'une salle, avec les
mêmes champs que les colonnes du CSV :

    {"room": "A101", "measured_at": "2026-11-16T10:00:00+00:00",
     "co2_ppm": 712, "temperature_c": 20.8, "humidity_pct": 46.3}

La clé du message est la salle : Kafka range toutes les mesures d'une salle dans
la même partition, elles sont donc lues dans leur ordre d'envoi.

Les capteurs mesurent 24 h/24, 7 j/7. Les valeurs suivent un modèle physique simple :
  - météo extérieure d'un climat français tempéré (moyennes mensuelles, cycle jour/nuit) ;
  - occupation des salles selon l'emploi du temps (lundi-vendredi, 8 h-12 h, 13 h 30-17 h 30) ;
  - température : chauffage d'octobre à avril (19,5 °C en journée, 16,5 °C la nuit et le
    week-end), sinon elle suit l'extérieur ; les occupants réchauffent la salle ;
  - CO2 : monte quand la salle est occupée (respiration), redescend vers 420 ppm (ventilation) ;
  - humidité : calculée à partir de l'eau contenue dans l'air ; plus la salle est chaude,
    plus l'humidité relative baisse ; les occupants ajoutent de la vapeur d'eau.
Chaque valeur évolue progressivement d'une minute à l'autre, avec un petit bruit de capteur.

Pour un vrai Raspberry Pi : remplacer Campus.measure() par la lecture du capteur
(par exemple un SCD41 en I2C) et retirer les anomalies ; le reste ne change pas.

Pour exercer les contrôles qualité, des anomalies sont envoyées volontairement,
toujours aux mêmes positions. Dans chaque bloc de 10 messages, le 5e est invalide
et le 10e est une copie exacte du 9e (un doublon, comme un capteur qui réémet).
30 messages donnent donc 24 mesures valides, 3 messages invalides et 3 doublons.
"""
import argparse
import json
import logging
import math
import os
import random
import signal
import threading
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone, tzinfo
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from confluent_kafka import Producer

log = logging.getLogger("simulator")


@dataclass(frozen=True)
class Room:
    name: str
    capacity: int  # nombre de places
    volume_m3: float  # volume d'air : une petite salle se charge plus vite en CO2
    usage: float  # probabilité qu'un créneau de cours soit occupé
    equipment_gain: float = 0.0  # chaleur des équipements en journée (°C), ex. ordinateurs


ROOMS = [
    Room("A101", capacity=30, volume_m3=180, usage=0.75),
    Room("A102", capacity=30, volume_m3=180, usage=0.65),
    Room("B201", capacity=35, volume_m3=200, usage=0.70),
    Room("B202", capacity=24, volume_m3=150, usage=0.60, equipment_gain=1.0),  # salle informatique
    Room("C301", capacity=120, volume_m3=900, usage=0.55),  # amphithéâtre
    Room("C302", capacity=12, volume_m3=50, usage=0.40),  # salle de réunion
]

# Créneaux de cours en minutes depuis minuit, heure de Paris, du lundi au vendredi.
SLOTS = [(8 * 60, 10 * 60), (10 * 60, 12 * 60), (13 * 60 + 30, 15 * 60 + 30), (15 * 60 + 30, 17 * 60 + 30)]

# Climat tempéré français (type Paris) : température moyenne et amplitude jour/nuit par mois.
MONTHLY_MEAN_C = [5.0, 5.8, 8.9, 11.7, 15.3, 18.6, 20.8, 20.6, 17.1, 13.3, 8.6, 5.6]
MONTHLY_SWING_C = [3.0, 3.5, 4.5, 5.0, 5.5, 5.5, 6.0, 5.5, 5.0, 4.0, 3.0, 3.0]
HEATING_MONTHS = {10, 11, 12, 1, 2, 3, 4}
COMFORT_C = 19.5  # consigne de chauffage, jours ouvrés 6 h 30-18 h 30
SETBACK_C = 16.5  # consigne réduite : nuit et week-end
MINIMUM_C = 15.0  # hors saison de chauffe : la salle ne descend pas sous 15 °C

OUTDOOR_CO2_PPM = 420.0
CO2_PER_PERSON_M3_PER_S = 0.0187 / 3600  # environ 19 L de CO2 expirés par heure et par personne
WATER_PER_PERSON_G_PER_S = 40 / 3600  # environ 40 g de vapeur d'eau par heure et par personne
AIR_CHANGES_OCCUPIED = 3.0 / 3600  # renouvellements d'air par seconde : ventilation en marche
AIR_CHANGES_EMPTY = 0.7 / 3600  # ventilation réduite : le CO2 redescend en une à deux heures


def _paris() -> tzinfo:
    try:
        return ZoneInfo("Europe/Paris")
    except ZoneInfoNotFoundError:  # image sans base des fuseaux : approximation heure d'hiver
        return timezone(timedelta(hours=1))


PARIS = _paris()


def saturation_g_m3(temperature_c: float) -> float:
    """Quantité maximale de vapeur d'eau dans l'air (g/m³) à cette température (formule de Magnus)."""
    pressure_hpa = 6.112 * math.exp(17.62 * temperature_c / (243.12 + temperature_c))
    return 216.7 * pressure_hpa / (273.15 + temperature_c)


def _monthly(values: list[float], local: datetime) -> float:
    """Interpoler une valeur mensuelle au jour près (chaque moyenne vaut pour le 15 du mois)."""
    position = (local.timetuple().tm_yday - 15) / (365.25 / 12)
    index = math.floor(position)
    fraction = position - index
    return values[index % 12] * (1 - fraction) + values[(index + 1) % 12] * fraction


def occupancy(room: Room, local: datetime) -> float:
    """Taux de remplissage de la salle (0 = vide, 1 = pleine) à cette heure de Paris.

    Pour un créneau donné, le tirage dépend seulement de la salle, du jour et du créneau :
    il reste le même pendant tout le cours.
    """
    if local.weekday() >= 5:  # samedi, dimanche
        return 0.0
    minutes = local.hour * 60 + local.minute
    for begin, end in SLOTS:
        if begin <= minutes < end:
            draw = random.Random(f"{room.name}|{local.date()}|{begin}")
            if draw.random() < room.usage:
                return draw.uniform(0.6, 1.0)
            return 0.0
    return 0.0


class Campus:
    """État physique des salles (température, CO2, eau dans l'air), avancé à chaque tour."""

    def __init__(self, rng: random.Random) -> None:
        self.rng = rng
        self.weather_offset = rng.gauss(0, 2)  # journée plus chaude ou plus froide que la normale
        self.state: dict[str, dict[str, float]] = {}

    def _outdoor(self, local: datetime) -> tuple[float, float, float]:
        """Température extérieure, moyenne du jour et humidité relative extérieure."""
        day_mean = _monthly(MONTHLY_MEAN_C, local) + self.weather_offset
        hour = local.hour + local.minute / 60
        temperature = day_mean + _monthly(MONTHLY_SWING_C, local) * math.cos(2 * math.pi * (hour - 15) / 24)
        season = math.cos(2 * math.pi * (local.timetuple().tm_yday - 15) / 365.25)  # 1 en janvier
        humidity = 75 + 10 * season + 8 * math.cos(2 * math.pi * (hour - 5) / 24)
        return temperature, day_mean, min(98.0, max(30.0, humidity))

    def _target_temperature(self, room: Room, local: datetime, outdoor: float, day_mean: float, occ: float) -> float:
        """Température vers laquelle la salle tend : bâtiment, chauffage, occupants, équipements."""
        passive = 0.5 * outdoor + 0.5 * day_mean + 3  # le bâtiment amortit et garde un peu de chaleur
        working_day = local.weekday() < 5
        minutes = local.hour * 60 + local.minute
        if local.month in HEATING_MONTHS:
            comfort = working_day and 6 * 60 + 30 <= minutes < 18 * 60 + 30
            passive = max(passive, COMFORT_C if comfort else SETBACK_C)
        else:
            passive = max(passive, MINIMUM_C)  # hors saison, le chauffage repart seulement s'il fait très froid
        equipment = room.equipment_gain if working_day and 8 * 60 <= minutes < 18 * 60 else 0.0
        return passive + 1.5 * occ + equipment

    def measure(self, at: datetime, elapsed: float | None) -> dict[str, dict]:
        """Avancer la physique de elapsed secondes, puis lire chaque capteur.

        elapsed=None au premier tour : les salles partent de leur état d'équilibre.
        """
        rng = self.rng
        if elapsed:
            # La météo dérive lentement et revient vers la normale en quelques jours.
            self.weather_offset += -self.weather_offset * elapsed / (3 * 86400)
            self.weather_offset += rng.gauss(0, 2 * math.sqrt(elapsed / 86400))
        local = at.astimezone(PARIS)
        outdoor, day_mean, outdoor_rh = self._outdoor(local)
        outdoor_water = outdoor_rh / 100 * saturation_g_m3(outdoor)
        readings = {}
        for room in ROOMS:
            occ = occupancy(room, local)
            people = occ * room.capacity
            target = self._target_temperature(room, local, outdoor, day_mean, occ)
            air_changes = AIR_CHANGES_OCCUPIED if occ > 0 else AIR_CHANGES_EMPTY
            co2_eq = OUTDOOR_CO2_PPM + people * CO2_PER_PERSON_M3_PER_S / room.volume_m3 * 1e6 / air_changes
            water_eq = outdoor_water + people * WATER_PER_PERSON_G_PER_S / room.volume_m3 / air_changes

            state = self.state.get(room.name)
            if state is None or elapsed is None:
                state = {"temperature": target, "co2": co2_eq, "water": water_eq}
            else:
                # Chaque grandeur se rapproche de son équilibre sans jamais sauter :
                # chauffer prend environ 45 min, refroidir environ 2 h 30.
                tau = 45 * 60 if target > state["temperature"] else 150 * 60
                state["temperature"] = target + (state["temperature"] - target) * math.exp(-elapsed / tau)
                mix = math.exp(-air_changes * elapsed)
                state["co2"] = co2_eq + (state["co2"] - co2_eq) * mix
                state["water"] = water_eq + (state["water"] - water_eq) * mix
            self.state[room.name] = state

            relative = 100 * state["water"] / saturation_g_m3(state["temperature"])
            # Bruit du capteur, puis arrondi comme un vrai capteur ; toujours dans les bornes de check_line.
            readings[room.name] = {
                "room": room.name,
                "measured_at": at.isoformat(),
                "co2_ppm": int(min(9000, max(400, round(state["co2"] + rng.gauss(0, 8))))),
                "temperature_c": round(min(45.0, max(5.0, state["temperature"] + rng.gauss(0, 0.05))), 1),
                "humidity_pct": round(min(95.0, max(10.0, relative + rng.gauss(0, 0.3))), 1),
            }
        return readings


def _encode(values: dict, **changes) -> bytes:
    """Une mesure au format JSON ; changes remplace un champ pour créer une anomalie."""
    return json.dumps({**values, **changes}).encode("utf-8")


# Les trois anomalies envoyées à tour de rôle (messages 5, 15, 25, puis 35...),
# avec la raison que le consommateur doit enregistrer.
ANOMALIES = [
    ("Invalid co2_ppm", lambda values: _encode(values, co2_ppm=99999)),
    ("Invalid message", lambda values: b"capteur en panne"),
    ("Invalid humidity_pct", lambda values: _encode(values, humidity_pct=140.0)),
]


def messages(start: datetime, interval: int, seed: int = 42) -> Iterator[tuple[int, str, bytes, str]]:
    """Produire sans fin les messages dans l'ordre d'envoi : (numéro, clé, valeur, nature).

    Fonction pure (aucun accès réseau ni horloge) : un test peut vérifier les premiers messages.
    Un « tour » envoie une mesure par salle ; measured_at avance de interval secondes par tour.
    """
    rng = random.Random(seed)  # graine fixe : la même suite de valeurs à chaque lancement
    campus = Campus(rng)
    previous: tuple[str, bytes] = ("", b"")
    readings: dict[str, dict] = {}
    number = 0
    while True:
        number += 1
        tick, index = divmod(number - 1, len(ROOMS))
        room = ROOMS[index].name
        if index == 0:  # début d'un tour : lire tous les capteurs au même instant
            measured_at = start + timedelta(seconds=tick * interval)
            readings = campus.measure(measured_at, interval if tick else None)
        if number % 10 == 0:
            key, value, kind = *previous, "duplicate"  # copie exacte du message précédent
        elif number % 10 == 5:
            reason, build = ANOMALIES[(number // 10) % len(ANOMALIES)]
            key, value, kind = room, build(readings[room]), f"invalid ({reason})"
        else:
            key, value, kind = room, _encode(readings[room]), "valid"
        previous = (key, value)
        yield number, key, value, kind


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    parser = argparse.ArgumentParser(description="CampusData sensor simulator")
    parser.add_argument("--count", type=int, default=0, help="number of messages (0 = endless)")
    parser.add_argument(
        "--interval",
        type=int,
        default=int(os.environ.get("SIMULATOR_INTERVAL_SECONDS", "60")),
        help="seconds between two rounds (one message per room and per round)",
    )
    args = parser.parse_args()
    interval = max(1, args.interval)  # au moins 1 s : deux tours n'ont jamais le même instant
    topic = os.environ.get("KAFKA_TOPIC", "campus.measurements")
    servers = os.environ.get("KAFKA_BOOTSTRAP_SERVERS", "127.0.0.1:9092")

    # Docker et Kubernetes arrêtent un conteneur avec SIGTERM, le terminal avec Ctrl+C (SIGINT) :
    # dans les deux cas on sort de l'attente tout de suite et on termine proprement.
    stopping = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stopping.set())
    signal.signal(signal.SIGINT, lambda *_: stopping.set())

    # Le producteur garde les messages en mémoire et les envoie en arrière-plan.
    producer = Producer({
        "bootstrap.servers": servers,
        "client.id": "campus-simulator",
        # Une nouvelle tentative après une confirmation perdue n'écrit pas le message deux fois.
        "enable.idempotence": True,
        # Si Kafka est injoignable, réessayer pendant 1 h (5 min par défaut) avant d'abandonner.
        "message.timeout.ms": 3_600_000,
    })
    failures: list[str] = []

    def delivered(error, message) -> None:
        # Appelé par producer.poll() ou flush() : Kafka a confirmé (ou refusé) le message.
        if error is not None:
            failures.append(str(error))
            log.error("message not delivered: %s", error)

    # measured_at part de l'heure courante, à la seconde près, en UTC.
    start = datetime.now(timezone.utc).replace(microsecond=0)
    log.info("sending to %s, topic %s, %s rooms, one round every %s s", servers, topic, len(ROOMS), interval)
    for number, key, value, kind in messages(start, interval):
        producer.produce(topic, key=key.encode("utf-8"), value=value, on_delivery=delivered)
        producer.poll(0)  # traiter les confirmations déjà reçues, sans attendre
        log.info("message %s -> %s: %s %s", number, key, kind, value.decode("utf-8", "replace"))
        if number == args.count or stopping.is_set():
            break
        if number % len(ROOMS) == 0:
            # Métronome : attendre l'instant exact du tour suivant (start + n × interval),
            # pour que les petits retards ne s'accumulent pas au fil des heures.
            next_round = start + timedelta(seconds=number // len(ROOMS) * interval)
            delay = (next_round - datetime.now(timezone.utc)).total_seconds()
            if stopping.wait(max(0.0, delay)):
                break
    # Attendre que tous les messages en mémoire soient confirmés par Kafka.
    remaining = producer.flush(30)
    if remaining or failures:
        log.error("%s message(s) not confirmed, %s failure(s)", remaining, len(failures))
        return 1
    log.info("all messages confirmed by Kafka")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
