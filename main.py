"""
EEU Prepaid Electricity - Prototype Backend (FastAPI)

Two payment modes, chosen automatically at start-up:
  sandbox  - built-in Telebirr simulator (default, no credentials needed)
  telebirr - real Telebirr H5 checkout, only when every variable listed in
             telebirr.py is set. In this mode the simulator routes are disabled.

Also serves the customer web page (index.html) at "/".
"""
import hashlib
import hmac
import logging
import os
import secrets
import sqlite3
import time
from contextlib import closing

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

import telebirr

log = logging.getLogger("eeu")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB = os.environ.get("EEU_DB", "eeu.db")
CALLBACK_SECRET = os.environ.get(
    "CALLBACK_SECRET", "prototype-shared-secret-change-me"
).encode()
TARIFF_ETB_PER_KWH = float(os.environ.get("TARIFF", "2.2"))  # mock flat tariff

app = FastAPI(title="EEU Prepaid Prototype")


def db():
    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row
    return con


def init_db():
    with closing(db()) as con:
        con.executescript("""
        CREATE TABLE IF NOT EXISTS meters(
            meter_no TEXT PRIMARY KEY, owner TEXT, balance_kwh REAL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS orders(
            id TEXT PRIMARY KEY, meter_no TEXT, amount REAL, kwh REAL,
            status TEXT, created REAL, token TEXT);
        CREATE TABLE IF NOT EXISTS tickets(
            ref TEXT PRIMARY KEY, meter_no TEXT, issue TEXT, description TEXT,
            created REAL);
        """)
        cols = [r["name"] for r in con.execute("PRAGMA table_info(orders)").fetchall()]
        if "secret" not in cols:
            con.execute("ALTER TABLE orders ADD COLUMN secret TEXT")
        for m, o in [("12345678911", "Demo Customer 1"),
                     ("10000000001", "Demo Customer 2")]:
            con.execute(
                "INSERT OR IGNORE INTO meters(meter_no, owner) VALUES(?,?)", (m, o))
        con.commit()


init_db()


def sign(order_id: str, status: str) -> str:
    return hmac.new(CALLBACK_SECRET, f"{order_id}:{status}".encode(),
                    hashlib.sha256).hexdigest()


def make_token() -> str:
    return "".join(str(secrets.randbelow(10)) for _ in range(20))


def new_order_id() -> str:
    # numeric only: Telebirr order IDs must not contain letters or hyphens
    return f"{int(time.time() * 1000)}{secrets.randbelow(1000):03d}"


def get_order(con, oid):
    return con.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()


def secret_ok(row, secret) -> bool:
    return bool(row) and bool(row["secret"]) and hmac.compare_digest(
        str(row["secret"]), str(secret))


def require_sandbox():
    if telebirr.enabled():
        raise HTTPException(404, "Not found")


class OrderIn(BaseModel):
    meter_no: str = Field(pattern=r"^\d{11}$")
    amount: float = Field(gt=0, le=10000)


class PayIn(BaseModel):
    order_id: str
    phone: str = Field(pattern=r"^(09|07)\d{8}$")
    pin: str = Field(pattern=r"^\d{6}$")


class TicketIn(BaseModel):
    meter_no: str
    issue: str
    description: str = ""


class CallbackIn(BaseModel):
    order_id: str
    status: str
    signature: str


class SecretIn(BaseModel):
    secret: str


@app.get("/", include_in_schema=False)
def home():
    return FileResponse(os.path.join(BASE_DIR, "index.html"))


@app.get("/api/config")
def config():
    return {"payment_mode": "telebirr" if telebirr.enabled() else "sandbox"}


@app.post("/api/orders")
def create_order(o: OrderIn):
    with closing(db()) as con:
        if not con.execute("SELECT 1 FROM meters WHERE meter_no=?",
                           (o.meter_no,)).fetchone():
            raise HTTPException(404, "Meter not found")
        oid = new_order_id()
        secret = secrets.token_urlsafe(16)
        kwh = round(o.amount / TARIFF_ETB_PER_KWH, 2)
        con.execute(
            "INSERT INTO orders(id, meter_no, amount, kwh, status, created, token, secret)"
            " VALUES(?,?,?,?,?,?,NULL,?)",
            (oid, o.meter_no, o.amount, kwh, "PENDING", time.time(), secret))
        con.commit()
    return {"order_id": oid, "kwh": kwh, "status": "PENDING", "claim_secret": secret}


# ---- Telebirr sandbox (simulated). Disabled when real Telebirr is on. ----
@app.post("/sandbox/telebirr/pay")
def telebirr_pay(p: PayIn):
    """Pretends to be Telebirr. PIN 000000 simulates a failed payment."""
    require_sandbox()
    status = "SUCCESS" if p.pin != "000000" else "FAILED"
    return {"order_id": p.order_id, "status": status,
            "signature": sign(p.order_id, status)}


@app.post("/api/payments/callback")
def payment_callback(c: CallbackIn):
    require_sandbox()
    if not hmac.compare_digest(c.signature, sign(c.order_id, c.status)):
        raise HTTPException(400, "Bad signature")
    with closing(db()) as con:
        row = get_order(con, c.order_id)
        if not row:
            raise HTTPException(404, "Order not found")
        if row["status"] != "PENDING":  # idempotent: ignore duplicates
            return {"status": row["status"], "token": row["token"]}
        if c.status == "SUCCESS":
            token = make_token()
            con.execute("UPDATE orders SET status='PAID', token=? WHERE id=?",
                        (token, c.order_id))
            con.commit()
            return {"status": "PAID", "token": token}
        con.execute("UPDATE orders SET status='FAILED' WHERE id=?",
                    (c.order_id,))
        con.commit()
        return {"status": "FAILED", "token": None}


@app.post("/api/checkout")
def checkout(p: PayIn):
    """Sandbox only: pay via the simulator, then process the signed callback."""
    res = telebirr_pay(p)
    return payment_callback(CallbackIn(**res))


# ---- Real Telebirr ----
def settle_telebirr(order_id: str) -> str:
    """Ask Telebirr how the order ended and credit it only if it was paid in
    full. Safe to call repeatedly: only a PENDING order can change."""
    with closing(db()) as con:
        row = get_order(con, order_id)
    if not row or row["status"] != "PENDING":
        return row["status"] if row else "NOT_FOUND"
    try:
        q = telebirr.query_order(order_id)
    except Exception:
        log.exception("queryOrder failed for %s", order_id)
        return "PENDING"
    if telebirr.is_paid(q["status"]):
        try:
            paid = float(q["amount"])
        except (TypeError, ValueError):
            paid = None
        new_status, token = "PAID", make_token()
        if paid is None or abs(paid - float(row["amount"])) > 0.005:
            log.error("Amount mismatch for %s: ordered %s, Telebirr %s",
                      order_id, row["amount"], q["amount"])
            new_status, token = "REVIEW", None  # no credit until a person checks
        with closing(db()) as con:
            con.execute("UPDATE orders SET status=?, token=? WHERE id=? AND status='PENDING'",
                        (new_status, token, order_id))
            con.commit()
        return new_status
    if telebirr.is_failed(q["status"]):
        with closing(db()) as con:
            con.execute("UPDATE orders SET status='FAILED' WHERE id=? AND status='PENDING'",
                        (order_id,))
            con.commit()
        return "FAILED"
    return "PENDING"


@app.post("/api/orders/{order_id}/telebirr/start")
def telebirr_start(order_id: str, b: SecretIn):
    if not telebirr.enabled():
        raise HTTPException(404, "Telebirr is not enabled")
    with closing(db()) as con:
        row = get_order(con, order_id)
    if not secret_ok(row, b.secret):
        raise HTTPException(404, "Order not found")
    if row["status"] != "PENDING":
        raise HTTPException(409, "Order is not pending")
    try:
        prepay_id = telebirr.pre_order(
            order_id, f"EEU prepaid {row['kwh']} kWh", row["amount"],
            telebirr.public_base_url() + "/?order=" + order_id)
        url = telebirr.checkout_url(prepay_id)
    except Exception:
        log.exception("Telebirr start failed for %s", order_id)
        raise HTTPException(502, "Telebirr request failed")
    return {"checkout_url": url}


@app.post("/api/payments/telebirr/notify")
async def telebirr_notify(request: Request):
    """Telebirr calls this when a payment finishes. The signature is checked,
    then the order is settled by asking Telebirr directly (queryOrder).
    VERIFY the body format and the reply Telebirr expects."""
    if not telebirr.enabled():
        raise HTTPException(404, "Telebirr is not enabled")
    try:
        payload = await request.json()
    except Exception:
        payload = dict(await request.form())
    if not telebirr.verify_notification(payload):
        raise HTTPException(400, "Bad signature")
    await run_in_threadpool(settle_telebirr, str(payload.get("merch_order_id", "")))
    return {"code": 0, "msg": "success"}


# ---- Customer-facing order data ----
@app.post("/api/orders/{order_id}/claim")
def claim_order(order_id: str, b: SecretIn):
    """Order status, plus the credit once it is paid. Needs the order's own
    secret, which only the device that created the order holds."""
    with closing(db()) as con:
        row = get_order(con, order_id)
    if not secret_ok(row, b.secret):
        raise HTTPException(404, "Order not found")
    if row["status"] == "PENDING" and telebirr.enabled():
        settle_telebirr(order_id)
        with closing(db()) as con:
            row = get_order(con, order_id)
    return {"order_id": row["id"], "meter_no": row["meter_no"],
            "amount": row["amount"], "kwh": row["kwh"], "status": row["status"],
            "token": row["token"] if row["status"] == "PAID" else None}


@app.post("/api/meter/{meter_no}/load")
def load_token(meter_no: str, body: dict):
    token = str(body.get("token", "")).replace(" ", "")
    with closing(db()) as con:
        row = con.execute("SELECT * FROM orders WHERE token=? AND meter_no=?",
                          (token, meter_no)).fetchone()
        if not row or row["status"] != "PAID":
            return {"result": "CARD NOT ACCEPTED"}
        con.execute("UPDATE orders SET status='LOADED' WHERE id=? AND status='PAID'", (row["id"],))
        con.execute(
            "UPDATE meters SET balance_kwh = balance_kwh + ? WHERE meter_no=?",
            (row["kwh"], meter_no))
        con.commit()
        bal = con.execute("SELECT balance_kwh FROM meters WHERE meter_no=?",
                          (meter_no,)).fetchone()[0]
    return {"result": "CARD ACCEPTED", "balance_kwh": bal}


@app.get("/api/history/{meter_no}")
def history(meter_no: str):
    """Order list for a meter. Never includes credit or secrets."""
    with closing(db()) as con:
        rows = con.execute(
            "SELECT id, meter_no, amount, kwh, status, created FROM orders"
            " WHERE meter_no=? ORDER BY created DESC", (meter_no,)).fetchall()
    return [dict(r) for r in rows]


@app.post("/api/tickets")
def ticket(t: TicketIn):
    ref = "T" + secrets.token_hex(3).upper()
    with closing(db()) as con:
        con.execute("INSERT INTO tickets VALUES(?,?,?,?,?)",
                    (ref, t.meter_no, t.issue, t.description, time.time()))
        con.commit()
    return {"ref": ref}
