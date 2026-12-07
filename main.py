import csv
import hashlib
import hmac
import io
import json
import os
import secrets
import sqlite3
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Literal
from uuid import uuid4

from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, ConfigDict, Field, model_validator

ROOT = Path(__file__).resolve().parent
DATABASE_URL = os.getenv("DATABASE_URL")
LEVELS = ("surface", "middle", "bottom")
METRICS = {"do": "Oxígeno disuelto", "temp": "Temperatura", "ph": "pH",
           "turbidity": "Turbidez", "conductivity": "Conductividad"}
MOTOR_ORDER_TTL = timedelta(minutes=2)   # una orden vieja no se ejecuta (la sonda podria moverse sin que nadie mire)
MOTOR_MAX_MS = 3_600_000   # 1 hora: solo un tope tecnico, la duracion es libre
DEFAULT_LIMITS = {"do": {"min": 6, "max": 8.5}, "temp": {"min": 9, "max": 14},
                  "ph": {"min": 6.5, "max": 8}, "turbidity": {"min": 5, "max": 20},
                  "conductivity": {"min": 20, "max": 500}}


def now():
    return datetime.now(timezone.utc).isoformat()


@contextmanager
def database():
    if DATABASE_URL:
        import psycopg
        from psycopg.rows import dict_row
        connection = psycopg.connect(DATABASE_URL, row_factory=dict_row)
    else:
        connection = sqlite3.connect(ROOT / "fishmon.sqlite3", timeout=15)
        connection.row_factory = sqlite3.Row
        connection.execute("BEGIN IMMEDIATE")
    try:
        def execute(sql, args=()):
            return connection.execute(sql.replace("?", "%s") if DATABASE_URL else sql, args)
        yield execute
        connection.commit()
    except BaseException:
        connection.rollback()
        raise
    finally:
        connection.close()


def initialize_db():
    with database() as q:
        q("CREATE TABLE IF NOT EXISTS settings (id INTEGER PRIMARY KEY, limits TEXT NOT NULL)")
        q("CREATE TABLE IF NOT EXISTS admin_credential (id INTEGER PRIMARY KEY, salt TEXT NOT NULL, digest TEXT NOT NULL)")
        q("CREATE TABLE IF NOT EXISTS readings (id TEXT PRIMARY KEY, received_at TEXT NOT NULL, depth TEXT NOT NULL, depth_m DOUBLE PRECISION NOT NULL, payload TEXT NOT NULL)")
        q("CREATE INDEX IF NOT EXISTS readings_depth_time ON readings(depth, received_at)")
        q("CREATE TABLE IF NOT EXISTS events (id TEXT PRIMARY KEY, received_at TEXT NOT NULL, payload TEXT NOT NULL)")
        q("CREATE TABLE IF NOT EXISTS motor_orders (id TEXT PRIMARY KEY, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, action TEXT NOT NULL, duration_ms INTEGER NOT NULL, level TEXT NOT NULL, status TEXT NOT NULL)")
        q("INSERT INTO settings VALUES (1, ?) ON CONFLICT (id) DO NOTHING", (json.dumps(DEFAULT_LIMITS),))
        if os.getenv("ADMIN_PASSWORD") and not q("SELECT id FROM admin_credential WHERE id=1").fetchone():
            salt, digest = hash_password(os.environ["ADMIN_PASSWORD"])
            q("INSERT INTO admin_credential VALUES (1, ?, ?) ON CONFLICT (id) DO NOTHING", (salt, digest))


def limits_from(q, lock=False):
    suffix = " FOR UPDATE" if lock and DATABASE_URL else ""
    return json.loads(q("SELECT limits FROM settings WHERE id=1" + suffix).fetchone()["limits"])


def latest(q, depth):
    row = q("SELECT payload FROM readings WHERE depth=? ORDER BY received_at DESC, id DESC LIMIT 1", (depth,)).fetchone()
    return json.loads(row["payload"]) if row else None


def classify(value, limits):
    if value is None:
        return "missing"
    low, high = limits["min"], limits["max"]
    margin = (high - low) * 0.07
    if value < low - margin or value > high + margin:
        return "critical"
    return "warning" if value < low or value > high else "good"


def record_transitions(q, reading, old, limits, previous_limits=None):
    for k, label in METRICS.items():
        value = reading[k]
        status = classify(value, limits[k])
        previous = classify(old[k], (previous_limits or limits)[k]) if old else "missing"
        if status in ("warning", "critical") and status != previous:
            event = dict(id=str(uuid4()), time=now(), severity=status, title=label + " fuera de rango",
                         value=value, metric=k, depth=reading["depth"], depth_m=reading["depth_m"])
            q("INSERT INTO events VALUES (?, ?, ?)", (event["id"], event["time"], json.dumps(event)))


class Reading(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    dispositivo: Literal["FM-01"] = "FM-01"
    nivel: Literal["surface", "middle", "bottom"]
    profundidad_m: float = Field(ge=0, le=100)
    oxigeno_disuelto: float | None = Field(default=None, ge=0)
    temperatura: float | None = None
    ph: float | None = Field(default=None, ge=-10, le=14)   # voltaje del sensor (puede ser negativo)
    turbidez: float | None = Field(default=None, ge=0)
    conductividad: float | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def has_measurement(self):
        if all(v is None for v in (self.oxigeno_disuelto, self.temperatura, self.ph, self.turbidez, self.conductividad)):
            raise ValueError("Debe incluir al menos una medición válida")
        return self


class Range(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    min: float
    max: float

    @model_validator(mode="after")
    def check_range(self):
        if self.min >= self.max:
            raise ValueError("El mínimo debe ser menor que el máximo")
        return self


class LimitsRequest(BaseModel):
    password: str
    limits: dict[str, Range]


class Confirmation(BaseModel):
    password: str


class PasswordChange(BaseModel):
    current_password: str = Field(max_length=128)
    new_password: str = Field(min_length=6, max_length=128)


class MotorOrder(BaseModel):
    model_config = ConfigDict(extra="forbid")
    accion: Literal["subir", "bajar", "detener"]
    duracion_ms: int = Field(default=0, ge=0, le=MOTOR_MAX_MS)
    nivel: Literal["surface", "middle", "bottom"]

    @model_validator(mode="after")
    def check_duration(self):
        if self.accion != "detener" and self.duracion_ms < 1:
            raise ValueError("La duración debe ser mayor que 0 ms")
        return self


class DeleteReadings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    password: str
    antes_de: datetime   # se borran las mediciones y alertas recibidas antes de esta fecha/hora


class MotorStatus(BaseModel):
    model_config = ConfigDict(extra="forbid")
    estado: Literal["recibida", "rechazada", "sin_respuesta"]


def hash_password(password, salt=None):
    salt = salt or secrets.token_hex(32)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), 600_000).hex()
    return salt, digest


def require_admin(q, password):
    row = q("SELECT salt, digest FROM admin_credential WHERE id=1").fetchone()
    if not row:
        raise HTTPException(503, "Falta configurar ADMIN_PASSWORD")
    if not password or len(password) > 128:
        raise HTTPException(401, "Contraseña incorrecta")
    _, digest = hash_password(password, row["salt"])
    if not hmac.compare_digest(digest, row["digest"]):
        raise HTTPException(401, "Contraseña incorrecta")


def require_secret(value, variable):
    expected = os.getenv(variable)
    if not expected:
        raise HTTPException(503, f"Falta configurar {variable}")
    if not value or not hmac.compare_digest(value.encode(), expected.encode()):
        raise HTTPException(401, "Credencial incorrecta")


@asynccontextmanager
async def lifespan(app):
    if os.getenv("RENDER") and not DATABASE_URL:
        raise RuntimeError("Configura DATABASE_URL en Render")
    initialize_db()
    yield


app = FastAPI(title="FishMon365", lifespan=lifespan)


@app.get("/")
def index():
    return FileResponse(ROOT / "index.html")


@app.get("/api/health")
def health():
    return {"status": "ok"}


@app.post("/api/mediciones", status_code=201)
def receive(data: Reading, x_api_key: str = Header(default="")):
    require_secret(x_api_key, "DEVICE_API_KEY")
    with database() as q:
        limits = limits_from(q, lock=True)
        reading = dict(id=str(uuid4()), time=now(), depth=data.nivel, depth_m=data.profundidad_m,
                       do=data.oxigeno_disuelto, temp=data.temperatura, ph=data.ph,
                       turbidity=data.turbidez, conductivity=data.conductividad)
        old = latest(q, data.nivel)
        q("INSERT INTO readings VALUES (?, ?, ?, ?, ?)",
          (reading["id"], reading["time"], reading["depth"], reading["depth_m"], json.dumps(reading)))
        record_transitions(q, reading, old, limits)
    return {"ok": True, "id": reading["id"], "received_at": reading["time"]}


@app.get("/api/estado")
def state():
    with database() as q:
        limits = limits_from(q)
        history = {}
        for depth in LEVELS:
            rows = q("SELECT payload FROM readings WHERE depth=? ORDER BY received_at DESC, id DESC LIMIT 100", (depth,)).fetchall()
            history[depth] = [json.loads(row["payload"]) for row in reversed(rows)]
        events = [json.loads(row["payload"]) for row in q("SELECT payload FROM events ORDER BY received_at DESC LIMIT 100").fetchall()]
    return {"limits": limits, "history": history, "events": events, "server_time": now()}


@app.put("/api/limites")
def save_limits(data: LimitsRequest):
    if set(data.limits) != set(METRICS):
        raise HTTPException(422, "Se requieren los cinco parámetros")
    limits = {k: v.model_dump() for k, v in data.limits.items()}
    with database() as q:
        before = limits_from(q, lock=True)
        require_admin(q, data.password)
        q("UPDATE settings SET limits=? WHERE id=1", (json.dumps(limits),))
        for depth in LEVELS:
            reading = latest(q, depth)
            if reading:
                record_transitions(q, reading, reading, limits, before)
    return {"ok": True, "limits": limits}


@app.post("/api/alertas/limpiar")
def clear_events(data: Confirmation):
    with database() as q:
        limits_from(q, lock=True)
        require_admin(q, data.password)
        q("DELETE FROM events")
    return {"ok": True}


@app.put("/api/contrasena")
def change_password(data: PasswordChange):
    with database() as q:
        limits_from(q, lock=True)
        require_admin(q, data.current_password)
        if data.current_password == data.new_password:
            raise HTTPException(422, "La nueva contraseña debe ser diferente")
        salt, digest = hash_password(data.new_password)
        q("UPDATE admin_credential SET salt=?, digest=? WHERE id=1", (salt, digest))
    return {"ok": True}


@app.get("/api/exportar")
def export():
    with database() as q:
        rows = q("SELECT payload FROM readings ORDER BY received_at").fetchall()
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["fecha_hora_utc", "nivel", "profundidad_m", "oxigeno_v", "temperatura_c", "ph_v", "turbidez_v", "resistencia_ohm"])
    for row in rows:
        r = json.loads(row["payload"])
        writer.writerow([r["time"], r["depth"], r["depth_m"], *(r[k] for k in METRICS)])
    return Response("\ufeff" + output.getvalue(), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": 'attachment; filename="fishmon365-mediciones.csv"'})


@app.post("/api/mediciones/borrar")
def delete_test_readings(data: DeleteReadings):
    limit = data.antes_de if data.antes_de.tzinfo else data.antes_de.replace(tzinfo=timezone.utc)
    limit = limit.astimezone(timezone.utc).isoformat()
    with database() as q:
        limits_from(q, lock=True)
        require_admin(q, data.password)
        readings = q("DELETE FROM readings WHERE received_at < ?", (limit,)).rowcount
        events = q("DELETE FROM events WHERE received_at < ?", (limit,)).rowcount
    return {"ok": True, "mediciones_borradas": readings, "alertas_borradas": events}


# ================= CONTROL MANUAL DEL MOTOR =================
# El dashboard crea la orden; la central la consulta con su clave de dispositivo,
# la envia por LoRa a la boya y luego informa si la boya la recibio.

def motor_row(row):
    return dict(id=row["id"], creada=row["created_at"], actualizada=row["updated_at"],
                accion=row["action"], duracion_ms=row["duration_ms"], nivel=row["level"], estado=row["status"])


def expire_old_orders(q):
    limit = (datetime.now(timezone.utc) - MOTOR_ORDER_TTL).isoformat()
    q("UPDATE motor_orders SET status='vencida', updated_at=? WHERE status IN ('pendiente', 'enviada') AND created_at < ?",
      (now(), limit))


@app.post("/api/motor", status_code=201)
def create_motor_order(data: MotorOrder):
    with database() as q:
        limits_from(q, lock=True)
        expire_old_orders(q)
        if data.accion == "detener":   # detener tiene prioridad: anula las ordenes que aun no llegan
            q("UPDATE motor_orders SET status='cancelada', updated_at=? WHERE status IN ('pendiente', 'enviada')", (now(),))
        elif q("SELECT id FROM motor_orders WHERE status IN ('pendiente', 'enviada')").fetchone():
            raise HTTPException(409, "Ya hay una orden en curso; espera a que la boya la reciba")
        order_id = uuid4().hex[:8]
        q("INSERT INTO motor_orders VALUES (?, ?, ?, ?, ?, ?, ?)",
          (order_id, now(), now(), data.accion, data.duracion_ms, data.nivel, "pendiente"))
        row = q("SELECT * FROM motor_orders WHERE id=?", (order_id,)).fetchone()
    return motor_row(row)


@app.get("/api/motor")
def motor_orders():
    with database() as q:
        expire_old_orders(q)
        rows = q("SELECT * FROM motor_orders ORDER BY created_at DESC LIMIT 8").fetchall()
    return {"ordenes": [motor_row(r) for r in rows], "max_ms": MOTOR_MAX_MS}


@app.get("/api/motor/pendiente")
def next_motor_order(x_api_key: str = Header(default="")):
    require_secret(x_api_key, "DEVICE_API_KEY")
    with database() as q:
        limits_from(q, lock=True)
        expire_old_orders(q)
        row = q("SELECT * FROM motor_orders WHERE status IN ('pendiente', 'enviada') ORDER BY created_at LIMIT 1").fetchone()
        if not row:
            return {"id": None}
        q("UPDATE motor_orders SET status='enviada', updated_at=? WHERE id=?", (now(), row["id"]))
    accion = {"subir": "up", "bajar": "down", "detener": "stop"}[row["action"]]
    return {"id": row["id"], "accion": accion,
            "duracion_ms": row["duration_ms"], "nivel": LEVELS.index(row["level"])}


@app.post("/api/motor/{order_id}/estado")
def report_motor_order(order_id: str, data: MotorStatus, x_api_key: str = Header(default="")):
    require_secret(x_api_key, "DEVICE_API_KEY")
    with database() as q:
        if not q("SELECT id FROM motor_orders WHERE id=?", (order_id,)).fetchone():
            raise HTTPException(404, "Orden no encontrada")
        q("UPDATE motor_orders SET status=?, updated_at=? WHERE id=?", (data.estado, now(), order_id))
    return {"ok": True}
