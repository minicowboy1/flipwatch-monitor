"""Alertas de subastas de eBay que cada amigo pone desde su link.

Cada alerta se convierte en un monitor más del motor, con dos diferencias:

  * sus claves llevan un prefijo propio (`amigo3-7|ebay:…`), así que si dos
    personas vigilan la misma carta, cada una tiene su historial y sus avisos;
  * avisa solo al ntfy de esa persona, nunca a los canales del administrador.

Usan las llaves de eBay del administrador. El plan gratuito de eBay da 5,000
llamadas al día: con el tope de alertas por persona y revisando cada 10
minutos (144 llamadas al día por alerta) caben unas 30 alertas en total.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import time
from typing import Any, Optional

SCHEMA = """
CREATE TABLE IF NOT EXISTS wl_subastas (
    id          INTEGER PRIMARY KEY,
    persona_id  INTEGER NOT NULL,
    carta       TEXT NOT NULL,
    precio_max  REAL,
    aviso_min   INTEGER NOT NULL DEFAULT 15,
    excluir     TEXT NOT NULL DEFAULT '[]',
    solo_usa    INTEGER NOT NULL DEFAULT 1,
    activo      INTEGER NOT NULL DEFAULT 1,
    creado      REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_wl_subastas_persona ON wl_subastas(persona_id);
"""

MAX_POR_PERSONA = 5
INTERVALO = 600                     # segundos entre revisiones de cada alerta
EXCLUIR = ["proxy", "custom", "altered", "playtest", "lot of"]
TEMA_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def prefijo(pid: int, aid: int) -> str:
    return f"amigo{pid}-{aid}|"


def nombre_target(pid: int, aid: int) -> str:
    return f"amigo:{pid}:{aid}"


def es_de_amigo(clave: str) -> bool:
    return clave.startswith("amigo")


def canal(tema: str) -> dict[str, Any]:
    """El ntfy de una persona. NTFY_SERVER sirve para un servidor ntfy propio."""
    c: dict[str, Any] = {"type": "ntfy", "topic": tema}
    if servidor := os.environ.get("NTFY_SERVER"):
        c["server"] = servidor
    return c


def _num(v: Any) -> Optional[float]:
    if v in (None, ""):
        return None
    try:
        n = float(str(v).replace(",", ".").replace("$", ""))
    except ValueError:
        raise ValueError(f"«{v}» no es un número.") from None
    return n if n > 0 else None


def _lista(v: Any) -> list[str]:
    if isinstance(v, list):
        return [str(x).strip() for x in v if str(x).strip()]
    return [x.strip() for x in str(v or "").split(",") if x.strip()]


class SubastasAmigos:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn
        self.conn.executescript(SCHEMA)
        columnas = {r["name"] for r in self.conn.execute("PRAGMA table_info(wl_personas)")}
        if "ntfy_topic" not in columnas:
            self.conn.execute("ALTER TABLE wl_personas ADD COLUMN ntfy_topic TEXT")
        self.conn.commit()

    # ---------- avisos de cada persona ----------

    def tema(self, pid: int) -> str:
        row = self.conn.execute("SELECT ntfy_topic FROM wl_personas WHERE id=?", (pid,)).fetchone()
        return (row["ntfy_topic"] or "") if row else ""

    def fijar_tema(self, pid: int, tema: str) -> None:
        tema = (tema or "").strip()
        if tema and not TEMA_RE.match(tema):
            raise ValueError("El tema solo puede llevar letras sin acentos, números, - y _ (máximo 64).")
        self.conn.execute("UPDATE wl_personas SET ntfy_topic=? WHERE id=?", (tema or None, pid))
        self.conn.commit()

    # ---------- alertas ----------

    def de(self, pid: int) -> list[sqlite3.Row]:
        return list(self.conn.execute(
            "SELECT * FROM wl_subastas WHERE persona_id=? ORDER BY creado", (pid,)))

    def conteos(self) -> dict[int, int]:
        return {r["persona_id"]: r["n"] for r in self.conn.execute(
            "SELECT persona_id, COUNT(*) AS n FROM wl_subastas GROUP BY persona_id")}

    def agregar(self, pid: int, d: dict[str, Any]) -> int:
        carta = str(d.get("carta") or "").strip()
        if not carta:
            raise ValueError("Escribe el nombre de la carta.")
        if len(self.de(pid)) >= MAX_POR_PERSONA:
            raise ValueError(f"Puedes tener hasta {MAX_POR_PERSONA} alertas. Borra una para agregar otra.")
        try:
            aviso = int(float(d.get("aviso_min") or 15))
        except (TypeError, ValueError):
            raise ValueError("Escribe los minutos con número.") from None
        if not 1 <= aviso <= 180:
            raise ValueError("El aviso va de 1 a 180 minutos antes del cierre.")
        excluir = _lista(d.get("excluir")) if d.get("excluir") is not None else EXCLUIR
        cur = self.conn.execute(
            "INSERT INTO wl_subastas (persona_id, carta, precio_max, aviso_min, excluir, solo_usa, creado)"
            " VALUES (?,?,?,?,?,?,?)",
            (pid, carta, _num(d.get("precio_max")), aviso, json.dumps(excluir),
             int(bool(d.get("solo_usa", True))), time.time()))
        self.conn.commit()
        return int(cur.lastrowid)

    def _suya(self, aid: int, pid: int) -> sqlite3.Row:
        row = self.conn.execute("SELECT * FROM wl_subastas WHERE id=? AND persona_id=?",
                                (aid, pid)).fetchone()
        if row is None:
            raise KeyError("Esa alerta no existe.")
        return row

    def activar(self, aid: int, pid: int, activo: bool) -> None:
        self._suya(aid, pid)
        self.conn.execute("UPDATE wl_subastas SET activo=? WHERE id=?", (int(activo), aid))
        self.conn.commit()

    def borrar(self, aid: int, pid: int) -> None:
        self._suya(aid, pid)
        self.conn.execute("DELETE FROM wl_subastas WHERE id=?", (aid,))
        # sus resultados, su historial y sus avisos se van con ella
        patron = prefijo(pid, aid) + "%"
        for tabla in ("offer_state", "price_history", "alerts"):
            self.conn.execute(f"DELETE FROM {tabla} WHERE key LIKE ?", (patron,))
        self.conn.commit()

    # ---------- para el motor ----------

    @staticmethod
    def ebay_listo() -> bool:
        return bool(os.environ.get("EBAY_CLIENT_ID") and os.environ.get("EBAY_CLIENT_SECRET"))

    def targets(self) -> list[dict[str, Any]]:
        """Un monitor de eBay por alerta activa de cada persona activa."""
        if not self.ebay_listo():
            return []
        out = []
        for r in self.conn.execute(
                "SELECT s.*, p.ntfy_topic FROM wl_subastas s JOIN wl_personas p ON p.id = s.persona_id"
                " WHERE s.activo=1 AND p.activo=1 ORDER BY s.id"):
            t: dict[str, Any] = {
                "name": nombre_target(r["persona_id"], r["id"]),
                "type": "ebay", "environment": "production",
                "client_id": os.environ.get("EBAY_CLIENT_ID", ""),
                "client_secret": os.environ.get("EBAY_CLIENT_SECRET", ""),
                "card_name": r["carta"], "auctions": True, "include_shipping": True,
                "alert_on_new": True, "market": "US", "interval": INTERVALO,
                "exclude": json.loads(r["excluir"] or "[]"),
                "ending_soon_minutes": r["aviso_min"],
                "key_prefix": prefijo(r["persona_id"], r["id"]),
                # sin tema no hay a quién avisar, pero los resultados sí se ven en su página
                "notify": [canal(r["ntfy_topic"])] if r["ntfy_topic"] else [],
            }
            if host := os.environ.get("EBAY_API_HOST"):       # para pruebas sin internet
                t["api_host"] = host
            if r["precio_max"] is not None:
                t["max_price"] = r["precio_max"]
            if r["solo_usa"]:
                t["item_location_country"] = "US"
            out.append(t)
        return out
