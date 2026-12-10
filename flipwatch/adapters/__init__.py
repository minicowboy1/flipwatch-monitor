"""Adaptadores incluidos.

Todos usan endpoints públicos y documentados o APIs oficiales con llave.
Ninguno evade protecciones anti-bot ni automatiza compras.
"""
from __future__ import annotations

import re
from typing import Any
from urllib.parse import urlencode

import logging

from ..models import Offer
from .base import Adapter, REGISTRY, build, register  # noqa: F401

log = logging.getLogger("flipwatch.adapters")


# --------------------------------------------------------------------------
# Shopify — /products.json es un endpoint público y documentado.
# Cubre cientos de tiendas de TCG en MX y US (card shops, distribuidores).
# --------------------------------------------------------------------------
@register("shopify")
class ShopifyAdapter(Adapter):
    default_market = "US"

    async def poll(self) -> list[Offer]:
        base = self.target["url"].rstrip("/")
        limit = int(self.target.get("limit", 250))
        data = await self.fetcher.json(f"{base}/products.json?limit={limit}")
        if not data or "products" not in data:
            return []
        currency = self.target.get("currency", "MXN" if self.market == "MX" else "USD")
        offers: list[Offer] = []
        for product in data["products"]:
            handle = product.get("handle", "")
            image = (product.get("images") or [{}])[0].get("src")
            for variant in product.get("variants", []):
                title = product.get("title", "")
                vt = variant.get("title", "")
                if vt and vt != "Default Title":
                    title = f"{title} — {vt}"
                offers.append(Offer(
                    key=f"shopify:{self.retailer}:{variant['id']}",
                    title=title,
                    url=f"{base}/products/{handle}?variant={variant['id']}",
                    retailer=self.retailer,
                    market=self.market,
                    in_stock=bool(variant.get("available")),
                    price=_as_float(variant.get("price")),
                    currency=currency,
                    image=image,
                    sku=variant.get("sku"),
                ))
        return self.filter(offers)


# --------------------------------------------------------------------------
# Mercado Libre — API pública oficial (MX). Búsqueda por query o por vendedor.
# --------------------------------------------------------------------------
@register("mercadolibre")
class MercadoLibreAdapter(Adapter):
    default_market = "MX"
    API = "https://api.mercadolibre.com/sites/{site}/search"

    async def poll(self) -> list[Offer]:
        site = self.target.get("site", "MLM")
        params: dict[str, Any] = {"limit": self.target.get("limit", 50)}
        if q := self.target.get("query"):
            params["q"] = q
        if seller := self.target.get("seller_id"):
            params["seller_id"] = seller
        if cat := self.target.get("category"):
            params["category"] = cat
        headers = {}
        if token := self.target.get("access_token"):
            headers["Authorization"] = f"Bearer {token}"
        url = f"{self.API.format(site=site)}?{urlencode(params)}"
        resp = await self.fetcher.get(url, headers=headers, api=True)
        if resp is None:
            return []
        async with resp:
            if resp.status == 403:
                raise RuntimeError(
                    "Mercado Libre cerró /sites/{site}/search: desde 2025 devuelve 403 incluso "
                    "con token válido y no hay endpoint público de reemplazo para buscar por "
                    "término o vendedor. Desactiva este target y usa tiendas Shopify para MX."
                )
            if resp.status != 200:
                log.warning("mercadolibre: HTTP %s", resp.status)
                return []
            data = await resp.json(content_type=None)
        if not data:
            return []
        offers = [
            Offer(
                key=f"mercadolibre:{item['id']}",
                title=item.get("title", ""),
                url=item.get("permalink", ""),
                retailer=self.retailer if self.retailer != "mercadolibre" else "Mercado Libre",
                market="MX",
                in_stock=item.get("available_quantity", 0) > 0,
                price=_as_float(item.get("price")),
                currency=item.get("currency_id", "MXN"),
                image=item.get("thumbnail"),
                extra={"condition": item.get("condition"), "sold": item.get("sold_quantity")},
            )
            for item in data.get("results", [])
        ]
        return self.filter(offers)


# --------------------------------------------------------------------------
# Best Buy US — API oficial de developer.bestbuy.com (requiere api_key).
# --------------------------------------------------------------------------
@register("bestbuy")
class BestBuyAdapter(Adapter):
    default_market = "US"
    API = "https://api.bestbuy.com/v1/products"

    async def poll(self) -> list[Offer]:
        key = self.target.get("api_key")
        if not key:
            raise ValueError("bestbuy: falta api_key (regístrate en developer.bestbuy.com)")
        skus = self.target.get("skus") or []
        if skus:
            selector = "(sku in({}))".format(",".join(str(s) for s in skus))
        else:
            search = self.target.get("search", "")
            selector = f"(search={search}&categoryPath.id={self.target.get('category', 'abcat0700000')})"
        params = {
            "apiKey": key,
            "format": "json",
            "show": "sku,name,salePrice,onlineAvailability,inStoreAvailability,url,image",
            "pageSize": self.target.get("limit", 50),
        }
        data = await self.fetcher.json(f"{self.API}{selector}?{urlencode(params)}", api=True)
        if not data:
            return []
        offers = [
            Offer(
                key=f"bestbuy:{p['sku']}",
                title=p.get("name", ""),
                url=p.get("url", ""),
                retailer="Best Buy",
                market="US",
                in_stock=bool(p.get("onlineAvailability")),
                price=_as_float(p.get("salePrice")),
                currency="USD",
                image=p.get("image"),
                sku=str(p.get("sku")),
                extra={"in_store": p.get("inStoreAvailability")},
            )
            for p in data.get("products", [])
        ]
        return self.filter(offers)


# --------------------------------------------------------------------------
# JSON genérico — para cualquier endpoint público/propio o API con llave.
# Se configura con rutas tipo "data.items[].attributes.price".
# --------------------------------------------------------------------------
@register("json_api")
class JsonApiAdapter(Adapter):
    async def poll(self) -> list[Offer]:
        url = self.target["url"]
        data = await self.fetcher.json(
            url, headers=self.target.get("headers", {}), api=self.target.get("api", False)
        )
        if data is None:
            return []
        m = self.target.get("map", {})
        items = _dig(data, m.get("items", "")) or []
        if isinstance(items, dict):
            items = list(items.values())
        offers = []
        for item in items:
            stock_raw = _dig(item, m.get("in_stock", ""))
            offers.append(Offer(
                key=f"json:{self.retailer}:{_dig(item, m.get('id', '')) or _dig(item, m.get('url', ''))}",
                title=str(_dig(item, m.get("title", "")) or ""),
                url=str(_dig(item, m.get("url", "")) or url),
                retailer=self.retailer,
                market=self.market,
                in_stock=_truthy(stock_raw, self.target.get("in_stock_values")),
                price=_as_float(_dig(item, m.get("price", ""))),
                currency=self.target.get("currency", "USD"),
                image=_dig(item, m.get("image", "")),
            ))
        return self.filter(offers)


# --------------------------------------------------------------------------
# RSS/Atom — anuncios de lanzamientos, blogs de retailers, feeds de noticias.
# --------------------------------------------------------------------------
@register("rss")
class RssAdapter(Adapter):
    ITEM_RE = re.compile(r"<(?:item|entry)\b.*?</(?:item|entry)>", re.S | re.I)
    TITLE_RE = re.compile(r"<title[^>]*>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</title>", re.S | re.I)
    LINK_RE = re.compile(r"<link[^>]*?href=[\"'](.*?)[\"']|<link[^>]*>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</link>", re.S | re.I)

    async def poll(self) -> list[Offer]:
        body = await self.fetcher.text(self.target["url"])
        if not body:
            return []
        offers = []
        for chunk in self.ITEM_RE.findall(body):
            tm = self.TITLE_RE.search(chunk)
            lm = self.LINK_RE.search(chunk)
            title = (tm.group(1).strip() if tm else "")
            link = ""
            if lm:
                link = (lm.group(1) or lm.group(2) or "").strip()
            if not title:
                continue
            offers.append(Offer(
                key=f"rss:{self.retailer}:{link or title}",
                title=title,
                url=link,
                retailer=self.retailer,
                market=self.market,
                in_stock=True,           # un ítem nuevo del feed = evento "new_listing"
            ))
        return self.filter(offers)


# ---- utilidades ----

def _as_float(value: Any) -> float | None:
    if value in (None, ""):
        return None
    try:
        return float(str(value).replace(",", "").replace("$", ""))
    except ValueError:
        return None


def _truthy(value: Any, positives: list[Any] | None = None) -> bool:
    if positives:
        return value in positives
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value > 0
    if isinstance(value, str):
        return value.strip().lower() in {"true", "in_stock", "instock", "available", "yes", "1", "disponible"}
    return bool(value)


def _dig(obj: Any, path: str) -> Any:
    """Camino tipo 'data.items[0].price'. Devuelve None si no existe."""
    if not path:
        return None
    cur = obj
    for part in path.replace("[", ".").replace("]", "").split("."):
        if part == "":
            continue
        if isinstance(cur, list):
            try:
                cur = cur[int(part)]
                continue
            except (ValueError, IndexError):
                return None
        if isinstance(cur, dict):
            cur = cur.get(part)
        else:
            return None
        if cur is None:
            return None
    return cur


# los adaptadores de MTG viven aparte porque tienen su propia lógica de mazos
from . import ebay, gamecenter95, mtg  # noqa: E402,F401
