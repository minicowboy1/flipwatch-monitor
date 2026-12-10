"""Comparación de precios de cartas de Magic: 95 Game Center contra otras tiendas.

Tres fuentes, cada una con su ritmo y su caché en la misma base SQLite:

  TCGplayer      Precio de mercado que publica Scryfall en cada impresión
                 (`prices.usd`, `usd_foil`, `usd_etched`). Una búsqueda por
                 carta trae todas sus impresiones. Caché de 24 h.
  Card Kingdom   Precio de venta de Card Kingdom (NM) del archivo diario de
                 MTGJSON, AllPricesToday.json.gz (~5 MB comprimido, ~50 MB
                 sin comprimir). Se lee en streaming, una vez al día, y solo
                 se guardan las cartas que están en alguna wishlist o monitor.
                 MTGJSON identifica las cartas con su propio uuid: el uuid de
                 cada impresión se saca del archivo de su edición (IKO.json.gz),
                 también en streaming, y se guarda para siempre.
  Star City      API GraphQL de su tienda (BigCommerce), la misma que usa su
  Games          sitio. Pide un token público que viene en el HTML de la
                 portada. Una consulta por carta, en cola, con varios segundos
                 entre consultas. Trae todas las impresiones con su precio por
                 condición (NM, PL, HP), también las agotadas, y un campo
                 "Scryfall ID" que permite empatar la impresión exacta.
                 Caché de 12 h. Si SCG falla o bloquea, se muestra
                 "SCG no disponible por ahora" y se reintenta en el ciclo siguiente.

La impresión de 95 Game Center (edición + número) se empata con la de
Scryfall; desde ahí salen el uuid de MTGJSON y el producto de SCG.

  cmp_scryfall   nombre -> impresiones de Scryfall con precios TCGplayer
  cmp_uuid       id de Scryfall -> uuid de MTGJSON y link de Card Kingdom
  cmp_ck         uuid de MTGJSON -> precio de Card Kingdom (normal, foil, etched)
  cmp_scg        nombre -> productos de SCG en inglés con sus variantes
  cmp_estado     cuándo corrió cada fuente y su último error
"""
from __future__ import annotations

import asyncio
import base64
import codecs
import json
import logging
import os
import random
import re
import sqlite3
import time
import zlib
from typing import Any, AsyncIterator, Callable, Iterable, Iterator, Optional
from urllib.parse import quote, urlencode

from .adapters.base import normalizar

log = logging.getLogger("flipwatch.precios")

SCRYFALL = os.environ.get("SCRYFALL_BASE", "https://api.scryfall.com").rstrip("/")
MTGJSON = os.environ.get("MTGJSON_BASE", "https://mtgjson.com/api/v5").rstrip("/")
SCG = os.environ.get("SCG_URL", "https://starcitygames.com").rstrip("/")

TTL_SCRYFALL = 24 * 3600.0
TTL_SCG = 12 * 3600.0
TTL_CK = 24 * 3600.0
#: una impresión que MTGJSON no tenía se vuelve a buscar después de esto
TTL_UUID_FALTANTE = 7 * 86400.0
#: pausa entre consultas a SCG (más un poco al azar)
PAUSA_SCG = 6.0
#: cada cuánto despierta el revisor de precios
CICLO = 30 * 60.0
#: páginas de 50 productos por carta en SCG (las cartas con muchas impresiones traen idiomas)
PAGINAS_SCG = 4

SCHEMA = """
CREATE TABLE IF NOT EXISTS cmp_scryfall (
    nombre      TEXT PRIMARY KEY,
    impresiones TEXT NOT NULL DEFAULT '[]',
    revisado    REAL,
    error       TEXT
);
CREATE TABLE IF NOT EXISTS cmp_uuid (
    scryfall_id TEXT PRIMARY KEY,
    uuid        TEXT,
    links       TEXT NOT NULL DEFAULT '{}',
    revisado    REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS cmp_ck (
    uuid   TEXT PRIMARY KEY,
    normal REAL,
    foil   REAL,
    etched REAL,
    fecha  TEXT
);
CREATE TABLE IF NOT EXISTS cmp_scg (
    nombre    TEXT PRIMARY KEY,
    productos TEXT NOT NULL DEFAULT '[]',
    revisado  REAL,
    error     TEXT
);
CREATE TABLE IF NOT EXISTS cmp_estado (
    fuente   TEXT PRIMARY KEY,
    revisado REAL,
    error    TEXT,
    dato     TEXT
);
"""

#: condiciones de SCG como las escribe su tienda -> abreviatura
COND_SCG = {"near mint": "NM", "lightly played": "LP", "moderately played": "MP",
            "played": "PL", "heavily played": "HP", "damaged": "DMG"}
ACABADO_SCG = {"non-foil": "nonfoil", "foil": "foil", "foil etched": "etched", "etched": "etched"}
NOMBRE_ACABADO = {"nonfoil": "", "foil": "foil", "etched": "etched"}

UUID_RE = re.compile(r'"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})":\s*\{')


class FuenteNoDisponible(RuntimeError):
    """La fuente respondió con un bloqueo, un error o algo que no se entiende."""


# ---------------------------------------------------------------------------
# Scryfall -> TCGplayer
# ---------------------------------------------------------------------------

def impresion_scryfall(c: dict[str, Any]) -> dict[str, Any]:
    """Lo que se guarda de cada impresión: identidad, acabados y precios TCGplayer."""
    p = c.get("prices") or {}

    def num(v: Any) -> Optional[float]:
        try:
            return float(v) if v not in (None, "") else None
        except (TypeError, ValueError):
            return None

    return {"id": c.get("id"), "nombre": c.get("name", ""), "set": (c.get("set") or "").lower(),
            "set_nombre": c.get("set_name", ""), "numero": str(c.get("collector_number", "")),
            "acabados": list(c.get("finishes") or []),
            "tcg": {"nonfoil": num(p.get("usd")), "foil": num(p.get("usd_foil")),
                    "etched": num(p.get("usd_etched"))},
            "tcg_url": (c.get("purchase_uris") or {}).get("tcgplayer", ""),
            "lanzada": c.get("released_at", "")}


async def impresiones_scryfall(fetcher, nombre: str) -> list[dict[str, Any]]:
    """Todas las impresiones en papel de una carta (nombre exacto), con sus precios."""
    params = {"q": f'!"{nombre}" game:paper', "unique": "prints",
              "include_extras": "true", "include_variations": "true", "order": "released"}
    url = f"{SCRYFALL}/cards/search?{urlencode(params)}"
    out: list[dict[str, Any]] = []
    for _ in range(6):                               # 175 por página; sobra para cualquier carta
        resp = await fetcher.get(url, api=True)
        if resp is None:
            raise FuenteNoDisponible("Scryfall no respondió")
        async with resp:
            if resp.status == 404:                   # "no hay resultados"
                return out
            if resp.status != 200:
                raise FuenteNoDisponible(f"Scryfall: HTTP {resp.status}")
            data = await resp.json(content_type=None)
        out.extend(impresion_scryfall(c) for c in data.get("data", []))
        if not data.get("has_more") or not data.get("next_page"):
            break
        url = data["next_page"]
    return out


def _numero(n: Any) -> str:
    """'035' y '35' son el mismo número de colección."""
    s = str(n or "").strip().lower()
    return s.lstrip("0") or s


def _codigos(codigo: str) -> list[str]:
    """Códigos de edición de 95 Game Center -> los de Scryfall.

    'IKO' -> iko; 'psIKO' (promos de Ikoria) -> piko; 'pLIST' -> plst.
    """
    c = (codigo or "").strip().lower()
    out = [c]
    if c.startswith("ps") and len(c) > 3:
        out.append("p" + c[2:])
    if c == "plist":
        out.append("plst")
    return out


def acabado_de(foil: bool, acabados: Iterable[str]) -> Optional[str]:
    """El acabado de la impresión que corresponde a una copia foil o no foil."""
    acabados = list(acabados)
    if not foil:
        return "nonfoil" if "nonfoil" in acabados or not acabados else None
    for a in ("foil", "etched"):
        if a in acabados:
            return a
    return None


def emparejar(impresiones: list[dict[str, Any]], codigo: str, edicion: str, numero: str,
              foil: bool = False) -> tuple[Optional[dict[str, Any]], bool]:
    """La impresión de Scryfall que corresponde a una de 95 Game Center.

    Devuelve (impresión, exacta). Exacta = misma edición y mismo número de
    colección sin ambigüedad. Si hay varias posibles (promos 250p y 250s que
    la tienda anota las dos como "250"), se toma la que tiene ese acabado y
    se marca como aproximada.
    """
    num = _numero(numero)
    codigos = set(_codigos(codigo))
    ed = normalizar(edicion or "")

    def por_edicion(i: dict[str, Any]) -> bool:
        return i["set"] in codigos or (bool(ed.strip()) and normalizar(i["set_nombre"]) == ed)

    exactas = [i for i in impresiones if por_edicion(i) and _numero(i["numero"]) == num]
    if len(exactas) == 1:
        return exactas[0], True
    if len(exactas) > 1:
        con_acabado = [i for i in exactas if acabado_de(foil, i["acabados"])]
        return (con_acabado or exactas)[0], len(con_acabado) == 1
    # número con letra de variante: la tienda dice "250" y Scryfall "250p" / "250s"
    parecidas = [i for i in impresiones if por_edicion(i)
                 and re.sub(r"[^0-9]", "", i["numero"]).lstrip("0") == num.lstrip("0") and num]
    con_acabado = [i for i in parecidas if acabado_de(foil, i["acabados"])]
    if con_acabado:
        return con_acabado[0], False
    if parecidas:
        return parecidas[0], False
    return None, False


# ---------------------------------------------------------------------------
# MTGJSON -> Card Kingdom
# ---------------------------------------------------------------------------

async def _gzip_en_trozos(fetcher, url: str) -> AsyncIterator[str]:
    """Baja un .gz y lo entrega descomprimido en trozos de texto, sin guardarlo entero."""
    import aiohttp
    # MTGJSON publica estos archivos para descargarse (mtgjson.com/downloads): es su API
    resp = await fetcher.get(url, api=True, timeout=aiohttp.ClientTimeout(total=300))
    if resp is None:
        raise FuenteNoDisponible(f"MTGJSON no respondió ({url.rsplit('/', 1)[-1]})")
    dec = zlib.decompressobj(16 + zlib.MAX_WBITS)
    utf8 = codecs.getincrementaldecoder("utf-8")(errors="replace")
    async with resp:
        if resp.status != 200:
            raise FuenteNoDisponible(f"MTGJSON: HTTP {resp.status} en {url.rsplit('/', 1)[-1]}")
        async for crudo in resp.content.iter_chunked(1 << 16):
            yield utf8.decode(dec.decompress(crudo))
        yield utf8.decode(dec.flush(), final=True)


def _ultimo(serie: Any) -> Optional[float]:
    """{"2026-09-25": 8.49} -> 8.49 (el día más reciente)."""
    if not isinstance(serie, dict) or not serie:
        return None
    try:
        return float(serie[max(serie)])
    except (TypeError, ValueError):
        return None


def precio_ck(entrada: dict[str, Any]) -> dict[str, Optional[float]]:
    retail = (((entrada.get("paper") or {}).get("cardkingdom") or {}).get("retail") or {})
    return {a: _ultimo(retail.get(a)) for a in ("normal", "foil", "etched")}


class LectorPrecios:
    """Lee AllPricesToday a medida que llega y se queda solo con los uuid buscados.

    El archivo es un objeto {"meta":…, "data": {uuid: {...}, ...}}. Se busca
    cada clave con forma de uuid seguida de "{"; si es de las que interesan,
    se decodifica solo ese objeto. El búfer nunca guarda más que un trozo.
    """

    def __init__(self, buscados: set[str]):
        self.buscados = buscados
        self.encontrados: dict[str, dict[str, Optional[float]]] = {}
        self.fecha = ""
        self._buf = ""
        self._dec = json.JSONDecoder()

    def alimentar(self, texto: str, fin: bool = False) -> None:
        self._buf += texto
        if not self.fecha:
            m = re.search(r'"date"\s*:\s*"(\d{4}-\d{2}-\d{2})"', self._buf[:500])
            if m:
                self.fecha = m.group(1)
        pos = 0
        while True:
            m = UUID_RE.search(self._buf, pos)
            if m is None:
                break
            if m.group(1) not in self.buscados:
                pos = m.end()
                continue
            try:
                obj, fin_obj = self._dec.raw_decode(self._buf, m.end() - 1)
            except ValueError:
                if fin:
                    pos = m.end()
                    continue
                pos = m.start()                # el objeto sigue en el próximo trozo
                break
            self.encontrados[m.group(1)] = precio_ck(obj)
            pos = fin_obj
        if m is None:
            # se guarda la cola por si una clave quedó partida entre dos trozos
            pos = max(pos, len(self._buf) - 64)
        self._buf = self._buf[pos:]


def cartas_de_set(texto: str) -> Iterator[dict[str, Any]]:
    """Las cartas de un archivo de edición de MTGJSON, una por una.

    Evita json.loads del archivo completo (The List pesa ~17 MB sin comprimir):
    se recorren las claves de "data" y solo se decodifica "cards" elemento
    por elemento.
    """
    dec = json.JSONDecoder()
    n = len(texto)

    def blanco(i: int) -> int:
        while i < n and texto[i] in " \t\r\n,:":
            i += 1
        return i

    i = texto.find('"data"')
    if i < 0:
        return
    i = texto.index("{", i + 6) + 1
    while True:
        i = blanco(i)
        if i >= n or texto[i] == "}":
            return
        clave, i = dec.raw_decode(texto, i)
        i = blanco(i)
        if clave != "cards":
            _, i = dec.raw_decode(texto, i)
            continue
        i += 1                                     # "["
        while True:
            i = blanco(i)
            if i >= n or texto[i] == "]":
                i += 1
                break
            carta, i = dec.raw_decode(texto, i)
            yield carta


# ---------------------------------------------------------------------------
# Star City Games (GraphQL de su tienda)
# ---------------------------------------------------------------------------

CONSULTA_SCG = """
query Buscar($q: String!, $despues: String) {
  site { search { searchProducts(filters: {searchTerm: $q}) {
    products(first: 50, after: $despues) {
      pageInfo { hasNextPage endCursor }
      edges { node {
        entityId sku name path
        customFields(names: ["Card Name", "Scryfall ID", "Language", "Finish",
                             "Collector Number", "Set", "Game"]) {
          edges { node { name value } } }
        variants(first: 10) { edges { node {
          sku
          inventory { isInStock aggregated { availableToSell } }
          prices { price { value } }
          productOptions { edges { node { displayName
            ... on MultipleChoiceOption { values { edges { node { label } } } } } } }
        } } }
      } }
    }
  } } }
}
"""
TOKEN_RE = re.compile(r'bcStoreFrontToken\\?"\s*:\s*\\?"([A-Za-z0-9._-]+)')


def _vence(token: str) -> float:
    """Cuándo vence el token (campo `eat` del JWT); 0 si no se entiende."""
    try:
        cuerpo = token.split(".")[1]
        return float(json.loads(base64.urlsafe_b64decode(cuerpo + "=" * (-len(cuerpo) % 4)))["eat"])
    except Exception:
        return 0.0


def productos_scg(respuesta: dict[str, Any], nombre: str) -> tuple[list[dict[str, Any]], Optional[str]]:
    """Productos en inglés de esa carta, y el cursor de la página siguiente (o None)."""
    try:
        prods = respuesta["data"]["site"]["search"]["searchProducts"]["products"]
    except (KeyError, TypeError):
        errores = (respuesta or {}).get("errors") if isinstance(respuesta, dict) else None
        raise FuenteNoDisponible(f"SCG respondió algo inesperado: {str(errores)[:120]}") from None
    buscados = {normalizar(nombre), normalizar(nombre.split(" // ")[0])}
    out = []
    for e in prods.get("edges", []):
        n = e.get("node") or {}
        cf = {x["node"]["name"]: x["node"]["value"] for x in (n.get("customFields") or {}).get("edges", [])}
        if cf.get("Game", "Magic: The Gathering") != "Magic: The Gathering":
            continue
        if (cf.get("Language") or "English") != "English":
            continue
        carta = cf.get("Card Name") or re.sub(r"\s*\[.*$", "", n.get("name", ""))
        if normalizar(carta) not in buscados and normalizar(carta.split(" // ")[0]) not in buscados:
            continue
        variantes = []
        for v in (n.get("variants") or {}).get("edges", []):
            vn = v.get("node") or {}
            etiqueta = ""
            for o in (vn.get("productOptions") or {}).get("edges", []):
                o = o.get("node") or {}
                if (o.get("displayName") or "").lower() == "condition":
                    vals = (o.get("values") or {}).get("edges", [])
                    etiqueta = vals[0]["node"]["label"] if vals else ""
            precio = ((vn.get("prices") or {}).get("price") or {}).get("value")
            inv = vn.get("inventory") or {}
            cantidad = ((inv.get("aggregated") or {}).get("availableToSell"))
            variantes.append({
                "cond": COND_SCG.get(etiqueta.lower(), etiqueta or "?"),
                "precio": float(precio) if precio is not None else None,
                "stock": bool(inv.get("isInStock")) and (cantidad is None or cantidad > 0),
                "cantidad": cantidad})
        orden = {"NM": 0, "LP": 1, "PL": 2, "MP": 3, "HP": 4, "DMG": 5}
        variantes.sort(key=lambda x: orden.get(x["cond"], 9))
        out.append({"sku": n.get("sku", ""), "scryfall_id": cf.get("Scryfall ID", ""),
                    "set": cf.get("Set", ""), "numero": cf.get("Collector Number", ""),
                    "acabado": ACABADO_SCG.get((cf.get("Finish") or "").lower(), "nonfoil"),
                    "url": SCG + (n.get("path") or ""), "variantes": variantes})
    info = prods.get("pageInfo") or {}
    return out, (info.get("endCursor") if info.get("hasNextPage") else None)


class ClienteSCG:
    def __init__(self, fetcher, guardar_token: Callable[[str], None], token: str = ""):
        self.fetcher = fetcher
        self.token = token
        self._guardar = guardar_token

    def _cabeceras(self) -> dict[str, str]:
        ua = self.fetcher.user_agent
        if not ua.startswith("Mozilla/5.0"):
            ua = f"Mozilla/5.0 (compatible; {ua})"     # misma convención que con 95 Game Center
        return {"User-Agent": ua, "Accept": "application/json", "Origin": SCG, "Referer": SCG + "/"}

    async def _nuevo_token(self) -> str:
        """El token público de la tienda viene en el HTML de la portada."""
        resp = await self.fetcher.get(SCG + "/", headers={**self._cabeceras(), "Accept": "text/html"})
        if resp is None:
            raise FuenteNoDisponible("SCG no respondió la portada")
        async with resp:
            if resp.status != 200:
                raise FuenteNoDisponible(f"SCG: HTTP {resp.status} en la portada")
            html = await resp.text()
        m = TOKEN_RE.search(html)
        if not m:
            raise FuenteNoDisponible("SCG cambió su página: no encontré el token de la tienda")
        self.token = m.group(1)
        self._guardar(self.token)
        return self.token

    async def _graphql(self, variables: dict[str, Any]) -> dict[str, Any]:
        if not self.token or _vence(self.token) - time.time() < 3600:
            await self._nuevo_token()
        url = SCG + "/graphql"
        if not await self.fetcher._allowed(url):
            raise FuenteNoDisponible("robots.txt de SCG no permite consultar su API")
        for intento in range(2):
            status, cuerpo = await self.fetcher.post_json_datos(
                url, {"query": CONSULTA_SCG, "variables": variables},
                headers={**self._cabeceras(), "Authorization": f"Bearer {self.token}"})
            if status == 401 and intento == 0:
                await self._nuevo_token()
                continue
            if status != 200 or not isinstance(cuerpo, dict):
                raise FuenteNoDisponible(f"SCG: HTTP {status}" + (" (bloqueo)" if status in (403, 429, 503) else ""))
            return cuerpo
        raise FuenteNoDisponible("SCG rechazó el token")

    async def buscar(self, nombre: str) -> list[dict[str, Any]]:
        """Todas las impresiones en inglés de una carta, con precio por condición."""
        frente = nombre.split(" // ")[0]
        productos: list[dict[str, Any]] = []
        despues = None
        for _ in range(PAGINAS_SCG):
            cuerpo = await self._graphql({"q": f'"{frente}"', "despues": despues})
            nuevos, despues = productos_scg(cuerpo, nombre)
            productos.extend(nuevos)
            if not despues:
                break
            await asyncio.sleep(PAUSA_SCG / 2)
        return productos


def producto_scg(productos: list[dict[str, Any]], imp: dict[str, Any], acabado: str
                 ) -> Optional[dict[str, Any]]:
    """El producto de SCG de esa impresión y acabado: por Scryfall ID o, si falta, por número."""
    mismos = [p for p in productos if p["acabado"] == acabado]
    for p in mismos:
        if p["scryfall_id"] and p["scryfall_id"] == imp["id"]:
            return p
    num = _numero(imp["numero"])
    set_nombre = normalizar(imp["set_nombre"])
    for p in mismos:
        if not p["scryfall_id"] and _numero(p["numero"]) == num and normalizar(p["set"]) == set_nombre:
            return p
    return None


def variante_nm(producto: dict[str, Any]) -> Optional[dict[str, Any]]:
    """La variante NM de SCG, con o sin existencia. Las demás condiciones no se comparan."""
    return next((v for v in producto["variantes"] if v["cond"] == "NM" and v["precio"] is not None), None)


# ---------------------------------------------------------------------------
# Comparación
# ---------------------------------------------------------------------------

def _dinero(n: float) -> str:
    return f"${n:,.2f}"


def comparar(o95: Optional[dict[str, Any]], imp: Optional[dict[str, Any]], exacta: bool,
             acabado: Optional[str], ck: Optional[dict[str, Any]], ck_url: str,
             scg: Optional[list[dict[str, Any]]], scg_error: Optional[str],
             nombre: str = "") -> dict[str, Any]:
    """La fila de comparación de una copia de 95 Game Center (o de una impresión de referencia).

    o95: {"precio", "condicion", "foil", "cantidad"} o None si 95 GC no la tiene.
    95 GC va con su condición real; las otras tiendas, solo en NM: SCG NM (con su
    existencia, y con precio aunque esté agotado), Card Kingdom NM y TCGplayer
    mercado como referencia. El resumen compara 95 GC contra el NM más barato de
    SCG y Card Kingdom (TCGplayer no entra: es un promedio, no una tienda).
    """
    cond95 = (o95 or {}).get("condicion") or "NM"
    fuentes: list[dict[str, Any]] = []
    notas: list[str] = []
    if o95 is not None:
        fuentes.append({"id": "95gc", "nombre": "95 GC", "precio": o95.get("precio"),
                        "cond": cond95, "agotado": not o95.get("cantidad"), "url": ""})
    tcg = (imp or {}).get("tcg", {}).get(acabado or "", None) if imp else None
    fuentes.append({"id": "tcg", "nombre": "TCGplayer", "precio": tcg, "cond": "mercado · referencia",
                    "agotado": False, "url": (imp or {}).get("tcg_url", ""), "referencia": True})
    ck_precio = None
    if ck and acabado:
        ck_precio = ck.get({"nonfoil": "normal"}.get(acabado, acabado))
    fuentes.append({"id": "ck", "nombre": "Card Kingdom", "precio": ck_precio, "cond": "NM",
                    "agotado": False, "url": ck_url or ""})
    f_scg: dict[str, Any] = {"id": "scg", "nombre": "SCG", "precio": None, "cond": "NM",
                             "agotado": False, "url": ""}
    if scg is None:
        f_scg["nota"] = "SCG no disponible por ahora" if scg_error else "SCG pendiente"
    elif imp is not None and acabado:
        prod = producto_scg(scg, imp, acabado)
        if prod is None:
            f_scg["nota"] = "SCG no tiene esta impresión"
        else:
            f_scg["url"] = prod["url"]
            var = variante_nm(prod)
            if var is None:
                f_scg["nota"] = "SCG sin precio NM"
            else:
                f_scg.update(precio=var["precio"], agotado=not var["stock"])
    if scg is not None and scg_error:
        f_scg["viejo"] = True                         # datos de antes del error
    fuentes.append(f_scg)

    # el NM más barato de las otras tiendas: primero lo que tiene existencia; si solo
    # hay agotados, el agotado (y se dice)
    nms = [f for f in fuentes if f["id"] in ("ck", "scg") and f["precio"] is not None]
    ref = min([f for f in nms if not f["agotado"]] or nms, key=lambda f: f["precio"], default=None)
    f95 = fuentes[0] if o95 is not None else None
    barata = ref
    if f95 is not None and f95["precio"] is not None and not f95["agotado"] \
            and (ref is None or f95["precio"] < ref["precio"] - 0.004):
        barata = f95
    for f in fuentes:
        f["barata"] = barata is not None and f is barata

    texto = ""
    diferencia = porcentaje = None
    if ref is not None:
        donde = f"{_dinero(ref['precio'])} en {ref['nombre']}" + (" (agotado)" if ref["agotado"] else "")
        if f95 is not None and f95["precio"] is not None:
            diferencia = round(f95["precio"] - ref["precio"], 2)
            porcentaje = round(diferencia / ref["precio"] * 100)
            quien = f"95 GC ({cond95})"
            if diferencia < -0.004:
                texto = (f"{quien} está {-porcentaje}% debajo del NM más barato: {donde}"
                         f" ({_dinero(-diferencia)} menos)")
            elif diferencia > 0.004:
                texto = (f"{quien} está {porcentaje}% arriba del NM más barato: {donde}"
                         f" ({_dinero(diferencia)} más)")
            else:
                texto = f"{quien} cuesta lo mismo que el NM más barato: {donde}"
        elif f95 is None:
            texto = f"No hay copia en 95 GC; el NM más barato es {donde}"
    elif f95 is None and tcg is not None:
        texto = f"No hay copia en 95 GC; TCGplayer (mercado) la tiene en {_dinero(tcg)}"

    if imp is None:
        notas.append("No pude empatar esta impresión con Scryfall")
    elif not exacta:
        notas.append("Impresión aproximada: la tienda no distingue la variante")

    return {"impresion": (f"{imp['set'].upper()} #{imp['numero']}" if imp else ""),
            "acabado": NOMBRE_ACABADO.get(acabado or "", ""),
            "fuentes": fuentes, "diferencia": diferencia, "porcentaje": porcentaje,
            "texto": texto, "notas": notas, "carta": nombre}


class Comparador:
    """Guarda en SQLite lo que traen las tres fuentes y arma las filas de comparación.

    `nombres` devuelve las cartas de Magic que están en alguna wishlist o monitor.
    `copias` devuelve las copias de 95 GC conocidas (para saber qué impresiones
    hacen falta en MTGJSON): dicts con carta, codigo, edicion, numero, foil.
    """

    def __init__(self, conn: sqlite3.Connection, fetcher,
                 nombres: Callable[[], Iterable[str]] = lambda: [],
                 copias: Callable[[], Iterable[dict[str, Any]]] = lambda: [],
                 pausa_scg: float = PAUSA_SCG):
        self.conn = conn
        self.conn.executescript(SCHEMA)
        self.conn.commit()
        self.fetcher = fetcher
        self.nombres = nombres
        self.copias = copias
        self.pausa_scg = pausa_scg
        self._parar = asyncio.Event()
        self._despertar = asyncio.Event()
        token = self._estado("scg_token")
        self.scg = ClienteSCG(fetcher, lambda t: self._fijar_estado("scg_token", dato=t),
                              token=(token or {}).get("dato") or "")

    # ---------- estado ----------

    def _estado(self, fuente: str) -> Optional[dict[str, Any]]:
        r = self.conn.execute("SELECT * FROM cmp_estado WHERE fuente=?", (fuente,)).fetchone()
        return dict(r) if r else None

    def _fijar_estado(self, fuente: str, revisado: Optional[float] = None, error: Optional[str] = None,
                      dato: Optional[str] = None) -> None:
        previo = self._estado(fuente) or {}
        self.conn.execute(
            "INSERT INTO cmp_estado (fuente, revisado, error, dato) VALUES (?,?,?,?)"
            " ON CONFLICT(fuente) DO UPDATE SET revisado=excluded.revisado, error=excluded.error,"
            " dato=excluded.dato",
            (fuente, revisado if revisado is not None else previo.get("revisado"), error,
             dato if dato is not None else previo.get("dato")))
        self.conn.commit()

    def estado(self) -> dict[str, Any]:
        out = {}
        for f in ("scryfall", "mtgjson", "scg"):
            e = self._estado(f) or {}
            out[f] = {"revisado": e.get("revisado"), "error": e.get("error")}
        return out

    # ---------- nombres que se siguen ----------

    def _seguidas(self) -> list[str]:
        vistos: dict[str, str] = {}
        for n in self.nombres():
            n = (n or "").strip()
            if n:
                vistos.setdefault(normalizar(n).strip(), n)
        return list(vistos.values())

    # ---------- Scryfall ----------

    def _impresiones(self) -> dict[str, list[dict[str, Any]]]:
        """nombre normalizado (y su cara frontal) -> impresiones."""
        out: dict[str, list[dict[str, Any]]] = {}
        for r in self.conn.execute("SELECT nombre, impresiones FROM cmp_scryfall"):
            imps = json.loads(r["impresiones"])
            claves = {r["nombre"]}
            for i in imps[:1]:
                claves |= {normalizar(i["nombre"]).strip(), normalizar(i["nombre"].split(" // ")[0]).strip()}
            for c in claves:
                out.setdefault(c, imps)
        return out

    async def revisar_scryfall(self, nombres: list[str], forzar: bool = False) -> int:
        hechas = 0
        ahora = time.time()
        guardado = {r["nombre"]: r["revisado"] or 0 for r in self.conn.execute(
            "SELECT nombre, revisado FROM cmp_scryfall")}
        ultimo_error = None
        for n in nombres:
            clave = normalizar(n).strip()
            if not forzar and ahora - guardado.get(clave, 0) < TTL_SCRYFALL:
                continue
            try:
                imps = await impresiones_scryfall(self.fetcher, n)
                self.conn.execute(
                    "INSERT INTO cmp_scryfall (nombre, impresiones, revisado, error) VALUES (?,?,?,NULL)"
                    " ON CONFLICT(nombre) DO UPDATE SET impresiones=excluded.impresiones,"
                    " revisado=excluded.revisado, error=NULL", (clave, json.dumps(imps), time.time()))
                hechas += 1
            except Exception as exc:
                ultimo_error = str(exc)
                log.warning("precios: Scryfall %s: %s", n, exc)
                self.conn.execute(
                    "INSERT INTO cmp_scryfall (nombre, revisado, error) VALUES (?,?,?)"
                    " ON CONFLICT(nombre) DO UPDATE SET error=excluded.error", (clave, None, str(exc)))
            self.conn.commit()
        self._fijar_estado("scryfall", revisado=time.time(), error=ultimo_error)
        return hechas

    # ---------- MTGJSON / Card Kingdom ----------

    def _impresiones_necesarias(self, nombres: list[str]) -> dict[str, dict[str, Any]]:
        """Las impresiones de Scryfall que hacen falta: las que empatan con alguna
        copia de 95 GC y, por carta, la más barata en TCGplayer (referencia)."""
        imps = self._impresiones()
        out: dict[str, dict[str, Any]] = {}
        for c in self.copias():
            lista = self._buscar(imps, c.get("carta", ""))
            imp, _ = emparejar(lista, c.get("codigo", ""), c.get("edicion", ""), c.get("numero", ""),
                               bool(c.get("foil")))
            if imp:
                out[imp["id"]] = imp
        for n in nombres:
            ref = referencia(self._buscar(imps, n))
            if ref:
                out[ref["id"]] = ref
        return out

    @staticmethod
    def _buscar(imps: dict[str, list[dict[str, Any]]], nombre: str) -> list[dict[str, Any]]:
        return imps.get(normalizar(nombre).strip()) or imps.get(
            normalizar(nombre.split(" // ")[0]).strip()) or []

    async def _mapear_uuids(self, necesarias: dict[str, dict[str, Any]]) -> None:
        ahora = time.time()
        conocidas = {r["scryfall_id"]: r for r in self.conn.execute("SELECT * FROM cmp_uuid")}
        por_set: dict[str, set[str]] = {}
        for sid, imp in necesarias.items():
            r = conocidas.get(sid)
            if r is not None and (r["uuid"] or ahora - r["revisado"] < TTL_UUID_FALTANTE):
                continue
            por_set.setdefault(imp["set"].upper(), set()).add(sid)
        for codigo, ids in por_set.items():
            encontrados: dict[str, tuple[str, dict[str, str]]] = {}
            try:
                texto = "".join([t async for t in _gzip_en_trozos(self.fetcher, f"{MTGJSON}/{quote(codigo)}.json.gz")])
                for carta in cartas_de_set(texto):
                    sid = (carta.get("identifiers") or {}).get("scryfallId")
                    # las cartas de dos caras repiten el id de Scryfall: basta la primera cara
                    if sid in ids and sid not in encontrados:
                        urls = carta.get("purchaseUrls") or {}
                        encontrados[sid] = (carta["uuid"], {k: v for k, v in urls.items()
                                                             if k.startswith("cardKingdom")})
                del texto
            except FuenteNoDisponible as exc:
                log.warning("precios: MTGJSON %s: %s", codigo, exc)
            for sid in ids:
                uuid, links = encontrados.get(sid, (None, {}))
                self.conn.execute(
                    "INSERT INTO cmp_uuid (scryfall_id, uuid, links, revisado) VALUES (?,?,?,?)"
                    " ON CONFLICT(scryfall_id) DO UPDATE SET uuid=excluded.uuid, links=excluded.links,"
                    " revisado=excluded.revisado", (sid, uuid, json.dumps(links), time.time()))
            self.conn.commit()

    async def revisar_mtgjson(self, nombres: list[str], forzar: bool = False) -> int:
        """Una vez al día: mapea impresiones nuevas y lee los precios de Card Kingdom."""
        e = self._estado("mtgjson") or {}
        if not forzar and time.time() - (e.get("revisado") or 0) < TTL_CK:
            return 0
        try:
            await self._mapear_uuids(self._impresiones_necesarias(nombres))
            buscados = {r["uuid"] for r in self.conn.execute("SELECT uuid FROM cmp_uuid WHERE uuid IS NOT NULL")}
            if not buscados:
                self._fijar_estado("mtgjson", revisado=time.time(), error=None)
                return 0
            lector = LectorPrecios(buscados)
            async for trozo in _gzip_en_trozos(self.fetcher, f"{MTGJSON}/AllPricesToday.json.gz"):
                lector.alimentar(trozo)
            lector.alimentar("", fin=True)
            for uuid, p in lector.encontrados.items():
                self.conn.execute(
                    "INSERT INTO cmp_ck (uuid, normal, foil, etched, fecha) VALUES (?,?,?,?,?)"
                    " ON CONFLICT(uuid) DO UPDATE SET normal=excluded.normal, foil=excluded.foil,"
                    " etched=excluded.etched, fecha=excluded.fecha",
                    (uuid, p["normal"], p["foil"], p["etched"], lector.fecha))
            # lo que ya no aparece en el archivo del día no tiene precio hoy
            for uuid in buscados - set(lector.encontrados):
                self.conn.execute("DELETE FROM cmp_ck WHERE uuid=?", (uuid,))
            self.conn.commit()
            self._fijar_estado("mtgjson", revisado=time.time(), error=None, dato=lector.fecha)
            log.info("precios: Card Kingdom (MTGJSON %s): %d de %d cartas",
                     lector.fecha, len(lector.encontrados), len(buscados))
            return len(lector.encontrados)
        except Exception as exc:
            log.warning("precios: MTGJSON: %s", exc)
            # se reintenta en el siguiente ciclo, no mañana
            self._fijar_estado("mtgjson", error=str(exc))
            return 0

    # ---------- SCG ----------

    def pendientes_scg(self, nombres: list[str]) -> list[str]:
        ahora = time.time()
        guardado = {r["nombre"]: r for r in self.conn.execute("SELECT nombre, revisado, error FROM cmp_scg")}
        out = []
        for n in nombres:
            r = guardado.get(normalizar(n).strip())
            # con error se reintenta en el siguiente ciclo aunque haya datos viejos
            if r is None or r["error"] or ahora - (r["revisado"] or 0) >= TTL_SCG:
                out.append(n)
        return out

    async def revisar_scg(self, nombres: list[str], forzar: bool = False) -> int:
        cola = list(nombres) if forzar else self.pendientes_scg(nombres)
        hechas = 0
        for i, n in enumerate(cola):
            if self._parar.is_set():
                break
            clave = normalizar(n).strip()
            try:
                productos = await self.scg.buscar(n)
                self.conn.execute(
                    "INSERT INTO cmp_scg (nombre, productos, revisado, error) VALUES (?,?,?,NULL)"
                    " ON CONFLICT(nombre) DO UPDATE SET productos=excluded.productos,"
                    " revisado=excluded.revisado, error=NULL", (clave, json.dumps(productos), time.time()))
                self.conn.commit()
                hechas += 1
                self._fijar_estado("scg", revisado=time.time(), error=None)
            except Exception as exc:
                log.warning("precios: SCG %s: %s", n, exc)
                # se conserva lo último que se supo; el error hace que se reintente
                self.conn.execute(
                    "INSERT INTO cmp_scg (nombre, error) VALUES (?,?)"
                    " ON CONFLICT(nombre) DO UPDATE SET error=excluded.error", (clave, str(exc)))
                self.conn.commit()
                self._fijar_estado("scg", error=str(exc))
                # un bloqueo o una caída no se insiste: el siguiente ciclo vuelve a probar
                break
            if i + 1 < len(cola):
                await asyncio.sleep(self.pausa_scg + random.uniform(0, self.pausa_scg / 2))
        return hechas

    # ---------- ciclo ----------

    async def ciclo(self) -> None:
        nombres = self._seguidas()
        if not nombres:
            return
        await self.revisar_scryfall(nombres)
        await self.revisar_mtgjson(nombres)
        await self.revisar_scg(nombres)

    async def correr(self) -> None:
        await asyncio.sleep(20)                     # que arranque primero lo demás
        while not self._parar.is_set():
            try:
                await self.ciclo()
            except Exception:
                log.exception("precios: falló el ciclo")
            self._despertar.clear()
            try:
                await asyncio.wait_for(self._despertar.wait(), timeout=CICLO)
            except asyncio.TimeoutError:
                pass

    def despertar(self) -> None:
        """Una carta nueva en una lista: que se busque sin esperar al siguiente ciclo."""
        self._despertar.set()

    def parar(self) -> None:
        self._parar.set()
        self._despertar.set()

    # ---------- vista ----------

    def instantanea(self) -> "Instantanea":
        return Instantanea(self)


def referencia(imps: list[dict[str, Any]], ediciones: Iterable[str] = ()) -> Optional[dict[str, Any]]:
    """Sin copia en 95 GC: la impresión no foil más barata en TCGplayer (de las ediciones aceptadas)."""
    eds = {normalizar(e).strip() for e in ediciones if e}
    candidatas = [i for i in imps if i["tcg"].get("nonfoil") is not None
                  and (not eds or i["set"] in {e.replace(" ", "") for e in eds}
                       or normalizar(i["set_nombre"]).strip() in eds)]
    return min(candidatas, key=lambda i: i["tcg"]["nonfoil"]) if candidatas else None


class Instantanea:
    """Todo lo guardado, leído una vez por petición, para armar muchas filas rápido."""

    def __init__(self, comp: Comparador):
        conn = comp.conn
        self.imps = comp._impresiones()
        self.uuid = {r["scryfall_id"]: (r["uuid"], json.loads(r["links"] or "{}"))
                     for r in conn.execute("SELECT * FROM cmp_uuid")}
        self.ck = {r["uuid"]: dict(r) for r in conn.execute("SELECT * FROM cmp_ck")}
        self.scg: dict[str, tuple[Optional[list[dict[str, Any]]], Optional[str]]] = {}
        for r in conn.execute("SELECT * FROM cmp_scg"):
            productos = json.loads(r["productos"]) if r["revisado"] else None
            self.scg[r["nombre"]] = (productos, r["error"])
        self.estado = comp.estado()

    def _scg(self, nombre: str) -> tuple[Optional[list[dict[str, Any]]], Optional[str]]:
        return self.scg.get(normalizar(nombre).strip()) or self.scg.get(
            normalizar(nombre.split(" // ")[0]).strip()) or (None, self.estado["scg"]["error"])

    def _fila(self, nombre: str, o95: Optional[dict[str, Any]], imp: Optional[dict[str, Any]],
              exacta: bool, foil: bool) -> dict[str, Any]:
        acabado = acabado_de(foil, imp["acabados"]) if imp else None
        uuid, links = self.uuid.get(imp["id"], (None, {})) if imp else (None, {})
        ck = self.ck.get(uuid) if uuid else None
        ck_url = links.get({"foil": "cardKingdomFoil", "etched": "cardKingdomEtched"}.get(
            acabado or "", "cardKingdom"), "") if links else ""
        scg, scg_error = self._scg(nombre)
        fila = comparar(o95, imp, exacta, acabado, ck, ck_url, scg, scg_error, nombre)
        if ck is None:
            for f in fila["fuentes"]:
                if f["id"] == "ck":
                    f["nota"] = "Card Kingdom sin precio" if uuid or not imp else "Card Kingdom pendiente"
        return fila

    def de_copia(self, nombre: str, copia: dict[str, Any]) -> Optional[dict[str, Any]]:
        """copia: una oferta de 95 GC (carta, codigo, edicion, numero, condicion, foil, precio, cantidad)."""
        imps = Comparador._buscar(self.imps, copia.get("carta") or nombre) or Comparador._buscar(self.imps, nombre)
        if not imps:
            return None
        foil = bool(copia.get("foil"))
        imp, exacta = emparejar(imps, copia.get("codigo", ""), copia.get("edicion", ""),
                                copia.get("numero", ""), foil)
        return self._fila(nombre, copia, imp, exacta, foil)

    def de_referencia(self, nombre: str, ediciones: Iterable[str] = ()) -> Optional[dict[str, Any]]:
        imps = Comparador._buscar(self.imps, nombre)
        imp = referencia(imps, ediciones) if imps else None
        if imp is None:
            return None
        return self._fila(nombre, None, imp, True, False)


__all__ = ["Comparador", "Instantanea", "comparar", "emparejar", "LectorPrecios", "cartas_de_set",
           "productos_scg", "impresion_scryfall"]
