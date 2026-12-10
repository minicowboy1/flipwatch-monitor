"""Adaptador de eBay (API oficial Browse).

Necesitas una cuenta gratuita en developer.ebay.com y las llaves de producción
(App ID y Cert ID). El flujo es client_credentials: la aplicación pide un token
que dura 2 h y se renueva sola. No hace falta que un usuario inicie sesión
porque solo se consultan listados públicos.

Casos de uso típicos:
  * "avísame si este vendedor lista tal carta por debajo de X"
  * "avísame de cualquier listado nuevo de este producto bajo Y, con envío incluido"

Límite de la API: 5,000 llamadas al día en el plan gratuito. Con intervalos de
5 minutos caben unos 17 targets sin acercarse al tope.
"""
from __future__ import annotations

import datetime as _dt
import logging
import os
import time
from typing import Any
from urllib.parse import urlencode

import aiohttp

from ..models import Offer
from .base import Adapter, register

log = logging.getLogger("flipwatch.ebay")

#: tokens compartidos entre targets: {client_id: (token, expira_en)}
_TOKEN_CACHE: dict[str, tuple[str, float]] = {}

HOSTS = {
    "production": "https://api.ebay.com",
    "sandbox": "https://api.sandbox.ebay.com",
}

#: IDs de condición de eBay, por si quieres filtrar del lado del servidor
CONDITIONS = {"new": 1000, "new_other": 1500, "used": 3000, "for_parts": 7000}


@register("ebay")
class EbayAdapter(Adapter):
    default_market = "US"

    def __init__(self, target: dict[str, Any], fetcher):
        super().__init__(target, fetcher)
        self.retailer = target.get("retailer", "eBay")
        self.host = target.get("api_host") or HOSTS[target.get("environment", "production")]
        self.client_id = target.get("client_id", "")
        self.client_secret = target.get("client_secret", "")
        self.marketplace = target.get("marketplace", "EBAY_US")
        self.include_shipping = target.get("include_shipping", True)
        self.auctions = bool(target.get("auctions", False))
        self.ultimo_error_token: str = ""
        self.min_seller_score = target.get("min_seller_score")
        # eBay solo calcula el envío si sabe a dónde llega el paquete
        self.zip = str(target.get("delivery_postal_code") or os.environ.get("EBAY_ZIP", "")).strip()
        self.pais_entrega = target.get("delivery_country", "US")
        self.exigir_envio = bool(target.get("require_shipping_known", False))
        # atajo para cartas: el título casi siempre trae "MTG" o "Magic the Gathering"
        if card := target.get("card_name"):
            self.target.setdefault("query", card)
            if not self.keywords:
                self.keywords = [k.lower() for k in target.get("card_keywords",
                                 ["mtg", "magic the gathering", "magic: the gathering"])]
            # la búsqueda de eBay es difusa: "Force of Will" devuelve "Force of Vigor".
            # Por eso se exige que el nombre exacto esté en el título.
            if target.get("strict_name", True) and card not in self.require:
                self.require.append(card)

    # ---------- OAuth ----------

    async def _token(self, force: bool = False) -> str | None:
        cached = _TOKEN_CACHE.get(self.client_id)
        if cached and not force and cached[1] > time.time() + 60:
            return cached[0]
        if not self.client_id or not self.client_secret:
            raise ValueError("ebay: faltan client_id / client_secret (developer.ebay.com)")
        status, body = await self.fetcher.post_form(
            f"{self.host}/identity/v1/oauth2/token",
            {"grant_type": "client_credentials", "scope": "https://api.ebay.com/oauth/api_scope"},
            auth=aiohttp.BasicAuth(self.client_id, self.client_secret),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        if status == 0:
            self.ultimo_error_token = f"sin conexión con {self.host}"
            log.error("ebay: no hubo conexión con %s", self.host)
            return None
        if status != 200 or not isinstance(body, dict) or "access_token" not in body:
            detalle = body.get("error_description") or body.get("error") if isinstance(body, dict) else str(body)
            self.ultimo_error_token = f"HTTP {status}: {detalle}"
            log.error("ebay: no se pudo obtener token (HTTP %s): %s", status, body)
            return None
        self.ultimo_error_token = ""
        token = body["access_token"]
        _TOKEN_CACHE[self.client_id] = (token, time.time() + float(body.get("expires_in", 7200)))
        return token

    # ---------- consulta ----------

    def _filters(self) -> str:
        parts: list[str] = []
        if sellers := self.target.get("sellers"):
            parts.append("sellers:{%s}" % "|".join(sellers))
        lo = self.target.get("min_price")
        hi = self.target.get("max_price")
        if lo is not None or hi is not None:
            rng = f"[{lo if lo is not None else ''}..{hi if hi is not None else ''}]"
            parts.append(f"price:{rng}")
            parts.append(f"priceCurrency:{self.target.get('currency', 'USD')}")
        if conds := self.target.get("conditions"):
            ids = [str(CONDITIONS.get(str(c).lower(), c)) for c in conds]
            parts.append("conditionIds:{%s}" % "|".join(ids))
        if self.auctions and not self.target.get("buying_options"):
            parts.append("buyingOptions:{AUCTION}")
        if opts := self.target.get("buying_options"):
            parts.append("buyingOptions:{%s}" % "|".join(o.upper() for o in opts))
        if country := self.target.get("item_location_country"):
            parts.append(f"itemLocationCountry:{country}")
        return ",".join(parts)

    async def _search(self, token: str) -> tuple[int, Any]:
        params: dict[str, Any] = {"limit": min(int(self.target.get("limit", 50)), 200)}
        if q := self.target.get("query"):
            params["q"] = q
        if cats := self.target.get("category_ids"):
            params["category_ids"] = ",".join(str(c) for c in cats)
        if sort := self.target.get("sort"):
            params["sort"] = sort
        if flt := self._filters():
            params["filter"] = flt
        url = f"{self.host}/buy/browse/v1/item_summary/search?{urlencode(params)}"
        headers = {
            "Authorization": f"Bearer {token}",
            "X-EBAY-C-MARKETPLACE-ID": self.marketplace,
        }
        if self.zip:
            headers["X-EBAY-C-ENDUSERCTX"] = (
                f"contextualLocation=country%3D{self.pais_entrega}%2Czip%3D{self.zip}"
            )
        resp = await self.fetcher.get(url, api=True, headers=headers)
        if resp is None:
            return 0, None
        async with resp:
            try:
                return resp.status, await resp.json(content_type=None)
            except Exception:
                return resp.status, None

    async def poll(self) -> list[Offer]:
        token = await self._token()
        if token is None:
            return []
        status, data = await self._search(token)
        if status == 401:                      # token vencido antes de tiempo
            token = await self._token(force=True)
            if token is None:
                return []
            status, data = await self._search(token)
        if status != 200 or not isinstance(data, dict):
            log.warning("ebay: búsqueda devolvió HTTP %s", status)
            return []

        offers: list[Offer] = []
        now = time.time()
        for item in data.get("itemSummaries", []) or []:
            opciones = item.get("buyingOptions") or []
            es_subasta = "AUCTION" in opciones
            # en una subasta lo que importa es la puja actual, no el "Buy It Now"
            price_block = (item.get("currentBidPrice") if es_subasta else None) \
                or item.get("price") or {}
            price = _f(price_block.get("value"))
            currency = price_block.get("currency", "USD")
            termina = _epoch(item.get("itemEndDate"))
            shipping = _shipping_cost(item)
            base = price
            envio_conocido = shipping is not None
            if self.include_shipping and price is not None and envio_conocido:
                price = round(price + shipping, 2)
            vendedor = item.get("seller") or {}
            seller = vendedor.get("username", "")
            puntuacion = vendedor.get("feedbackScore")
            porcentaje = _f(vendedor.get("feedbackPercentage"))
            offers.append(Offer(
                key=f"ebay:{item.get('itemId')}",
                title=item.get("title", ""),
                url=item.get("itemWebUrl", ""),
                retailer=f"eBay · {seller}" if seller else "eBay",
                market=self.market,
                # una subasta sigue "viva" mientras no haya terminado
                in_stock=True if termina is None else termina > now,
                price=price,
                currency=currency,
                image=_foto(item),
                extra={
                    "seller": seller,
                    "seller_score": puntuacion,
                    "seller_pct": porcentaje,
                    "condition": item.get("condition"),
                    "images": [i["imageUrl"] for i in item.get("additionalImages") or []
                               if isinstance(i, dict) and i.get("imageUrl")][:8],
                    "shipping": shipping,
                    "shipping_known": envio_conocido,
                    "shipping_included": self.include_shipping and envio_conocido,
                    "base_price": base,
                    "buying_options": opciones,
                    "is_auction": es_subasta,
                    "ends_at": termina,
                    "bids": item.get("bidCount"),
                    "labels": {
                        "new_listing": "🔨 SUBASTA NUEVA" if es_subasta else "🔔 LISTADO NUEVO",
                        "back_out": "🏁 SUBASTA TERMINADA" if es_subasta else "🔴 AGOTADO",
                    },
                },
            ))
        if self.exigir_envio:
            offers = [o for o in offers if o.extra.get("shipping_known")]
        if self.min_seller_score is not None:
            offers = [o for o in offers
                      if (o.extra.get("seller_score") or 0) >= self.min_seller_score]
        return self.filter(offers)


def _f(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _foto(item: dict[str, Any]) -> str | None:
    """La foto principal del listado. Si no viene, la primera miniatura."""
    for bloque in [item.get("image")] + list(item.get("thumbnailImages") or []):
        if isinstance(bloque, dict) and bloque.get("imageUrl"):
            return bloque["imageUrl"]
    return None


def _shipping_cost(item: dict[str, Any]) -> float | None:
    for opt in item.get("shippingOptions") or []:
        cost = _f((opt.get("shippingCost") or {}).get("value"))
        if cost is not None:
            return cost
    return None


def _epoch(value: Any) -> float | None:
    """Convierte la fecha ISO de eBay (2026-09-14T03:11:00.000Z) a timestamp."""
    if not value:
        return None
    try:
        return _dt.datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None
