# Recette 2 : temps réel et séance 3 (Docker Compose)

**Équipe :** Keumouo Diroil. **Date des essais :** 2026-12-31.
**Exécution :** essais S3 lancés par l'assistant IA (Claude Code) sur le poste de l'équipe ; relecture par l'équipe : à faire.
**Commits applicatifs :** `140efac` (envoi en temps réel, SSE), `d01c008` (écran Temps réel), `f38f02e` (carte des salles et échelle adaptative).
**Configuration S3 testée :** `compose.yaml` et `api/Dockerfile` modifiés à partir de `f38f02e`, avant leur commit.
Les images de cet essai affichent donc la version `f38f02e` : les reconstruire après le commit S3.

Ce document complète `documents/recette.md` (S2) et `S2/recette1.md`.

## 1. Ce qui a changé

- **`compose.yaml` : de 4 à 7 services.** Ajout de `kafka`, `simulator` et `stream`, et du volume `kafkadata`.
  - Kafka annonce l'adresse `kafka:9092` (et non `127.0.0.1:9092` comme en S2), car ses clients sont maintenant dans des conteneurs.
  - Kafka écrit dans `/var/lib/kafka/data`, dans le volume. Sinon ses messages seraient perdus à chaque `down`.
  - `simulator` et `stream` attendent que Kafka soit `healthy`.
- **`api/Dockerfile` : arrêt en 3 s au plus** (`--timeout-graceful-shutdown 3`). La page Temps réel garde une connexion ouverte en permanence ; sans cette limite, Uvicorn attendrait qu'elle se ferme.

## 2. Résultats

| ID | Essai | Attendu | Observé | Preuve | Résultat |
|---|---|---|---|---|---|
| S3-1 | Image API : `docker run --rm --entrypoint id campus-api:local` | Pas root | `uid=10001(appuser)` ; image de 347 Mo (web : 91 Mo) | Sortie terminal | validé |
| S3-2 | `docker compose up -d` après `init_db` | 7 services, ready 200 | 7 services `Up` ; `db`, `api`, `kafka` `healthy` ; `{"status":"ready"}` | Sortie terminal | validé |
| S3-3 | Ports | Seul 8080 publié | `web 127.0.0.1:8080->8080/tcp` ; 5432, 8000 et 9092 fermés depuis le poste | Sortie terminal | validé |
| S3-4 | Réseau interne | L'API trouve `db` | Le nom `db` est résolu en `172.24.0.2` | Sortie terminal | validé |
| S3-5 (US10 positif) | `docker compose down` puis `up -d` | Même jeu, 63 mesures | Même identifiant, 63 mesures ; le flux continue (24 puis 39) | `proofs/s3-persistance.txt` | validé |
| S3-6 (US10 erreur) | `docker compose stop db` | live 200, ready 503 | live 200, ready 503 ; worker et stream signalent la panne | `proofs/s3-panne-db.txt` | validé |
| S3-7 | `docker compose start db` | Reprise sans intervention | ready à 200 après 1 s ; fichier d'erreurs traité : 4 / 7 / 1 | `proofs/s3-panne-db.txt` | validé |
| S3-8 | `stream` arrêté 30 s, puis relancé | Lag > 0, puis 0 | Lag 7 + 9 + 2 = 18, puis 0 partout ; le jeu passe de 53 à 72 mesures | `proofs/s3-flux.txt` | validé |
| S3-9 | Texte modifié dans `web/index.html`, puis `docker compose up -d --build` | Changement visible | Nouveau texte servi par l'image | Sortie terminal | validé |
| S3-10 | Section « Première fois » du README suivie dans une copie neuve du dépôt (volumes neufs) | Pile complète qui démarre | 7 services, ready 200, flux reçu | Sortie terminal | validé |
| S3-11 | README suivi par une autre personne | Démarrage sans aide | - | - | **non exécuté** |
| TR-1 | Écran Temps réel dans Chrome, pile Compose | 6 salles en direct | « En direct », 6 cartes, 6 salles sur la carte, délai affiché 0,1 s | Lecture automatique de la page | validé |
| TR-2 | Écran Temps réel sur 390 px | Pas de débordement | Largeur du contenu : 390 px | Lecture automatique de la page | validé |

## 3. Limites et écarts

| ID | Constat | Impact | État |
|---|---|---|---|
| B1 | Le navigateur demande `favicon.ico`, qui n'existe pas (404 dans la console) | Aucun pour l'utilisateur | Ouvert |
| B2 | Après recréation de l'API seule, Nginx peut garder l'ancienne adresse (502) | Interface indisponible jusqu'à `docker compose restart web` | Contournement dans le README |
| B3 | Aucun test automatique du JavaScript ; l'interface est vérifiée dans Chrome | Une régression visuelle peut passer inaperçue | Ouvert |
| B4 | Kafka n'a qu'un seul broker et aucun mot de passe | Acceptable sur un réseau Docker privé, pas en production | Accepté |

## 4. Composants externes

| Composant | Version | Origine et licence |
|---|---|---|
| D3 | 7.9.2 | Registre npm, ISC ; empreinte SHA-512 vérifiée ; copie locale dans `web/vendor/`, sans CDN |
| Kafka | 4.1.0 | Image officielle `apache/kafka:4.1.0` |
