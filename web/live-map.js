"use strict";
// Carte des salles (écran « Temps réel »), dessinée avec D3 (web/vendor, servi par notre Nginx).
// Plan SCHÉMATIQUE : les salles sont regroupées par bâtiment (lettre du nom) et une grande salle
// occupe plus de place. Ce n'est pas la position réelle des pièces.
// live.js appelle renderLiveMap() ; les mêmes valeurs sont écrites dans les cartes.

// Nombre de places, comme ROOMS dans api/app/simulator.py. Salle inconnue : taille par défaut.
const ROOM_SEATS = { A101: 30, A102: 30, B201: 35, B202: 24, C301: 120, C302: 12 };
const DEFAULT_SEATS = 30;

// Couleur continue selon le CO₂ ; teintes claires pour que le texte reste lisible dessus.
const MAP_STOPS = [400, 1000, 1500, 2000];
const MAP_COLORS = ["#d3efda", "#fdeaa8", "#f5aaa3", "#e67f79"];
const SILENT_COLOR = "#e6e9ee";
const mapColor = d3.scaleLinear().domain(MAP_STOPS).range(MAP_COLORS).clamp(true);

// Calculer la place de chaque salle dans width × height.
function mapLayout(rooms, width, height) {
  const buildings = d3.group(rooms, (room) => room.name.match(/^\p{L}+/u)?.[0] ?? "");
  const tree = d3
    .hierarchy({
      children: [...buildings].map(([building, children]) => ({ building, children })),
    })
    // Racine carrée : sans elle, l'amphithéâtre (120 places) écraserait les autres salles.
    .sum((node) => (node.name ? Math.sqrt(ROOM_SEATS[node.name] ?? DEFAULT_SEATS) : 0));
  // Bâtiments côte à côte sur grand écran, empilés sur téléphone.
  const between = width >= 600 ? d3.treemapDice : d3.treemapSlice;
  return d3
    .treemap()
    .size([width, height])
    .tile((node, ...box) => (node.depth === 0 ? between : d3.treemapSquarify)(node, ...box))
    .paddingInner((node) => (node.depth === 0 ? 14 : 6))
    .paddingTop((node) => (node.depth === 1 ? 26 : 0)) // place du nom du bâtiment
    .round(true)(tree);
}

// rooms : [{ name, co2, level, text, silent }], triées par nom.
function renderLiveMap(rooms) {
  const box = $("#live-map");
  const width = box.clientWidth;
  if (width === 0) return; // écran masqué
  const height = width >= 600 ? 260 : 460;
  const root = mapLayout(rooms, width, height);
  const svg = d3.select(box).selectAll("svg").data([null]).join("svg")
    .attr("role", "img")
    .attr("aria-label", "Plan schématique des salles, colorées selon leur CO₂ ; mêmes valeurs dans les cartes")
    .attr("width", width)
    .attr("height", height);

  svg.selectAll("text.building")
    .data(root.children ?? [], (node) => node.data.building)
    .join("text")
    .attr("class", "building")
    .attr("x", (node) => node.x0)
    .attr("y", (node) => node.y0 + 17)
    .text((node) => (node.data.building ? `Bâtiment ${node.data.building}` : "Autres salles"));

  const tiles = svg.selectAll("g.room")
    .data(rooms.length ? root.leaves() : [], (node) => node.data.name)
    .join((enter) => {
      const tile = enter.append("g").attr("class", "room");
      tile.append("rect").attr("rx", 6).attr("fill", SILENT_COLOR);
      tile.append("text").attr("class", "map-name").attr("x", 10).attr("y", 21);
      tile.append("text").attr("class", "map-value").attr("x", 10).attr("y", 43);
      tile.append("text").attr("class", "map-status").attr("x", 10).attr("y", 62);
      return tile;
    })
    .attr("transform", (node) => `translate(${node.x0},${node.y0})`);

  tiles.select("rect")
    .attr("width", (node) => node.x1 - node.x0)
    .attr("height", (node) => node.y1 - node.y0)
    .classed("silent", (node) => node.data.silent)
    // Couleur posée tout de suite ; le fondu est fait par le CSS (.live-map rect).
    .attr("fill", (node) => (node.data.silent ? SILENT_COLOR : mapColor(node.data.co2)));
  tiles.select(".map-name").text((node) => node.data.name);
  // Case étroite : sans unité, et le symbole seul (✓ ! ✕) ; la carte de la salle dit tout.
  tiles.select(".map-value").text((node) => {
    if (node.data.co2 == null) return "—";
    return node.x1 - node.x0 >= 120 ? `${format(node.data.co2)} ppm` : format(node.data.co2);
  });
  tiles.select(".map-status").text((node) => {
    const { silent, text } = node.data;
    if (node.x1 - node.x0 >= 160) return text;
    return silent ? "Muette" : text.split(" ")[0];
  });
}

// Légende : la même échelle de couleurs, avec ses seuils.
function drawMapLegend() {
  const legend = d3.select("#live-map-legend");
  const span = MAP_STOPS.at(-1) - MAP_STOPS[0];
  const percent = (value) => `${((value - MAP_STOPS[0]) / span) * 100}%`;
  legend.append("div")
    .attr("class", "map-ramp")
    .style("background", `linear-gradient(90deg, ${MAP_STOPS.map((v, i) => `${MAP_COLORS[i]} ${percent(v)}`)})`);
  legend.append("div")
    .attr("class", "map-ticks")
    .selectAll("span")
    .data(MAP_STOPS)
    .join("span")
    .style("left", percent)
    .text((value) => (value === MAP_STOPS.at(-1) ? `${format(value)} ppm et +` : format(value)));
}
drawMapLegend();

// Largeur modifiée (fenêtre, rotation du téléphone) : replacer les salles.
new ResizeObserver(() => renderLive()).observe($("#live-map"));
