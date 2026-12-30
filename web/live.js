"use strict";
// Temps réel : reçoit chaque mesure dès son enregistrement (GET /api/live, Server-Sent Events).
// Utilise request(), cell(), message, showScreen() et closeRoom() (app.js), ainsi que
// METRICS, STREAM_DATASET, colorFor(), format(), axes() et $() (dashboard.js), et
// renderLiveMap() (live-map.js), chargés avant.

const WINDOW_MS = 15 * 60_000; // courbes : les 15 dernières minutes
const FEED_SIZE = 10; // lignes du journal des dernières mesures
const PAGE_SIZE = 100; // maximum accepté par /api/measurements
const MAX_PAGES = 30; // 6 salles toutes les 2 s pendant 15 min = 27 pages
const RECONNECT_MS = 3000;

// Échelle verticale adaptée aux valeurs affichées : bornes arrondies à « step », hauteur d'au
// moins « span » (sinon le seul bruit du capteur remplirait le graphique).
const LIVE_SCALE = {
  co2_ppm: { step: 20, span: 80 },
  temperature_c: { step: 0.5, span: 2 },
  humidity_pct: { step: 1, span: 4 },
};
const SMOOTH_MS = 15_000; // un point de courbe = moyenne de 15 s : le bruit s'efface, la tendance reste

// Niveau de CO₂ d'une salle : symbole et mot, la couleur ne porte jamais le sens seule.
const CO2_LEVELS = [
  { max: 1000, level: "good", text: "✓ Air sain" },
  { max: 1500, level: "warning", text: "! À aérer" },
  { max: Infinity, level: "critical", text: "✕ Aérer maintenant" },
];
const LINK_STATES = {
  connecting: { level: "warning", text: "Connexion…" },
  live: { level: "good", text: "✓ En direct" },
  database: { level: "critical", text: "✕ Base indisponible" },
  offline: { level: "critical", text: "✕ Déconnecté, nouvel essai…" },
};

const liveRooms = new Map(); // salle → { points triés par date, last, card }
let liveFeed = []; // dernières annonces, la plus récente d'abord
let liveArrivals = []; // instants de réception, pour le débit par minute
let liveSource = null; // connexion EventSource ouverte (null : écran fermé)
let liveSession = 0; // numéro d'ouverture de l'écran : une réponse plus ancienne est ignorée
let liveRetry = null;
let liveChart = null;
let liveDelay = null; // délai mesure → écran de la dernière mesure reçue en direct, en ms
let livePaused = false;

// ---- Données ----
function liveRoom(name) {
  if (!liveRooms.has(name)) liveRooms.set(name, { points: [], last: null, card: null });
  return liveRooms.get(name);
}

// Ajouter une mesure à sa place. Renvoie false si elle est déjà connue
// (reçue en direct ET relue dans l'historique).
function addPoint(measurement) {
  const room = liveRoom(measurement.room);
  const point = {
    at: Date.parse(measurement.measured_at),
    co2_ppm: Number(measurement.co2_ppm),
    temperature_c: Number(measurement.temperature_c),
    humidity_pct: Number(measurement.humidity_pct),
  };
  let index = room.points.length;
  while (index > 0 && room.points[index - 1].at > point.at) index--;
  if (index > 0 && room.points[index - 1].at === point.at) return false;
  room.points.splice(index, 0, point);
  if (!room.last || point.at >= room.last.at) room.last = point;
  return true;
}

// Une salle est « muette » après 3 intervalles sans mesure (au moins 15 s). L'intervalle est
// observé, pas supposé : 2 s en démonstration, 60 s en usage normal.
function silenceLimit(room) {
  const recent = room.points.slice(-6);
  const gaps = recent.slice(1).map((point, i) => point.at - recent[i].at).sort((a, b) => a - b);
  const usual = gaps.length ? gaps[Math.floor(gaps.length / 2)] : 60_000;
  return Math.max(15_000, 3 * usual);
}

// Relire les 15 dernières minutes : à l'ouverture, et après chaque coupure
// (les annonces émises pendant une coupure sont perdues, pas les mesures).
async function loadLiveHistory(session) {
  const datasets = await request("/api/datasets");
  const stream = datasets.find((dataset) => dataset.name === STREAM_DATASET);
  if (!stream) return; // aucun message Kafka reçu depuis la création de la base
  const summary = await request(`/api/dashboard/summary?dataset_id=${stream.id}`);
  const to = Date.now() + 1000;
  const params = new URLSearchParams({
    dataset_id: stream.id,
    from: new Date(to - WINDOW_MS).toISOString(),
    to: new Date(to).toISOString(), // borne fixe : les pages ne glissent pas pendant la lecture
    page_size: PAGE_SIZE,
  });
  const read = (page) => request(`/api/measurements?${params}&page=${page}`);
  const first = await read(1);
  const others = [];
  for (let page = 2; page <= Math.min(first.pages, MAX_PAGES); page++) others.push(read(page));
  const pages = [first, ...(await Promise.all(others))];
  if (session !== liveSession) return; // écran quitté entre-temps
  for (const { room } of summary.rooms) liveRoom(room); // salles muettes : affichées aussi
  // Du plus ancien au plus récent : chaque ajout se fait en fin de liste.
  for (const item of pages.flatMap((page) => page.items).reverse()) addPoint(item);
  if (liveFeed.length === 0) {
    liveFeed = first.items.slice(0, FEED_SIZE).map((item) => ({ type: "measurement", ...item }));
  }
  renderLive();
}

// ---- Connexion ----
function setLink(state) {
  const status = $("#live-link");
  if (status.dataset.state === state) return; // ne pas relire le même état à voix haute
  status.dataset.state = state;
  status.dataset.level = LINK_STATES[state].level;
  status.textContent = LINK_STATES[state].text;
}

function connectLive() {
  const session = liveSession;
  const source = new EventSource("/api/live");
  liveSource = source;
  source.addEventListener("ready", async () => {
    setLink("live");
    try {
      await loadLiveHistory(session);
      if (session === liveSession) message.textContent = "";
    } catch (error) {
      if (session === liveSession) message.textContent = `Historique non chargé. ${error.message}`;
    }
  });
  source.addEventListener("unavailable", () => setLink("database"));
  source.addEventListener("measurement", (event) => {
    const measurement = JSON.parse(event.data);
    const now = Date.now();
    if (!addPoint(measurement)) return;
    liveArrivals.push(now);
    liveDelay = Math.max(0, now - Date.parse(measurement.measured_at));
    pushFeed(measurement);
  });
  source.addEventListener("ingestion", (event) => pushFeed(JSON.parse(event.data)));
  source.addEventListener("error", () => {
    setLink("offline");
    // Coupure : le navigateur réessaie seul. Réponse d'erreur (ex. 502 de Nginx quand l'API
    // est arrêtée) : il abandonne (CLOSED), c'est à nous de rouvrir la connexion.
    if (source.readyState === EventSource.CLOSED) {
      clearTimeout(liveRetry);
      liveRetry = setTimeout(connectLive, RECONNECT_MS);
    }
  });
}

function pushFeed(event) {
  liveFeed = [event, ...liveFeed].slice(0, FEED_SIZE);
  renderLive();
}

function disconnectLive() {
  liveSession++;
  clearTimeout(liveRetry);
  if (liveSource) liveSource.close();
  liveSource = null;
}

// ---- Affichage ----
function ago(at) {
  const seconds = Math.max(0, Math.round((Date.now() - at) / 1000));
  if (seconds < 60) return `il y a ${seconds} s`;
  if (seconds < 3600) return `il y a ${Math.floor(seconds / 60)} min`;
  return `le ${new Date(at).toLocaleString("fr-FR", { dateStyle: "short", timeStyle: "short" })}`;
}

function createCard(name) {
  const card = document.createElement("article");
  card.className = "kpi live-card";
  card.style.borderTopColor = colorFor(name); // même couleur que la courbe de la salle
  const line = (className, tag = "p") => {
    const element = document.createElement(tag);
    element.className = className;
    card.append(element);
    return element;
  };
  line("live-room", "h2").textContent = name;
  return {
    card,
    value: line("kpi-value"),
    status: line("kpi-status"),
    details: line("kpi-note"),
    age: line("kpi-note"),
  };
}

// État d'une salle, partagé par sa carte et par le plan : ils ne peuvent pas se contredire.
function roomState(name) {
  const room = liveRooms.get(name);
  const last = room.last;
  const silent = !last || Date.now() - last.at > silenceLimit(room);
  // Une vieille valeur ne dit rien de l'air actuel : on n'affiche plus « Air sain ».
  const { level, text } = silent
    ? { level: "none", text: "Aucune mesure récente" }
    : CO2_LEVELS.find((step) => last.co2_ppm <= step.max);
  return { name, co2: last?.co2_ppm, silent, level, text };
}

function renderCards() {
  const names = [...liveRooms.keys()].sort();
  $("#live-empty").hidden = names.length > 0;
  for (const name of names) {
    const room = liveRooms.get(name);
    if (!room.card) {
      room.card = createCard(name);
      // Garder les cartes dans l'ordre des salles quand une nouvelle apparaît.
      const next = names.slice(names.indexOf(name) + 1).find((other) => liveRooms.get(other).card);
      $("#live-cards").insertBefore(room.card.card, next ? liveRooms.get(next).card.card : null);
    }
    const { card, value, status, details, age } = room.card;
    const last = room.last;
    const { silent, level, text } = roomState(name);
    card.classList.toggle("silent", silent);
    value.textContent = last ? `${format(last.co2_ppm)} ppm` : "—";
    status.dataset.level = level;
    status.textContent = text;
    details.textContent = last
      ? `${format(last.temperature_c, 1)} °C · ${format(last.humidity_pct, 1)} % d'humidité`
      : "";
    age.textContent = last ? `Mesuré ${ago(last.at)}` : "Rien depuis 15 minutes";
  }
  renderLiveMap(names.map(roomState));
}

function renderLiveKpis() {
  const lasts = [...liveRooms.values()].filter((room) => room.last).map((room) => room.last.at);
  $("#live-last").textContent = lasts.length ? ago(Math.max(...lasts)) : "—";
  $("#live-delay").textContent = liveDelay == null ? "—" : `${format(liveDelay / 1000, 1)} s`;
  $("#live-rate").textContent = format(liveArrivals.length);
}

function renderFeed() {
  const rows = liveFeed.map((event) => {
    const row = document.createElement("tr");
    if (event.type === "ingestion") {
      const text = event.status === "succeeded"
        ? `${event.rows_accepted} acceptées, ${event.rows_rejected} rejetées, ${event.rows_duplicate} doublons`
        : "échec du traitement";
      const summary = cell(`Dépôt ${event.filename} : ${text}`);
      summary.colSpan = 5;
      row.append(summary);
    } else {
      row.append(
        cell(new Date(event.measured_at).toLocaleTimeString("fr-FR")),
        cell(event.room),
        cell(`${format(event.co2_ppm)} ppm`),
        cell(`${format(event.temperature_c, 1)} °C`),
        cell(`${format(event.humidity_pct, 1)} %`),
      );
    }
    return row;
  });
  if (rows.length === 0) {
    const row = document.createElement("tr");
    const empty = cell("En attente de la première mesure…");
    empty.colSpan = 5;
    row.append(empty);
    rows.push(row);
  }
  $("#live-feed").replaceChildren(...rows);
}

// Moyenne par tranche de 15 s. Une mesure par minute : chaque tranche a un seul point, rien ne change.
function smooth(points, metric) {
  const slices = new Map();
  for (const point of points) {
    const key = Math.floor(point.at / SMOOTH_MS);
    const slice = slices.get(key) ?? { x: 0, y: 0, count: 0 };
    slice.x += point.at;
    slice.y += point[metric];
    slice.count++;
    slices.set(key, slice);
  }
  return [...slices.values()].map(({ x, y, count }) => ({ x: x / count, y: y / count }));
}

function liveScale(datasets, metric) {
  const values = datasets.flatMap((dataset) => dataset.data.map((point) => point.y));
  if (values.length === 0) return {};
  const { step, span } = LIVE_SCALE[metric];
  const low = Math.min(...values);
  const high = Math.max(...values);
  const margin = Math.max((high - low) * 0.1, (span - (high - low)) / 2);
  return {
    min: Math.max(0, Math.floor((low - margin) / step) * step),
    max: Math.ceil((high + margin) / step) * step,
  };
}

function renderLiveChart() {
  const metric = $("#live-metric").value;
  const info = METRICS[metric];
  const now = Date.now();
  const clock = (at, options) => new Date(at).toLocaleTimeString("fr-FR", options);
  const datasets = [...liveRooms.keys()].sort().map((name) => {
    const room = liveRooms.get(name);
    return {
      label: name,
      data: smooth(room.points, metric),
      borderColor: colorFor(name),
      backgroundColor: colorFor(name),
      borderWidth: 2,
      pointRadius: room.points.length <= 2 ? 4 : 0,
      pointHoverRadius: 5,
      tension: 0.25,
      spanGaps: Math.max(3 * SMOOTH_MS, silenceLimit(room)), // coupure plus longue : la courbe s'interrompt
    };
  });
  const scales = axes({ valueTitle: info.unit, beginAtZero: false });
  Object.assign(scales.y, liveScale(datasets, metric));
  scales.x = {
    ...scales.x,
    type: "linear", // instants en millisecondes : l'écart entre deux points reste exact
    min: now - WINDOW_MS,
    max: now,
    ticks: {
      stepSize: 3 * 60_000,
      maxRotation: 0,
      callback: (at) => clock(at, { hour: "2-digit", minute: "2-digit" }),
    },
  };
  const options = {
    animation: false, // redessiné chaque seconde : une animation ne finirait jamais
    parsing: false,
    interaction: { mode: "nearest", axis: "x", intersect: false },
    scales,
    plugins: {
      crosshair: { enabled: true },
      threshold: metric === "co2_ppm" ? { value: 1000, label: "Seuil 1000 ppm" } : {},
      legend: { position: "top", labels: { boxWidth: 16, boxHeight: 3 } },
      tooltip: {
        callbacks: {
          title: (items) => (items.length ? clock(items[0].parsed.x) : ""),
          label: (item) => ` ${format(item.parsed.y, info.decimals)} ${info.unit}  ${item.dataset.label}`,
        },
      },
    },
  };
  // Seuil hors de l'échelle : le dire, au lieu d'écraser les courbes pour le montrer.
  const thresholdHidden = metric === "co2_ppm" && scales.y.max < 1000;
  $("#live-chart-hint").textContent =
    `Moyenne par tranche de ${SMOOTH_MS / 1000} s ; l'échelle s'adapte aux valeurs.` +
    (thresholdHidden ? " Le seuil de 1000 ppm est au-dessus du graphique." : "");
  $("#live-chart-title").textContent = `15 dernières minutes : ${info.label} (${info.unit})`;
  if (liveChart) {
    liveChart.data.datasets = datasets;
    liveChart.options = options;
    liveChart.update("none");
  } else {
    liveChart = new Chart($("#live-chart"), { type: "line", data: { datasets }, options });
  }
}

// Cartes, chiffres et journal : à chaque mesure. En pause, les données continuent d'arriver.
function renderLive() {
  if (livePaused || $("#live-view").hidden) return;
  renderCards();
  renderLiveKpis();
  renderFeed();
}

// Chaque seconde : faire avancer les âges et les courbes, oublier ce qui sort de la fenêtre.
setInterval(() => {
  if ($("#live-view").hidden) return;
  const now = Date.now();
  liveArrivals = liveArrivals.filter((at) => at > now - 60_000);
  for (const room of liveRooms.values()) {
    while (room.points.length && room.points[0].at < now - WINDOW_MS) room.points.shift();
  }
  if (livePaused || document.visibilityState !== "visible") return;
  renderCards();
  renderLiveKpis();
  renderLiveChart();
}, 1000);

// ---- Navigation et événements ----
async function showLive() {
  if (liveSource) return; // déjà ouvert
  followId++; // arrêter le suivi d'un dépôt de l'écran précédent
  currentDataset = null;
  closeRoom();
  showScreen("#live-view");
  history.replaceState(null, "", "#temps-reel");
  window.scrollTo(0, 0);
  message.textContent = "";
  liveFeed = [];
  liveArrivals = [];
  liveDelay = null;
  const session = liveSession;
  setLink("connecting");
  try {
    // Mêmes couleurs que le tableau de bord : d'après toutes les salles connues, triées.
    const all = await request("/api/dashboard/summary");
    for (const r of all.rooms) colorFor(r.room);
  } catch {
    // API arrêtée : la connexion ci-dessous l'affichera et réessaiera seule.
  }
  if (session !== liveSession || liveSource) return;
  connectLive();
  renderLive();
  renderLiveChart();
}

function togglePause() {
  livePaused = !livePaused;
  $("#live-pause").textContent = livePaused ? "Reprendre" : "Mettre en pause";
  renderLive();
}

$("#tab-live").addEventListener("click", showLive);
$("#live-pause").addEventListener("click", togglePause);
$("#live-metric").addEventListener("change", renderLiveChart);
// Écran quitté : fermer la connexion, le serveur ne garde rien d'ouvert inutilement.
document.addEventListener("screenchange", (event) => {
  if (event.detail !== "#live-view") disconnectLive();
});

if (location.hash === "#temps-reel") showLive();
