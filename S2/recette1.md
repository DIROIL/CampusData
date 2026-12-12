# Recette 1 : améliorations après la S2

**Équipe :** Keumouo Diroil. **Date :** 2026-12-12.
**Exécutant/relecteur :** Keumouo Diroil.
**Point de départ :** commit `7eeebc3` (`docs: maj recette S2`), dont la recette est `documents/recette.md`.
**Commits applicatifs recettés :**

| Commit | Contenu |
|---|---|
| `ff9c858` | Simulateur réaliste : 6 salles, une mesure par minute, 24 h/24 |
| `f802ce9` | Mesures d'une salle avec pagination (`GET /api/measurements`) et ses tests |
| `907886d` | API du tableau de bord : 5 routes et leurs tests |
| `0460b7d` | Écran « Tableau de bord » (onglets, filtres, graphiques Chart.js) |

**Digests API/web :** non applicable : aucune image construite, l'API tourne sur le poste (S1-S2).

Ce document décrit les quatre améliorations (ce qui a changé, comment cela marche, pourquoi),
puis les cas de recette et leurs résultats. Il complète `documents/recette.md` sans le remplacer :
les cas US01 à US09 et le flux Kafka de la S2 restent valables.

---

## 1. Les améliorations

### 1.1 Simulateur de capteurs réaliste (`api/app/simulator.py`)

**Avant :** 3 salles, une mesure toutes les 10 s, valeurs tirées au hasard (le CO₂ pouvait
sauter de 420 à 1400 ppm en 10 s), horodatage calculé.

**Maintenant :**

- **6 salles** avec un type et une capacité : A101, A102 (30 places), B201 (35), B202 (salle
  informatique, 24), C301 (amphithéâtre, 120), C302 (salle de réunion, 12).
- **Une mesure par salle et par minute, 24 h/24, 7 j/7** : lancement par `python -m app.simulator`,
  arrêt par Ctrl+C. Les capteurs mesurent aussi la nuit et le week-end ; l'emploi du temps ne
  change que les valeurs.
- **Métronome :** chaque tour part à l'instant prévu (`début + n × 60 s`) et non après « 60 s
  d'attente » : les retards ne s'accumulent pas au fil des heures.
- **Modèle physique simple, à l'heure de Paris :**
  - météo extérieure d'un climat tempéré français (moyennes mensuelles, cycle jour/nuit,
    dérive sur quelques jours) ;
  - occupation selon l'emploi du temps (lundi-vendredi, 8 h-12 h et 13 h 30-17 h 30) ;
  - température : chauffage d'octobre à avril (19,5 °C en journée, 16,5 °C la nuit et le
    week-end), jamais sous 15 °C le reste de l'année ; les occupants réchauffent la salle ;
  - CO₂ : monte pendant les cours (respiration), redescend vers 420 ppm (ventilation) ;
  - humidité : calculée à partir de l'eau contenue dans l'air ; elle baisse quand on chauffe.
  - Chaque valeur évolue progressivement, avec un petit bruit de capteur.
- **Kafka plus fiable :** `enable.idempotence` (une nouvelle tentative réseau n'écrit pas deux
  fois le message) et `message.timeout.ms` à 1 h (si Kafka est injoignable, les mesures
  attendent en mémoire au lieu d'être perdues au bout de 5 min).
- **Arrêt propre :** Ctrl+C ou l'arrêt d'un conteneur vident la mémoire vers Kafka avant de quitter.
- **Inchangé :** format du message (les 5 champs du CSV), clé = salle, anomalies du cours
  (5e message invalide, 10e doublon dans chaque bloc de 10). `stream.py`, l'API et la base
  n'ont pas changé.

**Pourquoi :** des données crédibles et corrélées rendent les indicateurs et les graphiques
interprétables. Le jour où un vrai Raspberry Pi est utilisé, seule la fonction qui fabrique les
valeurs (`Campus.measure`) est remplacée par la lecture du capteur ; le reste du programme et de
l'architecture ne change pas.

### 1.2 Mesures d'une salle avec pagination

**API :** `GET /api/measurements`, paramètres tous facultatifs :

| Paramètre | Rôle |
|---|---|
| `dataset_id` / `ingestion_id` | un jeu / un dépôt ; sans eux : tous les jeux |
| `room`, `from`, `to` | mêmes filtres que les indicateurs (`from` inclus, `to` exclu) |
| `page` (défaut 1, min 1), `page_size` (défaut 10, max 100) | la page demandée |

Réponse : `{items, page, page_size, total, pages}`, mesures les plus récentes d'abord.

**Comment :** PostgreSQL compte (`COUNT`) puis découpe (`OFFSET` / `LIMIT`) : seules 10 lignes
voyagent jusqu'au navigateur. Le tri complet (date, salle, identifiant) garantit qu'une mesure
n'apparaît jamais sur deux pages.

**Interface :** dans « Indicateurs », la salle est cliquable ; ses mesures s'affichent dessous
(Date, CO₂, Température, Humidité), 10 par page, avec « ← Précédent », « Page x / y • N mesures »,
« Suivant → » et « Fermer ✕ ». Les dates « Du / Au » s'appliquent aussi au détail.

**Pourquoi :** voir les valeurs réelles d'une salle, et pas seulement ses moyennes, sans
charger des milliers de lignes dans le navigateur.

### 1.3 API du tableau de bord (`api/app/dashboard.py`)

Cinq routes en lecture, avec les **mêmes filtres** que `/api/measurements` :

| Route | Contenu |
|---|---|
| `GET /api/dashboard/summary` | chiffres clés + les mêmes indicateurs par salle, dont le % de mesures au-dessus de 1000 ppm |
| `GET /api/dashboard/timeseries?bucket=hour\|day` | moyennes par salle et par heure (ou par jour) |
| `GET /api/dashboard/histogram?metric=…` | nombre de mesures par tranche (100 ppm, 0,5 °C, 2 %), sans trou |
| `GET /api/dashboard/heatmap?metric=…` | moyenne par jour de la semaine × heure |
| `GET /api/dashboard/quality` | acceptées, rejetées, doublons par dépôt terminé (filtres jeu et dépôt seulement) |

**Comment :** tous les calculs sont faits par PostgreSQL (`GROUP BY`, `AVG`, `date_trunc`,
`floor`), avec les heures et les jours **de Paris**. Les filtres sont écrits une seule fois
(`services.Filters`) et partagés par toutes les routes. Valeur non autorisée → 422 ; jeu ou
dépôt inconnu → 404 ; périmètre vide → valeurs nulles, pas une erreur.

**Pourquoi :** le flux produit 8 640 mesures par jour ; le navigateur ne doit recevoir que des
résultats déjà agrégés.

### 1.4 Écran « Tableau de bord » (`web/dashboard.js`)

- **Onglets** « Jeux de données » / « Tableau de bord » dans le bandeau ; même page, même
  transition que les autres écrans. Adresse directe : `http://127.0.0.1:8080/#tableau-de-bord`.
- **Filtres** sur une ligne : jeu, dépôt, salle, période (24 h, 7 j, 30 j, tout, dates libres),
  grandeur (CO₂, température, humidité).
- **Chiffres clés :** mesures, CO₂ moyen et max, % au-dessus de 1000 ppm avec un statut écrit
  (« ✓ Air sain », « ! À surveiller », « ✕ Aérer plus souvent »), température, humidité,
  dernière mesure.
- **Graphiques :** CO₂ moyen par salle avec la ligne de seuil ; part du temps au-dessus du seuil ;
  courbes dans le temps (une couleur par salle) ; histogramme ; qualité des dépôts (barres
  empilées) ; carte de chaleur jour × heure.
- **Accessibilité :** « Voir les données » sous chaque graphique (le même contenu en tableau) ;
  palette vérifiée pour les daltoniens, couleur fixe par salle ; le sens n'est jamais porté par
  la couleur seule ; animations réduites si le système le demande.
- **Temps réel :** actualisation chaque minute, seulement si l'écran est affiché et la case cochée.
- **Premier affichage :** « Flux capteurs (Kafka) » sur 24 h ; si rien sur 24 h, toute la période.

#### Traçabilité de Chart.js

Chart.js est une bibliothèque **JavaScript** exécutée par le navigateur : elle ne figure pas dans
les `requirements` (réservés aux dépendances Python de l'API). Elle est copiée dans le dépôt et
servie par notre Nginx, sans CDN : l'interface marche sans Internet.

| Élément | Valeur |
|---|---|
| Fichier | `web/vendor/chart.umd.min.js` (licence : `web/vendor/chart.js-LICENSE.md`, MIT) |
| Version | 4.6.3 |
| Source | `https://registry.npmjs.org/chart.js/-/chart.js-4.6.3.tgz` (registre npm officiel) |
| Intégrité de l'archive (SHA-512, vérifiée = valeur publiée par le registre) | `sha512-KbF9XJ3USE/eqhh5yNJh5fNIu/yDtVabYaNk2SueG86wpmN4XPAp+EAiOsTMQWdvnhUEDfvqd3RJuM37cWEKXg==` |
| Image Docker | `web/Dockerfile` copie `dashboard.js` et `vendor/` |

**Mise à jour :** télécharger l'archive de la nouvelle version depuis le registre, comparer son
SHA-512 à la valeur `dist.integrity` publiée, extraire `package/dist/chart.umd.min.js` et
`package/LICENSE.md`, remplacer les deux fichiers, rejouer les cas R11 à R14, mettre à jour ce tableau.

---

## 2. Conditions d'exécution

- **Poste :** MacBook Air, macOS (Darwin 25.6), zsh, Docker Desktop, Google Chrome.
- **Versions :** identiques à `documents/recette.md` (Python 3.12, PostgreSQL 17, Nginx
  `nginx-unprivileged:stable-alpine`, Kafka 4.1.0), plus Chart.js 4.6.3.
- **Terminaux :** T1 API (base `campus`), T2 curl et simulateur (`campus`), T3 pytest
  (`campus_test`), T4 consommateur `app.stream` (`campus`).
- **Données :** fichiers du kit `data/` ; base `campus` contenant les jeux des essais S2
  (« Bâtiment A », « Flux capteurs (Kafka) »…).
- **Captures d'écran automatiques :** Chrome sans fenêtre (`--headless`), largeurs 1280 px et
  520 px. Chrome sans fenêtre ne descend pas sous environ 500 px : la largeur téléphone (390 px)
  est vérifiée à la main (cas R13).
- Aucun mot de passe ni DSN complet n'apparaît dans ce rapport.

## 3. Résultats

| ID | Préconditions | Action / commande | Attendu | Observé | Preuve | Résultat |
|---|---|---|---|---|---|---|
| R1 Simulateur : contrat | Aucune (fonction pure, sans Kafka) | Passer les 30 premiers messages de `messages()` dans `parse_message` de `stream.py` | 24 valides, 3 invalides, 3 doublons | 24 / 3 / 3 | Script de contrôle (sortie terminal) | validé |
| R2 Simulateur : bornes sur un an | Aucune | Simuler une année (une mesure toutes les 10 min, 6 salles) et contrôler chaque mesure valide | 0 rejet ; valeurs plausibles | 0 rejet ; CO₂ 400 à 1924 ppm, température 14,9 à 33,4 °C (canicule d'été), humidité 24 à 80 % | Script de contrôle | validé |
| R3 Simulateur : journée cohérente | Aucune | Simuler un mercredi de janvier, salle A101 | Nuit froide et CO₂ bas ; chauffage le matin ; CO₂ qui monte en cours et redescend après | 06:00 : 420 ppm, 16,5 °C ; 10:00 : 1121 ppm, 20,4 °C ; 12:00 : 1432 ppm, 20,9 °C ; 20:00 : 545 ppm, 18,5 °C | Script de contrôle | validé |
| R4 Simulateur : temps réel via Kafka | Kafka, `app.stream` (T4) et l'API lancés | `python -m app.simulator` pendant quelques minutes | 6 messages par minute ; les 6 salles apparaissent dans « Flux capteurs (Kafka) » | *À compléter* | Logs T2 et T4 ; écran Indicateurs du flux | à confirmer |
| R5 Mesures : pagination | Jeu avec les 63 mesures de référence | `test_measurements_pagination` | A101 : 21 mesures, 3 pages (10, 10, 1), ordre décroissant, sans recouvrement ; page 4 vide ; sans filtre : 63 | Conforme | pytest (test 13) | validé |
| R6 Mesures : erreurs | - | `test_measurements_errors` | `page=0`, `page_size=101`, période inversée → 422 ; jeu inconnu → 404 | Conforme | pytest (test 14) | validé |
| R7 Mesures : API réelle | Base `campus`, API (T1) et Nginx lancés | `curl …/api/measurements?page_size=2` via le port 8080 | Une page de 2 mesures et les totaux | `"total":182,"pages":91`, 2 mesures les plus récentes | Sortie curl | validé |
| R8 Détail d'une salle (interface) | Jeu de référence ouvert | Clic sur A101, puis Suivant jusqu'à la dernière page ; filtre de dates ; Fermer | « Page 1 / 3 • 21 mesures », page 3 d'une ligne, retour page 1 après Filtrer, détail fermé | Conforme | Vérification dans Chrome (Keumouo Diroil) | validé |
| R9 Tableau de bord : chiffres clés | Jeu avec les 63 mesures de référence | `test_dashboard_summary` (attendus recalculés depuis le CSV, indépendamment de l'API) | 63 mesures, 3 salles, CO₂ moyen 738,2, max 1572 ; 23,8 % au-dessus de 1000 ppm (A101 14,3 ; A102 23,8 ; B201 33,3) ; salle inconnue → réponse vide | Conforme | pytest (test 15) | validé |
| R10 Tableau de bord : graphiques | Même jeu | `test_dashboard_charts` | 33 points horaires, 1re heure = 8 h à Paris ; histogramme 400 à 1500 ppm sans trou (tranche 1400 à 0) ; lundi 5 octobre ; A101 à 9 h = 901 ppm | Conforme | pytest (test 16) | validé |
| R11 Tableau de bord : qualité et erreurs | Dépôt de `mesures-avec-erreurs.csv` | `test_dashboard_quality_and_errors` | Bilan du dépôt ; `metric` ou `bucket` inconnu → 422 ; période inversée → 422 ; jeu inconnu → 404 | Conforme | pytest (test 17) | validé |
| R12 Tableau de bord : API réelle | Base `campus`, API et Nginx lancés | `curl` des 5 routes via le port 8080 | Réponses 200 cohérentes | Les 5 routes répondent (ex. `summary` : 182 mesures, CO₂ moyen 794,5, 29,7 % au-dessus de 1000 ppm) après correction de A5 | Sorties curl | validé |
| R13 Écran Tableau de bord | API, Nginx ; Cmd+Shift+R | Onglet « Tableau de bord » ; changer les filtres et la grandeur ; largeur téléphone dans l'inspecteur | Chiffres, 6 graphiques, tableaux « Voir les données », carte de chaleur ; une colonne sur téléphone | Captures 1280 px et 520 px conformes, avec les données réelles. Parcours des filtres vérifié dans Chrome (Keumouo Diroil). Largeur 390 px : *à compléter* | Captures Chrome ; vérification manuelle | validé (390 px à confirmer) |
| R14 Accès direct | Navigateur fermé | Ouvrir `http://127.0.0.1:8080/#tableau-de-bord` | Le tableau de bord s'ouvre directement | Conforme (adresse utilisée pour les captures) | Captures Chrome | validé |
| R15 Intégrité de Chart.js | - | Comparer le SHA-512 de l'archive téléchargée à `dist.integrity` du registre npm | Identiques | Identiques (valeur au §1.4) | Sortie terminal | validé |
| R16 Image web | - | `docker build` de `web/` | L'image contient `dashboard.js` et `vendor/` | Non exécuté : la construction des images commence en S3 | - | non exécuté (S3) |
| Qualité : lint | Code des 4 commits | `python -m ruff check api` | All checks passed! | `All checks passed!` | Sortie terminal | validé |
| Qualité : tests | Base `campus_test` | `python -m pytest -q` | Tous verts | `18 passed` (13 de la S2 + 5 nouveaux) | Sortie T3 | validé |

## 4. Anomalies rencontrées

| ID | Reproduction minimale | Attendu/observé | Impact | Priorité | Correction | État |
|---|---|---|---|---|---|---|
| A5 | `GET /api/dashboard/summary` sur la base `campus` | Attendu 200 ; observé 500 : PostgreSQL refuse `round(double precision, integer)` dans le calcul du % au-dessus de 1000 ppm | Route inutilisable | Haute | Calcul fait sur des entiers (1/0), dont la moyenne est un `numeric` accepté par `round` ; vérifié avant l'écriture des tests (R12, R9) | Clos |
| A6 | Écran Tableau de bord, première capture | Case « Actualiser chaque minute » écrasée (elle héritait d'une largeur de 100 %) ; légende des courbes sans couleur | Cosmétique | Basse | Largeur automatique pour la case ; légende en traits de couleur ; nouvelle capture conforme | Clos |

## 5. Synthèse

- **Validé :** simulateur (contrat, bornes, cohérence), mesures paginées (API et interface),
  API du tableau de bord (tests et données réelles), écran Tableau de bord, intégrité de
  Chart.js, lint, `18 passed`.
- **À confirmer :** R4 (simulateur en continu dans Kafka) et la largeur 390 px de R13.
- **Non exécuté :** R16, prévu en S3 avec la construction des images.
- **Anomalies :** A5 et A6, closes.
- **Version à évaluer :** commit `0460b7d`, qui contient les quatre améliorations.
