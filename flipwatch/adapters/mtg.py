"""Adaptadores de Magic: The Gathering (Scryfall).

Scryfall es API oficial, gratuita y sin llave. Piden ~100 ms entre peticiones
y un User-Agent identificable; eso se configura en `http.host_intervals`.

`scryfall_deck` toma una decklist y, por cada carta, busca la impresión más
barata (`unique=prints&order=usd`). Emite:
  * una oferta por carta  -> alertas de baja de precio y de mejor precio
  * una oferta "total"    -> avisa cuando el mazo entra o sale del presupuesto
"""
from __future__ import annotations

import os
import re
from typing import Any
from urllib.parse import urlencode

from ..models import Offer
from .base import Adapter, register

BASICS = {
    "plains", "island", "swamp", "mountain", "forest", "wastes",
    "snow-covered plains", "snow-covered island", "snow-covered swamp",
    "snow-covered mountain", "snow-covered forest",
}
LINE_RE = re.compile(r"^\s*(?:(\d+)\s*[xX]?\s+)?(.+?)\s*(?:\([A-Za-z0-9]{3,5}\)\s*[\w-]*)?\s*$")
SKIP_RE = re.compile(r"^\s*(//|#|sideboard|deck|commander\s*$|maybeboard|$)", re.I)


def parse_decklist(text: str) -> list[tuple[int, str]]:
    """Acepta formato MTGO/Moxfield: '1 Sol Ring', '4x Lightning Bolt', comentarios."""
    out: list[tuple[int, str]] = []
    for raw in text.splitlines():
        if SKIP_RE.match(raw):
            continue
        m = LINE_RE.match(raw)
        if not m:
            continue
        qty = int(m.group(1) or 1)
        name = m.group(2).strip()
        if name:
            out.append((qty, name))
    return out


@register("scryfall_deck")
class ScryfallDeckAdapter(Adapter):
    default_market = "US"
    API = os.environ.get("SCRYFALL_API", "https://api.scryfall.com/cards/search")

    def __init__(self, target: dict[str, Any], fetcher):
        super().__init__(target, fetcher)
        self.retailer = target.get("retailer", "Scryfall")
        self.budget: float | None = target.get("budget")
        self.ignore_basics: bool = target.get("ignore_basics", True)
        self.currency_field: str = target.get("price_field", "usd")   # usd | usd_foil | eur
        self.targets_by_card: dict[str, float] = {
            k.lower(): v for k, v in (target.get("card_targets") or {}).items()
        }
        self.deck_name: str = target.get("name", "mazo")
        self.cards: list[tuple[int, str]] = []
        if inline := target.get("cards"):
            self.cards = parse_decklist("\n".join(inline))
        elif path := target.get("decklist_file"):
            with open(path, "r", encoding="utf-8") as fh:
                self.cards = parse_decklist(fh.read())

    async def _cheapest(self, name: str) -> tuple[float | None, str, str, str | None]:
        """Devuelve (precio, url, nombre canónico, imagen) de la impresión más barata."""
        q = f'!"{name}" -is:digital'
        params = {"q": q, "unique": "prints", "order": "usd", "dir": "asc"}
        data = await self.fetcher.json(f"{self.API}?{urlencode(params)}", api=True)
        if not data or not data.get("data"):
            return None, "", name, None
        best_price, best_card = None, None
        for card in data["data"]:
            raw = (card.get("prices") or {}).get(self.currency_field)
            if raw in (None, ""):
                continue
            price = float(raw)
            if best_price is None or price < best_price:
                best_price, best_card = price, card
        if best_card is None:
            first = data["data"][0]
            return None, first.get("scryfall_uri", ""), first.get("name", name), None
        return (best_price, best_card.get("scryfall_uri", ""), best_card.get("name", name),
                _imagen_carta(best_card))

    async def poll(self) -> list[Offer]:
        if not self.cards:
            return []
        currency = "USD" if self.currency_field.startswith("usd") else "EUR"
        offers: list[Offer] = []
        total = 0.0
        missing: list[str] = []

        for qty, name in self.cards:
            if self.ignore_basics and name.lower() in BASICS:
                continue
            price, url, canonical, imagen = await self._cheapest(name)
            if price is None:
                missing.append(name)
                continue
            total += price * qty
            target_price = self.targets_by_card.get(name.lower())
            offers.append(Offer(
                key=f"scryfall:{canonical.lower()}",
                title=f"{canonical}" + (f" ×{qty}" if qty > 1 else ""),
                url=url,
                retailer=self.retailer,
                market=self.market,
                # con precio objetivo, "in_stock" significa "ya está en tu precio"
                in_stock=True if target_price is None else price <= target_price,
                price=price,
                currency=currency,
                image=imagen,
                extra={
                    "qty": qty,
                    "target_price": target_price,
                    "labels": {
                        "restock": "🎯 LLEGÓ A TU PRECIO",
                        "back_out": "↗️ SE PASÓ DE TU PRECIO",
                    } if target_price is not None else {},
                },
            ))

        if self.budget is not None:
            over = total - self.budget
            offers.append(Offer(
                key=f"deck:{self.deck_name}",
                title=f"{self.deck_name} · {len(offers)} cartas"
                      + (" (sin tierras básicas)" if self.ignore_basics else ""),
                url=self.target.get("deck_url", ""),
                retailer="Presupuesto",
                market=self.market,
                in_stock=total <= self.budget,
                price=round(total, 2),
                currency=currency,
                extra={
                    "budget": self.budget,
                    "over_by": round(over, 2),
                    "missing": missing,
                    "labels": {
                        "restock": "🎯 MAZO DENTRO DE PRESUPUESTO",
                        "back_out": "⚠️ MAZO FUERA DE PRESUPUESTO",
                        "price_drop": "📉 EL MAZO BAJÓ DE PRECIO",
                        "best_price": "🏆 EL MAZO NUNCA HABÍA ESTADO TAN BARATO",
                    },
                },
            ))
        # el filtro de keywords no aplica al total del mazo
        return [o for o in offers if o.key.startswith("deck:")] + self.filter(
            [o for o in offers if not o.key.startswith("deck:")]
        )


def _imagen_carta(card: dict) -> str | None:
    """La imagen de la impresión; las cartas de dos caras la traen en cada cara."""
    uris = card.get("image_uris") or ((card.get("card_faces") or [{}])[0].get("image_uris")) or {}
    return uris.get("normal") or uris.get("small")
