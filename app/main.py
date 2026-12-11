"""Aplicación FastAPI: una web pública de solo lectura y un admin con Basic Auth."""

from __future__ import annotations

import asyncio
import logging
import math
import os
import re
import secrets
import sqlite3
import threading
import time
from collections import deque
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.staticfiles import StaticFiles

from app import db, market, views

BASE_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = BASE_DIR / "static"
security = HTTPBasic()
TICKER_RE = re.compile(r"^[a-z0-9][a-z0-9.\-^=]{0,19}$")

# Freno a la fuerza bruta: tras MAX_FAILURES fallos en FAIL_WINDOW segundos, el admin
# responde 429 hasta que caduquen. Es global (el admin tiene un único usuario).
MAX_FAILURES = 10
FAIL_WINDOW = 600
_failures: deque[float] = deque()
_failures_lock = threading.Lock()


def check_auth(credentials: HTTPBasicCredentials = Depends(security)) -> None:
    now = time.monotonic()
    with _failures_lock:
        while _failures and now - _failures[0] > FAIL_WINDOW:
            _failures.popleft()
        if len(_failures) >= MAX_FAILURES:
            raise HTTPException(429, "Demasiados intentos; prueba más tarde")

    user = os.getenv("ADMIN_USER", "admin").encode()
    password = os.getenv("ADMIN_PASSWORD", "").encode()
    valid = (
        bool(password)
        and secrets.compare_digest(credentials.username.encode(), user)
        and secrets.compare_digest(credentials.password.encode(), password)
    )
    if not valid:
        with _failures_lock:
            _failures.append(now)
        raise HTTPException(401, "No autorizado", headers={"WWW-Authenticate": "Basic"})


def _number(payload: dict, key: str, required: bool = True) -> float | None:
    raw = payload.get(key)
    if raw in (None, ""):
        if required:
            return 0.0
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        raise HTTPException(400, f"{key} no es un número")
    if not math.isfinite(value) or value < 0:
        raise HTTPException(400, f"{key} debe ser un número positivo")
    return value


def _connect(db_path: Path) -> sqlite3.Connection:
    c = sqlite3.connect(db_path, timeout=10)
    c.row_factory = sqlite3.Row
    return c


def create_app(conn: sqlite3.Connection | None = None, refresh_fn=None, scheduler: bool | None = None) -> FastAPI:
    """Con `conn` (tests) se usa esa conexión; si no, una conexión por petición al fichero."""
    if scheduler is None:
        scheduler = conn is None and os.getenv("ENABLE_SCHEDULER", "1") != "0"

    if conn is None:
        db_path = Path(os.getenv("DB_PATH", str(BASE_DIR / "data" / "stocks.db")))
        db_path.parent.mkdir(parents=True, exist_ok=True)
        with _connect(db_path) as init:
            init.execute("PRAGMA journal_mode=WAL")
            db.init_db(init)

        def get_conn():
            c = _connect(db_path)
            try:
                yield c
            finally:
                c.close()

        def run_refresh(fn):
            c = _connect(db_path)
            try:
                return fn(c)
            finally:
                c.close()
    else:
        def get_conn():
            return conn

        def run_refresh(fn):
            return fn(conn)

    refresh = refresh_fn or (lambda c: market.refresh(c))
    if not os.getenv("ADMIN_PASSWORD"):
        logging.warning("ADMIN_PASSWORD vacío: el admin rechazará todos los accesos")

    @asynccontextmanager
    async def lifespan(application: FastAPI):
        task = None
        if scheduler:
            async def loop():
                interval = int(os.getenv("REFRESH_INTERVAL_SECONDS", "3600"))
                await asyncio.sleep(5)
                while True:
                    try:
                        await asyncio.to_thread(run_refresh, refresh)
                    except Exception:
                        logging.exception("Fallo en la actualización programada")
                    await asyncio.sleep(interval)

            task = asyncio.create_task(loop())
        yield
        if task:
            task.cancel()

    app = FastAPI(title="Stocks Dashboard", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)

    @app.get("/healthz")
    @app.get("/health")
    def healthz():
        return {"status": "ok"}

    @app.get("/", response_class=FileResponse)
    def index():
        return FileResponse(STATIC_DIR / "index.html")

    @app.get("/robots.txt", response_class=FileResponse)
    def robots():
        return FileResponse(STATIC_DIR / "robots.txt")

    @app.get("/admin", response_class=FileResponse)
    def admin(_=Depends(check_auth)):
        return FileResponse(STATIC_DIR / "admin.html")

    @app.get("/api/public/dashboard")
    def public_dashboard(c: sqlite3.Connection = Depends(get_conn)):
        return views.public_dashboard(c)

    @app.get("/api/admin/dashboard")
    def admin_dashboard(_=Depends(check_auth), c: sqlite3.Connection = Depends(get_conn)):
        return views.admin_dashboard(c)

    @app.post("/api/admin/assets")
    async def save_asset(payload: dict, _=Depends(check_auth), c: sqlite3.Connection = Depends(get_conn)):
        ticker = str(payload.get("ticker", "")).strip().lower()
        if not TICKER_RE.match(ticker):
            raise HTTPException(400, "Ticker no válido")
        db.upsert_asset(
            c,
            {
                "ticker": ticker,
                "name": str(payload.get("name", "")).strip()[:80],
                "kind": payload.get("kind") if payload.get("kind") in ("stock", "etf") else "stock",
                "quantity": _number(payload, "quantity"),
                "avg_buy": _number(payload, "avg_buy"),
                "override_price": _number(payload, "override_price", required=False),
            },
        )
        return {"ok": True, "ticker": ticker}

    @app.delete("/api/admin/assets/{ticker}")
    def remove_asset(ticker: str, _=Depends(check_auth), c: sqlite3.Connection = Depends(get_conn)):
        db.delete_asset(c, ticker.lower())
        return {"ok": True}

    @app.post("/api/admin/refresh")
    def refresh_now(_=Depends(check_auth), c: sqlite3.Connection = Depends(get_conn)):
        result = refresh(c) or {}
        return {"ok": True, **result}

    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
    return app


app = create_app()
