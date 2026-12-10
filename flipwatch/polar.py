"""Polar Jogos (polarjogos.com.br): existencia y precio de cartas de Magic en Brasil.

Polar Jogos es una tienda hecha con la plataforma de tiendas de LigaMagic. No
tiene API: la búsqueda del sitio (`?view=ecom/itens&busca=<nombre>`) responde
HTML hecho en el servidor, sin JavaScript. Cuando el nombre corresponde a una
sola carta, la tienda redirige a la página de esa carta (`?view=ecom/item&refid=…`),
que trae una tabla con TODAS sus copias: edición (icono con código, p. ej.
`BLC_U.gif`), idioma (bandera), condición (M, NM, SP, MP, HP, D), extras (Foil,
Foil Etched, Textless…), existencia ("3 unid.") y precio en reales ("R$ 10,90").
Las agotadas vienen con "0 unid." y se descartan.

Si la búsqueda simple devuelve una lista (p. ej. "Lightning Bolt" también trae
"Emeritus of Conflict // Lightning Bolt"), se repite con `searchExactMatch=1`;
si sigue siendo lista, se busca en ella un título igual al nombre.

Ritmo: el robots.txt de la tienda pide `Crawl-delay: 360` (una consulta cada 6
minutos) y aquí se respeta: una carta cada 6 min, en cola, y cada resultado se
guarda 24 h. Si la tienda bloquea o falla, se para la cola y se reintenta en el
ciclo siguiente, conservando el último dato.

Dólares: los reales se pasan a USD con el dólar PTAX de venta del Banco Central
do Brasil (API pública Olinda, `CotacaoDolarPeriodo`), el último día hábil
publicado. Se guarda y se renueva cada 12 h; si falla, se usa el último conocido.

  polar_busquedas  nombre -> copias en existencia (en BRL), url de la carta
  polar_estado     tipo de cambio y estado de la fuente
"""
from __future__ import annotations

import asyncio
import html as html_lib
import json
import logging
import os
import re
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterable, Optional
from urllib.parse import urlencode

from .adapters.base import normalizar
from .precios import (Comparador, FuenteNoDisponible, Instantanea, _codigos, acabado_de,
                      producto_scg, variante_nm)

log = logging.getLogger("flipwatch.polar")

POLAR = os.environ.get("POLAR_URL", "https://www.polarjogos.com.br").rstrip("/")
BCB = os.environ.get("BCB_URL", "https://olinda.bcb.gov.br").rstrip("/")

#: lo que pide el robots.txt de la tienda (Crawl-delay: 360)
PAUSA_POLAR = float(os.environ.get("POLAR_PAUSA", "360"))
TTL_POLAR = 24 * 3600.0
TTL_CAMBIO = 12 * 3600.0
#: tras una caída, cuánto esperar antes de volver a probar
ESPERA_ERROR = 30 * 60.0
#: tras un bloqueo (403, 429, verificación de Cloudflare): la tienda no quiere consultas
#: automáticas desde aquí; insistir cada media hora no lo arregla y es de mala educación
ESPERA_BLOQUEO = float(os.environ.get("POLAR_ESPERA_BLOQUEO", str(6 * 3600)))

SCHEMA = """
CREATE TABLE IF NOT EXISTS polar_busquedas (
    nombre   TEXT PRIMARY KEY,
    carta    TEXT NOT NULL,
    url      TEXT NOT NULL DEFAULT '',
    copias   TEXT NOT NULL DEFAULT '[]',
    revisado REAL,
    error    TEXT
);
CREATE TABLE IF NOT EXISTS polar_estado (
    clave TEXT PRIMARY KEY,
    valor TEXT
);
"""

#: condiciones de LigaMagic -> las de la app. "M" (nueva) cuenta como NM.
CONDICION = {"M": "NM", "NM": "NM", "SP": "SP", "MP": "MP", "HP": "HP", "D": "D"}
IDIOMA = {"en": "EN", "pt": "PT", "jp": "JP", "ja": "JP", "de": "DE", "it": "IT", "fr": "FR",
          "es": "ES", "ru": "RU", "ko": "KO", "cn": "ZHS", "tw": "ZHT"}

_FILA_RE = re.compile(r'<div class="table-cards-row[^"]*">')
_CODIGO_RE = re.compile(r'ed_[a-z]+/([A-Za-z0-9]+?)(?:_[A-Z])?\.gif')
_TOOLTIP_RE = re.compile(r'<div class="tooltip">([^<]*)</div>')
_IDIOMA_RE = re.compile(r'bandeiras/([a-z]+)\.svg')
_COND_RE = re.compile(r'Qualidade</div>\s*(?:<i>)?\s*([A-Z]{1,2})\b')
_EXTRAS_RE = re.compile(r'<div class="title-mobile">Extras</div>(.*?)<div class="table-cards-body-cell', re.S)
_STOCK_RE = re.compile(r'Estoque</div>\s*(\d+)\s*unid')
_PRECIO_RE = re.compile(r'R\$\s*([\d.]+,\d{2})')
_ID_RE = re.compile(r'(?:txt_qty_|btn-put-alert-item-)([\d-]+)')
_NOMBRE_EN_RE = re.compile(r'<div class="nome_en_cards">\s*(?:<i>)?([^<]+)')
_NOMBRE_PT_RE = re.compile(r'<div class="nome_pt_cards">\s*([^<]+)')
_LISTA_RE = re.compile(r'<div class="title"><a href="([^"]*view=ecom/item[^"]*)">([^<]+)</a>')
_BLOQUEO_RE = re.compile(r"cf-chl|challenge-platform|Just a moment|Attention Required", re.I)


class BloqueoPolar(FuenteNoDisponible):
    """La tienda (o Cloudflare delante de ella) rechazó la consulta."""


def _cloudflare(resp) -> bool:
    h = resp.headers
    return bool(h.get("cf-ray") or h.get("cf-mitigated")) or "cloudflare" in (h.get("server") or "").lower()


def _texto(fragmento: str) -> str:
    return re.sub(r"\s+", " ", html_lib.unescape(re.sub(r"<[^>]+>", " ", fragmento))).strip()


def precio_brl(texto: str) -> Optional[float]:
    """'R$ 7.499,88' -> 7499.88. Si la celda trae precio anterior y de oferta, vale el último."""
    m = _PRECIO_RE.findall(texto or "")
    if not m:
        return None
    return float(m[-1].replace(".", "").replace(",", "."))


def leer_carta(cuerpo: str) -> Optional[dict[str, Any]]:
    """La página de una carta: nombres y todas sus copias con existencia. None si no es esa página."""
    if 'class="table-cards' not in cuerpo and 'class="nome_en_cards"' not in cuerpo:
        return None
    en = _NOMBRE_EN_RE.search(cuerpo)
    pt = _NOMBRE_PT_RE.search(cuerpo)
    copias: list[dict[str, Any]] = []
    trozos = _FILA_RE.split(cuerpo)[1:]
    for fila in trozos:
        cantidad = _STOCK_RE.search(fila)
        precio = precio_brl(fila.split("card-preco", 1)[1] if "card-preco" in fila else "")
        if not cantidad or precio is None:
            continue
        n = int(cantidad.group(1))
        codigo = _CODIGO_RE.search(fila)
        tooltips = _TOOLTIP_RE.findall(fila)
        cond = _COND_RE.search(fila)
        extras_m = _EXTRAS_RE.search(fila)
        extras = [e.strip() for e in _texto(extras_m.group(1)).split(",")] if extras_m else []
        extras = [e for e in extras if e and e != "-"]
        idioma = _IDIOMA_RE.search(fila)
        ident = _ID_RE.search(fila)
        cond_liga = cond.group(1) if cond else ""
        copias.append({
            "id": ident.group(1) if ident else "",
            "edicion": html_lib.unescape(tooltips[0]).strip() if tooltips else "",
            "codigo": codigo.group(1).upper() if codigo else "",
            "idioma": IDIOMA.get(idioma.group(1), idioma.group(1).upper()) if idioma else "",
            "condicion": CONDICION.get(cond_liga, cond_liga),
            "condicion_tienda": cond_liga,
            "extras": extras,
            "foil": any("foil" in e.lower() for e in extras),
            "etched": any("etched" in e.lower() for e in extras),
            "cantidad": n,
            "precio_brl": precio,
        })
    return {"nombre_en": _texto(en.group(1)) if en else "", "nombre_pt": _texto(pt.group(1)) if pt else "",
            "copias": copias}


def leer_lista(cuerpo: str) -> list[tuple[str, str]]:
    """Resultados de una búsqueda con varias cartas: [(título, url)]."""
    return [(_texto(t), html_lib.unescape(u)) for u, t in _LISTA_RE.findall(cuerpo)]


def _mismo_nombre(a: str, b: str) -> bool:
    na, nb = normalizar(a).strip(), normalizar(b).strip()
    return bool(na) and (na == nb or na.split(" // ")[0] == nb.split(" // ")[0])


class ClientePolar:
    def __init__(self, fetcher, pausa: float = PAUSA_POLAR):
        self.fetcher = fetcher
        self.pausa = pausa
        self._ultima = 0.0                           # time.monotonic() de la última consulta

    async def _esperar_turno(self) -> None:
        """Nunca dos consultas a la tienda con menos de `pausa` segundos entre ellas."""
        falta = self._ultima + self.pausa - time.monotonic()
        if self._ultima and falta > 0:
            await asyncio.sleep(falta)
        self._ultima = time.monotonic()

    def _cabeceras(self) -> dict[str, str]:
        ua = self.fetcher.user_agent
        if not ua.startswith("Mozilla/5.0"):
            ua = f"Mozilla/5.0 (compatible; {ua})"     # misma convención que con 95 GC y SCG
        return {"User-Agent": ua, "Accept": "text/html", "Accept-Language": "pt-BR,pt;q=0.9,en;q=0.5"}

    async def _pagina(self, url: str) -> tuple[str, str]:
        await self._esperar_turno()
        resp = await self.fetcher.get(url, headers=self._cabeceras())
        if resp is None:
            raise FuenteNoDisponible("Polar Jogos no respondió")
        async with resp:
            if resp.status in (403, 429) or (resp.status == 503 and _cloudflare(resp)):
                quien = "Cloudflare" if _cloudflare(resp) else "la tienda"
                desafio = resp.headers.get("cf-mitigated") == "challenge"
                log.warning("polar: HTTP %s de %s en %s (cf-ray %s%s)", resp.status, quien, url,
                            resp.headers.get("cf-ray", "-"), ", desafío de navegador" if desafio else "")
                raise BloqueoPolar(f"la tienda bloquea las consultas automáticas desde el servidor"
                                   f" (HTTP {resp.status} de {quien})")
            if resp.status != 200:
                raise FuenteNoDisponible(f"Polar Jogos: HTTP {resp.status}")
            cuerpo = await resp.text()
            final = str(resp.url)
        if _BLOQUEO_RE.search(cuerpo) and "table-cards" not in cuerpo:
            raise BloqueoPolar("la tienda pidió verificación de navegador (Cloudflare)")
        return cuerpo, final

    async def buscar(self, nombre: str) -> dict[str, Any]:
        """{"url", "copias", "nombre_en"} de la carta, o copias=[] y url="" si la tienda no la maneja."""
        intentos = [{"view": "ecom/itens", "busca": nombre},
                    {"view": "ecom/itens", "busca": nombre, "searchExactMatch": "1"}]
        lista: list[tuple[str, str]] = []
        for i, params in enumerate(intentos):
            cuerpo, final = await self._pagina(f"{POLAR}/?{urlencode(params)}")
            carta = leer_carta(cuerpo)
            if carta is not None:
                if carta["nombre_en"] and not _mismo_nombre(carta["nombre_en"], nombre):
                    log.info("polar: «%s» llevó a «%s»; no es la misma carta", nombre, carta["nombre_en"])
                else:
                    return {**carta, "url": final}
            lista = lista or leer_lista(cuerpo)
            if "alertaErro" in cuerpo and not lista and i == 0 and "Nenhum item" in cuerpo:
                # la búsqueda simple no encontró nada: la exacta tampoco va a encontrar
                return {"nombre_en": "", "nombre_pt": "", "copias": [], "url": ""}
        for titulo, url in lista:
            if _mismo_nombre(titulo, nombre):
                cuerpo, final = await self._pagina(url)
                carta = leer_carta(cuerpo)
                if carta is not None:
                    return {**carta, "url": final}
        return {"nombre_en": "", "nombre_pt": "", "copias": [], "url": ""}


# ---------------------------------------------------------------------------
# Tipo de cambio: dólar PTAX del Banco Central do Brasil
# ---------------------------------------------------------------------------

async def dolar_ptax(fetcher, hoy: Optional[datetime] = None) -> tuple[float, str]:
    """(reales por dólar, fecha) del último boletín PTAX de venta publicado (últimos 10 días)."""
    hoy = hoy or datetime.now(timezone.utc)
    ini = (hoy - timedelta(days=10)).strftime("%m-%d-%Y")
    fin = hoy.strftime("%m-%d-%Y")
    url = (f"{BCB}/olinda/servico/PTAX/versao/v1/odata/"
           "CotacaoDolarPeriodo(dataInicial=@dataInicial,dataFinalCotacao=@dataFinalCotacao)"
           f"?@dataInicial='{ini}'&@dataFinalCotacao='{fin}'&$format=json&$select=cotacaoVenda,dataHoraCotacao")
    datos = await fetcher.json(url, api=True, headers={"Accept": "application/json"})
    valores = (datos or {}).get("value") if isinstance(datos, dict) else None
    if not valores:
        raise FuenteNoDisponible("Banco Central do Brasil no devolvió el dólar PTAX")
    ultimo = max(valores, key=lambda v: v.get("dataHoraCotacao") or "")
    tasa = float(ultimo["cotacaoVenda"])
    if not 1 < tasa < 50:
        raise FuenteNoDisponible(f"Dólar PTAX fuera de rango: {tasa}")
    return tasa, str(ultimo.get("dataHoraCotacao", ""))[:10]


# ---------------------------------------------------------------------------
# Cola: una carta cada 6 minutos
# ---------------------------------------------------------------------------

class RevisorPolar:
    """Busca en Polar Jogos las cartas de Magic de las listas, de una en una.

    `nombres` devuelve las cartas de Magic de las wishlists activas.
    """

    def __init__(self, conn: sqlite3.Connection, fetcher,
                 nombres: Callable[[], Iterable[str]] = lambda: [], pausa: float = PAUSA_POLAR):
        self.conn = conn
        self.conn.executescript(SCHEMA)
        self.conn.commit()
        self.fetcher = fetcher
        self.nombres = nombres
        self.pausa = pausa
        self.cliente = ClientePolar(fetcher, pausa)
        self.actual = ""
        self._parar = asyncio.Event()
        self._despertar = asyncio.Event()

    # ---------- estado ----------

    def _leer(self, clave: str) -> Any:
        r = self.conn.execute("SELECT valor FROM polar_estado WHERE clave=?", (clave,)).fetchone()
        return json.loads(r["valor"]) if r and r["valor"] else None

    def _fijar(self, clave: str, valor: Any) -> None:
        self.conn.execute("INSERT INTO polar_estado (clave, valor) VALUES (?,?) ON CONFLICT(clave)"
                          " DO UPDATE SET valor=excluded.valor", (clave, json.dumps(valor)))
        self.conn.commit()

    def cambio(self) -> Optional[dict[str, Any]]:
        """{"tasa": reales por dólar, "fecha", "revisado", "error"} o None si nunca se obtuvo."""
        return self._leer("cambio")

    def estado(self) -> dict[str, Any]:
        return self._leer("fuente") or {}

    def bloqueo(self) -> Optional[dict[str, Any]]:
        """{"error", "hasta"} mientras dura la espera tras un bloqueo; None si no hay."""
        e = self.estado()
        if e.get("bloqueo_hasta") and e["bloqueo_hasta"] > time.time():
            return {"error": e.get("error") or "bloqueo", "hasta": e["bloqueo_hasta"]}
        return None

    async def revisar_cambio(self, forzar: bool = False) -> None:
        previo = self.cambio() or {}
        if not forzar and previo.get("tasa") and time.time() - (previo.get("revisado") or 0) < TTL_CAMBIO:
            return
        try:
            tasa, fecha = await dolar_ptax(self.fetcher)
            self._fijar("cambio", {"tasa": tasa, "fecha": fecha, "revisado": time.time(), "error": None})
            log.info("polar: dólar PTAX %s = R$ %.4f", fecha, tasa)
        except Exception as exc:
            log.warning("polar: tipo de cambio: %s", exc)
            # se conserva la última tasa; se reintenta en el ciclo siguiente
            self._fijar("cambio", {**previo, "error": str(exc), "revisado": previo.get("revisado")})

    # ---------- cola ----------

    def _seguidas(self) -> list[str]:
        vistos: dict[str, str] = {}
        for n in self.nombres():
            n = (n or "").strip()
            if n:
                vistos.setdefault(normalizar(n).strip(), n)
        return list(vistos.values())

    def pendientes(self) -> list[str]:
        """Primero las que nunca se buscaron, luego las de dato más viejo."""
        ahora = time.time()
        guardado = {r["nombre"]: r for r in self.conn.execute("SELECT nombre, revisado, error FROM polar_busquedas")}
        nuevas, viejas = [], []
        for n in self._seguidas():
            r = guardado.get(normalizar(n).strip())
            if r is None or not r["revisado"]:
                nuevas.append((0.0, n))
            elif r["error"] or ahora - r["revisado"] >= TTL_POLAR:
                viejas.append((r["revisado"], n))
        return [n for _, n in nuevas] + [n for _, n in sorted(viejas)]

    def posicion(self, nombre: str) -> Optional[int]:
        """Lugar en la cola (1 = la siguiente), o None si no está esperando."""
        clave = normalizar(nombre).strip()
        if normalizar(self.actual).strip() == clave:
            return 0
        for i, n in enumerate(self.pendientes(), start=1):
            if normalizar(n).strip() == clave:
                return i
        return None

    async def buscar(self, nombre: str) -> None:
        clave = normalizar(nombre).strip()
        self.actual = nombre
        try:
            r = await self.cliente.buscar(nombre)
            copias = [c for c in r["copias"] if c["cantidad"] > 0]
            self.conn.execute(
                "INSERT INTO polar_busquedas (nombre, carta, url, copias, revisado, error) VALUES (?,?,?,?,?,NULL)"
                " ON CONFLICT(nombre) DO UPDATE SET carta=excluded.carta, url=excluded.url,"
                " copias=excluded.copias, revisado=excluded.revisado, error=NULL",
                (clave, nombre, r["url"], json.dumps(copias, ensure_ascii=False), time.time()))
            self.conn.commit()
            self._fijar("fuente", {"revisado": time.time(), "error": None})
        except Exception as exc:
            # se conserva lo último que se supo; el error hace que se reintente
            self.conn.execute(
                "INSERT INTO polar_busquedas (nombre, carta, error) VALUES (?,?,?)"
                " ON CONFLICT(nombre) DO UPDATE SET error=excluded.error", (clave, nombre, str(exc)))
            self.conn.commit()
            fuente = {**self.estado(), "error": str(exc)}
            if isinstance(exc, BloqueoPolar):
                fuente["bloqueo_hasta"] = time.time() + ESPERA_BLOQUEO
            self._fijar("fuente", fuente)
            raise
        finally:
            self.actual = ""

    async def ciclo(self) -> bool:
        """Revisa el cambio y UNA carta. Devuelve True si queda trabajo."""
        await self.revisar_cambio()
        if self.bloqueo():
            return False
        cola = self.pendientes()
        if not cola:
            return False
        await self.buscar(cola[0])
        return len(cola) > 1

    async def correr(self) -> None:
        """Una carta por turno; la pausa de la tienda la pone `ClientePolar`."""
        await asyncio.sleep(30)                     # que arranque primero lo demás
        while not self._parar.is_set():
            self._despertar.clear()
            try:
                if await self.ciclo():
                    continue
            except FuenteNoDisponible as exc:
                log.warning("polar: %s", exc)
            except Exception:
                log.exception("polar: falló el ciclo")
            bloqueo = self.bloqueo()
            if bloqueo:
                # bloqueados: ni las cartas nuevas despiertan la cola hasta que pase la espera
                log.warning("polar: en pausa %d min por bloqueo", (bloqueo["hasta"] - time.time()) // 60)
                try:
                    await asyncio.wait_for(self._parar.wait(), timeout=max(1.0, bloqueo["hasta"] - time.time()))
                except asyncio.TimeoutError:
                    pass
                continue
            # sin trabajo (o tras una caída): espera una carta nueva o el siguiente ciclo
            try:
                await asyncio.wait_for(self._despertar.wait(), timeout=ESPERA_ERROR)
            except asyncio.TimeoutError:
                pass

    def despertar(self) -> None:
        self._despertar.set()

    def parar(self) -> None:
        self._parar.set()
        self._despertar.set()

    # ---------- vista ----------

    def instantanea(self) -> "FotoPolar":
        return FotoPolar(self)


# ---------------------------------------------------------------------------
# Comparación de cada copia de Polar contra SCG
# ---------------------------------------------------------------------------

def _codigos_polar(codigo: str, edicion: str, sets: set[str]) -> tuple[list[str], bool]:
    """Códigos de Scryfall posibles para un código de LigaMagic, y si es una variante.

    LigaMagic antepone letras a las variantes de una edición: BFCMM (Commander
    Masters, Borderless Frame Break), VBPIP, CIKO (Ikoria, variantes), PRFDN
    (promos de Foundations), SLD107 (un drop de Secret Lair)…
    """
    c = (codigo or "").lower()
    directos = [x for x in _codigos(c) if x in sets]
    if directos:
        return directos, "(" in (edicion or "")
    out = []
    if c.startswith("pr") and "p" + c[2:] in sets:
        out.append("p" + c[2:])
    if c.startswith("sld") and "sld" in sets:
        out.append("sld")
    for k in (1, 2, 3):
        if len(c) - k >= 3 and c[k:] in sets:
            out.append(c[k:])
    return list(dict.fromkeys(out)), True


def emparejar_polar(imps: list[dict[str, Any]], copia: dict[str, Any], precio_usd: Optional[float]
                    ) -> tuple[Optional[dict[str, Any]], Optional[str], bool]:
    """(impresión de Scryfall, acabado, exacta) de una copia de Polar.

    Polar no publica número de colección: se empata por edición y acabado.
    LigaMagic pone cada variante en su propia edición ("Ikoria (Variantes)", código
    CIKO), así que la edición simple es la impresión base (el número más bajo) y
    una variante nunca lo es. Si quedan varias variantes posibles, se toma la de
    precio TCGplayer más cercano al de la copia y se marca como aproximada.
    """
    sets = {i["set"] for i in imps}
    codigos, variante = _codigos_polar(copia.get("codigo", ""), copia.get("edicion", ""), sets)
    candidatas = [i for i in imps if i["set"] in codigos]
    foil = bool(copia.get("foil"))
    con_acabado = []
    for i in candidatas:
        acabado = acabado_de(foil, i["acabados"])
        if copia.get("etched") and "etched" in i["acabados"]:
            acabado = "etched"
        if acabado:
            con_acabado.append((i, acabado))
    if not con_acabado:
        return None, None, False

    def numero(par: tuple[dict[str, Any], str]) -> tuple[int, str]:
        digitos = re.sub(r"[^0-9]", "", par[0]["numero"])
        return (int(digitos) if digitos else 10**6, par[0]["numero"])

    con_acabado.sort(key=numero)
    if not variante:
        # LigaMagic separa las variantes en ediciones propias: la edición simple es la impresión base
        i, a = con_acabado[0]
        return i, a, True
    # una variante (borderless, showcase…) nunca es la impresión base de la edición
    resto = con_acabado[1:] if len(con_acabado) > 1 and len(candidatas) > 1 else con_acabado
    if len(resto) == 1:
        return resto[0][0], resto[0][1], True

    def distancia(par: tuple[dict[str, Any], str]) -> float:
        p = par[0]["tcg"].get(par[1])
        return abs(p - precio_usd) if p is not None and precio_usd is not None else float("inf")

    i, a = min(resto, key=distancia)
    return i, a, False


class FotoPolar:
    """Lo guardado de Polar, leído una vez por petición."""

    def __init__(self, rev: RevisorPolar):
        self.rev = rev
        self.busquedas = {r["nombre"]: dict(r) for r in rev.conn.execute("SELECT * FROM polar_busquedas")}
        self.cambio = rev.cambio() or {}
        self.fuente = rev.estado()
        self.bloqueo = rev.bloqueo()
        self._cola: Optional[list[str]] = None

    def _posicion(self, nombre: str) -> Optional[int]:
        if self._cola is None:
            self._cola = [normalizar(n).strip() for n in self.rev.pendientes()]
        clave = normalizar(nombre).strip()
        if normalizar(self.rev.actual).strip() == clave:
            return 0
        return self._cola.index(clave) + 1 if clave in self._cola else None

    def de_deseo(self, d: dict[str, Any], precios: Optional[Instantanea]) -> dict[str, Any]:
        """El bloque de Polar de una carta de "Mi lista": copias que pasan los filtros, en USD,
        cada una con el NM de SCG de la misma impresión."""
        nombre = d["carta"]
        b = self.busquedas.get(normalizar(nombre).strip())
        tasa = self.cambio.get("tasa")
        out: dict[str, Any] = {
            "tasa": tasa, "fecha_tasa": self.cambio.get("fecha"), "url": (b or {}).get("url") or "",
            "revisado": (b or {}).get("revisado"), "error": (b or {}).get("error"),
            "copias": [], "otras": 0, "pausa_min": round(self.rev.pausa / 60),
            "busqueda": f"{POLAR}/?{urlencode({'view': 'ecom/itens', 'busca': nombre})}",
        }
        if self.bloqueo:
            horas = max(1, round((self.bloqueo["hasta"] - time.time()) / 3600))
            out["bloqueo_hasta"] = self.bloqueo["hasta"]
            out["error"] = f"{self.bloqueo['error']}; próximo intento en unas {horas} h"
        if b is None or not b.get("revisado"):
            out["estado"] = "error" if self.bloqueo or (b and b.get("error")) else "pendiente"
            out["posicion"] = None if self.bloqueo else self._posicion(nombre)
            return out
        copias = json.loads(b["copias"] or "[]")
        if not out["url"]:
            out["estado"] = "no_la_maneja"
            return out
        eds = {normalizar(e).strip() for e in d.get("ediciones") or []}
        conds = {c.upper() for c in d.get("condiciones") or []}
        tope = d.get("precio_max")
        imps = Comparador._buscar(precios.imps, nombre) if precios is not None else []
        scg, scg_error = precios._scg(nombre) if precios is not None else (None, None)
        filas = []
        for c in copias:
            if eds and not {normalizar(c["edicion"]).strip(), normalizar(c["codigo"]).strip()} & eds:
                continue
            if conds and c["condicion"] not in conds:
                continue
            usd = round(c["precio_brl"] / tasa, 2) if tasa else None
            f = {**c, "precio": usd, "dentro": tope is None or (usd is not None and usd <= tope + 1e-9)}
            f.update(_contra_scg(imps, c, usd, scg, scg_error))
            filas.append(f)
        filas.sort(key=lambda f: (f["precio_brl"], f["edicion"]))
        out["otras"] = len(copias) - len(filas)
        out["copias"] = filas
        out["estado"] = "disponible" if filas else ("filtrada" if copias else "sin_stock")
        out["scg_minimo"] = _scg_minimo(scg, bool(filas and filas[0]["foil"]))
        return out


def _contra_scg(imps: list[dict[str, Any]], c: dict[str, Any], usd: Optional[float],
                scg: Optional[list[dict[str, Any]]], scg_error: Optional[str]) -> dict[str, Any]:
    out: dict[str, Any] = {"scg": None, "scg_agotado": False, "scg_url": "", "impresion": "",
                           "exacta": False, "diferencia": None, "porcentaje": None, "scg_nota": ""}
    imp, acabado, exacta = emparejar_polar(imps, c, usd) if imps else (None, None, False)
    if imp is None:
        out["scg_nota"] = "No pude empatar la edición" if imps else "Falta la lista de impresiones"
        return out
    out["impresion"] = f"{imp['set'].upper()} #{imp['numero']}"
    out["exacta"] = exacta
    if scg is None:
        out["scg_nota"] = "SCG no disponible por ahora" if scg_error else "SCG pendiente"
        return out
    prod = producto_scg(scg, imp, acabado or "nonfoil")
    if prod is None:
        out["scg_nota"] = "SCG no tiene esta impresión"
        return out
    out["scg_url"] = prod["url"]
    var = variante_nm(prod)
    if var is None:
        out["scg_nota"] = "SCG sin precio NM"
        return out
    out["scg"] = var["precio"]
    out["scg_agotado"] = not var["stock"]
    if usd is not None and var["precio"]:
        out["diferencia"] = round(usd - var["precio"], 2)
        out["porcentaje"] = round(out["diferencia"] / var["precio"] * 100)
    return out


def _scg_minimo(scg: Optional[list[dict[str, Any]]], foil: bool) -> Optional[dict[str, Any]]:
    """El NM más barato de SCG en cualquier edición (con existencia, si hay)."""
    if not scg:
        return None
    nms = []
    for p in scg:
        if (p["acabado"] != "nonfoil") != foil:
            continue
        v = variante_nm(p)
        if v is not None:
            nms.append({"precio": v["precio"], "agotado": not v["stock"], "url": p["url"],
                        "edicion": p.get("set", "")})
    con = [x for x in nms if not x["agotado"]]
    return min(con or nms, key=lambda x: x["precio"], default=None)


__all__ = ["ClientePolar", "RevisorPolar", "FotoPolar", "leer_carta", "leer_lista", "dolar_ptax",
           "emparejar_polar", "precio_brl"]
