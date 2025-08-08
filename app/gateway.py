"""
FastAPI Gateway unifié pour /book/search, /music/search, /movie/search, /videogames/search
- Authentification par clé d'API (X-API-Key)
- Limitation de débit par clé :
    * plan "free" : X requêtes/mois, Y req/s
    * plan "paid" : X2 requêtes/mois, Y2 req/s
- Proxy vers vos micro-services "searchers"

DEPLOY: python -m uvicorn gateway:app --reload --port 8080
REQS:   fastapi, uvicorn[standard], httpx, pydantic-settings, redis (optionnel)
ENV  :  voir classe Settings ci-dessous (ou .env)
"""
from __future__ import annotations

import asyncio
import datetime as dt
import os
import time
from dataclasses import dataclass
from typing import Any, Dict, Optional, Tuple

import httpx
from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from pydantic_settings import BaseSettings, SettingsConfigDict

try:  # Redis est optionnel; fallback mémoire si absent
    from redis import asyncio as aioredis
except Exception:  # pragma: no cover
    aioredis = None  # type: ignore


# =========================
# Configuration
# =========================
class Settings(BaseSettings):
    # URLs de base vers VOS services searchers
    BOOKS_URL: str = "http://localhost:8083"  # ex: http://books:8080
    MUSIC_URL: str = "http://localhost:8084"
    MOVIES_URL: str = "http://localhost:8085"
    VIDEOGAMES_URL: str = "http://localhost:8086"

    # (Optionnel) URL du service d'auth/billing pour valider les clés dynamiques
    AUTH_URL: Optional[str] = None  # ex: http://auth:8090

    # Liste des clés: "key1:free,key2:paid" (fallback si AUTH_URL est absent)
    API_KEYS: str = "demo-free:free,demo-paid:paid"

    # Quotas
    FREE_MONTHLY_QUOTA: int = 1000
    FREE_PER_SECOND: int = 2
    PAID_MONTHLY_QUOTA: int = 10000
    PAID_PER_SECOND: int = 10

    # Optionnel: Redis pour la limitation de débit
    REDIS_URL: Optional[str] = None  # ex: redis://localhost:6379/0

    # Timeout d'appel aux backends
    REQUEST_TIMEOUT: float = 10.0
    # Lit automatiquement les variables depuis `.env` (et l'environnement)
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    def parse_api_keys(self) -> Dict[str, str]:
        pairs = [p.strip() for p in self.API_KEYS.split(",") if p.strip()]
        mapping: Dict[str, str] = {}
        for p in pairs:
            try:
                k, v = p.split(":", 1)
            except ValueError:
                continue
            mapping[k.strip()] = v.strip()
        return mapping


settings = Settings()
API_KEY_TO_PLAN = settings.parse_api_keys()


@dataclass(frozen=True)
class PlanLimits:
    monthly: int
    per_second: int


def get_plan_limits(plan: str) -> PlanLimits:
    plan = plan.lower()
    if plan == "paid":
        return PlanLimits(settings.PAID_MONTHLY_QUOTA, settings.PAID_PER_SECOND)
    return PlanLimits(settings.FREE_MONTHLY_QUOTA, settings.FREE_PER_SECOND)


# =========================
# Rate limiting (Redis ou mémoire)
# =========================
class RateLimiter:
    def __init__(self, redis_url: Optional[str] = None):
        self._use_redis = bool(redis_url and aioredis is not None)
        self._redis: Optional[aioredis.Redis] = None
        if self._use_redis:
            self._redis = aioredis.from_url(redis_url, encoding="utf-8", decode_responses=True)
        # Fallback mémoire
        self._lock = asyncio.Lock()
        self._sec_counts: Dict[Tuple[str, int], int] = {}
        self._mon_counts: Dict[Tuple[str, str], int] = {}

    # ----- Helpers temporels -----
    @staticmethod
    def current_second() -> int:
        return int(time.time())

    @staticmethod
    def current_month_key() -> str:
        return dt.datetime.utcnow().strftime("%Y%m")

    @staticmethod
    def seconds_to_next_month() -> int:
        now = dt.datetime.utcnow()
        if now.month == 12:
            nxt = dt.datetime(year=now.year + 1, month=1, day=1)
        else:
            nxt = dt.datetime(year=now.year, month=now.month + 1, day=1)
        return int((nxt - now).total_seconds())

    # ----- Public API -----
    async def enforce(self, api_key: str, limits: PlanLimits) -> Tuple[int, int]:
        """
        Enforce rate limits. Retourne (monthly_used, monthly_limit).
        Lève HTTPException 429 si limite per-second atteinte,
        ou 402 si quota mensuel dépassé.
        """
        if self._use_redis and self._redis is not None:
            return await self._enforce_redis(api_key, limits)
        return await self._enforce_memory(api_key, limits)

    async def usage(self, api_key: str, limits: PlanLimits) -> Dict[str, Any]:
        if self._use_redis and self._redis is not None:
            return await self._usage_redis(api_key, limits)
        return await self._usage_memory(api_key, limits)

    # ----- Impl Redis -----
    async def _enforce_redis(self, api_key: str, limits: PlanLimits) -> Tuple[int, int]:
        r = self._redis  # type: ignore
        # Per-second (fenêtre 1s)
        sec_key = f"rl:s:{api_key}:{self.current_second()}"
        sec_count = await r.incr(sec_key)
        # expire légèrement > 1s pour couvrir la fenêtre
        await r.expire(sec_key, 2)
        if sec_count > limits.per_second:
            raise HTTPException(status_code=429, detail="Trop de requêtes par seconde.")

        # Mensuel
        month_key = f"rl:m:{api_key}:{self.current_month_key()}"
        # On lit d'abord pour éviter de dépasser (race condition minime acceptable)
        cur = await r.get(month_key)
        cur_i = int(cur) if cur else 0
        if cur_i >= limits.monthly:
            raise HTTPException(status_code=402, detail="Quota mensuel atteint.")
        new_val = await r.incr(month_key)
        if new_val == 1:  # première fois -> définir l'expiration fin de mois
            await r.expire(month_key, self.seconds_to_next_month())
        return new_val, limits.monthly

    async def _usage_redis(self, api_key: str, limits: PlanLimits) -> Dict[str, Any]:
        r = self._redis  # type: ignore
        month_key = f"rl:m:{api_key}:{self.current_month_key()}"
        cur = await r.get(month_key)
        used = int(cur) if cur else 0
        return {
            "period": self.current_month_key(),
            "monthly_used": used,
            "monthly_limit": limits.monthly,
            "per_second_limit": limits.per_second,
            "monthly_remaining": max(limits.monthly - used, 0),
        }

    # ----- Impl mémoire (dev) -----
    async def _enforce_memory(self, api_key: str, limits: PlanLimits) -> Tuple[int, int]:
        now_sec = self.current_second()
        month_key = self.current_month_key()
        async with self._lock:
            # purge sommaire des compteurs seconde
            for (k, s) in list(self._sec_counts.keys()):
                if s < now_sec - 2:
                    self._sec_counts.pop((k, s), None)
            # per-second
            sec_pair = (api_key, now_sec)
            self._sec_counts[sec_pair] = self._sec_counts.get(sec_pair, 0) + 1
            if self._sec_counts[sec_pair] > limits.per_second:
                raise HTTPException(status_code=429, detail="Trop de requêtes par seconde.")
            # mensuel
            mon_pair = (api_key, month_key)
            used = self._mon_counts.get(mon_pair, 0)
            if used >= limits.monthly:
                raise HTTPException(status_code=402, detail="Quota mensuel atteint.")
            used += 1
            self._mon_counts[mon_pair] = used
            return used, limits.monthly

    async def _usage_memory(self, api_key: str, limits: PlanLimits) -> Dict[str, Any]:
        month_key = self.current_month_key()
        async with self._lock:
            used = self._mon_counts.get((api_key, month_key), 0)
        return {
            "period": month_key,
            "monthly_used": used,
            "monthly_limit": limits.monthly,
            "per_second_limit": limits.per_second,
            "monthly_remaining": max(limits.monthly - used, 0),
        }


rate_limiter = RateLimiter(settings.REDIS_URL)


# =========================
# Auth / contexte clé d'API
# =========================
class AuthContext(BaseModel):
    api_key: str
    plan: str
    limits: PlanLimits


async def require_api_key(request: Request) -> AuthContext:
    api_key = request.headers.get("X-API-Key") or request.query_params.get("api_key")
    if not api_key:
        raise HTTPException(status_code=401, detail="Clé d'API requise (X-API-Key).")

    # Si un service d'auth est configuré, on l'utilise comme source de vérité
    if settings.AUTH_URL:
        try:
            resp = await http_client.get(f"{settings.AUTH_URL.rstrip('/')}/internal/keys/{api_key}")
        except httpx.RequestError as e:
            raise HTTPException(status_code=502, detail=f"Service d'auth indisponible: {e}")
        if resp.status_code != 200:
            raise HTTPException(status_code=403, detail="Clé d'API invalide.")
        data = resp.json()
        if not data.get("valid"):
            raise HTTPException(status_code=403, detail="Compte invalide ou email non vérifié.")
        plan = data.get("plan", "free")
        return AuthContext(api_key=api_key, plan=plan, limits=get_plan_limits(plan))

    # Fallback local (liste statique)
    plan = API_KEY_TO_PLAN.get(api_key)
    if not plan:
        raise HTTPException(status_code=403, detail="Clé d'API invalide.")
    return AuthContext(api_key=api_key, plan=plan, limits=get_plan_limits(plan))


# =========================
# App & client HTTP
# =========================
app = FastAPI(title="Unified Search Gateway", version="1.0.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"]
)

http_client = httpx.AsyncClient(timeout=settings.REQUEST_TIMEOUT)

SERVICE_MAP = {
    "book": (settings.BOOKS_URL, "/books"),
    "music": (settings.MUSIC_URL, "/music"),
    "movie": (settings.MOVIES_URL, "/movies"),
    "videogames": (settings.VIDEOGAMES_URL, "/videogames"),
}


async def proxy_search(service: str, query_text: str) -> Any:
    base, path = SERVICE_MAP[service]
    url = f"{base.rstrip('/')}{path}"
    try:
        # Les searchers attendent un paramètre `query`
        resp = await http_client.get(url, params={"query": query_text})
    except httpx.RequestError as e:
        raise HTTPException(status_code=502, detail=f"Service {service} indisponible: {e}")
    if resp.status_code >= 400:
        raise HTTPException(status_code=resp.status_code, detail={
            "message": f"Erreur du service {service}",
            "body": resp.text,
        })
    return resp.json()


# =========================
# Hooks / réponses standardisées
# =========================
@app.exception_handler(HTTPException)
async def http_exception_handler(request: Request, exc: HTTPException):
    return JSONResponse(status_code=exc.status_code, content={
        "error": True,
        "status": exc.status_code,
        "detail": exc.detail,
    })


def _extract_query(query: Optional[str], q: Optional[str], title: Optional[str]) -> str:
    for val in (query, q, title):
        if val:
            return val
    raise HTTPException(status_code=422, detail="Paramètre 'query' manquant.")


async def _handle_search(service: str, query: Optional[str], q: Optional[str], title: Optional[str], auth: AuthContext):
    search_query = _extract_query(query, q, title)


    # Appliquer rate limiting
    used, limit = await rate_limiter.enforce(auth.api_key, auth.limits)
    # Proxy
    data = await proxy_search(service, search_query)

    # Exposer quelques en-têtes de quota
    headers = {
        "X-RateLimit-PerSecond": str(auth.limits.per_second),
        "X-RateLimit-Month": str(limit),
        "X-RateLimit-Month-Used": str(used),
        "X-RateLimit-Month-Remaining": str(max(limit - used, 0)),
        "X-Plan": auth.plan,
    }
    return JSONResponse(content=data, headers=headers)


# =========================
# Endpoints publics
# =========================
@app.get("/book/search")
async def book_search(
    query: Optional[str] = None,
    q: Optional[str] = Query(default=None, alias="q"),
    title: Optional[str] = None,
    auth: AuthContext = Depends(require_api_key),
):
    return await _handle_search("book", query, q, title, auth)


@app.get("/music/search")
async def music_search(
    query: Optional[str] = None,
    q: Optional[str] = Query(default=None, alias="q"),
    title: Optional[str] = None,
    auth: AuthContext = Depends(require_api_key),
):
    return await _handle_search("music", query, q, title, auth)


@app.get("/movie/search")
async def movie_search(
    query: Optional[str] = None,
    q: Optional[str] = Query(default=None, alias="q"),
    title: Optional[str] = None,
    auth: AuthContext = Depends(require_api_key),
):
    return await _handle_search("movie", query, q, title, auth)


@app.get("/videogames/search")
async def videogames_search(
    query: Optional[str] = None,
    q: Optional[str] = Query(default=None, alias="q"),
    title: Optional[str] = None,
    auth: AuthContext = Depends(require_api_key),
):
    return await _handle_search("videogames", query, q, title, auth)


@app.get("/me/usage")
async def my_usage(auth: AuthContext = Depends(require_api_key)):
    return await rate_limiter.usage(auth.api_key, auth.limits)


# =========================
# Shutdown propre du client HTTP
# =========================
@app.on_event("shutdown")
async def _shutdown():
    await http_client.aclose()
    # Pas besoin de fermer Redis; le client se ferme avec le process


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("gateway:app", host="0.0.0.0", port=int(os.getenv("PORT", 8080)), reload=True)
