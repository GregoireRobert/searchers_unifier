"""
Bootstrap Stripe (mode test): crée le Product et un Price mensuel récurrent,
retourne les IDs à coller dans le .env

Usage:
  export STRIPE_SECRET_KEY=sk_test_...
  python scripts/stripe_bootstrap.py --name "Unified Search API" --amount 990 --currency eur

Note: le script est idempotent (réutilise un product/price existant s'il correspond)
"""
from __future__ import annotations
import argparse
import os
import sys
import stripe


def get_or_create_product(name: str, description: str | None = None):
    # Stripe Product.search est dispo en GA; fallback sur list si indispo
    try:
        res = stripe.Product.search(query=f"name:'{name}' AND active:'true'", limit=1)
        if res.data:
            return res.data[0]
    except Exception:
        pass
    # fallback: parcourir (limité)
    for p in stripe.Product.list(limit=50).auto_paging_iter():
        if p.name == name and p.active:
            return p
    return stripe.Product.create(name=name, description=description)


def get_or_create_price(product_id: str, amount: int, currency: str):
    for pr in stripe.Price.list(product=product_id, active=True, limit=50).auto_paging_iter():
        if (
            pr.get("unit_amount") == amount
            and pr.get("currency") == currency
            and pr.get("recurring")
            and pr["recurring"].get("interval") == "month"
        ):
            return pr
    return stripe.Price.create(
        unit_amount=amount,
        currency=currency,
        recurring={"interval": "month"},
        product=product_id,
    )


def main():
    sk = os.environ.get("STRIPE_SECRET_KEY")
    if not sk:
        print("ERROR: set STRIPE_SECRET_KEY in your environment", file=sys.stderr)
        sys.exit(1)
    stripe.api_key = sk

    ap = argparse.ArgumentParser()
    ap.add_argument("--name", default="Unified Search API")
    ap.add_argument("--amount", type=int, default=990, help="centimes (ex: 990 = 9,90€)")
    ap.add_argument("--currency", default="eur")
    ap.add_argument("--description", default="Monthly subscription for Unified Search API")
    args = ap.parse_args()

    product = get_or_create_product(args.name, args.description)
    price = get_or_create_price(product.id, args.amount, args.currency)

    print("=== Stripe test resources ===")
    print("PRODUCT_ID=", product.id)
    print("STRIPE_PRICE_ID=", price.id)
    print("➡️  Ajoute STRIPE_PRICE_ID dans ton .env puis redémarre le service 'auth'.")


if __name__ == "__main__":
    main()