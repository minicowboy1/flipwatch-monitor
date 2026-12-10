"""Contrato de un adaptador y registro global.

Agregar un retailer = escribir una subclase de Adapter con @register.
El motor no sabe nada de retailers; solo pide `poll()` y recibe Offers.
"""
from __future__ import annotations

from typing import Any, Callable, Iterable

import re
import unicodedata

from ..fetch import Fetcher
from ..models import Offer


def normalizar(texto: str) -> str:
    """Minúsculas, sin acentos y con la puntuación vuelta espacios.

    Así 'MTG, Force of Will (V.2)' y 'force of will' se comparan igual.
    """
    sin_acentos = "".join(
        c for c in unicodedata.normalize("NFD", texto) if unicodedata.category(c) != "Mn"
    )
    return " " + re.sub(r"[^a-z0-9]+", " ", sin_acentos.lower()).strip() + " "

REGISTRY: dict[str, type["Adapter"]] = {}


def register(name: str) -> Callable[[type["Adapter"]], type["Adapter"]]:
    def deco(cls: type["Adapter"]) -> type["Adapter"]:
        cls.name = name
        REGISTRY[name] = cls
        return cls
    return deco


def build(name: str, target: dict[str, Any], fetcher: Fetcher) -> "Adapter":
    if name not in REGISTRY:
        raise KeyError(f"adaptador desconocido: {name!r}. Disponibles: {sorted(REGISTRY)}")
    return REGISTRY[name](target, fetcher)


class Adapter:
    name: str = "base"
    #: mercado por defecto si el target no lo especifica
    default_market: str = "US"
    #: si una oferta que nunca habíamos visto llega con stock, avisar aunque el
    #: target no tenga alert_on_new. Nunca en la primera pasada del monitor, que
    #: solo aprende lo que ya había.
    nuevos_avisan: bool = False

    def __init__(self, target: dict[str, Any], fetcher: Fetcher):
        self.target = target
        self.fetcher = fetcher
        self.label: str = target.get("name", target.get("url", self.name))
        self.market: str = target.get("market", self.default_market)
        self.retailer: str = target.get("retailer", self.name)
        self.keywords: list[str] = [k.lower() for k in target.get("keywords", [])]
        self.exclude: list[str] = [k.lower() for k in target.get("exclude", [])]
        #: frases que TODAS deben aparecer en el título (a diferencia de keywords,
        #: donde basta una). Es lo que evita que "Force of Will" traiga "Force of Vigor".
        self.require: list[str] = list(target.get("require", []))
        self.max_price: float | None = target.get("max_price")

    async def poll(self) -> list[Offer]:
        raise NotImplementedError

    # ---- helpers compartidos ----

    def matches(self, title: str) -> bool:
        t = title.lower()
        if self.exclude and any(x in t for x in self.exclude):
            return False
        if self.require:
            norm = normalizar(title)
            if not all(normalizar(frase).strip() in norm for frase in self.require):
                return False
        if not self.keywords:
            return True
        return any(k in t for k in self.keywords)

    def filter(self, offers: Iterable[Offer]) -> list[Offer]:
        out = []
        for o in offers:
            if not self.matches(o.title):
                continue
            if self.max_price is not None and o.price is not None and o.price > self.max_price:
                continue
            out.append(o)
        return out
