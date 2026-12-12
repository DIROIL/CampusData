"use strict";
// Tableau de bord : lit les agrégats de /api/dashboard/* (calculés par PostgreSQL)
// et les dessine avec Chart.js. Utilise request(), toIso(), message, showScreen()
// et closeRoom() définis dans app.js (chargé avant ce fichier).

// ---- Couleurs : palette de référence vérifiée pour les daltoniens (ordre fixe) ----
const INK = "#191919"; // texte principal des graphiques
const INK_2 = "#666666"; // axes, légendes
const GRID = "#e7e7e7"; // quadrillage discret
const AXIS = "#c2c2c2"; // ligne de base
// Une couleur par salle, attribuée dans cet ordre et jamais recyclée.
const SERIES = ["#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac", "#008a17", "#6a4ce2", "#ec4647"];
const OTHER = "#9c9c9c"; // au-delà de 8 salles
const STATUS = { good: "#0aac23", warning: "#fbb315", critical: "#dc3c3d" };
// Rampe d'un seul bleu, du clair (faible) au foncé (élevé) : la carte de chaleur.
const RAMP = ["#cce3fd", "#9dc8f7", "#6aabf1", "#338ced", "#2370cd", "#1757ac", "#0e3d7e"];

const METRICS = {
  co2_ppm: { label: "CO₂", unit: "ppm", decimals: 0, field: "co2_avg" },
  temperature_c: { label: "Température", unit: "°C", decimals: 1, field: "temperature_avg" },
  humidity_pct: { label: "Humidité", unit: "%", decimals: 1, field: "humidity_avg" },
};
const WEEKDAYS = ["Lundi", "Mardi", "Mercredi", "Jeudi", "Vendredi", "Samedi", "Dimanche"];
const STREAM_DATASET = "Flux capteurs (Kafka)";
const PERIOD_DAYS = { "24h": 1, "7d": 7, "30d": 30 };
const DAY_MS = 86_400_000;

const charts = {}; // graphiques déjà créés : on les met à jour au lieu de les recréer
const roomColors = new Map(); // salle → couleur, fixée une fois : un filtre ne repeint jamais une salle
let dashRequest = 0; // numéro du dernier chargement : une réponse plus ancienne est ignorée
let dashboardReady = false;

const $ = (selector) => document.querySelector(selector);

// ---- Réglages communs de Chart.js ----
Chart.defaults.font.family = 'system-ui, -apple-system, "Segoe UI", sans-serif';
Chart.defaults.color = INK_2;
Chart.defaults.borderColor = GRID;
Chart.defaults.locale = "fr-FR"; // virgule décimale dans les infobulles
Chart.defaults.maintainAspectRatio = false; // la hauteur vient du CSS (.chart-box)
Object.assign(Chart.defaults.plugins.tooltip, {
  backgroundColor: "#ffffff",
  titleColor: INK,
  bodyColor: INK,
  borderColor: "rgba(11, 11, 11, 0.10)",
  borderWidth: 1,
  padding: 10,
  boxPadding: 4,
});
if (window.matchMedia("(prefers-reduced-motion: reduce)").matches) Chart.defaults.animation = false;

// Ligne de seuil horizontale (ex. 1000 ppm), activée par options.plugins.threshold.value.
Chart.register({
  id: "threshold",
  afterDatasetsDraw(chart, _args, options) {
    if (options.value == null) return;
    const { ctx, chartArea: area, scales } = chart;
    const y = scales.y.getPixelForValue(options.value);
    if (y < area.top || y > area.bottom) return;
    ctx.save();
    ctx.strokeStyle = INK;
    ctx.lineWidth = 1;
    ctx.setLineDash([4, 4]);
    ctx.beginPath();
    ctx.moveTo(area.left, y);
    ctx.lineTo(area.right, y);
    ctx.stroke();
    ctx.fillStyle = INK;
    ctx.font = `12px ${Chart.defaults.font.family}`;
    ctx.textAlign = "right";
    ctx.fillText(options.label, area.right, y - 5);
    ctx.restore();
  },
});

// Trait vertical qui suit la souris sur les courbes (options.plugins.crosshair.enabled).
Chart.register({
  id: "crosshair",
  afterDatasetsDraw(chart, _args, options) {
    const active = chart.tooltip && chart.tooltip.getActiveElements();
    if (!options.enabled || !active || active.length === 0) return;
    const { ctx, chartArea: area } = chart;
    const x = active[0].element.x;
    ctx.save();
    ctx.strokeStyle = AXIS;
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.moveTo(x, area.top);
    ctx.lineTo(x, area.bottom);
    ctx.stroke();
    ctx.restore();
  },
});

// ---- Petits outils ----
function colorFor(room) {
  if (!roomColors.has(room)) roomColors.set(room, SERIES[roomColors.size] ?? OTHER);
  return roomColors.get(room);
}

function format(value, decimals = 0) {
  if (value == null) return "—";
  return Number(value).toLocaleString("fr-FR", {
    minimumFractionDigits: decimals,
    maximumFractionDigits: decimals,
  });
}

function option(value, text) {
  const element = document.createElement("option");
  element.value = value;
  element.textContent = text;
  return element;
}

// Axes discrets : quadrillage fin sur l'axe des valeurs, aucun sur l'axe des catégories.
function axes({ valueTitle = "", categoryTitle = "", horizontal = false, stacked = false, beginAtZero = true } = {}) {
  const value = {
    beginAtZero,
    stacked,
    grid: { color: GRID },
    border: { color: AXIS },
    title: { display: Boolean(valueTitle), text: valueTitle },
  };
  const category = {
    stacked,
    grid: { display: false },
    border: { color: AXIS },
    ticks: { autoSkip: true, maxRotation: 0 },
    title: { display: Boolean(categoryTitle), text: categoryTitle },
  };
  return horizontal ? { x: value, y: category } : { x: category, y: value };
}

// Ajouter des réglages à l'axe vertical des valeurs.
function withValueAxis(scales, extra) {
  return { ...scales, y: { ...scales.y, ...extra } };
}

// Barres fines, bout arrondi de 4 px, posées sur la ligne de base.
function barStyle(color) {
  return { backgroundColor: color, borderRadius: 4, borderSkipped: "start", maxBarThickness: 24 };
}

// Créer le graphique la première fois, puis seulement remplacer ses données.
function draw(id, config, tableHead) {
  const canvas = document.getElementById(id);
  if (charts[id]) {
    charts[id].data = config.data;
    charts[id].options = config.options;
    charts[id].update();
  } else {
    charts[id] = new Chart(canvas, config);
  }
  fillDataTable(canvas, config.data, tableHead);
}

// « Voir les données » : les mêmes valeurs dans un tableau (lecteurs d'écran, impression).
function fillDataTable(canvas, data, firstHeader) {
  const wrap = canvas.closest(".chart-card").querySelector(".data-view .table-wrap");
  const table = document.createElement("table");
  const head = document.createElement("tr");
  for (const title of [firstHeader, ...data.datasets.map((d) => d.label)]) {
    const th = document.createElement("th");
    th.scope = "col";
    th.textContent = title;
    head.append(th);
  }
  table.createTHead().append(head);
  const body = table.createTBody();
  data.labels.forEach((label, index) => {
    const row = document.createElement("tr");
    const value = (v) => (v == null ? "—" : Number(v).toLocaleString("fr-FR", { maximumFractionDigits: 1 }));
    row.append(cell(label), ...data.datasets.map((d) => cell(value(d.data[index]))));
    body.append(row);
  });
  if (data.labels.length === 0) {
    const row = document.createElement("tr");
    const td = cell("Aucune donnée.");
    td.colSpan = data.datasets.length + 1;
    row.append(td);
    body.append(row);
  }
  wrap.replaceChildren(table);
}

// ---- Filtres → paramètres de l'URL ----
function periodRange() {
  const period = $("#dash-period").value;
  if (period === "all") return [null, null];
  if (period === "custom") return [toIso($("#dash-from").value), toIso($("#dash-to").value)];
  return [new Date(Date.now() - PERIOD_DAYS[period] * DAY_MS).toISOString(), null];
}

function scopeParams({ room = true, period = true } = {}) {
  const params = new URLSearchParams();
  if ($("#dash-dataset").value) params.set("dataset_id", $("#dash-dataset").value);
  if ($("#dash-ingestion").value) params.set("ingestion_id", $("#dash-ingestion").value);
  if (room && $("#dash-room").value) params.set("room", $("#dash-room").value);
  if (period) {
    const [from, to] = periodRange();
    if (from) params.set("from", from);
    if (to) params.set("to", to);
  }
  return params;
}

// ---- Listes déroulantes ----
async function loadDatasetOptions() {
  const datasets = await request("/api/datasets");
  const select = $("#dash-dataset");
  const previous = select.value;
  select.replaceChildren(
    option("", "Tous les jeux"),
    ...datasets.map((d) => option(d.id, `${d.name} (${d.measurement_count} mesures)`)),
  );
  if (!dashboardReady) {
    // Premier affichage : le flux temps réel s'il existe, sinon tous les jeux sur toute la période.
    const stream = datasets.find((d) => d.name === STREAM_DATASET);
    select.value = stream ? stream.id : "";
    if (!stream) $("#dash-period").value = "all";
  } else {
    select.value = datasets.some((d) => d.id === previous) ? previous : "";
  }
}

async function loadIngestionOptions() {
  const select = $("#dash-ingestion");
  const datasetId = $("#dash-dataset").value;
  const previous = select.value;
  select.replaceChildren(option("", "Tous les dépôts"));
  select.disabled = !datasetId; // un dépôt appartient toujours à un jeu
  if (!datasetId) return;
  const ingestions = await request(`/api/datasets/${datasetId}/ingestions?status=succeeded`);
  for (const ingestion of ingestions) {
    const date = new Date(ingestion.created_at).toLocaleString("fr-FR");
    select.append(option(ingestion.id, `${ingestion.filename} (${date})`));
  }
  select.value = ingestions.some((i) => i.id === previous) ? previous : "";
}

// Les salles présentes dans le jeu ou le dépôt choisi, sans tenir compte des dates.
async function loadRoomOptions() {
  const select = $("#dash-room");
  const previous = select.value;
  const summary = await request(`/api/dashboard/summary?${scopeParams({ room: false, period: false })}`);
  select.replaceChildren(option("", "Toutes les salles"), ...summary.rooms.map((r) => option(r.room, r.room)));
  select.value = summary.rooms.some((r) => r.room === previous) ? previous : "";
}

// ---- Chargement et dessin ----
async function loadDashboard() {
  const mine = ++dashRequest;
  const params = scopeParams();
  const metric = $("#dash-metric").value;
  let summary, series, histogram, heatmap, quality;
  try {
    summary = await request(`/api/dashboard/summary?${params}`);
    // Par heure si les données couvrent au plus 7 jours, sinon par jour.
    const span = summary.measurements
      ? new Date(summary.last_measured_at) - new Date(summary.first_measured_at)
      : 0;
    const bucket = span <= 7 * DAY_MS ? "hour" : "day";
    [series, histogram, heatmap, quality] = await Promise.all([
      request(`/api/dashboard/timeseries?${params}&bucket=${bucket}`),
      request(`/api/dashboard/histogram?${params}&metric=${metric}`),
      request(`/api/dashboard/heatmap?${params}&metric=${metric}`),
      request(`/api/dashboard/quality?${scopeParams({ room: false, period: false })}`),
    ]);
  } catch (error) {
    if (mine === dashRequest) message.textContent = error.message; // ex. 422 si la période est inversée
    return;
  }
  if (mine !== dashRequest) return; // un chargement plus récent a été demandé
  message.textContent = "";
  renderKpis(summary);
  renderRooms(summary);
  renderThreshold(summary);
  renderSeries(series, metric);
  renderHistogram(histogram, metric);
  renderQuality(quality);
  renderHeatmap(heatmap, metric);
  const time = new Date().toLocaleTimeString("fr-FR");
  $("#dash-updated").textContent = summary.measurements
    ? `Mis à jour à ${time}.`
    : `Mis à jour à ${time} : aucune mesure sur ce périmètre et cette période.`;
}

// Statut de la qualité de l'air : toujours un symbole et un mot, jamais la couleur seule.
function airStatus(percent) {
  if (percent == null) return null;
  if (percent <= 10) return { level: "good", text: "✓ Air sain" };
  if (percent <= 30) return { level: "warning", text: "! À surveiller" };
  return { level: "critical", text: "✕ Aérer plus souvent" };
}

function renderKpis(s) {
  const empty = s.measurements === 0;
  const last = empty ? "—" : new Date(s.last_measured_at).toLocaleString("fr-FR");
  const tiles = [
    { label: "Mesures", value: format(s.measurements), note: `${s.rooms_count} salle${s.rooms_count > 1 ? "s" : ""}` },
    { label: "CO₂ moyen", value: `${format(s.co2_avg)} ppm`, note: `maximum ${format(s.co2_max)} ppm` },
    {
      label: `Au-dessus de ${s.co2_threshold} ppm`,
      value: `${format(s.co2_above_threshold_pct, 1)} %`,
      note: "des mesures",
      status: airStatus(s.co2_above_threshold_pct),
    },
    {
      label: "Température moyenne",
      value: `${format(s.temperature_avg, 1)} °C`,
      note: `de ${format(s.temperature_min, 1)} à ${format(s.temperature_max, 1)} °C`,
    },
    { label: "Humidité moyenne", value: `${format(s.humidity_avg, 1)} %`, note: "confort : 40 à 60 %" },
    { label: "Dernière mesure", value: last, note: empty ? "" : `depuis le ${new Date(s.first_measured_at).toLocaleDateString("fr-FR")}`, small: true },
  ];
  const nodes = tiles.map((tile) => {
    const box = document.createElement("div");
    box.className = "kpi";
    const label = document.createElement("p");
    label.className = "kpi-label";
    label.textContent = tile.label;
    const value = document.createElement("p");
    value.className = tile.small ? "kpi-value small" : "kpi-value";
    value.textContent = empty && !tile.small && tile.label !== "Mesures" ? "—" : tile.value;
    const note = document.createElement("p");
    note.className = "kpi-note";
    note.textContent = tile.note;
    box.append(label, value, note);
    if (tile.status && !empty) {
      const status = document.createElement("p");
      status.className = "kpi-status";
      status.dataset.level = tile.status.level;
      status.textContent = tile.status.text;
      box.append(status);
    }
    return box;
  });
  $("#dash-kpis").replaceChildren(...nodes);
}

function renderRooms(s) {
  const highest = Math.max(0, ...s.rooms.map((r) => r.co2_avg));
  draw(
    "chart-rooms",
    {
      type: "bar",
      data: {
        labels: s.rooms.map((r) => r.room),
        datasets: [{ label: "CO₂ moyen (ppm)", data: s.rooms.map((r) => r.co2_avg), ...barStyle(SERIES[0]) }],
      },
      options: {
        scales: withValueAxis(axes({ valueTitle: "ppm" }), { suggestedMax: Math.max(1100, highest) }), // seuil toujours visible
        plugins: {
          legend: { display: false }, // une seule série : le titre la nomme
          threshold: { value: s.co2_threshold, label: `Seuil ${s.co2_threshold} ppm` },
          tooltip: { callbacks: { label: (item) => `${format(item.raw, 1)} ppm` } },
        },
      },
    },
    "Salle",
  );
}

function renderThreshold(s) {
  draw(
    "chart-threshold",
    {
      type: "bar",
      data: {
        labels: s.rooms.map((r) => r.room),
        datasets: [
          { label: `Mesures au-dessus de ${s.co2_threshold} ppm (%)`, data: s.rooms.map((r) => r.co2_above_threshold_pct), ...barStyle(SERIES[0]) },
        ],
      },
      options: {
        scales: withValueAxis(axes(), { max: 100, ticks: { callback: (v) => `${v} %` } }),
        plugins: {
          legend: { display: false },
          tooltip: { callbacks: { label: (item) => `${format(item.raw, 1)} % des mesures` } },
        },
      },
    },
    "Salle",
  );
}

function renderSeries(result, metric) {
  const info = METRICS[metric];
  const hourly = result.bucket === "hour";
  const starts = [...new Set(result.points.map((p) => p.start))].sort();
  const position = new Map(starts.map((start, index) => [start, index]));
  const rooms = [...new Set(result.points.map((p) => p.room))].sort();
  const datasets = rooms.map((room) => {
    const values = new Array(starts.length).fill(null); // null : pas de mesure, la courbe s'interrompt
    for (const p of result.points) if (p.room === room) values[position.get(p.start)] = p[info.field];
    const color = colorFor(room);
    return {
      label: room,
      data: values,
      borderColor: color,
      backgroundColor: color,
      borderWidth: 2,
      tension: 0.25,
      pointRadius: starts.length <= 2 ? 4 : 0, // un seul point : le montrer
      pointHoverRadius: 5,
      pointBorderColor: "#ffffff",
      pointBorderWidth: 2,
      borderCapStyle: "round",
      borderJoinStyle: "round",
    };
  });
  const labelFormat = hourly
    ? { day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit" }
    : { weekday: "short", day: "2-digit", month: "2-digit" };
  const labels = starts.map((start) => new Date(start).toLocaleString("fr-FR", labelFormat));
  $("#series-title").textContent = `Évolution : ${info.label} (${info.unit})`;
  $("#series-hint").textContent = `Moyenne ${hourly ? "par heure" : "par jour"}, une courbe par salle, heure de Paris.`;
  draw(
    "chart-series",
    {
      type: "line",
      data: { labels, datasets },
      options: {
        interaction: { mode: "index", intersect: false }, // une infobulle avec toutes les salles
        scales: axes({ valueTitle: info.unit, beginAtZero: false }),
        plugins: {
          crosshair: { enabled: true },
          legend: { display: datasets.length >= 2, position: "top", labels: { boxWidth: 16, boxHeight: 3 } }, // trait de la couleur de la salle
          tooltip: {
            callbacks: {
              label: (item) => ` ${format(item.raw, info.decimals || 1)} ${info.unit}  ${item.dataset.label}`,
            },
          },
        },
      },
    },
    hourly ? "Heure" : "Jour",
  );
}

function renderHistogram(result, metric) {
  const info = METRICS[metric];
  const decimals = result.width < 1 ? 1 : 0;
  const labels = result.bins.map((b) => `${format(b.start, decimals)}–${format(b.end, decimals)}`);
  $("#histogram-title").textContent = `Répartition : ${info.label} (${info.unit})`;
  $("#histogram-hint").textContent = `Nombre de mesures par tranche de ${format(result.width, decimals)} ${info.unit}.`;
  draw(
    "chart-histogram",
    {
      type: "bar",
      data: {
        labels,
        datasets: [
          {
            label: "Mesures",
            data: result.bins.map((b) => b.count),
            backgroundColor: SERIES[0],
            borderRadius: 4,
            borderSkipped: "start",
            categoryPercentage: 1, // tranches côte à côte…
            barPercentage: 0.92, // …séparées par un mince espace
          },
        ],
      },
      options: {
        scales: axes({ valueTitle: "mesures", categoryTitle: `${info.label} (${info.unit})` }),
        plugins: {
          legend: { display: false },
          tooltip: {
            callbacks: {
              title: (items) => `${items[0].label} ${info.unit}`,
              label: (item) => `${format(item.raw)} mesure${item.raw > 1 ? "s" : ""}`,
            },
          },
        },
      },
    },
    `Tranche (${info.unit})`,
  );
}

function renderQuality(result) {
  const items = result.ingestions;
  const short = (text) => (text.length > 30 ? `${text.slice(0, 29)}…` : text);
  // Hauteur selon le nombre de dépôts : une barre lisible par dépôt.
  document.getElementById("chart-quality").parentElement.style.height = `${Math.max(220, 46 * items.length + 90)}px`;
  const segment = (label, key, color) => ({
    label,
    data: items.map((i) => i[key] ?? 0),
    backgroundColor: color,
    borderColor: "#ffffff", // fin liseré blanc entre deux segments
    borderWidth: { right: 2 },
    borderSkipped: false,
    maxBarThickness: 24,
  });
  draw(
    "chart-quality",
    {
      type: "bar",
      data: {
        labels: items.map((i) => `${i.filename} — ${i.dataset_name}`),
        datasets: [
          segment("Acceptées", "rows_accepted", STATUS.good),
          segment("Doublons", "rows_duplicate", STATUS.warning),
          segment("Rejetées", "rows_rejected", STATUS.critical),
        ],
      },
      options: {
        indexAxis: "y",
        scales: {
          ...axes({ horizontal: true, stacked: true, valueTitle: "lignes" }),
          y: {
            ...axes({ horizontal: true, stacked: true }).y,
            ticks: {
              callback(value) {
                return short(this.getLabelForValue(value)); // nom complet dans l'infobulle et le tableau
              },
            },
          },
        },
        plugins: {
          legend: { position: "top", labels: { usePointStyle: true, pointStyle: "rectRounded" } },
          tooltip: { callbacks: { label: (item) => ` ${format(item.raw)} ${item.dataset.label.toLowerCase()}` } },
        },
      },
    },
    "Dépôt",
  );
}

// Carte de chaleur en tableau HTML : 7 jours × 24 heures, une seule teinte de bleu.
function renderHeatmap(result, metric) {
  const info = METRICS[metric];
  $("#heatmap-title").textContent = `${info.label} moyen par jour et par heure`;
  const values = result.cells.map((c) => c.avg);
  const low = Math.min(...values);
  const high = Math.max(...values);
  const step = (value) => (high === low ? 3 : Math.min(RAMP.length - 1, Math.floor(((value - low) / (high - low)) * RAMP.length)));
  const byKey = new Map(result.cells.map((c) => [`${c.weekday}-${c.hour}`, c]));

  const head = document.createElement("tr");
  const corner = document.createElement("th");
  corner.scope = "col";
  corner.append(Object.assign(document.createElement("span"), { className: "visually-hidden", textContent: "Jour" }));
  head.append(corner);
  for (let hour = 0; hour < 24; hour++) {
    const th = document.createElement("th");
    th.scope = "col";
    th.textContent = hour % 3 === 0 ? `${hour}h` : "";
    th.append(Object.assign(document.createElement("span"), { className: "visually-hidden", textContent: hour % 3 === 0 ? "" : `${hour}h` }));
    head.append(th);
  }
  const rows = WEEKDAYS.map((name, index) => {
    const row = document.createElement("tr");
    const th = document.createElement("th");
    th.scope = "row";
    th.textContent = name.slice(0, 3);
    row.append(th);
    for (let hour = 0; hour < 24; hour++) {
      const td = document.createElement("td");
      const c = byKey.get(`${index + 1}-${hour}`);
      const text = c
        ? `${name} ${hour}h : ${format(c.avg, info.decimals)} ${info.unit} (${c.measurements} mesures)`
        : `${name} ${hour}h : aucune mesure`;
      td.title = text; // infobulle au survol
      const hidden = document.createElement("span");
      hidden.className = "visually-hidden";
      hidden.textContent = c ? `${format(c.avg, info.decimals)} ${info.unit}` : "aucune mesure";
      td.append(hidden);
      if (c) td.style.backgroundColor = RAMP[step(c.avg)];
      row.append(td);
    }
    return row;
  });
  const thead = document.createElement("thead");
  thead.append(head);
  const tbody = document.createElement("tbody");
  tbody.append(...rows);
  $("#heatmap").replaceChildren(thead, tbody);

  // Légende de l'échelle : valeur basse → valeur haute.
  const legend = $("#heatmap-legend");
  if (values.length === 0) {
    legend.textContent = "Aucune mesure sur ce périmètre.";
    return;
  }
  const swatches = RAMP.map((color) => {
    const swatch = document.createElement("span");
    swatch.className = "swatch";
    swatch.style.backgroundColor = color;
    return swatch;
  });
  legend.replaceChildren(
    `${format(low, info.decimals)} ${info.unit}`,
    Object.assign(document.createElement("span"), { className: "ramp" }),
    `${format(high, info.decimals)} ${info.unit}`,
  );
  legend.querySelector(".ramp").append(...swatches);
}

// ---- Navigation et événements ----
async function showDashboard() {
  followId++; // arrêter le suivi d'un dépôt de l'écran précédent
  currentDataset = null;
  closeRoom();
  showScreen("#dashboard-view");
  history.replaceState(null, "", "#tableau-de-bord"); // adresse à mettre en favori
  window.scrollTo(0, 0);
  message.textContent = "";
  try {
    const first = !dashboardReady;
    await loadDatasetOptions();
    if (first) {
      // Couleurs fixées une fois, d'après toutes les salles connues, triées.
      const all = await request("/api/dashboard/summary");
      for (const r of all.rooms) colorFor(r.room);
      dashboardReady = true;
    }
    await loadIngestionOptions();
    await loadRoomOptions();
    if (first && $("#dash-period").value === "24h") {
      // Simulateur arrêté : aucune mesure récente, on montre plutôt toute la période.
      const recent = await request(`/api/dashboard/summary?${scopeParams()}`);
      if (recent.measurements === 0) $("#dash-period").value = "all";
    }
  } catch (error) {
    message.textContent = error.message;
    return;
  }
  toggleCustomDates();
  loadDashboard();
}

function toggleCustomDates() {
  const custom = $("#dash-period").value === "custom";
  for (const field of document.querySelectorAll("[data-custom]")) field.hidden = !custom;
}

async function changeScope(withIngestions) {
  try {
    if (withIngestions) await loadIngestionOptions();
    await loadRoomOptions();
  } catch (error) {
    message.textContent = error.message;
    return;
  }
  loadDashboard();
}

$("#tab-dashboard").addEventListener("click", showDashboard);
$("#dash-dataset").addEventListener("change", () => changeScope(true));
$("#dash-ingestion").addEventListener("change", () => changeScope(false));
$("#dash-room").addEventListener("change", loadDashboard);
$("#dash-metric").addEventListener("change", loadDashboard);
$("#dash-period").addEventListener("change", () => {
  toggleCustomDates();
  if ($("#dash-period").value !== "custom") loadDashboard(); // dates personnalisées : attendre « Actualiser »
});
$("#dash-filters").addEventListener("submit", (event) => {
  event.preventDefault();
  loadDashboard();
});

// Temps réel : recharger chaque minute, seulement si le tableau de bord est affiché,
// l'onglet du navigateur visible et la case cochée.
setInterval(() => {
  const visible = !$("#dashboard-view").hidden && document.visibilityState === "visible";
  if (visible && $("#dash-auto").checked) loadDashboard();
}, 60_000);

// Ouvrir directement le tableau de bord si l'adresse se termine par #tableau-de-bord.
if (location.hash === "#tableau-de-bord") showDashboard();
