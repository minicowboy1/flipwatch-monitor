"""Panel de control local.

Sirve el panel en http://localhost:8080/admin desde el mismo proceso que corre los
monitores. Desde ahí se configuran llaves, canales de aviso y monitores, sin
tocar archivos. En la PC escucha solo en la máquina local; en un servidor
queda en internet y por eso exige la contraseña de FLIPWATCH_PASSWORD.

Dos copias de la configuración conviven aquí:
  * `raw`    — tal cual está en config.yaml, con ${VARIABLES} sin expandir.
               Es la que se guarda en disco. Así los secretos nunca acaban
               escritos en el YAML.
  * `config` — la expandida, que es la que usa el motor.
"""
from __future__ import annotations

import asyncio
import base64
import hmac
import json
import logging
import os
import re
import shutil
import time
from urllib.parse import quote
from pathlib import Path
from typing import Any

import yaml
from aiohttp import web

from .diagnostics import probar_ebay, probar_notificaciones
from .engine import Engine
from .models import foto_ebay
from .notifiers import build_notifiers
from .polar import RevisorPolar
from .precios import Comparador
from .state import Store, _copia_95gc
from .subastas_amigos import SubastasAmigos, es_de_amigo
from .wishlist import Revisor, Wishlists
from .wishlist_web import PREFIJO, RUTA_CORTA, RutasWishlist

log = logging.getLogger("flipwatch.web")

STATIC = Path(__file__).parent / "static"
ENV_RE = re.compile(r"\$\{([A-Z0-9_]+)\}")

AJUSTES = {   # variable de entorno -> etiqueta que ve el usuario
    "NTFY_TOPIC": "Tema de ntfy (tu canal privado de avisos)",
    "EBAY_CLIENT_ID": "eBay App ID (Client ID)",
    "EBAY_CLIENT_SECRET": "eBay Cert ID (Client Secret)",
    "EBAY_ZIP": "Código postal donde recibes (para que eBay calcule el envío)",
}
SECRETOS = {"EBAY_CLIENT_SECRET"}


def expandir(value: Any) -> Any:
    if isinstance(value, str):
        return ENV_RE.sub(lambda m: os.environ.get(m.group(1), ""), value)
    if isinstance(value, dict):
        return {k: expandir(v) for k, v in value.items()}
    if isinstance(value, list):
        return [expandir(v) for v in value]
    return value


def leer_env(path: str) -> dict[str, str]:
    valores: dict[str, str] = {}
    if not os.path.exists(path):
        return valores
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, _, v = line.partition("=")
            valores[k.strip()] = v.strip().strip('"').strip("'")
    return valores


def escribir_env(path: str, valores: dict[str, str]) -> None:
    actuales = leer_env(path)
    actuales.update(valores)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("# Generado por el panel de KartonBarato. No lo compartas.\n")
        for k, v in actuales.items():
            fh.write(f"{k}={v}\n")
    for k, v in valores.items():
        os.environ[k] = v


class Panel:
    def __init__(self, config_path: str, env_path: str, store: Store, engine: Engine):
        self.config_path = config_path
        self.env_path = env_path
        self.store = store
        self.engine = engine
        self.raw: dict[str, Any] = {}
        self.last_cycle: float | None = None
        self.running = False
        self.comparador: Comparador | None = None
        self.recargar()

    # ---------- configuración ----------

    def recargar(self) -> None:
        with open(self.config_path, "r", encoding="utf-8") as fh:
            self.raw = yaml.safe_load(fh) or {}
        self.raw.setdefault("targets", [])
        self.raw.setdefault("notifiers", [{"type": "console"}, {"type": "ntfy", "topic": "${NTFY_TOPIC}"}])
        config = expandir(self.raw)
        self.engine.config = config
        self.engine.notifiers = build_notifiers(config.get("notifiers", []), self.engine.fetcher)

    def guardar(self) -> None:
        backup = Path(f"{self.config_path}.bak")
        if not backup.exists() and os.path.exists(self.config_path):
            shutil.copy(self.config_path, backup)
        with open(self.config_path, "w", encoding="utf-8") as fh:
            yaml.safe_dump(self.raw, fh, allow_unicode=True, sort_keys=False)
        self.recargar()

    # ---------- datos ----------

    def _monitores(self) -> list[dict[str, Any]]:
        out = []
        for t in self.raw.get("targets", []):
            nombre = t.get("name", t.get("type", "sin nombre"))
            out.append({
                "nombre": nombre,
                "tipo": t.get("type"),
                "activo": t.get("enabled", True),
                "mercado": t.get("market", ""),
                "intervalo": t.get("interval", self.raw.get("defaults", {}).get("interval", 180)),
                "resumen": _resumen(t),
                "ultima": self.engine.last_run.get(nombre),
                "error": self.engine.last_error.get(nombre),
            })
        return out

    def _ajustes(self) -> dict[str, Any]:
        # en la nube las llaves pueden venir de las variables del servidor
        archivo = leer_env(self.env_path)
        env = {k: archivo.get(k) or os.environ.get(k, "") for k in AJUSTES}
        return {
            k: {"etiqueta": v, "valor": ("••••••••" if k in SECRETOS and env.get(k) else env.get(k, "")),
                "definido": bool(env.get(k)), "secreto": k in SECRETOS}
            for k, v in AJUSTES.items()
        }

    def _vigilado(self) -> list[dict[str, Any]]:
        # las subastas de los amigos se ven en su propia página, no aquí
        items = [self.store.vista(row) for row in self.store.tracked() if not es_de_amigo(row["key"])]
        # 95 Game Center (Magic): cada copia con su comparación contra otras tiendas
        con_copia = [i for i in items if i.get("copia")]
        if con_copia and self.comparador is not None:
            foto = self.comparador.instantanea()
            for i in con_copia:
                i["comparacion"] = foto.de_copia(i["copia"]["carta"], i["copia"])
        return items

    def _alertas(self) -> list[dict[str, Any]]:
        rows = self.store.conn.execute(
            "SELECT a.key, a.kind, a.sent_at, s.title, s.price, s.currency, s.url, s.image"
            " FROM alerts a LEFT JOIN offer_state s ON s.key = a.key"
            " WHERE a.key NOT LIKE 'amigo%'"
            " ORDER BY a.sent_at DESC LIMIT 25"
        )
        return [{
            "clave": r["key"], "tipo": r["kind"], "cuando": r["sent_at"],
            "titulo": r["title"] or r["key"], "precio": r["price"],
            "moneda": r["currency"] or "", "url": r["url"] or "",
            "imagen": foto_ebay(r["image"], 140),
        } for r in rows]

    # ---------- rutas ----------

    async def index(self, _r: web.Request) -> web.Response:
        return web.FileResponse(STATIC / "panel.html")

    async def salud(self, _r: web.Request) -> web.Response:
        """Para que el servidor sepa que el proceso sigue vivo. No pide contraseña."""
        return web.json_response({"ok": True, "monitores": len(self.engine.targets)})

    async def estado(self, _r: web.Request) -> web.Response:
        return web.json_response({
            "monitores": self._monitores(), "vigilado": self._vigilado(),
            "alertas": self._alertas(), "ajustes": self._ajustes(),
            "resumen": self.store.stats(), "ultimo_ciclo": self.last_cycle,
            "corriendo": self.running, "ahora": time.time(),
        })

    async def ciclo(self, _r: web.Request) -> web.Response:
        if self.running:
            return web.json_response({"error": "Ya hay una revisión en curso."}, status=409)
        self.running = True
        try:
            eventos = await self.engine.run_once()
            self.last_cycle = time.time()
            return web.json_response({"eventos": len(eventos)})
        except Exception as exc:
            log.exception("fallo durante el ciclo")
            return web.json_response({"error": str(exc)}, status=500)
        finally:
            self.running = False

    async def guardar_ajustes(self, r: web.Request) -> web.Response:
        data = await r.json()
        valores = {k: str(v).strip() for k, v in data.items() if k in AJUSTES and v is not None}
        # un campo secreto que llega enmascarado no se sobrescribe
        valores = {k: v for k, v in valores.items() if not (k in SECRETOS and v.startswith("••"))}
        escribir_env(self.env_path, valores)
        self.recargar()
        return web.json_response({"ok": True, "ajustes": self._ajustes()})

    async def probar_avisos(self, _r: web.Request) -> web.Response:
        pasos = await probar_notificaciones(self.engine.config.get("notifiers", []), self.engine.fetcher)
        return web.json_response({"pasos": pasos})

    async def probar_ebay_ruta(self, r: web.Request) -> web.Response:
        data = await r.json() if r.can_read_body else {}
        nombre = data.get("nombre")
        objetivos = [t for t in self.engine.config.get("targets", []) if t.get("type") == "ebay"]
        target = next((t for t in objetivos if t.get("name") == nombre), objetivos[0] if objetivos else None)
        if target is None:
            target = {"type": "ebay", "name": "prueba", "query": "magic the gathering",
                      "client_id": os.environ.get("EBAY_CLIENT_ID", ""),
                      "client_secret": os.environ.get("EBAY_CLIENT_SECRET", ""), "limit": 3}
        pasos = await probar_ebay(target, self.engine.fetcher)
        return web.json_response({"pasos": pasos})

    async def sugerencias(self, r: web.Request) -> web.Response:
        """Autocompletado de nombres de carta, vía el endpoint oficial de Scryfall."""
        q = (r.query.get("q") or "").strip()
        if len(q) < 2:
            return web.json_response({"nombres": []})
        data = await self.engine.fetcher.json(
            f"https://api.scryfall.com/cards/autocomplete?q={quote(q)}", api=True)
        return web.json_response({"nombres": (data or {}).get("data", [])[:15]})

    async def _nombre_canonico(self, nombre: str) -> str | None:
        data = await self.engine.fetcher.json(
            f"https://api.scryfall.com/cards/named?fuzzy={quote(nombre)}", api=True)
        return (data or {}).get("name")

    async def olvidar(self, r: web.Request) -> web.Response:
        clave = (await r.json()).get("clave")
        return web.json_response({"ok": self.store.olvidar(clave)})

    async def alternar(self, r: web.Request) -> web.Response:
        nombre = (await r.json()).get("nombre")
        for t in self.raw["targets"]:
            if t.get("name") == nombre:
                t["enabled"] = not t.get("enabled", True)
                self.guardar()
                return web.json_response({"nombre": nombre, "activo": t["enabled"]})
        return web.json_response({"error": f"No existe el monitor {nombre!r}"}, status=404)

    async def eliminar(self, r: web.Request) -> web.Response:
        nombre = (await r.json()).get("nombre")
        antes = len(self.raw["targets"])
        self.raw["targets"] = [t for t in self.raw["targets"] if t.get("name") != nombre]
        if len(self.raw["targets"]) == antes:
            return web.json_response({"error": "No existe ese monitor"}, status=404)
        self.guardar()
        return web.json_response({"ok": True})

    async def agregar(self, r: web.Request) -> web.Response:
        data = await r.json()
        es_magic = (data.get("tipo", "").startswith("ebay") and data.get("es_carta")) or (
            data.get("tipo") == "gamecenter95" and data.get("juego", "mtg") == "mtg")
        if es_magic and data.get("busca"):
            canonico = await self._nombre_canonico(data["busca"])
            if not canonico:
                return web.json_response(
                    {"error": f"No encontré ninguna carta llamada «{data['busca']}». "
                              + ("Revisa el nombre." if data.get("tipo") == "gamecenter95" else
                                 "Revisa el nombre o desmarca la casilla de carta de Magic.")},
                    status=400)
            data["busca"] = canonico
        try:
            target = construir_target(data)
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        nombres = {t.get("name") for t in self.raw["targets"]}
        base, n = target["name"], 2
        while target["name"] in nombres:
            target["name"] = f"{base} ({n})"
            n += 1
        self.raw["targets"].append(target)
        self.guardar()
        return web.json_response({"ok": True, "nombre": target["name"]})


# ---------- de formulario a target ----------

def _num(v: Any) -> float | None:
    try:
        return float(str(v).replace(",", ".")) if v not in (None, "") else None
    except ValueError:
        return None


def _lista(v: Any) -> list[str]:
    if isinstance(v, list):
        return [str(x).strip() for x in v if str(x).strip()]
    return [x.strip() for x in str(v or "").split(",") if x.strip()]


def construir_target(d: dict[str, Any]) -> dict[str, Any]:
    tipo = d.get("tipo")
    if tipo in ("ebay_subasta", "ebay_fijo"):
        busca = (d.get("busca") or "").strip()
        if not busca:
            raise ValueError("Escribe qué buscar.")
        es_carta = bool(d.get("es_carta", True))
        t: dict[str, Any] = {
            "name": (d.get("nombre") or "").strip() or f"{'Subastas' if tipo == 'ebay_subasta' else 'eBay'}: {busca}",
            "type": "ebay",
            "environment": "production",
            "client_id": "${EBAY_CLIENT_ID}",
            "client_secret": "${EBAY_CLIENT_SECRET}",
            "market": "US",
            "include_shipping": True,
            "alert_on_new": True,
            "interval": int(_num(d.get("intervalo_min")) or 3) * 60,
            "exclude": _lista(d.get("excluir")) or ["proxy", "custom", "altered", "playtest", "lot of"],
        }
        if es_carta:
            t["card_name"] = busca
        else:
            t["query"] = busca
        if (p := _num(d.get("precio_max"))) is not None:
            t["max_price"] = p
        if v := _lista(d.get("vendedores")):
            t["sellers"] = v
        if tipo == "ebay_subasta":
            t["auctions"] = True
            t["ending_soon_minutes"] = int(_num(d.get("aviso_min")) or 15)
        else:
            t["buying_options"] = ["fixed_price"]
        if d.get("solo_usa", True):
            t["item_location_country"] = "US"
        return t

    if tipo == "shopify":
        url = (d.get("url") or "").strip().rstrip("/")
        if not url.startswith("http"):
            raise ValueError("La dirección de la tienda debe empezar con https://")
        t = {
            "name": (d.get("nombre") or "").strip() or f"Tienda: {re.sub(r'^https?://', '', url)}",
            "type": "shopify", "url": url,
            "retailer": re.sub(r"^https?://(www\.)?", "", url),
            "market": d.get("mercado") or "MX",
            "currency": "MXN" if (d.get("mercado") or "MX") == "MX" else "USD",
            "interval": int(_num(d.get("intervalo_min")) or 3) * 60,
        }
        if k := _lista(d.get("palabras")):
            t["keywords"] = k
        if x := _lista(d.get("excluir")):
            t["exclude"] = x
        if (p := _num(d.get("precio_max"))) is not None:
            t["max_price"] = p
        return t

    if tipo == "gamecenter95":
        carta = (d.get("busca") or "").strip()
        if not carta:
            raise ValueError("Escribe el nombre de la carta.")
        t = {
            "name": (d.get("nombre") or "").strip() or f"95 Game Center: {carta}",
            "type": "gamecenter95",
            "card_name": carta,
            "game": d.get("juego") or "mtg",
            "interval": int(_num(d.get("intervalo_min")) or 10) * 60,
        }
        if e := _lista(d.get("ediciones")):
            t["sets"] = e
        if c := _lista(d.get("condiciones")):
            t["conditions"] = [x.upper() for x in c]
        if (p := _num(d.get("precio_max"))) is not None:
            t["max_price"] = p
        return t

    raise ValueError("Tipo de monitor desconocido.")


def _resumen(t: dict[str, Any]) -> str:
    tipo = t.get("type")
    if tipo == "ebay":
        que = t.get("card_name") or t.get("query") or ""
        partes = [("subastas" if t.get("auctions") else "precio fijo"), que]
        if t.get("max_price") is not None:
            tope = t["max_price"]
            partes.append(f"hasta {tope:g}")
        if t.get("sellers"):
            partes.append("vendedor " + ", ".join(t["sellers"]))
        return ", ".join(p for p in partes if p)
    if tipo == "shopify":
        return f"{t.get('url', '')}" + (f", {', '.join(t.get('keywords', []))}" if t.get("keywords") else "")
    if tipo == "gamecenter95":
        partes = [t.get("card_name", ""), str(t.get("game", "mtg"))]
        if t.get("sets"):
            partes.append(", ".join(t["sets"]))
        if t.get("conditions"):
            partes.append("/".join(t["conditions"]))
        if t.get("max_price") is not None:
            partes.append(f"hasta {t['max_price']:g}")
        return ", ".join(p for p in partes if p)
    if tipo == "scryfall_deck":
        return f"lista {t.get('decklist_file', '')}, tope {t.get('budget', '—')}"
    return tipo or ""


PUBLICAS = {"/salud"}
#: el login de amigos: sin contraseña de admin, pero sí con el bloqueo de otros sitios
LOGIN = {"/", "/entrar", "/registro", "/salir"}
#: tipografías propias: las páginas no le piden nada a Google, así nadie más se entera
#: de quién las abre. Los links cortos son solo letras y números, así que "_" no choca con ellos.
FUENTES = "/_fuentes/"
FUENTES_DIR = STATIC / "fuentes"


async def fuente(r: web.Request) -> web.Response:
    """Sirve un archivo de static/fuentes. Un .woff2 no cambia nunca: se guarda un año."""
    archivo = FUENTES_DIR / r.match_info["archivo"]
    if archivo.parent != FUENTES_DIR or not archivo.is_file():
        raise web.HTTPNotFound()
    if archivo.suffix == ".woff2":
        cabeceras = {"Content-Type": "font/woff2", "Cache-Control": "public, max-age=31536000, immutable"}
    else:
        cabeceras = {"Content-Type": "text/plain; charset=utf-8", "Cache-Control": "public, max-age=86400"}
    return web.FileResponse(archivo, headers=cabeceras)


def _clave_recibida(cabecera: str) -> str | None:
    """Saca la contraseña de una cabecera 'Basic base64(usuario:clave)'."""
    tipo, _, datos = cabecera.partition(" ")
    if tipo.lower() != "basic":
        return None
    try:
        return base64.b64decode(datos.strip(), validate=True).decode("utf-8").partition(":")[2]
    except (ValueError, UnicodeDecodeError):
        return None


def _proteccion(clave: str):
    """Contraseña (HTTP Basic, cualquier usuario) y bloqueo de peticiones de otros sitios."""

    @web.middleware
    async def proteger(request: web.Request, handler):
        if request.path in PUBLICAS or request.path.startswith(FUENTES):
            return await handler(request)
        # otra página abierta en el mismo navegador no debe poder tocar el panel
        if request.method != "GET" and request.headers.get("Sec-Fetch-Site") not in (None, "same-origin", "none"):
            return web.json_response({"error": "Petición de otro sitio rechazada."}, status=403)
        # los links de amigos no llevan contraseña: su token es la llave y lo
        # valida cada ruta. Solo dan acceso a /a/<token>/…, nunca al panel.
        # El link corto (/David/…) da acceso a lo mismo que su /a/<token>/….
        if request.path in LOGIN or request.path.startswith(PREFIJO) or (request.match_info.route.name or "").startswith(RUTA_CORTA + "."):
            return await handler(request)
        if not clave:
            return await handler(request)
        dada = _clave_recibida(request.headers.get("Authorization", ""))
        if dada is not None and hmac.compare_digest(dada.encode(), clave.encode()):
            return await handler(request)
        if dada is not None:
            await asyncio.sleep(1)       # frena a quien pruebe contraseñas a lo bruto
        return web.Response(status=401, text="Falta la contraseña de KartonBarato.",
                            headers={"WWW-Authenticate": 'Basic realm="KartonBarato", charset="UTF-8"'})

    return proteger


def _cartas_seguidas(wl: Wishlists, engine: Engine):
    """Las cartas de Magic que están en alguna wishlist o en un monitor de 95 Game Center."""
    def nombres() -> list[str]:
        out = [carta for _clave, juego, carta in wl.claves_activas() if juego == "mtg"]
        for t in engine.config.get("targets", []):
            if (t.get("type") == "gamecenter95" and t.get("enabled", True) and t.get("card_name")
                    and str(t.get("game", "mtg")).strip().lower() in ("mtg", "magic")):
                out.append(t["card_name"])
        return out
    return nombres


def _copias_95gc(wl: Wishlists, store: Store):
    """Las copias de Magic conocidas en 95 Game Center (wishlists y monitores)."""
    def copias() -> list[dict[str, Any]]:
        out = [o for clave, b in wl.busquedas().items() if clave.startswith("mtg|") for o in b["ofertas"]]
        for row in store.conn.execute("SELECT key, price, extra FROM offer_state WHERE key LIKE '95gc:%'"):
            try:
                extra = json.loads(row["extra"] or "{}")
            except ValueError:
                continue
            if (c := _copia_95gc(row, extra)) is not None:
                out.append(c)
        return out
    return copias


def create_app(config_path: str, env_path: str, store: Store, engine: Engine,
               clave: str = "", revisor: Revisor | None = None) -> web.Application:
    panel = Panel(config_path, env_path, store, engine)
    app = web.Application(middlewares=[_proteccion(clave)])
    app["panel"] = panel
    if revisor is None:
        revisor = Revisor(Wishlists(store.conn), engine.fetcher)
    app["revisor"] = revisor
    subastas = SubastasAmigos(store.conn)
    engine.extra_targets = subastas.targets
    comparador = Comparador(store.conn, engine.fetcher, nombres=_cartas_seguidas(revisor.wl, engine),
                            copias=_copias_95gc(revisor.wl, store))
    app["comparador"] = panel.comparador = comparador
    # Polar Jogos (Brasil): solo las cartas de Magic de las listas, una cada 6 min
    polar = RevisorPolar(store.conn, engine.fetcher, nombres=lambda: [
        carta for _clave, juego, carta in revisor.wl.claves_activas() if juego == "mtg"])
    app["polar"] = polar
    rutas = RutasWishlist(revisor.wl, revisor, engine.fetcher, subastas=subastas, engine=engine,
                          comparador=comparador, polar=polar)
    rutas.registrar(app)
    app.router.add_get("/salud", panel.salud)
    app.router.add_get(FUENTES + "{archivo}", fuente)
    app.router.add_get("/", rutas.login)
    app.router.add_post("/entrar", rutas.entrar)
    app.router.add_post("/registro", rutas.registro)
    app.router.add_post("/salir", rutas.salir)
    app.router.add_get("/admin", panel.index)
    app.router.add_get("/api/estado", panel.estado)
    app.router.add_post("/api/ciclo", panel.ciclo)
    app.router.add_post("/api/ajustes", panel.guardar_ajustes)
    app.router.add_post("/api/probar/avisos", panel.probar_avisos)
    app.router.add_post("/api/probar/ebay", panel.probar_ebay_ruta)
    app.router.add_post("/api/monitor/alternar", panel.alternar)
    app.router.add_post("/api/monitor/eliminar", panel.eliminar)
    app.router.add_post("/api/monitor/agregar", panel.agregar)
    app.router.add_post("/api/vigilado/olvidar", panel.olvidar)
    app.router.add_get("/api/cartas/sugerencias", panel.sugerencias)
    rutas.registrar_cortos(app)
    return app
