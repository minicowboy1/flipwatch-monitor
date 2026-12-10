"""Estado persistente: qué vimos la última vez y qué ya avisamos.

Sin esto el monitor manda la misma alerta cada 30 segundos y la gente
silencia el canal. La deduplicación es la mitad del producto.
"""
from __future__ import annotations

import json
import sqlite3
import time
from typing import Optional

from .models import Event, Offer, foto_ebay

SCHEMA = """
CREATE TABLE IF NOT EXISTS offer_state (
    key           TEXT PRIMARY KEY,
    in_stock      INTEGER NOT NULL,
    price         REAL,
    first_seen    REAL NOT NULL,
    updated       REAL NOT NULL,
    title         TEXT,
    currency      TEXT,
    url           TEXT,
    ends_at       REAL,
    target        TEXT,
    extra         TEXT,
    image         TEXT
);
CREATE TABLE IF NOT EXISTS alerts (
    key        TEXT NOT NULL,
    kind       TEXT NOT NULL,
    sent_at    REAL NOT NULL,
    PRIMARY KEY (key, kind)
);
CREATE INDEX IF NOT EXISTS idx_alerts_sent ON alerts(sent_at);
CREATE TABLE IF NOT EXISTS price_history (
    key    TEXT NOT NULL,
    price  REAL NOT NULL,
    ts     REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_hist_key_ts ON price_history(key, ts);
CREATE TABLE IF NOT EXISTS migraciones (
    nombre  TEXT PRIMARY KEY,
    ts      REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS target_seen (
    name        TEXT PRIMARY KEY,
    first_poll  REAL NOT NULL
);
"""

#: cada cuánto se guarda un punto aunque el precio no haya cambiado
HISTORY_HEARTBEAT = 6 * 3600.0


#: campos de `extra` que vale la pena conservar entre sesiones
GUARDABLES = ("seller", "seller_score", "seller_pct", "bids", "is_auction", "condition",
              "shipping", "shipping_known", "shipping_included", "base_price", "images",
              # 95 Game Center: la impresión exacta, para compararla con otras tiendas
              "card", "set", "set_code", "number", "foil", "language", "quantity", "game")


def _extra_json(offer: Offer) -> str:
    return json.dumps({k: offer.extra[k] for k in GUARDABLES if k in offer.extra})


def _copia_95gc(row: sqlite3.Row, extra: dict) -> Optional[dict]:
    """Una copia de Magic de 95 Game Center, con lo necesario para compararla."""
    if not str(row["key"]).startswith("95gc:") or extra.get("game") != "MTG":
        return None
    return {"carta": extra.get("card", ""), "codigo": extra.get("set_code", ""),
            "edicion": extra.get("set", ""), "numero": str(extra.get("number", "")),
            "condicion": extra.get("condition", ""), "foil": bool(extra.get("foil")),
            "precio": row["price"], "cantidad": int(extra.get("quantity") or 0)}


class Store:
    def __init__(self, path: str = "flipwatch.db"):
        self.conn = sqlite3.connect(path)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        # migración suave para bases creadas antes de estas columnas
        existing = {r["name"] for r in self.conn.execute("PRAGMA table_info(offer_state)")}
        for column in ("title", "currency", "url", "ends_at", "target", "extra", "image"):
            if column not in existing:
                self.conn.execute(f"ALTER TABLE offer_state ADD COLUMN {column} TEXT")
        self._migrar()
        self.conn.commit()

    def _migrar(self) -> None:
        hechas = {r["nombre"] for r in self.conn.execute("SELECT nombre FROM migraciones")}
        if "precios_venta_95gc" not in hechas:
            # 95 Game Center guardaba el precio de lista; ahora es el de venta (≈11 % menos).
            # Sin esto, el primer ciclo avisaría una "baja de precio" falsa en cada copia.
            self.conn.execute("UPDATE offer_state SET price=NULL WHERE key LIKE '95gc:%'")
            self.conn.execute("DELETE FROM price_history WHERE key LIKE '95gc:%'")
            self.conn.execute("INSERT INTO migraciones (nombre, ts) VALUES (?,?)",
                              ("precios_venta_95gc", time.time()))

    def close(self) -> None:
        self.conn.close()

    # ---------- historial de precios ----------

    def record_price(self, key: str, price: Optional[float]) -> None:
        """Guarda un punto si el precio cambió o si ya pasó el heartbeat."""
        if price is None:
            return
        now = time.time()
        row = self.conn.execute(
            "SELECT price, ts FROM price_history WHERE key=? ORDER BY ts DESC LIMIT 1", (key,)
        ).fetchone()
        if row and abs(row["price"] - price) < 1e-9 and now - row["ts"] < HISTORY_HEARTBEAT:
            return
        self.conn.execute(
            "INSERT INTO price_history (key, price, ts) VALUES (?,?,?)", (key, price, now)
        )
        self.conn.commit()

    def price_context(self, key: str, days: int) -> dict[str, float]:
        """min/max/muestras/antigüedad del historial dentro de la ventana."""
        since = time.time() - days * 86400
        row = self.conn.execute(
            "SELECT MIN(price) AS lo, MAX(price) AS hi, COUNT(*) AS n, MIN(ts) AS first"
            " FROM price_history WHERE key=? AND ts >= ?",
            (key, since),
        ).fetchone()
        if not row or not row["n"]:
            return {"n": 0}
        return {
            "lo": row["lo"], "hi": row["hi"], "n": row["n"],
            "age_days": (time.time() - row["first"]) / 86400,
        }

    def deal_score(self, key: str, price: Optional[float], days: int) -> Optional[int]:
        """0-100. 100 = no habíamos visto este producto tan barato en la ventana."""
        if price is None:
            return None
        since = time.time() - days * 86400
        row = self.conn.execute(
            "SELECT COUNT(*) AS n, SUM(CASE WHEN price > ? THEN 1 ELSE 0 END) AS above"
            " FROM price_history WHERE key=? AND ts >= ?",
            (price, key, since),
        ).fetchone()
        if not row or not row["n"]:
            return None
        return round((row["above"] or 0) / row["n"] * 100)

    def history(self, key: str, days: int = 90) -> list[tuple[float, float]]:
        since = time.time() - days * 86400
        return [
            (r["ts"], r["price"])
            for r in self.conn.execute(
                "SELECT ts, price FROM price_history WHERE key=? AND ts>=? ORDER BY ts", (key, since)
            )
        ]

    # ---------- detección de eventos ----------

    def diff(
        self,
        offer: Offer,
        target_name: str,
        *,
        price_drop_pct: float = 10.0,
        alert_on_new: bool = False,
        alert_on_sold_out: bool = False,
        best_price_days: int = 90,
        best_price_min_samples: int = 5,
        best_price_min_age_days: float = 3.0,
        ending_soon_minutes: float = 0.0,
    ) -> Optional[Event]:
        """Compara la oferta contra lo último visto y devuelve un Event si aplica."""
        now = time.time()
        row = self.conn.execute(
            "SELECT in_stock, price FROM offer_state WHERE key = ?", (offer.key,)
        ).fetchone()
        ctx = self.price_context(offer.key, best_price_days)
        score = self.deal_score(offer.key, offer.price, best_price_days)
        is_best = bool(
            offer.price is not None
            and ctx.get("n", 0) >= best_price_min_samples
            and ctx.get("age_days", 0) >= best_price_min_age_days
            and offer.price < ctx["lo"]
        )
        self.record_price(offer.key, offer.price)
        ends_at = offer.extra.get("ends_at")
        # una vez avisado que termina pronto, el aviso no debe tapar las pujas
        # nuevas durante el resto de la subasta
        termina_pronto = bool(
            ending_soon_minutes
            and ends_at
            and 0 < ends_at - now <= ending_soon_minutes * 60
            and not self.already_alerted(offer.key, "ending_soon")
        )

        event: Optional[Event] = None
        if row is None:
            if termina_pronto:
                event = Event("ending_soon", offer, target_name)
            elif alert_on_new and offer.in_stock:
                event = Event("new_listing", offer, target_name)
            self.conn.execute(
                "INSERT INTO offer_state (key, in_stock, price, first_seen, updated,"
                " title, currency, url, ends_at, target, extra, image)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (offer.key, int(offer.in_stock), offer.price, now, now,
                 offer.title, offer.currency, offer.url, offer.extra.get("ends_at"),
                 target_name, _extra_json(offer), offer.image),
            )
        else:
            was_in_stock = bool(row["in_stock"])
            old_price = row["price"]
            if termina_pronto:
                event = Event("ending_soon", offer, target_name, previous_price=old_price)
            elif offer.in_stock and not was_in_stock:
                event = Event("restock", offer, target_name, previous_price=old_price)
            elif not offer.in_stock and was_in_stock and alert_on_sold_out:
                event = Event("back_out", offer, target_name, previous_price=old_price)
            elif (
                offer.extra.get("is_auction")
                and offer.in_stock
                and old_price is not None
                and offer.price is not None
                and offer.price > old_price
            ):
                event = Event("bid_up", offer, target_name, previous_price=old_price)
            elif offer.in_stock and is_best:
                event = Event(
                    "best_price", offer, target_name, previous_price=old_price,
                    note=f"no lo veíamos por debajo de {ctx['lo']:,.2f} en {best_price_days} días",
                )
            elif (
                offer.in_stock
                and old_price
                and offer.price
                and offer.price < old_price
                and (old_price - offer.price) / old_price * 100 >= price_drop_pct
            ):
                event = Event("price_drop", offer, target_name, previous_price=old_price)
            self.conn.execute(
                "UPDATE offer_state SET in_stock=?, price=?, updated=?, title=?,"
                " currency=?, url=?, ends_at=?, target=?, extra=?, image=? WHERE key=?",
                (int(offer.in_stock), offer.price, now, offer.title,
                 offer.currency, offer.url, offer.extra.get("ends_at"), target_name,
                 _extra_json(offer), offer.image, offer.key),
            )
        self.conn.commit()
        if event is not None:
            event.score = score
        return event

    def already_alerted(self, key: str, kind: str) -> bool:
        return self.conn.execute(
            "SELECT 1 FROM alerts WHERE key=? AND kind=?", (key, kind)
        ).fetchone() is not None

    def should_send(self, event: Event, cooldown: float = 900.0) -> bool:
        """Evita repetir la misma alerta dentro de la ventana de enfriamiento."""
        now = time.time()
        row = self.conn.execute(
            "SELECT sent_at FROM alerts WHERE key=? AND kind=?",
            (event.offer.key, event.kind),
        ).fetchone()
        if row and now - row["sent_at"] < cooldown:
            return False
        self.conn.execute(
            "INSERT INTO alerts (key, kind, sent_at) VALUES (?,?,?)"
            " ON CONFLICT(key, kind) DO UPDATE SET sent_at=excluded.sent_at",
            (event.offer.key, event.kind, now),
        )
        self.conn.commit()
        return True

    def target_conocido(self, name: str) -> bool:
        """¿Este monitor ya completó una pasada? Sirve aunque no haya devuelto nada."""
        return self.conn.execute(
            "SELECT 1 FROM target_seen WHERE name=?", (name,)
        ).fetchone() is not None

    def marcar_target(self, name: str) -> None:
        self.conn.execute(
            "INSERT OR IGNORE INTO target_seen (name, first_poll) VALUES (?,?)", (name, time.time())
        )
        self.conn.commit()

    def tracked(self, incluir_terminadas: bool = False) -> list[sqlite3.Row]:
        """Todo lo que se está vigilando ahora mismo, con su último precio.

        Las subastas que ya terminaron no cuentan: salen de la lista solas.
        """
        filtro = "" if incluir_terminadas else \
            " WHERE ends_at IS NULL OR ends_at = '' OR CAST(ends_at AS REAL) > ?"
        return list(self.conn.execute(
            "SELECT key, title, price, currency, in_stock, updated, ends_at, target, url,"
            " extra, image FROM offer_state" + filtro + " ORDER BY key",
            () if incluir_terminadas else (time.time(),)
        ))

    def vista(self, row: sqlite3.Row) -> dict:
        """Una fila de `tracked()` lista para mostrarse en una página."""
        historial = self.history(row["key"], days=90)
        try:
            extra = json.loads(row["extra"] or "{}")
        except (TypeError, ValueError):
            extra = {}
        return {
            "clave": row["key"], "titulo": row["title"] or row["key"],
            "url": row["url"] or "",
            "precio": row["price"], "moneda": row["currency"] or "",
            "en_objetivo": bool(row["in_stock"]), "actualizado": row["updated"],
            "monitor": row["target"] or "",
            "vendedor": extra.get("seller") or "",
            "resenas": extra.get("seller_score"),
            "porcentaje": extra.get("seller_pct"),
            "pujas": extra.get("bids"),
            "envio": extra.get("shipping"),
            "envio_conocido": extra.get("shipping_known"),
            "precio_base": extra.get("base_price"),
            "envio_incluido": extra.get("shipping_included"),
            "condicion": extra.get("condition") or "",
            "subasta": bool(extra.get("is_auction")),
            "imagen": foto_ebay(row["image"], 500),
            "fotos": [foto_ebay(u, 1600) for u in [row["image"], *(extra.get("images") or [])] if u],
            "termina": row["ends_at"], "historial": [p for _, p in historial][-40:],
            "copia": _copia_95gc(row, extra),
        }

    def marcar_terminada(self, key: str, ends_at: float) -> None:
        """Guarda la hora real de cierre (eBay puede moverla), para que salga de la lista."""
        self.conn.execute("UPDATE offer_state SET ends_at=? WHERE key=?", (ends_at, key))
        self.conn.commit()

    def purgar_subastas(self, dias: float = 7.0) -> int:
        """Borra del todo las subastas que terminaron hace más de `dias`.

        Mientras tanto ya no aparecen en la lista, pero su aviso sigue legible
        en "Alertas recientes".
        """
        limite = time.time() - dias * 86400
        claves = [r["key"] for r in self.conn.execute(
            "SELECT key FROM offer_state WHERE ends_at IS NOT NULL AND ends_at != ''"
            " AND CAST(ends_at AS REAL) < ?", (limite,))]
        for key in claves:
            self.conn.execute("DELETE FROM offer_state WHERE key=?", (key,))
            self.conn.execute("DELETE FROM price_history WHERE key=?", (key,))
            self.conn.execute("DELETE FROM alerts WHERE key=?", (key,))
        if claves:
            self.conn.commit()
        return len(claves)

    def olvidar(self, key: str) -> bool:
        """Borra un elemento y todo su historial. Para limpiar falsos positivos."""
        cur = self.conn.execute("DELETE FROM offer_state WHERE key=?", (key,))
        self.conn.execute("DELETE FROM price_history WHERE key=?", (key,))
        self.conn.execute("DELETE FROM alerts WHERE key=?", (key,))
        self.conn.commit()
        return cur.rowcount > 0

    def stats(self) -> dict[str, int]:
        c = self.conn.execute
        return {
            "ofertas_rastreadas": c("SELECT COUNT(*) FROM offer_state").fetchone()[0],
            "en_stock": c("SELECT COUNT(*) FROM offer_state WHERE in_stock=1").fetchone()[0],
            "alertas_enviadas": c("SELECT COUNT(*) FROM alerts").fetchone()[0],
            "puntos_de_precio": c("SELECT COUNT(*) FROM price_history").fetchone()[0],
        }
