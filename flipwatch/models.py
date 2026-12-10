"""Estructuras de datos compartidas por adaptadores, motor y notificadores."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Optional


@dataclass(frozen=True)
class Offer:
    """Una oferta concreta: un SKU/variante en un retailer, en un momento dado."""

    key: str                      # id estable y único: "shopify:tienda:variant_id"
    title: str
    url: str
    retailer: str
    market: str                   # "MX" | "US" | otro
    in_stock: bool
    price: Optional[float] = None
    currency: str = "USD"
    image: Optional[str] = None
    sku: Optional[str] = None
    extra: dict[str, Any] = field(default_factory=dict)

    def price_str(self) -> str:
        if self.price is None:
            return "—"
        return f"${self.price:,.2f} {self.currency}"


@dataclass
class Event:
    """Algo que le importa al usuario: restock, baja de precio o listado nuevo."""

    kind: str                     # "restock" | "price_drop" | "new_listing" | "back_out"
    offer: Offer
    target_name: str
    previous_price: Optional[float] = None
    #: 100 = el precio más bajo que hemos visto nunca; None si no hay historial
    score: Optional[int] = None
    note: str = ""

    @property
    def headline(self) -> str:
        labels = {
            "restock": "🟢 RESTOCK",
            "price_drop": "💸 BAJA DE PRECIO",
            "best_price": "🏆 MEJOR PRECIO EN MESES",
            "new_listing": "🆕 NUEVO",
            "ending_soon": "⏳ TERMINA PRONTO",
            "bid_up": "🔨 NUEVA PUJA",
            "back_out": "🔴 AGOTADO",
        }
        # un target puede renombrar los eventos (p.ej. un mazo entrando en presupuesto)
        labels.update(self.offer.extra.get("labels", {}))
        return f"{labels.get(self.kind, self.kind.upper())} · {self.offer.retailer}"

    @property
    def restante(self) -> str:
        """Cuánto falta para que termine la subasta, en texto."""
        import time as _t
        ends = self.offer.extra.get("ends_at")
        if not ends:
            return ""
        s = ends - _t.time()
        if s <= 0:
            return "ya terminó"
        if s < 3600:
            return f"termina en {int(s // 60)} min"
        if s < 86400:
            return f"termina en {s / 3600:.1f} h"
        return f"termina en {int(s // 86400)} días"

    @property
    def delta_str(self) -> str:
        if self.kind in ("price_drop", "best_price") and self.previous_price and self.offer.price:
            pct = (self.previous_price - self.offer.price) / self.previous_price * 100
            return f"antes {self.previous_price:,.2f} → ahora {self.offer.price:,.2f} (-{pct:.1f}%)"
        return ""


_EBAY_TAM = re.compile(r"/s-l\d+(\.\w+)$")


def foto_ebay(url: Optional[str], px: int) -> Optional[str]:
    """eBay sirve la misma foto en varios tamaños: .../s-l225.jpg, .../s-l1600.jpg.

    Así se pide la que toca en cada lugar: miniatura en la lista, grande al
    ampliar o en el teléfono. Las URLs de otras tiendas pasan tal cual.
    """
    if not url or "ebayimg.com" not in url:
        return url or None
    return _EBAY_TAM.sub(rf"/s-l{px}\1", url.replace("/thumbs/images/", "/images/"))
