"""
Service d'authentification & billing (FastAPI)
- Création de compte par email + vérification via lien signé
- Délivrance d'une clé d'API par utilisateur
- Intégration Stripe (test) pour abonnement mensuel auto-renouvelé
- Webhook Stripe pour synchroniser l'état d'abonnement
- Endpoint interne pour valider une clé côté gateway
- Pages /success et /cancel pour les retours Checkout
"""
from __future__ import annotations

import os
import smtplib
import secrets
from email.message import EmailMessage
from datetime import datetime, timezone
from typing import Optional

import stripe
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse, HTMLResponse
from pydantic import BaseModel, EmailStr
from pydantic_settings import BaseSettings, SettingsConfigDict
from itsdangerous import URLSafeTimedSerializer, BadSignature, SignatureExpired

from sqlalchemy import Column, Integer, String, Boolean, DateTime, create_engine, select
from sqlalchemy.orm import declarative_base, sessionmaker


class Settings(BaseSettings):
    APP_BASE_URL: str = "http://localhost:8090"
    SECRET_KEY: str = "change-me"
    AUTH_DEBUG: bool = True

    # DB (sqlite persistée dans /data)
    DB_URL: str = "sqlite:////data/auth.db"

    # Stripe
    STRIPE_SECRET_KEY: Optional[str] = None
    STRIPE_WEBHOOK_SECRET: Optional[str] = None
    STRIPE_PRICE_ID: Optional[str] = None
    STRIPE_SUCCESS_URL: str = "http://localhost:8090/success"
    STRIPE_CANCEL_URL: str = "http://localhost:8090/cancel"

    # SMTP (optionnel)
    SMTP_HOST: Optional[str] = None
    SMTP_PORT: int = 587
    SMTP_USER: Optional[str] = None
    SMTP_PASSWORD: Optional[str] = None
    SMTP_STARTTLS: bool = True
    SMTP_FROM: str = "no-reply@example.com"

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")


settings = Settings()
serializer = URLSafeTimedSerializer(settings.SECRET_KEY)

# Stripe config
if settings.STRIPE_SECRET_KEY:
    stripe.api_key = settings.STRIPE_SECRET_KEY

# DB setup
Base = declarative_base()


def _utc_dt(ts: int | float | None):
    if not ts:
        return None
    # Crée un datetime UTC puis le rend naïf (UTC) pour rester cohérent avec la colonne SQLAlchemy
    return datetime.fromtimestamp(ts, tz=timezone.utc).replace(tzinfo=None)
engine = create_engine(settings.DB_URL, connect_args={"check_same_thread": False} if settings.DB_URL.startswith("sqlite") else {})
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)


class User(Base):
    __tablename__ = "users"
    id = Column(Integer, primary_key=True)
    email = Column(String, unique=True, nullable=False, index=True)
    email_verified = Column(Boolean, default=False, nullable=False)
    api_key = Column(String, unique=True, nullable=True, index=True)
    is_active = Column(Boolean, default=True, nullable=False)
    valid_until = Column(DateTime, nullable=True)
    stripe_customer_id = Column(String, nullable=True)
    subscription_status = Column(String, default="none", nullable=False)  # none|trialing|active|past_due|canceled|unpaid
    current_period_end = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)


Base.metadata.create_all(engine)

app = FastAPI(title="Auth & Billing Service", version="1.0.0")


# ===== util =====
class SignupBody(BaseModel):
    email: EmailStr


def _send_email_verification(email: str, link: str):
    if not settings.SMTP_HOST:
        # Dev: log sur stdout
        print(f"[DEV] Lien de vérification pour {email}: {link}")
        return
    msg = EmailMessage()
    msg["Subject"] = "Vérifie ton adresse email"
    msg["From"] = settings.SMTP_FROM
    msg["To"] = email
    msg.set_content(f"Clique sur ce lien pour vérifier ton adresse: {link}")
    with smtplib.SMTP(settings.SMTP_HOST, settings.SMTP_PORT) as s:
        if settings.SMTP_STARTTLS:
            s.starttls()
        if settings.SMTP_USER and settings.SMTP_PASSWORD:
            s.login(settings.SMTP_USER, settings.SMTP_PASSWORD)
        s.send_message(msg)


def _plan_for(user: User) -> str:
    return "paid" if user.subscription_status in ("active", "trialing") else "free"


# ===== endpoints =====
@app.post("/signup")
def signup(body: SignupBody):
    with SessionLocal() as db:
        user = db.execute(select(User).where(User.email == body.email)).scalar_one_or_none()
        if not user:
            user = User(email=body.email)
            db.add(user)
            db.commit()
            db.refresh(user)
        # créer un token de vérif de 72h
        token = serializer.dumps(body.email, salt="email-verify")
        link = f"{settings.APP_BASE_URL.rstrip('/')}/verify?token={token}"
        _send_email_verification(body.email, link)
        resp = {"ok": True, "message": "Email de vérification envoyé."}
        if settings.AUTH_DEBUG:
            resp["dev_verify_url"] = link
        return resp


@app.get("/verify")
def verify_email(token: str):
    try:
        email = serializer.loads(token, salt="email-verify", max_age=72*3600)
    except SignatureExpired:
        raise HTTPException(400, detail="Lien expiré")
    except BadSignature:
        raise HTTPException(400, detail="Lien invalide")
    with SessionLocal() as db:
        user = db.execute(select(User).where(User.email == email)).scalar_one_or_none()
        if not user:
            raise HTTPException(404, detail="Utilisateur introuvable")
        user.email_verified = True
        if not user.api_key:
            user.api_key = secrets.token_urlsafe(32)
        db.commit()
        return {"verified": True, "api_key": user.api_key}


@app.get("/internal/keys/{api_key}")
def check_key(api_key: str):
    with SessionLocal() as db:
        user = db.execute(select(User).where(User.api_key == api_key)).scalar_one_or_none()
        if not user:
            return {"valid": False}
        valid = bool(user.is_active and user.email_verified)
        return {
            "valid": valid,
            "email_verified": user.email_verified,
            "active": user.is_active,
            "plan": _plan_for(user),
            "subscription_status": user.subscription_status,
            "valid_until": user.valid_until.isoformat() if user.valid_until else None,
        }


@app.post("/billing/checkout")
def create_checkout(body: SignupBody):
    if not settings.STRIPE_SECRET_KEY or not settings.STRIPE_PRICE_ID:
        raise HTTPException(500, detail="Stripe non configuré")
    with SessionLocal() as db:
        user = db.execute(select(User).where(User.email == body.email)).scalar_one_or_none()
        if not user:
            raise HTTPException(404, detail="Utilisateur introuvable")
        if not user.stripe_customer_id:
            # créer customer
            customer = stripe.Customer.create(email=user.email)
            user.stripe_customer_id = customer["id"]
            db.commit()
        session = stripe.checkout.Session.create(
            mode="subscription",
            customer=user.stripe_customer_id,
            line_items=[{"price": settings.STRIPE_PRICE_ID, "quantity": 1}],
            success_url=settings.STRIPE_SUCCESS_URL + "?session_id={CHECKOUT_SESSION_ID}",
            cancel_url=settings.STRIPE_CANCEL_URL,
        )
        return {"url": session["url"]}


@app.post("/billing/portal")
def create_portal(body: SignupBody):
    if not settings.STRIPE_SECRET_KEY:
        raise HTTPException(500, detail="Stripe non configuré")
    with SessionLocal() as db:
        user = db.execute(select(User).where(User.email == body.email)).scalar_one_or_none()
        if not user or not user.stripe_customer_id:
            raise HTTPException(404, detail="Client Stripe introuvable")
        portal = stripe.billing_portal.Session.create(customer=user.stripe_customer_id, return_url=settings.STRIPE_SUCCESS_URL)
        return {"url": portal["url"]}


@app.post("/stripe/webhook")
async def stripe_webhook(request: Request):
    """Gère les webhooks Stripe et maintient l'état d'abonnement utilisateur.

    - Vérifie la signature si STRIPE_WEBHOOK_SECRET est défini (prod),
      sinon accepte sans vérif (dev).
    - Met à jour: subscription_status, current_period_end, valid_until.
    - Rattache stripe_customer_id à l'utilisateur via l'email Stripe si nécessaire.
    - Loggue chaque étape si AUTH_DEBUG=true.
    """
    # ---- Lecture + signature ------------------------------------------------
    try:
        body_bytes = await request.body()
        body_str = body_bytes.decode("utf-8")
        if settings.AUTH_DEBUG:
            print(f"[STRIPE][webhook] body_bytes={len(body_bytes)}")
    except Exception as exc:
        print(f"[STRIPE][webhook][error] read body failed: {exc}")
        raise HTTPException(400, detail="Unable to read request body")

    if settings.STRIPE_WEBHOOK_SECRET:
        sig_header = request.headers.get("Stripe-Signature")
        if not sig_header:
            print("[STRIPE][webhook][error] missing Stripe-Signature header")
            raise HTTPException(400, detail="Missing Stripe-Signature header")
        try:
            event = stripe.Webhook.construct_event(
                payload=body_str,
                sig_header=sig_header,
                secret=settings.STRIPE_WEBHOOK_SECRET,
            )
            if settings.AUTH_DEBUG:
                print(f"[STRIPE][webhook] signature OK id={event.get('id')}")
        except stripe.error.SignatureVerificationError as exc:
            print(f"[STRIPE][webhook][error] bad signature: {exc}")
            raise HTTPException(400, detail=str(exc))
        except Exception as exc:  # pragma: no cover
            print(f"[STRIPE][webhook][error] construct_event failed: {exc}")
            raise HTTPException(400, detail=str(exc))
    else:
        # Dev: pas de vérification de signature
        try:
            payload_json = await request.json()
            event = stripe.Event.construct_from(payload_json, stripe.api_key)  # type: ignore
            if settings.AUTH_DEBUG:
                print(f"[STRIPE][webhook] dev mode id={event.get('id')}")
        except Exception as exc:
            print(f"[STRIPE][webhook][error] invalid JSON: {exc}")
            raise HTTPException(400, detail="Webhook body invalid JSON")

    evt_type: str = event.get("type")
    obj = event.get("data", {}).get("object", {})
    if settings.AUTH_DEBUG:
        print(f"[STRIPE][webhook] type={evt_type}")

    # ---- Helpers ------------------------------------------------------------
    def get_user_by_customer(db, customer_id: Optional[str]):
        """Trouve l'utilisateur par customer_id ; fallback par email Stripe et lie le customer_id."""
        if not customer_id:
            return None
        try:
            user = db.execute(
                select(User).where(User.stripe_customer_id == customer_id)
            ).scalar_one_or_none()
        except Exception as exc:  # pragma: no cover
            print(f"[STRIPE][webhook][error] DB select by customer_id: {exc}")
            user = None
        if user:
            return user
        # Fallback par email Stripe
        try:
            if settings.STRIPE_SECRET_KEY:
                cust = stripe.Customer.retrieve(customer_id)
                email = cust.get("email")
                if settings.AUTH_DEBUG:
                    print(f"[STRIPE][webhook] fallback by email={email}")
                if email:
                    user = db.execute(
                        select(User).where(User.email == email)
                    ).scalar_one_or_none()
                    if user and not user.stripe_customer_id:
                        user.stripe_customer_id = customer_id
                        db.commit()
                        if settings.AUTH_DEBUG:
                            print("[STRIPE][webhook] linked stripe_customer_id to user")
        except Exception as exc:  # pragma: no cover
            print(f"[STRIPE][webhook][error] retrieve customer/email: {exc}")
        return user

    def update_user(db, user: User, status: Optional[str], cpe_ts: Optional[int]):
        """Applique les champs d'abonnement et commit si changement."""
        changed = False
        if status and user.subscription_status != status:
            user.subscription_status = status
            changed = True
            if settings.AUTH_DEBUG:
                print(f"[STRIPE][webhook] set status={status}")
        if cpe_ts is not None:
            cpe = _utc_dt(cpe_ts)
            if user.current_period_end != cpe:
                user.current_period_end = cpe
                user.valid_until = cpe
                changed = True
                if settings.AUTH_DEBUG:
                    print(f"[STRIPE][webhook] set current_period_end/valid_until={cpe}")
        if changed:
            db.commit()
            if settings.AUTH_DEBUG:
                print(f"[STRIPE][webhook] user updated ✔ email={user.email}")
        else:
            if settings.AUTH_DEBUG:
                print("[STRIPE][webhook] no changes to persist")

    def fetch_subscription(sub_id: Optional[str]):
        """Récupère la subscription si possible (nécessite STRIPE_SECRET_KEY)."""
        if not sub_id or not settings.STRIPE_SECRET_KEY:
            return None
        try:
            return stripe.Subscription.retrieve(sub_id)
        except Exception as exc:  # pragma: no cover
            print(f"[STRIPE][webhook][error] retrieve subscription {sub_id}: {exc}")
            return None

    # ---- Dispatch -----------------------------------------------------------
    try:
        with SessionLocal() as db:
            if evt_type.startswith("customer.subscription."):
                cust_id = obj.get("customer")
                status = obj.get("status")  # trialing|active|past_due|canceled|unpaid|incomplete
                cpe_ts = obj.get("current_period_end")
                if settings.AUTH_DEBUG:
                    print(f"[STRIPE][webhook] subscription.* cust={cust_id} status={status} cpe={cpe_ts}")
                user = get_user_by_customer(db, cust_id)
                if user:
                    update_user(db, user, status, cpe_ts)

            elif evt_type in {"checkout.session.completed", "checkout.session.async_payment_succeeded"}:
                cust_id = obj.get("customer")
                sub_id = obj.get("subscription")
                if settings.AUTH_DEBUG:
                    print(f"[STRIPE][webhook] checkout.* cust={cust_id} sub_id={sub_id}")
                sub = fetch_subscription(sub_id)
                status = sub.get("status") if sub else None
                cpe_ts = sub.get("current_period_end") if sub else None
                user = get_user_by_customer(db, cust_id)
                if user:
                    update_user(db, user, status, cpe_ts)

            elif evt_type in {"invoice.paid", "invoice.payment_succeeded"}:
                cust_id = obj.get("customer")
                sub_id = obj.get("subscription")
                if settings.AUTH_DEBUG:
                    print(f"[STRIPE][webhook] invoice.* cust={cust_id} sub_id={sub_id}")
                sub = fetch_subscription(sub_id)
                status = sub.get("status") if sub else None
                cpe_ts = sub.get("current_period_end") if sub else None
                user = get_user_by_customer(db, cust_id)
                if user:
                    update_user(db, user, status, cpe_ts)

            elif evt_type in {"invoice.payment_failed"}:
                cust_id = obj.get("customer")
                if settings.AUTH_DEBUG:
                    print(f"[STRIPE][webhook] invoice.payment_failed cust={cust_id}")
                user = get_user_by_customer(db, cust_id)
                if user:
                    update_user(db, user, "past_due", None)

            elif evt_type in {"customer.subscription.deleted", "customer.subscription.canceled"}:
                cust_id = obj.get("customer")
                if settings.AUTH_DEBUG:
                    print(f"[STRIPE][webhook] subscription canceled cust={cust_id}")
                user = get_user_by_customer(db, cust_id)
                if user:
                    # Si Stripe donne une fin de période, on la prend; sinon now
                    cpe_ts = obj.get("current_period_end") or int(datetime.now(tz=timezone.utc).timestamp())
                    update_user(db, user, "canceled", cpe_ts)

            else:
                if settings.AUTH_DEBUG:
                    print(f"[STRIPE][webhook] ignored type={evt_type}")

    except Exception as exc:  # pragma: no cover
        # Pour éviter un retry infini côté Stripe en cas de bug, on log et on renvoie 200
        print(f"[STRIPE][webhook][error] processing failed: {exc}")
        return JSONResponse({"received": False, "error": str(exc)}, status_code=200)

    return {"received": True}

@app.get("/success")
def success(session_id: str | None = None):
    """Page de succès Checkout. Optionnellement, vérifie la session Stripe si fournie."""
    details = ""
    if session_id and settings.STRIPE_SECRET_KEY:
        try:
            sess = stripe.checkout.Session.retrieve(session_id)
            status = sess.get("status")
            sub = sess.get("subscription")
            details = f"<p>Session: {session_id}<br>Status: {status}<br>Subscription: {sub}</p>"
        except Exception:
            details = f"<p>Session: {session_id} (non vérifiée)</p>"
    html = f"""
    <html><body>
      <h1>Paiement réussi ✅</h1>
      <p>Merci ! Votre abonnement est en cours d'activation.</p>
      <p>La prise d'effet est confirmée par le webhook Stripe sous quelques secondes.</p>
      {details}
    </body></html>
    """
    return HTMLResponse(content=html, status_code=200)


@app.get("/cancel")
def cancel():
    """Page d'annulation Checkout."""
    html = """
    <html><body>
      <h1>Paiement annulé ❌</h1>
      <p>Aucune facturation n'a été effectuée. Vous pouvez réessayer à tout moment.</p>
    </body></html>
    """
    return HTMLResponse(content=html, status_code=200)


@app.get("/healthz")
def healthz():
    return {"ok": True}


# ===== debug endpoints (optionnels en dev) =====
@app.get("/debug/user")
def debug_user(email: Optional[str] = None, api_key: Optional[str] = None):
    if not settings.AUTH_DEBUG:
        raise HTTPException(404)
    with SessionLocal() as db:
        user = None
        if email:
            user = db.execute(select(User).where(User.email == email)).scalar_one_or_none()
        elif api_key:
            user = db.execute(select(User).where(User.api_key == api_key)).scalar_one_or_none()
        if not user:
            return {"found": False}
        return {
            "found": True,
            "email": user.email,
            "email_verified": user.email_verified,
            "api_key": user.api_key,
            "stripe_customer_id": user.stripe_customer_id,
            "subscription_status": user.subscription_status,
            "current_period_end": user.current_period_end.isoformat() if user.current_period_end else None,
            "valid_until": user.valid_until.isoformat() if user.valid_until else None,
        }
