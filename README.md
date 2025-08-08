# Unified Search Gateway (Books/Music/Movies/Videogames)

Gateway **FastAPI** qui unifie les appels à vos services de recherche :

* `/book/search`
* `/music/search`
* `/movie/search`
* `/videogames/search`

Avec :

* **Clé d’API** obligatoire (`X-API-Key`)
* **Plans** *free* / *paid* (quotas mensuels + limite par seconde)
* **Rate limiting** via **Redis** (fallback mémoire pour le dev)
* **Service Auth/Billing** (FastAPI) : création de compte, vérification email, abonnement **Stripe (test)**, délivrance de clés d’API, endpoint interne de validation
* **Service `stripe-cli` (compose)** : écoute des webhooks Stripe en conteneur et génération automatique du **secret `whsec_...`**
* **/me/usage** pour exposer la conso et les limites

---

## Sommaire

* [Architecture](#architecture)
* [Endpoints](#endpoints)
* [En-têtes & erreurs](#en-têtes--erreurs)
* [Variables d’environnement](#variables-denvironnement)
* [Démarrage rapide](#démarrage-rapide)
* [Stripe (mode test)](#stripe-mode-test)
* [SMTP (optionnel)](#smtp-optionnel)
* [Exemples d’appels](#exemples-dappels)
* [Développement local](#développement-local)
* [Production – bonnes pratiques](#production--bonnes-pratiques)
* [Dépannage](#dépannage)

---

## Architecture

```
+-----------+        X-API-Key        +----------------+
|  Client   |  ---------------------> |   GATEWAY      |  --->  BOOKS /books?query=...
+-----------+                         |  FastAPI       |  --->  MUSIC /music?query=...
                                      |                |  --->  MOVIES /movies?query=...
                                      |                |  --->  VIDEOGAMES /videogames?query=...
                                      |                |
                                      |  Rate limit    |-- Redis
                                      |  /me/usage     |
                                      |  Auth via      |-- AUTH/BILLING (FastAPI)
                                      |  Webhooks      |-- STRIPE-CLI (service compose)
                                      +----------------+
```

**Fichiers clés**

* `gateway.py` — service FastAPI public (proxy + quotas)
* `auth_service.py` — service FastAPI privé (comptes, email, Stripe, clés)
* `docker-compose.yml`, `Dockerfile`, `Dockerfile.auth`
* `scripts/stripe_bootstrap.py`, `scripts/stripe_cli_setup.sh` (optionnel si vous utilisez le service compose)
* `.env` (exemple fourni)

---

## Endpoints

### Gateway (public)

* `GET /book/search?query=...`
* `GET /music/search?query=...`
* `GET /movie/search?query=...`
* `GET /videogames/search?query=...`
* `GET /me/usage` → retourne l’usage mensuel et les limites pour la clé courante

> **Paramètre** : `query` (alias tolérés `q` ou `title`).

### Auth/Billing (interne/public)

* `POST /signup` `{ email }` → crée/retourne un lien de **vérification email** (via email ou logs dev)
* `GET /verify?token=...` → vérifie l’email et **retourne `api_key`**
* `POST /billing/checkout` `{ email }` → crée une Session Checkout Stripe (test) pour abonnement mensuel
* `POST /billing/portal` `{ email }` → ouvre le Customer Portal (gestion abonnement)
* `POST /stripe/webhook` → synchronise l’état d’abonnement (active/trialing/past\_due/…)
* `GET /internal/keys/{api_key}` → **endpoint interne** pour le gateway (valide la clé, renvoie le `plan`)
* `GET /healthz` → healthcheck du service Auth

---

## En-têtes & erreurs

### Authentification

* Envoyer `X-API-Key: <clé>` (ou `?api_key=` en dépannage).

### En-têtes de quota renvoyés par le gateway

* `X-RateLimit-PerSecond`
* `X-RateLimit-Month`
* `X-RateLimit-Month-Used`
* `X-RateLimit-Month-Remaining`
* `X-Plan` (*free* | *paid*)

### Codes erreurs

* `401` : clé manquante
* `403` : clé invalide / email non vérifié / compte inactif
* `402` : **quota mensuel atteint**
* `429` : **trop de requêtes par seconde**
* `502` : service backend (searcher ou auth) indisponible

---

## Variables d’environnement

> Chargées via `pydantic-settings` (app) et `env_file` (compose). Voir `.env` d’exemple.

### Gateway

* `BOOKS_URL` — base URL du searcher **books** (ex. `http://books:8080`)
* `MUSIC_URL` — base URL du searcher **music**
* `MOVIES_URL` — base URL du searcher **movies**
* `VIDEOGAMES_URL` — base URL du searcher **videogames**
* `AUTH_URL` — URL du service **auth** (ex. `http://auth:8090`) ; si absent → fallback sur `API_KEYS`
* `API_KEYS` — liste statique `clé:plan,clé2:plan` (pour dev/sans auth)
* `FREE_MONTHLY_QUOTA`, `FREE_PER_SECOND`
* `PAID_MONTHLY_QUOTA`, `PAID_PER_SECOND`
* `REDIS_URL` — ex. `redis://redis:6379/0`
* `REQUEST_TIMEOUT` — timeout backend en secondes

### Auth/Billing

* `APP_BASE_URL` — base publique du service Auth (ex. `http://localhost:8090`)
* `SECRET_KEY` — clé de signature des liens de vérif (⚠️ changez en prod)
* `DB_URL` — par défaut `sqlite:////data/auth.db`
* `STRIPE_SECRET_KEY` — clé secrète **test** (`sk_test_...`)
* `STRIPE_WEBHOOK_SECRET` — secret de signature webhook (`whsec_...`)
* `STRIPE_PRICE_ID` — ID du prix mensuel récurrent à facturer
* `STRIPE_SUCCESS_URL`, `STRIPE_CANCEL_URL`
* SMTP (optionnel) : `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASSWORD`, `SMTP_STARTTLS`, `SMTP_FROM`

---

## Démarrage rapide

```bash
# 1) Copier .env et remplir les variables nécessaires
cp .env.example .env  # si vous utilisez un modèle séparé
# ou éditez le bloc .env fourni dans ce repo

# 2) Lancer la stack (inclut redis, auth, gateway, stripe-cli)
docker compose up -d --build

# 3) Récupérer le secret webhook généré par le service stripe-cli
#    Option A: via les logs
docker compose logs -f stripe-cli | grep -m1 whsec_
#    Option B: via le volume
docker compose exec stripe-cli cat /secrets/whsec.txt

# 4) Ajouter STRIPE_WEBHOOK_SECRET dans .env puis redémarrer 'auth'
# STRIPE_WEBHOOK_SECRET=whsec_...
docker compose up -d --no-deps --build auth

# 5) Créer un compte (dev)
curl -X POST http://localhost:8090/signup \
  -H 'content-type: application/json' \
  -d '{"email":"dev@example.com"}'
# Récupérer le lien de vérif (logs) et l’ouvrir ; /verify renverra votre api_key

# 6) Tester le gateway
curl -H "X-API-Key: <api_key>" \
  "http://localhost:8080/book/search?query=Dune"
```

---

## Stripe (mode test)

1. Mettre `STRIPE_SECRET_KEY=sk_test_...` dans `.env`.
2. Créer (ou réutiliser) un **Product** et un **Price** mensuel :

   ```bash
   export STRIPE_SECRET_KEY=sk_test_...
   python scripts/stripe_bootstrap.py --name "Unified Search API" --amount 990 --currency eur
   # Copier STRIPE_PRICE_ID dans .env puis redémarrer `auth`
   ```
3. **Webhook – 3 options**

   * **Option A — Stripe CLI (local)** :

     ```bash
     stripe login
     stripe listen --forward-to localhost:8090/stripe/webhook --print-secret
     ```

     Copiez le `whsec_...` affiché → `.env` → `STRIPE_WEBHOOK_SECRET=whsec_...`.
   * **Option B — Dashboard (prod)** : créez un endpoint webhooks public et révélez le **Signing secret**.
   * **Option C — *Recommandée ici* : Service `stripe-cli` via Docker Compose** (déjà inclus) :

     ```bash
     # Si ce n'est pas déjà fait
     docker compose up -d --build

     # Récupérer le secret depuis les logs
     docker compose logs -f stripe-cli | grep -m1 whsec_
     # OU depuis le volume
     docker compose exec stripe-cli cat /secrets/whsec.txt

     # Ajoutez-le dans .env
     STRIPE_WEBHOOK_SECRET=whsec_...
     # Puis redémarrez seulement auth
     docker compose up -d --no-deps --build auth
     ```
4. Faire un checkout test :

   ```bash
   curl -X POST http://localhost:8090/billing/checkout \
     -H 'content-type: application/json' \
     -d '{"email":"dev@example.com"}'
   # Ouvrir l’URL retournée ; carte test 4242 4242 4242 4242
   ```

> **Sécurité** : en prod, **exigez** un `STRIPE_WEBHOOK_SECRET` non vide et exposez le service derrière HTTPS.

---

## SMTP (optionnel)

Si `SMTP_HOST` n’est pas défini, le **lien de vérification** est simplement loggé en console (pratique en dev). En prod, configurez un SMTP et un expéditeur (`SMTP_FROM`).

---

## Exemples d’appels

```bash
# Recherche musique
curl -H "X-API-Key: <api_key>" \
  "http://localhost:8080/music/search?query=Radiohead"

# Consommation
curl -H "X-API-Key: <api_key>" http://localhost:8080/me/usage

# Portal Stripe (gestion abonnement)
curl -X POST http://localhost:8090/billing/portal \
  -H 'content-type: application/json' \
  -d '{"email":"dev@example.com"}'
```

---

## Développement local

Sans Docker :

```bash
# Gateway
pip install fastapi "uvicorn[standard]" httpx pydantic-settings redis
uvicorn gateway:app --reload --port 8080

# Auth/Billing
pip install fastapi "uvicorn[standard]" pydantic-settings sqlalchemy stripe itsdangerous
uvicorn auth_service:app --reload --port 8090
```

---

## Production – bonnes pratiques

* **Secrets** : changez `SECRET_KEY`, utilisez des secrets Docker/K8s, **ne commitez pas** `.env`.
* **TLS** : mettez un reverse proxy (nginx/traefik) avec HTTPS.
* **Redis** : obligatoire en prod pour un rate limiting correct (multi-réplicas).
* **DB** : montez un volume pour `/data` (sqlite) ou migrez vers Postgres/MySQL.
* **CORS** : réduisez `allow_origins` au strict nécessaire.
* **Stripe** : protégez le webhook avec `STRIPE_WEBHOOK_SECRET`.
* **Observabilité** : logs structurés, `/healthz`, métriques (Prometheus) en option.

---

## Dépannage

* `403 Clé invalide / email non vérifié` → vérifier `/verify`, `AUTH_URL`, et la présence de l’utilisateur côté auth.
* `402 Quota mensuel atteint` → passer au plan *paid* (Stripe) ou augmenter les limites.
* `429 Trop de requêtes` → réduire le débit côté client ; vérifier `*_PER_SECOND`.
* `502 Service indisponible` → vérifier l’URL d’un searcher ou d’`AUTH_URL`, délais (`REQUEST_TIMEOUT`).
* Webhooks Stripe non reçus → vérifier `stripe-cli` (service compose), `whsec_...` dans `.env`, et les logs d’`auth`.

---

## Licence

À préciser (MIT/Apache-2.0/GPL-3.0, etc.).
