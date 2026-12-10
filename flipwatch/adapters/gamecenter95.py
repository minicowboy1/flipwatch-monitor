"""95 Game Center (shop.95gamecenter.com): cartas sueltas con su inventario real.

La tienda no tiene API documentada. Su "kiosko" es una aplicación en
JavaScript que, al abrirla, descarga el catálogo y el inventario completos
como archivos estáticos (la pantalla de carga de ~30 s con porcentaje) y
luego busca en el navegador. Este adaptador lee esos mismos archivos, sin
navegador:

  jsons/card_index.js   nombres de los archivos del catálogo (cambian con él)
  jsons/cards-*.js      catálogo: marcador -> nombre, edición, número
  jsons/set-master-*.js ediciones: código -> juego (MTG, PKM, LRC…)
  jsons/sku_index.js    nombre del archivo de inventario vigente
  jsons/sku-master-*.js inventario: marcador -> {SKU: {quan, price}}
  php/kiosk_changes.php cambios de inventario desde que se generó el anterior
  php/kiosk_detail.php  la ficha de una impresión: precio de venta y existencia
                        de cada SKU, lo mismo que ve el cliente al tocar la carta

Ojo con el precio: el `price` de sku-master es el de lista; el kiosko cobra
otro, el de venta, que calcula el servidor (57.95 donde sku-master dice
64.95). Por eso precio y existencia de lo que tiene stock salen siempre de
kiosk_detail.php, y nunca se suma envío ni otro cargo al precio de la carta.

El inventario sí viene en los datos: `quan` es la cantidad en existencia de
cada SKU (edición + número + condición + idioma + foil). La interfaz no la
muestra, pero la usa: solo lista lo que tiene `quan > 0`. El "0" junto al
carrito es la cantidad que vas a comprar.

Costo por ciclo: ~25 KB (índice + cambios). El inventario completo (~3 MB
comprimido) se baja solo cuando la tienda lo regenera, y el catálogo
(~12 MB comprimido) se guarda en disco y solo se renuevan los archivos que
cambian.

El servidor rechaza (403) cualquier User-Agent que no empiece con
"Mozilla/5.0". Se usa la convención de los rastreadores ("Mozilla/5.0
(compatible; FlipWatchBot/…)", como Googlebot): pasa el filtro y sigue
diciendo quién es. No se finge ser un navegador.
"""
from __future__ import annotations

import asyncio
import gzip
import json
import logging
import os
import re
import time
from typing import Any, Optional

import aiohttp

from ..models import Offer
from .base import Adapter, normalizar, register

log = logging.getLogger("flipwatch.95gamecenter")

BASE = os.environ.get("GAMECENTER95_URL", "https://shop.95gamecenter.com").rstrip("/")
KIOSKO = "/app.php?soft_mode=kyosk"
TIENDA = "95 Game Center"

#: juegos del kiosko -> `set_supertype` del catálogo
JUEGOS = {
    "mtg": "MTG", "magic": "MTG",
    "pkm": "PKM", "pokemon": "PKM", "pokémon": "PKM",
    "lrc": "LRC", "lorcana": "LRC",
    "stw": "STW", "swu": "STW", "star wars": "STW", "star_wars": "STW",
    "star wars unlimited": "STW",
    "opc": "OPC", "one piece": "OPC", "one_piece": "OPC", "onepiece": "OPC",
    "rft": "RFT", "riftbound": "RFT",
}

#: condición interna -> como la muestra el kiosko (variable `kyosk_conds` de la tienda).
#: Ojo: lo que la tienda guarda como "NM" lo enseña como "SP".
ETIQUETA_COND = {"MT": "NM", "NM": "SP", "LP": "LP", "MP": "MP", "HP": "HP", "D": "D", "S": "S"}
#: lo que puede escribir el usuario (lo que ve en la tienda) -> condición interna
COND_USUARIO = {
    "nm": "MT", "near mint": "MT", "mint": "MT",
    "sp": "NM", "slightly played": "NM",
    "lp": "LP", "lightly played": "LP",
    "mp": "MP", "moderately played": "MP",
    "hp": "HP", "heavily played": "HP",
    "d": "D", "dmg": "D", "damaged": "D",
}
FOIL = {"true": "Foil", "RH": "Reverse Holo"}

#: cada cuánto se revisa si el catálogo cambió (se descarga solo lo nuevo)
CATALOGO_TTL = 12 * 3600.0
#: varios monitores de esta tienda en el mismo minuto comparten la consulta
INVENTARIO_TTL = 60.0
TIMEOUT_GRANDE = aiohttp.ClientTimeout(total=180)
#: sube si cambia lo que se guarda del catálogo, para rehacer la caché
CACHE_VERSION = 1
#: la ficha de una impresión se vuelve a pedir si cambió su inventario o pasó este tiempo.
#: Es corto a propósito: la tienda cambia el precio de venta (descuentos) en el servidor
#: sin tocar sku-master, así que la firma no se entera; con esto cada revisión de la
#: lista pide precios frescos, y solo se comparte la ficha entre consultas del mismo rato
DETALLE_TTL = 300.0
#: si la ficha falla, se usa la anterior solo si tiene menos de esto; más vieja, la
#: carta se marca con error (y la lista avisa "dato anterior") en vez de fingir que está al día
DETALLE_RESPALDO_MAX = 2 * 3600.0

_CARTA_RE = re.compile(
    r'"([^"]+)":\{"card_name":"((?:[^"\\]|\\.)*)","set_name":"((?:[^"\\]|\\.)*)",'
    r'"marker":"[^"]*","card_num":"((?:[^"\\]|\\.)*)"'
)
#: en sku-master cada marcador abre con su primer SKU: "C14_260":{"C14_260_NM_EN_false":…
_MARCADOR_RE = re.compile(r'"([^"]+)":\s*(\{)\s*"(?=\1_)')


def _js_objeto(texto: str, desde: str = "=") -> Any:
    """El primer objeto JSON después de `desde` en un archivo "var x = {...};"."""
    i = texto.find(desde)
    if i < 0:
        raise ValueError(f"no encontré {desde!r}")
    return json.JSONDecoder().raw_decode(texto, texto.index("{", i))[0]


def _js_cadena(texto: str) -> str:
    """Las cadenas del catálogo vienen escapadas como en JSON, y algunas con los
    acentos codificados dos veces ("PokÃ©mon"): se reparan si se puede."""
    if "\\" in texto:
        texto = json.loads(f'"{texto}"')
    if "Ã" in texto or "â€" in texto:
        try:
            return texto.encode("cp1252").decode("utf-8")
        except (UnicodeEncodeError, UnicodeDecodeError):
            pass
    return texto


def _lista_indice(texto: str) -> list[str]:
    """card_index.js / sku_index.js: 'var x = ["a","b"];...'"""
    i = texto.index("[")
    return json.JSONDecoder().raw_decode(texto, i)[0]


def _entero(v: Any) -> int:
    try:
        return max(0, int(float(v)))
    except (TypeError, ValueError):
        return 0


class _Tienda:
    """Catálogo e inventario compartidos por todos los monitores de 95 Game Center."""

    def __init__(self) -> None:
        self._candados: dict[int, asyncio.Lock] = {}
        # catálogo
        self.archivos: dict[str, list[list[str]]] = {}      # cards-x-N -> [[marcador, nombre, edición, número]]
        self.ediciones: dict[str, list[str]] = {}           # código -> [nombre, juego, código visible]
        self.archivo_ediciones = ""
        self.revisado = 0.0
        self.por_nombre: dict[str, list[tuple[str, str, str, str]]] = {}
        self.ruta_cache = ""
        # inventario
        self.sku_nombre = ""
        self.sku_texto = ""
        self.sku_pos: dict[str, int] = {}
        self.cambios: dict[str, dict[str, dict[str, Any]]] = {}
        self.inventario_ts = 0.0
        # fichas: marcador -> (firma del inventario, cuándo, {sku: (cantidad, precio)})
        self.detalles: dict[str, tuple[Any, float, dict[str, tuple[int, float]]]] = {}

    def _candado(self) -> asyncio.Lock:
        # un candado por event loop: las pruebas y el panel pueden crear loops nuevos
        loop = id(asyncio.get_running_loop())
        return self._candados.setdefault(loop, asyncio.Lock())

    # ---------- red ----------

    @staticmethod
    def _cabeceras(fetcher) -> dict[str, str]:
        ua = fetcher.user_agent
        if not ua.startswith("Mozilla/5.0"):
            ua = f"Mozilla/5.0 (compatible; {ua})"
        return {"User-Agent": ua, "Referer": BASE + KIOSKO}

    async def _texto(self, fetcher, ruta: str, grande: bool = False) -> str:
        kwargs: dict[str, Any] = {"headers": self._cabeceras(fetcher)}
        if grande:
            kwargs["timeout"] = TIMEOUT_GRANDE
        resp = await fetcher.get(BASE + ruta, **kwargs)
        if resp is None:
            raise RuntimeError(f"95 Game Center no respondió ({ruta})")
        async with resp:
            if resp.status != 200:
                raise RuntimeError(f"95 Game Center: HTTP {resp.status} en {ruta}")
            return (await resp.read()).decode("utf-8", errors="replace")

    # ---------- catálogo ----------

    def _cargar_cache(self, ruta: str) -> None:
        if self.ruta_cache == ruta:
            return
        self.ruta_cache = ruta
        try:
            with gzip.open(ruta, "rt", encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            return
        if data.get("version") != CACHE_VERSION:
            return
        self.archivos = data.get("archivos", {})
        self.ediciones = data.get("ediciones", {})
        self.archivo_ediciones = data.get("archivo_ediciones", "")
        self.revisado = float(data.get("revisado", 0))
        self._indexar()

    def _guardar_cache(self) -> None:
        tmp = self.ruta_cache + ".tmp"
        try:
            with gzip.open(tmp, "wt", encoding="utf-8") as fh:
                json.dump({"version": CACHE_VERSION, "archivos": self.archivos,
                           "ediciones": self.ediciones, "archivo_ediciones": self.archivo_ediciones,
                           "revisado": self.revisado}, fh, ensure_ascii=False)
            os.replace(tmp, self.ruta_cache)
        except OSError as exc:
            log.warning("no pude guardar el catálogo en %s: %s", self.ruta_cache, exc)

    def _indexar(self) -> None:
        indice: dict[str, list[tuple[str, str, str, str]]] = {}
        for filas in self.archivos.values():
            for marcador, nombre, edicion, numero in filas:
                indice.setdefault(normalizar(nombre), []).append((marcador, nombre, edicion, numero))
        self.por_nombre = indice

    async def catalogo(self, fetcher, ruta_cache: str) -> None:
        async with self._candado():
            self._cargar_cache(ruta_cache)
            if self.archivos and time.time() - self.revisado < CATALOGO_TTL:
                return
            try:
                await self._renovar_catalogo(fetcher)
            except Exception as exc:
                if not self.archivos:
                    raise
                log.warning("no pude renovar el catálogo de 95 Game Center, uso el guardado: %s", exc)

    async def _renovar_catalogo(self, fetcher) -> None:
        nombres = _lista_indice(await self._texto(fetcher, "/jsons/card_index.js"))
        cambio = False
        for nombre in nombres:
            es_ediciones = nombre.startswith("set-master")
            if nombre in self.archivos or (es_ediciones and nombre == self.archivo_ediciones):
                continue
            texto = await self._texto(fetcher, f"/jsons/{nombre}.js", grande=True)
            if es_ediciones:
                self.ediciones = {
                    codigo: [e.get("set_name", ""), e.get("set_supertype", ""),
                             e.get("set_code") or codigo]
                    for codigo, e in _js_objeto(texto).items()
                }
                self.archivo_ediciones = nombre
            else:
                self.archivos[nombre] = [
                    [m.group(1), _js_cadena(m.group(2)), _js_cadena(m.group(3)), _js_cadena(m.group(4))]
                    for m in _CARTA_RE.finditer(texto)
                ]
            cambio = True
        # los archivos viejos dejan de figurar en el índice cuando la tienda los regenera
        vigentes = set(nombres)
        for viejo in [n for n in self.archivos if n not in vigentes]:
            del self.archivos[viejo]
            cambio = True
        self.revisado = time.time()
        if cambio:
            self._indexar()
            log.info("catálogo de 95 Game Center: %d cartas",
                     sum(len(f) for f in self.archivos.values()))
        self._guardar_cache()

    def juego_de(self, marcador: str) -> tuple[str, str]:
        """(juego, código de edición) a partir del prefijo del marcador: 'C14_260' -> C14."""
        codigo = marcador.rsplit("_", 1)[0]
        e = self.ediciones.get(codigo) or self.ediciones.get(codigo.lower())
        return (e[1], e[2]) if e else ("", codigo)

    # ---------- inventario ----------

    async def inventario(self, fetcher) -> None:
        async with self._candado():
            if time.time() - self.inventario_ts < INVENTARIO_TTL:
                return
            indice = _lista_indice(await self._texto(fetcher, "/jsons/sku_index.js"))
            nombre = next((n for n in indice if n.startswith("sku-master")), "")
            if not nombre:
                raise RuntimeError("95 Game Center cambió su formato: no hay sku-master en sku_index.js")
            if nombre != self.sku_nombre:
                texto = await self._texto(fetcher, f"/jsons/{nombre}.js", grande=True)
                self.sku_pos = {m.group(1): m.start(2) for m in _MARCADOR_RE.finditer(texto)}
                self.sku_texto, self.sku_nombre = texto, nombre
                log.info("inventario de 95 Game Center: %d cartas", len(self.sku_pos))
            self.cambios = await self._cambios(fetcher)
            self.inventario_ts = time.time()

    async def _cambios(self, fetcher) -> dict[str, dict[str, dict[str, Any]]]:
        """Lo vendido o recibido desde que se generó sku-master. Pide la cookie de sesión."""
        url = BASE + "/php/kiosk_changes.php"
        for intento in range(2):
            status, cuerpo = await fetcher.post_form(
                url, {"user": "9999", "token": ""}, headers=self._cabeceras(fetcher))
            if status == 200 and isinstance(cuerpo, str) and "kiosk_changes" in cuerpo:
                try:
                    return _js_objeto(cuerpo, "kiosk_changes")
                except ValueError:
                    break
            if intento == 0:
                # sin sesión responde con un redirect(); abrir el kiosko la crea
                await self._texto(fetcher, KIOSKO)
        log.warning("95 Game Center: sin cambios recientes; uso el inventario de %s", self.sku_nombre)
        return {}

    async def detalle(self, fetcher, marcador: str, firma: Any
                      ) -> tuple[dict[str, tuple[int, float]], Optional[float]]:
        """Precio de venta y existencia por SKU, según la ficha de la tienda.

        Solo trae lo que tiene stock. Las filas que el kiosko enseña con "---"
        (sin precio o sin existencia, las que ofrece para lista de deseos) se
        descartan.

        Devuelve (fichas, None) si están al día, o (fichas, cuándo se leyeron)
        si la tienda no respondió y se usa la ficha anterior (máximo
        DETALLE_RESPALDO_MAX de vieja).
        """
        guardado = self.detalles.get(marcador)
        if guardado and guardado[0] == firma and time.time() - guardado[1] < DETALLE_TTL:
            return guardado[2], None
        url = BASE + "/php/kiosk_detail.php"
        for intento in range(2):
            status, cuerpo = await fetcher.post_form(
                url, {"user": "9999", "token": "", "marker": marcador}, headers=self._cabeceras(fetcher))
            if status == 200 and isinstance(cuerpo, str) and "kyosk_item_js" in cuerpo:
                items = leer_detalle(cuerpo)
                self.detalles[marcador] = (firma, time.time(), items)
                return items, None
            if intento == 0:
                await self._texto(fetcher, KIOSKO)        # sin sesión: abrir el kiosko la crea
        if guardado and time.time() - guardado[1] < DETALLE_RESPALDO_MAX:
            log.warning("95 Game Center: no pude leer la ficha de %s; uso la anterior", marcador)
            return guardado[2], guardado[1]
        raise RuntimeError(f"95 Game Center no respondió la ficha de {marcador} (precios de venta)")

    def skus(self, marcador: str) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        if (pos := self.sku_pos.get(marcador)) is not None:
            out = json.JSONDecoder().raw_decode(self.sku_texto, pos)[0]
        for sku, cambio in (self.cambios.get(marcador) or {}).items():
            out.setdefault(sku, {}).update(cambio)
        return out


def leer_detalle(cuerpo: str) -> dict[str, tuple[int, float]]:
    """kiosk_detail.php responde `kyosk_item_js = {sku: {price, quan}}` (o null)."""
    i = cuerpo.find("kyosk_item_js")
    resto = cuerpo[cuerpo.index("=", i) + 1:].lstrip()
    if resto.startswith("null"):
        return {}
    items = json.JSONDecoder().raw_decode(resto)[0] or {}
    out: dict[str, tuple[int, float]] = {}
    for sku, it in items.items():
        if not isinstance(it, dict) or it.get("wish"):
            continue
        try:
            cantidad, precio = int(str(it.get("quan"))), float(str(it.get("price")))
        except ValueError:                     # "---"
            continue
        if cantidad > 0 and precio > 0:
            out[str(it.get("sku") or sku)] = (cantidad, precio)
    return out


_TIENDA = _Tienda()


@register("gamecenter95")
class GameCenter95Adapter(Adapter):
    """Vigila una carta por nombre, con filtros opcionales de edición y condición.

    Emite una oferta por SKU con `in_stock = cantidad > 0`, incluidas las
    agotadas, para que el motor detecte cuando vuelven.
    """

    default_market = "US"
    #: una impresión que la tienda nunca había tenido y que entra con stock
    #: también es noticia, salvo en la primera pasada del monitor
    nuevos_avisan = True

    def __init__(self, target: dict[str, Any], fetcher):
        super().__init__(target, fetcher)
        self.retailer = target.get("retailer", TIENDA)
        self.carta: str = (target.get("card_name") or "").strip()
        juego = str(target.get("game", "mtg")).strip().lower()
        if juego not in JUEGOS:
            raise ValueError(f"95gamecenter: juego desconocido {juego!r}. "
                             "Usa mtg, pokemon, lorcana, star_wars, one_piece o riftbound.")
        self.juego = JUEGOS[juego]
        self.parcial = bool(target.get("partial", False))
        self.ediciones = [normalizar(str(e)) for e in _como_lista(target.get("sets"))]
        condiciones = [str(c).strip().lower() for c in _como_lista(target.get("conditions"))]
        desconocidas = [c for c in condiciones if c not in COND_USUARIO]
        if desconocidas:
            raise ValueError(f"95gamecenter: condición desconocida {desconocidas}. "
                             "Usa NM, SP, LP, MP, HP o D, como aparecen en la tienda.")
        self.condiciones = {COND_USUARIO[c] for c in condiciones}
        self.idiomas = {str(i).strip().upper() for i in _como_lista(target.get("languages"))}
        self.foil = str(target.get("foil", "any")).lower()     # any | only | no
        # envío opcional: se informa aparte, nunca se suma al precio de la carta
        envio = target.get("shipping")
        self.envio: dict[str, Any] = {} if envio in (None, "") else {
            "shipping": float(envio), "shipping_known": True, "shipping_included": False}
        #: tras poll(): cuándo se leyó la ficha más vieja que se tuvo que reutilizar
        #: porque la tienda no respondió (None = todo al día)
        self.datos_de: Optional[float] = None
        datos = os.environ.get("FLIPWATCH_DATA", "")
        self.ruta_cache = target.get("cache_file") or os.path.join(datos, "cache_95gamecenter.json.gz")

    def _impresiones(self) -> list[tuple[str, str, str, str, str]]:
        buscado = normalizar(self.carta)
        if self.parcial:
            candidatos = [f for n, filas in _TIENDA.por_nombre.items() if buscado.strip() in n for f in filas]
        else:
            candidatos = list(_TIENDA.por_nombre.get(buscado, []))
            if not candidatos and " // " in self.carta:
                # Scryfall nombra las cartas dobles "Frente // Reverso"; la tienda, solo por el frente
                candidatos = list(_TIENDA.por_nombre.get(normalizar(self.carta.split(" // ")[0]), []))
            if not candidatos:
                # cartas de dos caras: basta con el nombre de una cara
                for filas in _TIENDA.por_nombre.values():
                    if " // " in filas[0][1] and any(
                            normalizar(c) == buscado for c in filas[0][1].split(" // ")):
                        candidatos.extend(filas)
        out = []
        for marcador, nombre, edicion, numero in candidatos:
            juego, codigo = _TIENDA.juego_de(marcador)
            if juego != self.juego:
                continue
            if self.ediciones and not {normalizar(edicion), normalizar(codigo)} & set(self.ediciones):
                continue
            out.append((marcador, nombre, edicion, numero, codigo))
        return out

    def _aceptar(self, cond: str, idioma: str, foil: str) -> bool:
        if self.condiciones and cond not in self.condiciones:
            return False
        if self.idiomas and idioma not in self.idiomas:
            return False
        es_foil = foil in FOIL
        return not ((self.foil == "only" and not es_foil) or (self.foil == "no" and es_foil))

    async def poll(self) -> list[Offer]:
        if not self.carta:
            raise ValueError("95gamecenter: falta card_name")
        await _TIENDA.catalogo(self.fetcher, self.ruta_cache)
        impresiones = self._impresiones()
        if not impresiones:
            # el catálogo trae todo lo que la tienda conoce, con o sin stock:
            # si no aparece, casi seguro es el nombre, la edición o el juego
            raise ValueError(
                f"«{self.carta}» no aparece en el catálogo de 95 Game Center"
                + (" con esas ediciones" if self.ediciones else "")
                + ". Revisa el nombre, el juego o las ediciones (o usa partial: true).")
        await _TIENDA.inventario(self.fetcher)

        offers: list[Offer] = []
        self.datos_de = None
        for marcador, nombre, edicion, numero, codigo in impresiones:
            skus = _TIENDA.skus(marcador)
            venta: dict[str, tuple[int, float]] = {}
            if any(_entero(d.get("quan")) > 0 for d in skus.values()):
                firma = tuple(sorted((k, str(d.get("quan")), str(d.get("price"))) for k, d in skus.items()))
                venta, leida = await _TIENDA.detalle(self.fetcher, marcador, firma)
                if leida is not None:
                    self.datos_de = min(leida, self.datos_de or leida)
            for sku in list(skus) + [k for k in venta if k not in skus]:
                partes = sku[len(marcador) + 1:].split("_")
                if len(partes) != 3:          # producto sellado u otros SKU especiales
                    continue
                cond, idioma, foil = partes
                if not self._aceptar(cond, idioma, foil):
                    continue
                # existencia y precio de venta según la ficha; lo que no sale ahí, no se vende
                cantidad, precio = venta.get(sku, (0, None))
                etiqueta = ETIQUETA_COND.get(cond, cond)
                detalles = [etiqueta]
                if foil in FOIL:
                    detalles.append(FOIL[foil])
                if idioma != "EN":
                    detalles.append(idioma)
                detalles.append(f"{cantidad} disp." if cantidad else "agotado")
                offers.append(Offer(
                    key=f"95gc:{sku}",
                    title=f"{nombre} · {edicion} #{numero} · " + " · ".join(detalles),
                    url=BASE + KIOSKO,
                    retailer=self.retailer,
                    market=self.market,
                    in_stock=cantidad > 0,
                    # sin stock no hay precio de venta: el de lista no es lo que cobrarían
                    price=precio,
                    currency="USD",
                    image=_imagen(self.juego, codigo, numero),
                    sku=sku,
                    extra={
                        "card": nombre, "condition": etiqueta, "quantity": cantidad, "set": edicion,
                        "set_code": codigo, "number": numero, "language": idioma,
                        "foil": foil in FOIL, "game": self.juego,
                        "labels": {"new_listing": "🟢 NUEVO EN INVENTARIO"},
                        **self.envio,
                    },
                ))
        return self.filter(offers)


async def nombre_en_catalogo(fetcher, carta: str, juego: str = "mtg",
                             ruta_cache: str | None = None) -> str | None:
    """El nombre tal como lo tiene la tienda, o None si no conoce esa carta en ese juego.

    Sirve para validar nombres de juegos que Scryfall no cubre (Pokémon, Lorcana…).
    """
    ruta = ruta_cache or os.path.join(os.environ.get("FLIPWATCH_DATA", ""), "cache_95gamecenter.json.gz")
    await _TIENDA.catalogo(fetcher, ruta)
    supertipo = JUEGOS.get(juego.strip().lower(), "")
    for marcador, nombre, _edicion, _numero in _TIENDA.por_nombre.get(normalizar(carta), []):
        if _TIENDA.juego_de(marcador)[0] == supertipo:
            return nombre
    return None


def _como_lista(v: Any) -> list[Any]:
    if v in (None, ""):
        return []
    if isinstance(v, (list, tuple, set)):
        return [x for x in v if str(x).strip()]
    return [x.strip() for x in str(v).split(",") if x.strip()]


def _imagen(juego: str, codigo: str, numero: str) -> Optional[str]:
    """La tienda no expone la URL de sus imágenes; para Magic se usa la de Scryfall."""
    if juego != "MTG" or not numero:
        return None
    return f"https://api.scryfall.com/cards/{codigo.lower()}/{numero}?format=image&version=normal"
