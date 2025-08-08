#!/usr/bin/env bash
set -euo pipefail

# 1) Connexion au Stripe CLI (ouvre le navigateur)
stripe login

# 2) Ecoute des événements (terminal séparé). Le CLI affichera le secret du webhook.
#    Copie le secret dans STRIPE_WEBHOOK_SECRET du .env
stripe listen --forward-to localhost:8090/stripe/webhook --print-secret
```

## Procédure Stripe (mode test)
1. **Clé secrète test** : crée une clé test dans le dashboard Stripe et mets-la dans `.env` → `STRIPE_SECRET_KEY=sk_test_...`.
2. **Créer Product & Price** :
   ```bash
   export STRIPE_SECRET_KEY=sk_test_...
   python scripts/stripe_bootstrap.py --name "Unified Search API" --amount 990 --currency eur
   # récupère STRIPE_PRICE_ID et colle-le dans .env
   ```
3. **Webhook en local** (recommandé en dev):
   ```bash
   # install Stripe CLI si nécessaire, puis
   bash scripts/stripe_cli_setup.sh
   # copie le secret imprimé (whsec_...) dans STRIPE_WEBHOOK_SECRET du .env
   ```
4. **Relance** : `docker compose up -d --build`.
5. **Checkout test** :
   ```bash
   curl -X POST http://localhost:8090/billing/checkout \
     -H 'content-type: application/json' \
     -d '{"email":"dev@example.com"}'
   # Ouvre l'URL retournée, utilise cartes tests Stripe (ex: 4242 4242 4242 4242)
   ```
6. **Vérifier le webhook** : tu devrais voir les events `customer.subscription.created/updated` dans les logs,
   et l'utilisateur passer en `subscription_status=active` → plan `paid` appliqué par le gateway.
