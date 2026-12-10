"""Prueba end-to-end sin salir a internet.

Levanta un servidor local que imita /products.json de Shopify y comprueba:
  1. primer ciclo: se aprende el estado, no se alerta de lo que ya estaba;
  2. cambio a disponible: se dispara un restock;
  3. segundo ciclo idéntico: no se repite la alerta (cooldown);
  4. baja de precio por encima del umbral: se dispara price_drop;
  5. filtros de keywords/exclude/max_price.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
# Scryfall también apunta al servidor de prueba: nada sale a internet
os.environ.setdefault("SCRYFALL_API", "http://127.0.0.1:8899/cards/search")
os.environ.setdefault("GAMECENTER95_URL", "http://127.0.0.1:8899/gc95")
os.environ.setdefault("SCRYFALL_BASE", "http://127.0.0.1:8899")

import aiohttp
from aiohttp import web
from yarl import URL

from flipwatch import adapters
from flipwatch.engine import Engine
from flipwatch.models import Event
from flipwatch.fetch import Fetcher
from flipwatch.notifiers import ConsoleNotifier
from flipwatch.state import Store

STATE = {"available": False, "price": "1499.00"}
CARD_PRICES = {"Sol Ring": "1.50", "Demonic Tutor": "22.00", "Sign in Blood": "0.35"}


def products_payload() -> dict:
    return {"products": [
        {
            "title": "Pokémon TCG Elite Trainer Box", "handle": "etb",
            "images": [{"src": "https://example.test/etb.png"}],
            "variants": [{"id": 111, "title": "Default Title",
                          "available": STATE["available"], "price": STATE["price"], "sku": "ETB-1"}],
        },
        {
            "title": "Playmat genérico", "handle": "playmat", "images": [],
            "variants": [{"id": 222, "title": "Default Title",
                          "available": True, "price": "399.00", "sku": "PM-1"}],
        },
        {
            "title": "Pokémon TCG proxy custom", "handle": "proxy", "images": [],
            "variants": [{"id": 333, "title": "Default Title",
                          "available": True, "price": "99.00", "sku": "PX-1"}],
        },
        {
            "title": "Pokémon TCG Booster Box carísima", "handle": "caro", "images": [],
            "variants": [{"id": 444, "title": "Default Title",
                          "available": True, "price": "99999.00", "sku": "BB-1"}],
        },
    ]}


NTFY_INBOX: list[dict] = []
EBAY_LISTINGS: list[dict] = [
    {
        "itemId": "v1|111|0", "title": "Demonic Tutor Revised MP",
        "price": {"value": "19.99", "currency": "USD"},
        "shippingOptions": [{"shippingCost": {"value": "4.00"}}],
        "seller": {"username": "starcitygames"}, "condition": "Used",
        "itemWebUrl": "https://ebay.test/111",
        "image": {"imageUrl": "https://i.ebayimg.com/images/g/abc/s-l225.jpg"},
        "additionalImages": [{"imageUrl": "https://i.ebayimg.com/images/g/def/s-l225.jpg"}],
    },
]
EBAY_CALLS: list[str] = []
TOKEN_CALLS: list[int] = []


async def handle_ebay_token(request: web.Request) -> web.Response:
    TOKEN_CALLS.append(1)
    if "Authorization" not in request.headers:
        return web.json_response({"error": "unauthorized"}, status=401)
    return web.json_response({"access_token": "TOK-123", "expires_in": 7200})


async def handle_ebay_search(request: web.Request) -> web.Response:
    if request.headers.get("Authorization") != "Bearer TOK-123":
        return web.json_response({"errors": []}, status=401)
    EBAY_CALLS.append(str(request.query.get("filter", "")))
    return web.json_response({"total": len(EBAY_LISTINGS), "itemSummaries": EBAY_LISTINGS})


async def handle_ntfy(request: web.Request) -> web.Response:
    NTFY_INBOX.append(await request.json())
    return web.json_response({"id": "abc"})


async def handle_products(_request: web.Request) -> web.Response:
    return web.json_response(products_payload())


async def handle_scryfall(request: web.Request) -> web.Response:
    """Imita /cards/search de Scryfall: varias impresiones, la barata primero."""
    q = request.query.get("q", "")
    name = q.split('"')[1] if '"' in q else q
    if name not in CARD_PRICES:
        return web.json_response({"object": "error", "data": []}, status=404)
    cheap = CARD_PRICES[name]
    return web.json_response({"data": [
        {"name": name, "prices": {"usd": None}, "scryfall_uri": f"https://scryfall.test/{name}"},
        {"name": name, "prices": {"usd": cheap}, "scryfall_uri": f"https://scryfall.test/{name}"},
        {"name": name, "prices": {"usd": str(float(cheap) * 3)}, "scryfall_uri": ""},
    ]})


# ---- imitación de 95 Game Center: los mismos archivos "var x = {...};" que sirve la tienda ----
GC95_SKUS = {
    "C14_260": {"C14_260_MT_EN_false": {"quan": "0", "price": "2.49"},
                "C14_260_NM_EN_false": {"quan": "4", "price": "2.45"},
                "C14_260_HP_EN_false": {"quan": "-1", "price": "1.40"}},
    "pgo_27": {"pgo_27_NM_EN_RH": {"quan": "1", "price": "1.95"}},
    "ALL_54": {"ALL_54_NM_EN_false": {"quan": "1", "price": "79.95"}},
}
GC95_CAMBIOS: dict = {}
GC95_PETICIONES: list[tuple[str, str]] = []


def _gc95_carta(marcador: str, nombre: str, edicion: str, numero: str) -> str:
    return (f'"{marcador}":{{"card_name":"{nombre}","set_name":"{edicion}","marker":"{marcador}",'
            f'"card_num":"{numero}","color":{{"code":"C","val":0,"prod":"C"}},"reprints":[]}}')


# respuestas reales de la tienda (Fierce Guardianship y Ketria Triome), ver tests/fixtures/95gamecenter
FIX95 = Path(__file__).parent / "fixtures" / "95gamecenter"
FIX95_CATALOGO = json.loads((FIX95 / "catalogo_extracto.json").read_text(encoding="utf-8"))
FIX95_SKU = (FIX95 / "sku_master_extracto.js").read_text(encoding="utf-8")
FIX95_SKU = FIX95_SKU[FIX95_SKU.index("{") + 1:FIX95_SKU.rindex("}")]          # el interior del objeto
FIX95_DETALLES = {f.stem.removeprefix("kiosk_detail_"): f.read_text(encoding="utf-8")
                  for f in FIX95.glob("kiosk_detail_*.html")}


def _fix95_cambios() -> dict:
    t = (FIX95 / "kiosk_changes_extracto.html").read_text(encoding="utf-8")
    return json.JSONDecoder().raw_decode(t, t.index("{", t.index("kiosk_changes")))[0]


GC95_CAMBIOS.update(_fix95_cambios())       # la venta real de esa mañana


GC95_ARCHIVOS = {
    "card_index": 'var card_index = ["set-master-9","cards-c-9","cards-p-9","cards-f-9"];load_check();',
    "sku_index": 'var sku_index = ["sku-master-9","inv-master-9","old-master-4"];process_index(sku_index);',
    "set-master-9": "var set_master = " + json.dumps({
        "C14": {"set_name": "Commander 2014", "set_supertype": "MTG", "set_code": "C14"},
        "C16": {"set_name": "Commander 2016", "set_supertype": "MTG", "set_code": "C16"},
        "pgo": {"set_name": "PokÃ©mon GO", "set_supertype": "PKM", "set_code": "pgo"},
        "ALL": {"set_name": "Alliances", "set_supertype": "MTG", "set_code": "ALL"},
        **{c: {"set_name": e[0], "set_supertype": e[1], "set_code": e[2]}
           for c, e in FIX95_CATALOGO["ediciones"].items()},
    }) + ";card_compile();",
    "cards-f-9": "card_master_f = {" + ",".join(
        _gc95_carta(*fila) for fila in FIX95_CATALOGO["cartas"]) + "};",
    "cards-c-9": "card_master_c = {" + ",".join([
        _gc95_carta("C14_260", "Sol Ring", "Commander 2014", "270"),
        _gc95_carta("C16_274", "Sol Ring", "Commander 2016", "272"),
        _gc95_carta("C14_1", "Solemn Simulacrum", "Commander 2014", "1"),
    ]) + "};load_check('cards-c-9','done');",
    "cards-p-9": "card_master_p = {" + ",".join([
        _gc95_carta("pgo_27", "Pikachu", "PokÃ©mon GO", "27"),
        _gc95_carta("ALL_54", "Force of Will", "Alliances", "28"),
        _gc95_carta("C14_300", "Fili and Kili, Joyous", "Commander 2014", "300"),
    ]) + "};",
}

# ---- imitación de Scryfall: /cards/collection, /cards/named?fuzzy y autocompletado ----
SCRYFALL_NOMBRES = ["Sol Ring", "Force of Will", "Fíli and Kíli, Joyous", "Path to Exile",
                    "Fierce Guardianship", "Ketria Triome",
                    "Delver of Secrets // Insectile Aberration", "Sword of Light and Shadow"]
SCRYFALL_LLAMADAS: list[int] = []


def _sf_buscar(nombre: str):
    from flipwatch.adapters.base import normalizar
    for n in SCRYFALL_NOMBRES:
        if normalizar(nombre) in (normalizar(n), normalizar(n.split(" // ")[0])):
            return n
    return None


async def handle_sf_coleccion(request: web.Request) -> web.Response:
    ids = (await request.json())["identifiers"]
    SCRYFALL_LLAMADAS.append(len(ids))
    data, faltan = [], []
    for i in ids:
        n = _sf_buscar(i["name"])
        (data.append({"name": n}) if n else faltan.append(i))
    return web.json_response({"data": data, "not_found": faltan})


async def handle_sf_difusa(request: web.Request) -> web.Response:
    q = request.query.get("fuzzy", "").lower()
    if q == "sol rign":
        return web.json_response({"name": "Sol Ring"})
    return web.json_response({"object": "error"}, status=404)


async def handle_gc95_json(request: web.Request) -> web.Response:
    nombre = request.match_info["nombre"]
    GC95_PETICIONES.append((nombre, request.headers.get("User-Agent", "")))
    if not request.headers.get("User-Agent", "").startswith("Mozilla/5.0"):
        return web.Response(status=403, text="Forbidden")        # como el balanceador de la tienda
    if nombre == "sku-master-9":
        # lo inventado para las pruebas, más las entradas reales copiadas tal cual
        propio = json.dumps(GC95_SKUS, separators=(",", ":"))
        return web.Response(text="var sku_master = " + propio[:-1] + "," + FIX95_SKU + "};load_check();",
                            content_type="application/javascript")
    if nombre not in GC95_ARCHIVOS:
        return web.Response(status=404)
    return web.Response(text=GC95_ARCHIVOS[nombre], content_type="application/javascript")


async def handle_gc95_kiosko(_request: web.Request) -> web.Response:
    GC95_PETICIONES.append(("app.php", ""))
    resp = web.Response(text="<html>95 Online Shop</html>", content_type="text/html")
    resp.set_cookie("PHPSESSID", "sesion-de-prueba")
    return resp


GC95_FICHAS: list[str] = []
#: marcadores cuya ficha responde 500, para probar qué pasa cuando la tienda falla
GC95_FICHAS_FALLAN: set[str] = set()


async def handle_gc95_detalle(request: web.Request) -> web.Response:
    """La ficha de una impresión. Las reales salen de los fixtures; las inventadas se
    arman con el inventario de prueba y su precio de lista como precio de venta."""
    if "PHPSESSID" not in request.cookies:
        return web.Response(text="<script type='text/javascript'>\n\tredirect();\n</script>",
                            content_type="text/html")
    marcador = (await request.post()).get("marker", "")
    GC95_FICHAS.append(marcador)
    if marcador in GC95_FICHAS_FALLAN:
        return web.Response(status=500, text="error")
    if marcador in FIX95_DETALLES:
        return web.Response(text=FIX95_DETALLES[marcador], content_type="text/html")
    skus = {k: dict(v) for k, v in GC95_SKUS.get(marcador, {}).items()}
    for k, v in GC95_CAMBIOS.get(marcador, {}).items():
        skus.setdefault(k, {}).update(v)
    items = {k: {"sku": k, "price": float(v["price"]), "quan": v["quan"]}
             for k, v in skus.items() if int(float(v["quan"])) > 0}
    cuerpo = json.dumps(items) if items else "null"
    return web.Response(text=f"<script type='text/javascript'>kyosk_item_js = {cuerpo};current_stock_proc();</script>",
                        content_type="text/html")


async def handle_gc95_cambios(request: web.Request) -> web.Response:
    if "PHPSESSID" not in request.cookies:
        return web.Response(text="<script type='text/javascript'>\n\tredirect();\n</script>",
                            content_type="text/html")
    return web.Response(text="<script type='text/javascript'>\n\tkiosk_changes = "
                        + json.dumps(GC95_CAMBIOS) + ";process_kiosk_changes();</script>",
                        content_type="text/html")


async def handle_robots(_request: web.Request) -> web.Response:
    return web.Response(text="User-agent: *\nDisallow: /admin\n", content_type="text/plain")


async def main() -> int:
    app = web.Application()
    app.router.add_get("/products.json", handle_products)
    app.router.add_get("/cards/search", handle_scryfall)
    app.router.add_get("/robots.txt", handle_robots)
    app.router.add_post("/", handle_ntfy)
    app.router.add_post("/identity/v1/oauth2/token", handle_ebay_token)
    app.router.add_get("/buy/browse/v1/item_summary/search", handle_ebay_search)
    app.router.add_get("/gc95/jsons/{nombre}.js", handle_gc95_json)
    app.router.add_get("/gc95/app.php", handle_gc95_kiosko)
    app.router.add_post("/gc95/php/kiosk_changes.php", handle_gc95_cambios)
    app.router.add_post("/gc95/php/kiosk_detail.php", handle_gc95_detalle)
    app.router.add_post("/cards/collection", handle_sf_coleccion)
    app.router.add_get("/cards/named", handle_sf_difusa)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 8899)
    await site.start()

    tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    store = Store(tmp.name)
    config = {
        "defaults": {"cooldown": 900, "price_drop_pct": 10},
        "targets": [{
            "name": "tienda de prueba", "type": "shopify",
            "url": "http://127.0.0.1:8899", "retailer": "Prueba", "market": "MX",
            "currency": "MXN", "keywords": ["pokémon", "pokemon"],
            "exclude": ["proxy"], "max_price": 5000,
        }],
    }

    failures = []

    def check(label: str, condition: bool, detalle: str = "") -> None:
        print(("  ✅ " if condition else "  ❌ ") + label + (f"  ({detalle})" if detalle and not condition else ""))
        if not condition:
            failures.append(label)

    async with Fetcher(min_host_interval=0.0) as fetcher:
        engine = Engine(config, fetcher, store, [ConsoleNotifier({}, fetcher)])

        print("\n1) Primer ciclo (aprende el estado inicial)")
        events = await engine.run_once()
        check("no alerta de lo preexistente", len(events) == 0)
        check("filtros dejan pasar solo el ETB (fuera: playmat, proxy, booster carísima)",
              store.stats()["ofertas_rastreadas"] == 1)

        print("\n2) El ETB cambia a disponible")
        STATE["available"] = True
        events = await engine.run_once()
        check("se dispara exactamente 1 restock", len(events) == 1 and events[0].kind == "restock")

        print("\n3) Mismo estado otra vez (cooldown)")
        events = await engine.run_once()
        check("no se repite la alerta", len(events) == 0)

        print("\n4) Baja de precio del 20%")
        STATE["price"] = "1199.00"
        events = await engine.run_once()
        check("se dispara price_drop", len(events) == 1 and events[0].kind == "price_drop")
        if events:
            check("el delta se calcula bien", "-20.0%" in events[0].delta_str)

        print("\n5) Baja de precio insignificante (2%)")
        STATE["price"] = "1175.00"
        events = await engine.run_once()
        check("se ignora por debajo del umbral", len(events) == 0)

        print("\n6) robots.txt")
        allowed = await fetcher._allowed("http://127.0.0.1:8899/products.json")
        blocked = await fetcher._allowed("http://127.0.0.1:8899/admin/secreto")
        check("permite lo permitido y bloquea /admin", allowed and not blocked)

        # ---------------- historial y mejor precio ----------------
        print("\n7) Historial de precios y detección de 'mejor precio'")
        key = "hist:test"
        import time as _t
        from flipwatch.models import Offer as _O
        for i, price in enumerate([1000.0, 950.0, 1100.0, 980.0, 1050.0]):
            store.conn.execute(
                "INSERT INTO price_history (key, price, ts) VALUES (?,?,?)",
                (key, price, _t.time() - (10 - i) * 86400),
            )
        store.conn.execute(
            "INSERT INTO offer_state (key, in_stock, price, first_seen, updated) VALUES (?,?,?,?,?)",
            (key, 1, 1050.0, _t.time() - 10 * 86400, _t.time()),
        )
        store.conn.commit()
        ev = store.diff(_O(key=key, title="Producto con historial", url="", retailer="Prueba",
                           market="MX", in_stock=True, price=900.0, currency="MXN"), "historial")
        check("precio bajo el mínimo histórico dispara best_price",
              ev is not None and ev.kind == "best_price")
        check("score = 100 cuando es el más barato visto", ev is not None and ev.score == 100)
        ev2 = store.diff(_O(key=key, title="Producto con historial", url="", retailer="Prueba",
                            market="MX", in_stock=True, price=1200.0, currency="MXN"), "historial")
        check("un precio alto no dispara best_price", ev2 is None)

        # ---------------- decklist contra presupuesto ----------------
        print("\n8) Decklist de MTG contra tope de presupuesto")
        deck_cfg = {
            "defaults": {"cooldown": 0},
            "targets": [{
                "name": "mazo de prueba", "type": "scryfall_deck",
                "cards": ["1 Sol Ring", "1 Demonic Tutor", "2x Sign in Blood", "35 Swamp"],
                "budget": 30.0, "ignore_basics": True, "market": "US",
                "card_targets": {"Demonic Tutor": 15.0},
            }],
        }
        deck_engine = Engine(deck_cfg, fetcher, store, [ConsoleNotifier({}, fetcher)])
        adapter_offers = await adapters.build(
            deck_cfg["targets"][0]["type"], deck_cfg["targets"][0], fetcher
        ).poll()
        by_key = {o.key: o for o in adapter_offers}
        total = by_key["deck:mazo de prueba"]
        check("ignora tierras básicas (3 cartas, no 38)", "3 cartas" in total.title)
        check("suma con cantidades: 1.50 + 22.00 + 2×0.35 = 24.20", total.price == 24.20)
        check("marca el mazo dentro del tope de 30 USD", total.in_stock is True)
        check("toma la impresión más barata e ignora precios nulos",
              by_key["scryfall:sol ring"].price == 1.50)
        check("carta por encima de su precio objetivo queda fuera de objetivo",
              by_key["scryfall:demonic tutor"].in_stock is False)

        events = await deck_engine.run_once()
        check("primer ciclo del mazo no genera ruido", len(events) == 0)
        CARD_PRICES["Demonic Tutor"] = "12.00"      # baja: entra al objetivo
        events = await deck_engine.run_once()
        kinds = {(e.offer.key, e.kind) for e in events}
        check("la carta que llega a su precio objetivo alerta",
              ("scryfall:demonic tutor", "restock") in kinds)
        check("la etiqueta se renombra a 'LLEGÓ A TU PRECIO'",
              any("TU PRECIO" in e.headline for e in events
                  if e.offer.key == "scryfall:demonic tutor"))

        # ---------------- ntfy ----------------
        print("\n9) Notificador ntfy")
        from flipwatch.notifiers import NtfyNotifier
        n = NtfyNotifier({"topic": "mis-alertas", "server": f"http://127.0.0.1:8899"}, fetcher)
        await n.send(Event("best_price", total, "mazo de prueba", score=97))
        check("ntfy arma y envía el payload", NTFY_INBOX and NTFY_INBOX[-1]["topic"] == "mis-alertas")
        if NTFY_INBOX:
            check("prioridad alta y botón para abrir el enlace",
                  NTFY_INBOX[-1]["priority"] == 4 and "Más barato que el 97%" in NTFY_INBOX[-1]["message"])

        # ---------------- eBay ----------------
        print("\n10) Monitor de eBay por vendedor")
        ebay_cfg = {
            "defaults": {"cooldown": 0, "alert_on_new": True},
            "targets": [{
                "name": "SCG · singles baratos", "type": "ebay",
                "api_host": "http://127.0.0.1:8899",
                "client_id": "id", "client_secret": "secret",
                "query": "demonic tutor", "sellers": ["starcitygames"],
                "max_price": 40, "conditions": ["used"], "buying_options": ["fixed_price"],
                "include_shipping": True, "market": "US",
            }],
        }
        ebay_engine = Engine(ebay_cfg, fetcher, store, [ConsoleNotifier({}, fetcher)])
        events = await ebay_engine.run_once()
        check("un listado nuevo genera alerta", len(events) == 1 and events[0].kind == "new_listing")
        if events:
            check("suma el envío al precio (19.99 + 4.00)", events[0].offer.price == 23.99)
            check("etiqueta y vendedor en la alerta",
                  "LISTADO NUEVO" in events[0].headline and "starcitygames" in events[0].offer.retailer)
            check("guarda la foto del listado y sus fotos extra",
                  events[0].offer.image.endswith("/abc/s-l225.jpg")
                  and len(events[0].offer.extra["images"]) == 1)
            fila = store.conn.execute("SELECT image FROM offer_state WHERE key=?",
                                      (events[0].offer.key,)).fetchone()
            check("la foto queda en la base para el panel", fila and fila["image"].endswith("s-l225.jpg"))
            await n.send(events[0])
            check("ntfy adjunta la foto en grande",
                  NTFY_INBOX[-1].get("attach") == "https://i.ebayimg.com/images/g/abc/s-l1600.jpg")
        flt = EBAY_CALLS[-1] if EBAY_CALLS else ""
        check("filtro de vendedor bien formado", "sellers:{starcitygames}" in flt)
        check("filtro de precio y condición bien formados",
              "price:[..40]" in flt and "conditionIds:{3000}" in flt)

        events = await ebay_engine.run_once()
        check("el mismo listado no vuelve a alertar", len(events) == 0)
        check("el token se reutiliza entre ciclos", len(TOKEN_CALLS) == 1)

        EBAY_LISTINGS.append({
            "itemId": "v1|222|0", "title": "Demonic Tutor Revised DAMAGED",
            "price": {"value": "12.00", "currency": "USD"},
            "shippingOptions": [{"shippingCost": {"value": "0.00"}}],
            "seller": {"username": "starcitygames"}, "condition": "Used",
            "itemWebUrl": "https://ebay.test/222",
        })
        events = await ebay_engine.run_once()
        check("un listado nuevo posterior sí alerta",
              len(events) == 1 and events[0].offer.key == "ebay:v1|222|0")

        # ---------------- subastas ----------------
        print("\n11) Tracker de subastas")
        import datetime as _dt
        termina = _dt.datetime.now(_dt.timezone.utc) + _dt.timedelta(minutes=8)
        EBAY_LISTINGS.clear()
        EBAY_LISTINGS.append({
            "itemId": "v1|999|0",
            "title": "MTG Sword of Light and Shadow Darksteel NM",
            "price": {"value": "120.00", "currency": "USD"},
            "currentBidPrice": {"value": "45.00", "currency": "USD"},
            "shippingOptions": [{"shippingCost": {"value": "5.00"}}],
            "buyingOptions": ["AUCTION"], "bidCount": 7,
            "itemEndDate": termina.isoformat().replace("+00:00", "Z"),
            "seller": {"username": "cardguy"}, "itemWebUrl": "https://ebay.test/999",
        })
        EBAY_LISTINGS.append({
            "itemId": "v1|998|0",
            "title": "Sword of Light and Shadow PROXY custom",
            "price": {"value": "3.00", "currency": "USD"},
            "buyingOptions": ["AUCTION"], "itemEndDate": termina.isoformat().replace("+00:00", "Z"),
            "seller": {"username": "otro"}, "itemWebUrl": "https://ebay.test/998",
        })
        sub_cfg = {
            "defaults": {"cooldown": 0, "alert_on_new": True, "ending_soon_minutes": 10},
            "targets": [{
                "name": "Subastas · Sword of Light and Shadow", "type": "ebay",
                "api_host": "http://127.0.0.1:8899",
                "client_id": "id", "client_secret": "secret",
                "card_name": "Sword of Light and Shadow",
                "auctions": True, "max_price": 200, "include_shipping": True, "market": "US",
                "exclude": ["proxy"],
            }],
        }
        sub_engine = Engine(sub_cfg, fetcher, store, [ConsoleNotifier({}, fetcher)])
        eventos = await sub_engine.run_once()
        check("filtra el proxy y deja solo la subasta real", len(eventos) == 1)
        if eventos:
            e = eventos[0]
            check("avisa que termina pronto, no como listado nuevo", e.kind == "ending_soon")
            check("usa la puja actual + envío (45 + 5), no el Buy It Now", e.offer.price == 50.00)
            check("muestra el tiempo restante", "termina en" in e.restante)
            check("guarda el número de pujas", e.offer.extra["bids"] == 7)
        check("pide solo subastas a la API", "buyingOptions:{AUCTION}" in (EBAY_CALLS[-1] or ""))

        eventos = await sub_engine.run_once()
        check("no repite el aviso de 'termina pronto'", len(eventos) == 0)

        EBAY_LISTINGS[0]["currentBidPrice"]["value"] = "62.00"
        eventos = await sub_engine.run_once()
        check("una puja nueva genera aviso de puja, no de baja de precio",
              len(eventos) == 1 and eventos[0].kind == "bid_up")

        # la subasta termina y eBay la sigue devolviendo un rato
        ya = _dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(minutes=1)
        EBAY_LISTINGS[0]["itemEndDate"] = ya.isoformat().replace("+00:00", "Z")
        EBAY_LISTINGS[0]["currentBidPrice"]["value"] = "70.00"
        eventos = await sub_engine.run_once()
        check("una subasta terminada no genera avisos", len(eventos) == 0)
        check("y sale sola de la lista", "ebay:v1|999|0" not in {r["key"] for r in store.tracked()})
        check("su aviso sigue en la base unos días", store.already_alerted("ebay:v1|999|0", "bid_up"))
        store.conn.execute("UPDATE offer_state SET ends_at=? WHERE key=?",
                           (_t.time() - 8 * 86400, "ebay:v1|999|0"))
        store.conn.commit()
        check("a los 7 días se borra del todo",
              store.purgar_subastas() == 1 and not store.already_alerted("ebay:v1|999|0", "bid_up"))

        # ---------------- 95 Game Center ----------------
        print("\n12) 95 Game Center: inventario real por edición y condición")
        from flipwatch.adapters import gamecenter95
        gamecenter95.INVENTARIO_TTL = 0          # cada ciclo de la prueba vuelve a consultar
        cache95 = os.path.join(tempfile.mkdtemp(), "cache95.json.gz")
        gc_cfg = {
            # como la config que crea el panel: alert_on_new en defaults es para eBay
            "defaults": {"cooldown": 0, "alert_on_new": True},
            "targets": [{
                "name": "95GC · Sol Ring", "type": "gamecenter95", "card_name": "sol ring",
                "conditions": ["NM", "SP"], "cache_file": cache95,
            }],
        }
        gc_engine = Engine(gc_cfg, fetcher, store, [ConsoleNotifier({}, fetcher)])
        eventos = await gc_engine.run_once()
        check("la primera pasada solo aprende", len(eventos) == 0 and not gc_engine.last_error)
        filas = {r["key"]: r for r in store.tracked() if r["target"] == "95GC · Sol Ring"}
        check("una oferta por SKU filtrada por condición (fuera el HP)",
              set(filas) == {"95gc:C14_260_MT_EN_false", "95gc:C14_260_NM_EN_false"})
        sp = filas.get("95gc:C14_260_NM_EN_false")
        check("la condición se muestra como en la tienda (NM interno = SP) con su existencia",
              sp is not None and sp["title"] == "Sol Ring · Commander 2014 #270 · SP · 4 disp."
              and sp["in_stock"] == 1 and sp["price"] == 2.45)
        check("lo agotado también se guarda, para avisar cuando vuelva",
              filas.get("95gc:C14_260_MT_EN_false") is not None
              and filas["95gc:C14_260_MT_EN_false"]["in_stock"] == 0)
        uas = {ua for nombre, ua in GC95_PETICIONES if nombre != "app.php"}
        check("se identifica como FlipWatch con el prefijo que exige la tienda",
              uas and all(ua.startswith("Mozilla/5.0 (compatible; ") and "FlipWatch" in ua for ua in uas))
        check("abre el kiosko para obtener la sesión de los cambios",
              [n for n, _ in GC95_PETICIONES].count("app.php") == 1)

        GC95_CAMBIOS["C14_260"] = {"C14_260_MT_EN_false": {"quan": "2", "price": "2.49"}}
        eventos = await gc_engine.run_once()
        check("un cambio de inventario de 0 a 2 dispara restock",
              len(eventos) == 1 and eventos[0].kind == "restock"
              and eventos[0].offer.key == "95gc:C14_260_MT_EN_false"
              and "· NM · 2 disp." in eventos[0].offer.title)

        GC95_CAMBIOS["C16_274"] = {"C16_274_NM_EN_false": {"quan": "1", "price": "2.45"}}
        eventos = await gc_engine.run_once()
        check("una impresión que la tienda nunca tuvo avisa al llegar",
              len(eventos) == 1 and eventos[0].kind == "new_listing"
              and eventos[0].offer.key == "95gc:C16_274_NM_EN_false"
              and "NUEVO EN INVENTARIO" in eventos[0].headline)

        gc_cfg["targets"] = [
            {"name": "95GC · C16", "type": "gamecenter95", "card_name": "Sol Ring",
             "sets": ["c16"], "cache_file": cache95},
            {"name": "95GC · Pikachu", "type": "gamecenter95", "card_name": "Pikachu",
             "game": "pokemon", "cache_file": cache95},
            {"name": "95GC · errata", "type": "gamecenter95", "card_name": "Sol Rnig",
             "cache_file": cache95},
        ]
        eventos = await gc_engine.run_once()
        check("un monitor nuevo no avisa de lo que ya había", len(eventos) == 0)
        c16 = [r for r in store.tracked() if r["target"] == "95GC · C16"]
        check("filtra por código de edición", [r["key"] for r in c16] == ["95gc:C16_274_NM_EN_false"])
        pika = store.conn.execute("SELECT title FROM offer_state WHERE key=?",
                                  ("95gc:pgo_27_NM_EN_RH",)).fetchone()
        check("otros juegos, reverse holo y acentos reparados",
              pika is not None and pika["title"] == "Pikachu · Pokémon GO #27 · SP · Reverse Holo · 1 disp.")
        check("un nombre que no existe se ve como error del monitor",
              "no aparece en el catálogo" in gc_engine.last_error.get("95GC · errata", ""))

        antes = len(GC95_PETICIONES)
        otra = gamecenter95._Tienda()
        await otra.catalogo(fetcher, cache95)
        check("el catálogo se reutiliza desde disco sin volver a bajarlo",
              len(GC95_PETICIONES) == antes and "sol ring" in "".join(otra.por_nombre))

        print("   · casos reales: Fierce Guardianship y Ketria Triome (fixtures)")

        async def en_stock(target: dict) -> list[tuple]:
            ofertas = await adapters.build("gamecenter95", {"cache_file": cache95, **target}, fetcher).poll()
            return sorted((o.extra["set"], o.extra["number"], o.extra["condition"], o.price, o.extra["quantity"])
                          for o in ofertas if o.in_stock)

        fierce = await en_stock({"name": "fg", "card_name": "Fierce Guardianship"})
        check("Fierce Guardianship: precio de venta de la ficha, no el de lista (57.95, no 64.95)",
              fierce == [("Avatar The Last Airbender Eternal", "307", "SP", 65.95, 3),
                         ("Commander 2020", "35", "SP", 57.95, 1)])
        ketria = await en_stock({"name": "kt", "card_name": "Ketria Triome"})
        check("Ketria Triome: 16.95 (no 18.95) y también The List #IKO-250",
              ketria == [("Ikoria Lair of Behemoths", "250", "SP", 16.95, 12),
                         ("The List", "IKO-250", "SP", 16.95, 2)])
        agotadas = [o for o in await adapters.build("gamecenter95", {"name": "kt2", "card_name": "Ketria Triome",
                                                                     "cache_file": cache95}, fetcher).poll()
                    if not o.in_stock]
        check("lo agotado no lleva el precio de lista como si fuera de venta",
              agotadas and all(o.price is None for o in agotadas))
        check("solo se piden fichas de impresiones con stock",
              {m for m in GC95_FICHAS if m in FIX95_DETALLES} == {"C20_101", "TLE_307", "IKO_133", "pLIST_1114"})
        con_guiones = (FIX95 / "kiosko_ficha_con_guiones_TLE_307.html").read_text(encoding="utf-8")
        check("las filas '---' de la ficha se ignoran",
              gamecenter95.leer_detalle(con_guiones) == {"TLE_307_NM_EN_false": (3, 65.95)})
        con_envio = [o for o in await adapters.build("gamecenter95", {
            "name": "kt3", "card_name": "Ketria Triome", "shipping": 4.5, "cache_file": cache95}, fetcher).poll()
            if o.in_stock]
        check("un envío configurado va aparte y no se suma al precio",
              con_envio and all(o.price == 16.95 and o.extra["shipping"] == 4.5
                                and o.extra["shipping_included"] is False for o in con_envio))
        # la migración: precios de lista guardados antes de este cambio no deben verse como "baja"
        viejo = tempfile.NamedTemporaryFile(suffix=".db", delete=False).name
        s_viejo = Store(viejo)
        s_viejo.conn.execute("INSERT INTO offer_state (key, in_stock, price, first_seen, updated)"
                             " VALUES ('95gc:IKO_133_NM_EN_false', 1, 18.95, 0, 0)")
        s_viejo.conn.execute("DELETE FROM migraciones")
        s_viejo.conn.commit()
        s_viejo.close()
        s_viejo = Store(viejo)
        from flipwatch.models import Offer as _Of
        ev = s_viejo.diff(_Of(key="95gc:IKO_133_NM_EN_false", title="Ketria", url="", retailer="95",
                              market="US", in_stock=True, price=16.95), "kt")
        check("al actualizar, el cambio de lista a venta no avisa una baja falsa", ev is None)
        s_viejo.close()

        print("   · precios de venta frescos y fichas que fallan")
        from flipwatch import wishlist
        tienda = gamecenter95._TIENDA
        kt_ad = adapters.build("gamecenter95", {"name": "kt4", "card_name": "Ketria Triome",
                                                "cache_file": cache95}, fetcher)
        await kt_ad.poll()
        check("con todo al día no hay datos viejos", kt_ad.datos_de is None)
        # la tienda cambia el precio de venta sin tocar sku-master: la firma es la misma
        firma, _, items = tienda.detalles["IKO_133"]
        tienda.detalles["IKO_133"] = (firma, time.time() - gamecenter95.DETALLE_TTL - 1, items)
        antes = len(GC95_FICHAS)
        await kt_ad.poll()
        check("pasado DETALLE_TTL se vuelve a pedir la ficha aunque el inventario no cambie",
              "IKO_133" in GC95_FICHAS[antes:])
        check("DETALLE_TTL es menor que el intervalo de revisión de la lista",
              gamecenter95.DETALLE_TTL < wishlist.INTERVALO_MIN * 60)
        GC95_FICHAS_FALLAN.add("IKO_133")
        try:
            leida = time.time() - 600
            firma, _, items = tienda.detalles["IKO_133"]
            tienda.detalles["IKO_133"] = (firma, leida, items)
            ofs = [o for o in await kt_ad.poll() if o.in_stock]
            check("si la ficha falla, se usa la anterior y se dice de cuándo es",
                  kt_ad.datos_de == leida and any(o.price == 16.95 for o in ofs))
            tienda.detalles["IKO_133"] = (firma, time.time() - gamecenter95.DETALLE_RESPALDO_MAX - 1, items)
            try:
                await kt_ad.poll()
                check("una ficha demasiado vieja no se reutiliza: la carta da error", False)
            except RuntimeError:
                check("una ficha demasiado vieja no se reutiliza: la carta da error", True)
        finally:
            GC95_FICHAS_FALLAN.discard("IKO_133")
            tienda.detalles.pop("IKO_133", None)

        from flipwatch.web import construir_target
        t95 = construir_target({"tipo": "gamecenter95", "busca": "Sol Ring", "juego": "mtg",
                                "ediciones": "Commander 2014, C16", "condiciones": "nm, sp"})
        check("el panel arma el monitor de 95 Game Center",
              t95["type"] == "gamecenter95" and t95["sets"] == ["Commander 2014", "C16"]
              and t95["conditions"] == ["NM", "SP"] and t95["interval"] == 600)

        # ---------------- wishlists de amigos ----------------
        print("\n13) Wishlists: links por persona, pedido del grupo e importación")
        from flipwatch.cli import CONFIG_MINIMA
        from flipwatch.web import create_app
        from flipwatch.wishlist import Revisor, Wishlists, leer_lista
        import base64
        carpeta_wl = Path(tempfile.mkdtemp())
        (carpeta_wl / "config.yaml").write_text(CONFIG_MINIMA, encoding="utf-8")
        wl = Wishlists(store.conn)
        revisor = Revisor(wl, fetcher, pausa=0)
        wl_app = create_app(str(carpeta_wl / "config.yaml"), str(carpeta_wl / ".env"), store,
                            Engine({}, fetcher, store, []), clave="clave-admin", revisor=revisor)
        wl_runner = web.AppRunner(wl_app)
        await wl_runner.setup()
        await web.TCPSite(wl_runner, "127.0.0.1", 8897).start()
        wb = "http://127.0.0.1:8897"
        admin = {"Authorization": "Basic " + base64.b64encode(b"yo:clave-admin").decode()}

        async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as s:   # el servidor es una IP
            async def pide(metodo: str, ruta: str, datos=None, headers=None):
                async with s.request(metodo, wb + ruta, json=datos, headers=headers or {}) as r:
                    try:
                        cuerpo = await r.json(content_type=None)
                    except Exception:
                        cuerpo = await r.text()
                    return r.status, cuerpo

            st, _ = await pide("POST", "/api/amigos/crear", {"nombre": "Ana"})
            check("sin contraseña no se pueden crear amigos", st == 401)
            _, d = await pide("POST", "/api/amigos/crear", {"nombre": "Ana"}, admin)
            ana = next(p for p in d["personas"] if p["nombre"] == "Ana")
            _, d = await pide("POST", "/api/amigos/crear", {"nombre": "Beto"}, admin)
            beto = next(p for p in d["personas"] if p["nombre"] == "Beto")
            yo = next(p for p in d["personas"] if p["es_admin"])
            check("cada amigo recibe un token largo y distinto",
                  len(ana["token"]) >= 40 and ana["token"] != beto["token"] != yo["token"])
            A, B = f"/a/{ana['token']}", f"/a/{beto['token']}"

            st, html = await pide("GET", A)
            check("el link abre la página del amigo sin contraseña", st == 200 and "Mi lista" in html)
            for ruta in ("/admin", "/api/estado", "/api/amigos"):
                st, _ = await pide("GET", ruta)
                check(f"el panel de admin sigue cerrado: {ruta}", st == 401)
            st, html = await pide("GET", "/admin", None, admin)
            check("con contraseña, el panel está en /admin", st == 200 and "Amigos" in html)
            st, _ = await pide("POST", A + "/api/deseos", {"juego": "mtg", "carta": "Sol Ring"},
                               {"Sec-Fetch-Site": "cross-site"})
            check("otra página no puede escribir en una wishlist", st == 403)

            st, d = await pide("POST", A + "/api/deseos",
                               {"juego": "mtg", "carta": "sol rign", "condiciones": ["SP"]})
            check("corrige el nombre con Scryfall al agregar", st == 200 and d["carta"] == "Sol Ring")
            ana_sol = d["id"]
            await pide("POST", B + "/api/deseos", {"juego": "mtg", "carta": "Sol Ring", "cantidad": 5})
            _, d = await pide("POST", B + "/api/deseos", {"juego": "mtg", "carta": "Force of Will",
                                                           "precio_max": 100})
            beto_fow = d["id"]
            check("dos personas con la misma carta hacen una sola búsqueda",
                  len(revisor.cola) == 2 and revisor.progreso.total == 2)
            await revisor.vaciar()

            st, d = await pide("GET", A + "/api/estado")
            fila = d["lista"][0] if d["lista"] else {}
            check("la lista de Ana muestra solo lo suyo", [f["carta"] for f in d["lista"]] == ["Sol Ring"])
            copia = (fila.get("opciones") or [{}])[0]
            check("con edición, número, condición, precio, existencia e imagen",
                  copia.get("edicion") == "Commander 2014" and copia.get("numero") == "270"
                  and copia.get("condicion") == "SP" and copia.get("precio") == 2.45
                  and copia.get("cantidad") == 4 and "scryfall" in (copia.get("imagen") or ""))
            check("lo disponible no entra solo al pedido: todos empiezan fuera",
                  d["pedido"]["total"] == 0 and d["pedido"]["copias"] == 0 and fila["pedidas"] == []
                  and all(not g["cartas"] for g in d["pedido"]["personas"]))
            check("el pedido del grupo no trae comparación ni la lista de otros",
                  "filas" not in d["pedido"] and all("comparacion" not in r for g in d["pedido"]["personas"] for r in g["cartas"]))

            print("   · pedido del grupo por confirmación")
            sku_sol = copia["sku"]
            beto_sol = next(f["id"] for f in (await pide("GET", B + "/api/estado"))[1]["lista"] if f["carta"] == "Sol Ring")
            st, d = await pide("POST", A + "/api/pedido", {"deseo": ana_sol, "sku": sku_sol, "cantidad": 2})
            check("Ana agrega al pedido la copia exacta y la cantidad", st == 200)
            st, d = await pide("POST", B + "/api/pedido", {"deseo": beto_sol, "sku": sku_sol, "cantidad": 5})
            check("no se puede pedir más de lo que hay de esa copia",
                  st == 400 and "Solo hay 4" in d["error"], str(d))
            st, _ = await pide("POST", A + "/api/pedido", {"deseo": beto_sol, "sku": sku_sol, "cantidad": 1})
            check("nadie agrega cartas de la lista de otro", st == 404)
            st, _ = await pide("POST", A + "/api/pedido", {"deseo": ana_sol, "sku": "NO_EXISTE", "cantidad": 1})
            check("una copia que la tienda no tiene no se puede pedir", st == 400)
            await pide("POST", B + "/api/pedido", {"deseo": beto_sol, "sku": sku_sol, "cantidad": 3})
            _, d = await pide("GET", A + "/api/estado")
            grupo = {g["nombre"]: g for g in d["pedido"]["personas"]}
            r_ana = grupo["Ana"]["cartas"][0]
            check("subtotales por persona, total y número de cartas del grupo",
                  grupo["Ana"]["subtotal"] == 4.9 and grupo["Beto"]["subtotal"] == 7.35
                  and d["pedido"]["total"] == 12.25 and d["pedido"]["copias"] == 5)
            check("cada renglón: nombre, edición y número, condición, cantidad y precio",
                  (r_ana["carta"], r_ana["edicion"], r_ana["codigo"], r_ana["numero"], r_ana["condicion"],
                   r_ana["cantidad"], r_ana["precio"]) == ("Sol Ring", "Commander 2014", "C14", "270", "SP", 2, 2.45))
            check("si dos piden la misma copia y no alcanza, hay conflicto con aviso",
                  r_ana.get("conflicto") == {"piden": 5, "hay": 4, "con": ["Beto"]}
                  and any(a["tipo"] == "conflicto" for a in r_ana["avisos"]) and d["pedido"]["conflictos"] == 1)
            check("en el pedido, cada quien ve primero su sección", d["pedido"]["personas"][0]["nombre"] == "Ana")
            mia = d["lista"][0]
            check("en 'Mi lista' la carta dice qué copia y cuánto hay en el pedido",
                  [(x["sku"], x["cantidad"]) for x in mia["pedidas"]] == [(sku_sol, 2)])
            _, d = await pide("GET", B + "/api/estado")
            check("Beto también ve primero lo suyo", d["pedido"]["personas"][0]["nombre"] == "Beto")
            rid_beto = d["pedido"]["personas"][0]["cartas"][0]["id"]
            st, _ = await pide("POST", A + f"/api/pedido/{rid_beto}/quitar", {})
            check("nadie quita del pedido lo de otro", st == 404)
            st, _ = await pide("POST", B + f"/api/pedido/{rid_beto}/quitar", {})
            _, d = await pide("GET", A + "/api/estado")
            grupo = {g["nombre"]: g for g in d["pedido"]["personas"]}
            check("'Quitar del pedido' lo saca y el conflicto desaparece",
                  st == 200 and not grupo["Beto"]["cartas"] and not grupo["Ana"]["cartas"][0].get("conflicto")
                  and d["pedido"]["conflictos"] == 0)
            await pide("POST", A + "/api/pedido", {"deseo": ana_sol, "sku": sku_sol, "cantidad": 1})
            _, d = await pide("GET", A + "/api/estado")
            check("volver a agregar la misma copia cambia la cantidad, no duplica",
                  [(r["cantidad"]) for r in d["lista"][0]["pedidas"]] == [1])
            await pide("POST", A + "/api/pedido", {"deseo": ana_sol, "sku": sku_sol, "cantidad": 2})

            st, _ = await pide("POST", A + f"/api/deseos/{beto_fow}", {"cantidad": 3})
            check("Ana no puede editar la lista de Beto", st == 404)
            st, _ = await pide("POST", A + f"/api/deseos/{beto_fow}/borrar", {})
            check("Ana no puede borrar cartas de Beto", st == 404)
            _, d = await pide("GET", B + "/api/estado")
            check("la lista de Beto sigue intacta",
                  sorted((f["carta"], f["cantidad"]) for f in d["lista"]) == [("Force of Will", 1), ("Sol Ring", 5)])
            st, _ = await pide("POST", A + f"/api/deseos/{ana_sol}", {"cantidad": 2, "condiciones": ["SP", "NM"]})
            check("pero sí la suya", st == 200 and wl.deseo(ana_sol, ana["id"])["cantidad"] == 2)

            falso = "/a/" + "x" * 43
            for metodo, ruta in (("GET", falso), ("GET", falso + "/api/estado"),
                                 ("POST", falso + "/api/deseos"), ("GET", "/a/corto/api/estado")):
                st, _ = await pide(metodo, ruta, {} if metodo == "POST" else None)
                check(f"un token inválido no entra: {metodo} {ruta[:12]}…", st == 404)

            print("   · links cortos con el nombre")
            check("el panel da a cada amigo su link corto", (ana["corto"], beto["corto"]) == ("Ana", "Beto"))
            for ruta in ("/Ana", "/ana", "/ANA"):
                async with s.get(wb + ruta, allow_redirects=False) as r:
                    check(f"{ruta} abre la página de Ana ahí mismo, sin contraseña ni redirigir",
                          r.status == 200 and "Mi lista" in await r.text())
            _, d = await pide("GET", "/ana/api/estado")
            check("y su página lee los datos de Ana desde /ana/api/…", d["yo"]["nombre"] == "Ana")
            st, _ = await pide("POST", "/Beto/api/deseos", {"juego": "mtg", "carta": "Sol Ring"},
                               {"Sec-Fetch-Site": "cross-site"})
            check("otra página tampoco puede escribir por el link corto", st == 403)
            for ruta in ("/Nadie", "/salud", "/api"):
                st, _ = await pide("GET", ruta)
                check(f"un nombre que no existe o una ruta de la app no es link: {ruta}",
                      st == (200 if ruta == "/salud" else 404))
            st, html = await pide("GET", "/")
            check("la página principal es el login de amigos, sin contraseña de admin",
                  st == 200 and "Crear cuenta" in html)
            _, d = await pide("POST", "/api/amigos/crear", {"nombre": "José Luis"}, admin)
            jl = next(p for p in d["personas"] if p["nombre"] == "José Luis")
            _, d = await pide("GET", "/joseluis/api/estado")
            check("acentos y espacios se quitan: /JoseLuis",
                  jl["corto"] == "JoseLuis" and d["yo"]["nombre"] == "José Luis")
            _, d = await pide("POST", "/api/amigos/crear", {"nombre": "jose luis"}, admin)
            dos = [p for p in d["personas"] if p["nombre"].lower().replace("é", "e") == "jose luis"]
            st, _ = await pide("GET", "/JoseLuis")
            check("si dos se llaman igual, ninguno tiene link corto y se usa el largo",
                  all(p["corto"] is None for p in dos) and st == 404)
            for p in dos:
                wl.conn.execute("DELETE FROM wl_personas WHERE id=?", (p["id"],))
            wl.conn.commit()

            print("   · cuentas con usuario y contraseña")
            galletas = s.cookie_jar
            st, d = await pide("POST", "/registro", {"usuario": "Carla", "clave": "corta"})
            check("contraseña de menos de 6 no se acepta", st == 400)
            st, d = await pide("POST", "/registro", {"usuario": "ana", "clave": "secreta1"})
            check("no se puede registrar un usuario que ya es link de otro", st == 400 and "ocupado" in d["error"])
            st, d = await pide("POST", "/registro", {"usuario": "admin", "clave": "secreta1"})
            check("ni uno que choca con una ruta de la app", st == 400)
            st, _ = await pide("POST", "/registro", {"usuario": "Carla", "clave": "secreta1"},
                               {"Sec-Fetch-Site": "cross-site"})
            check("otra página no puede registrar cuentas", st == 403)

            st, d = await pide("POST", "/registro", {"usuario": "Carla", "clave": "secreta1"})
            check("los primeros registros entran sin aprobación y quedan con sesión",
                  st == 200 and d.get("ir") == "/Carla" and any(c.key == "karton_sesion" for c in galletas))
            fila = wl.por_corto("carla")
            check("la contraseña se guarda con hash, nunca tal cual",
                  fila["clave_hash"].startswith("scrypt$") and "secreta1" not in fila["clave_hash"])
            _, d = await pide("GET", "/carla/api/estado")
            check("con la sesión del dispositivo ve su página sin volver a entrar",
                  d["yo"]["nombre"] == "Carla" and d["yo"]["usuario"] == "Carla")
            async with s.get(wb + "/", allow_redirects=False) as r:
                check("y la página principal la manda directo a su link",
                      r.status == 302 and r.headers["Location"] == "/Carla")
            await pide("POST", "/salir", {})
            galletas.clear()
            async with s.get(wb + "/Carla", allow_redirects=False) as r:
                check("sin sesión, el link con su nombre pide iniciar sesión",
                      r.status == 302 and r.headers["Location"] == "/?u=Carla")
            st, _ = await pide("GET", "/Carla/api/estado")
            check("y sus datos tampoco se ven", st == 401)
            st, _ = await pide("POST", "/entrar", {"usuario": "CARLA", "clave": "mala-clave"})
            check("contraseña equivocada no entra", st == 401)
            st, d = await pide("POST", "/entrar", {"usuario": "CARLA", "clave": "secreta1", "recordar": True})
            recordada = next((c for c in galletas if c.key == "karton_sesion"), None)
            check("al entrar recordando el dispositivo, la sesión dura un año",
                  st == 200 and d["ir"] == "/Carla" and recordada is not None and recordada["max-age"] == str(365 * 24 * 3600))
            _, d = await pide("GET", "/Carla/api/estado")
            st2, _ = await pide("GET", "/Ana/api/estado")
            check("con sesión entra, y el link de alguien sin cuenta sigue abierto", d["yo"]["nombre"] == "Carla" and st2 == 200)
            galletas.clear()
            await pide("POST", "/entrar", {"usuario": "carla", "clave": "secreta1", "recordar": False})
            corta = next((c for c in galletas if c.key == "karton_sesion"), None)
            check("sin recordar, la sesión se va al cerrar el navegador", corta is not None and not corta["max-age"])
            galletas.clear()
            check("en la base solo queda el hash de la sesión",
                  all(len(t) == 64 for (t,) in wl.conn.execute("SELECT token_hash FROM wl_sesiones")))

            wl.fijar("registros_libres", 10)
            st, _ = await pide("POST", "/registro", {"usuario": "Dani", "clave": "secreta1"})
            st2, d = await pide("POST", "/entrar", {"usuario": "dani", "clave": "secreta1"})
            check("del registro 11 en adelante quedan pendientes de aprobación",
                  st == 200 and st2 == 403 and "aprobación" in d["error"])
            _, d = await pide("GET", "/api/amigos", None, admin)
            dani = next(p for p in d["personas"] if p["pendiente"])
            st, _ = await pide("POST", "/api/amigos/aprobar", {"id": dani["id"]})
            check("aprobar pide la contraseña de admin", st == 401)
            await pide("POST", "/api/amigos/aprobar", {"id": dani["id"]}, admin)
            st, d = await pide("POST", "/entrar", {"usuario": "Dani", "clave": "secreta1"})
            check("aprobada, entra y va a su link", st == 200 and d["ir"] == "/Dani")
            galletas.clear()
            await pide("POST", "/registro", {"usuario": "Spam", "clave": "secreta1"})
            _, d = await pide("GET", "/api/amigos", None, admin)
            spam = next(p for p in d["personas"] if p["pendiente"])
            await pide("POST", "/api/amigos/rechazar", {"id": spam["id"]}, admin)
            check("rechazar borra la cuenta pendiente", wl.persona(spam["id"]) is None)
            await pide("POST", "/api/amigos/rechazar", {"id": dani["id"]}, admin)
            check("pero no a alguien ya aprobado", wl.persona(dani["id"]) is not None)

            st, d = await pide("POST", "/Beto/api/cuenta", {"usuario": "BetoR", "clave": "secreta2"})
            _, d2 = await pide("GET", "/BetoR/api/estado")
            check("desde su link, un amigo crea su usuario, queda como su link y con sesión",
                  st == 200 and d["ir"] == "/BetoR" and d2["yo"]["usuario"] == "BetoR")
            galletas.clear()
            st, _ = await pide("GET", "/Beto/api/estado")
            st2, d = await pide("POST", "/entrar", {"usuario": "betor", "clave": "secreta2"})
            check("el link viejo por nombre deja de servir y entra con su usuario",
                  st == 404 and st2 == 200 and d["ir"] == "/BetoR")
            st, _ = await pide("GET", B + "/api/estado")
            check("el link largo sigue sirviendo", st == 200)
            galletas.clear()
            for p in (fila["id"], dani["id"]):
                wl.conn.execute("DELETE FROM wl_personas WHERE id=?", (p,))
            wl.conn.execute("UPDATE wl_personas SET usuario=NULL, clave_hash=NULL WHERE id=?", (beto["id"],))
            wl.conn.execute("DELETE FROM wl_sesiones")
            wl.conn.commit()

            _, d = await pide("POST", "/api/amigos/token", {"id": beto["id"]}, admin)
            st_viejo, _ = await pide("GET", B + "/api/estado")
            st_nuevo, _ = await pide("GET", f"/a/{d['token']}/api/estado")
            check("al regenerar el token, el link viejo deja de servir", st_viejo == 404 and st_nuevo == 200)
            B = f"/a/{d['token']}"
            await pide("POST", "/api/amigos/activo", {"id": beto["id"], "activo": False}, admin)
            st, _ = await pide("GET", B + "/api/estado")
            _, d = await pide("GET", A + "/api/estado")
            check("un amigo desactivado no entra y sale del pedido",
                  st == 404 and sorted(p["nombre"] for p in d["pedido"]["personas"]) == ["Ana", "Yo"])
            await pide("POST", "/api/amigos/activo", {"id": beto["id"], "activo": True}, admin)
            st, _ = await pide("POST", "/api/amigos/activo", {"id": yo["id"], "activo": False}, admin)
            check("tu propia lista no se puede desactivar", st == 400)

            print("   · importación")
            lineas, ignoradas = leer_lista(
                "Commander\n1 Thorin *CMDR*\n\nDeck\n1x Path to Exile\n1 Sol Ring (C14) 270 *F*\n"
                "2 Delver of Secrets / Insectile Aberration\nSideboard (1)\nSB: 1 Force of Will\n// nota")
            check("el lector entiende cantidades, ediciones, marcas y encabezados",
                  [(ln.cantidad, ln.nombre, ln.edicion) for ln in lineas] == [
                      (1, "Thorin", ""), (1, "Path to Exile", ""), (1, "Sol Ring", "C14"),
                      (2, "Delver of Secrets // Insectile Aberration", ""), (1, "Force of Will", "")]
                  and ignoradas == 4)
            SCRYFALL_LLAMADAS.clear()
            texto = "Deck\n1 Fili and Kili, Joyous\n1 Sol Ring (C14) 270\n1 Carta Que No Existe\n" + \
                "\n".join("1 Path to Exile" for _ in range(80))
            st, d = await pide("POST", A + "/api/importar/previa", {"texto": texto, "juego": "mtg"})
            estados = [(ln["nombre"], ln["estado"]) for ln in d.get("lineas", [])][:3]
            check("la vista previa valida nombres y marca lo no reconocido",
                  estados == [("Fíli and Kíli, Joyous", "ok"), ("Sol Ring", "ok"),
                              ("Carta Que No Existe", "no_reconocida")])
            check("consulta Scryfall de 75 en 75", SCRYFALL_LLAMADAS == [75, 8])
            items = [{"nombre": "Fíli and Kíli, Joyous", "cantidad": 1},
                     {"nombre": "Sol Ring", "cantidad": 1, "edicion": "C14"}]
            st, d = await pide("POST", A + "/api/importar/guardar",
                               {"items": items, "modo": "reemplazar", "juego": "mtg",
                                "condiciones": ["SP"], "precio_max": "3"})
            check("el lote se guarda con las opciones de todo el lote",
                  st == 200 and d["a_revisar"] == 1 and all(
                      x["condiciones"] == ["SP"] and x["precio_max"] == 3 for x in wl.deseos(ana["id"])))
            check("la edición de la línea queda como filtro",
                  [x["ediciones"] for x in wl.deseos(ana["id"])] == [[], ["C14"]])
            check("la búsqueda nueva entra a la cola con su avance",
                  d["progreso"]["total"] >= 1 and revisor.progreso.a_dict()["activo"])
            await revisor.vaciar()
            _, d = await pide("GET", A + "/api/exportar")
            check("exporta solo lo disponible, en el mismo formato", d["texto"] == "1 Sol Ring (C14) 270")
            fili = next(f for f in (await pide("GET", A + "/api/estado"))[1]["lista"] if f["carta"].startswith("F"))
            check("la búsqueda en la tienda ignora acentos (Fíli vs Fili)", fili["estado"] in ("sin_stock", "completa"))

            print("   · lo nuevo desde la última visita")
            wl.conn.execute("UPDATE wl_personas SET visita=? WHERE id=?", (1.0, ana["id"]))
            wl.conn.commit()
            await pide("GET", A)                      # visita: la anterior queda como referencia
            GC95_CAMBIOS["C14_260"]["C14_260_LP_EN_false"] = {"quan": "3", "price": "1.95"}
            wl.conn.execute("UPDATE wl_deseos SET condiciones='[]' WHERE persona_id=?", (ana["id"],))
            wl.conn.commit()
            revisor.encolar_todo()
            await revisor.vaciar()
            _, d = await pide("GET", A + "/api/estado")
            sol = next(f for f in d["lista"] if f["carta"] == "Sol Ring")
            check("lo que apareció después de la visita anterior sale como nuevo",
                  sol["copias"][0]["condicion"] == "LP" and sol["copias"][0]["nuevo"])
            print("   · estados con los casos reales")
            await pide("POST", A + "/api/deseos", {"juego": "mtg", "carta": "Fierce Guardianship",
                                                   "precio_max": 55})
            await pide("POST", A + "/api/deseos", {"juego": "mtg", "carta": "Ketria Triome"})
            await revisor.vaciar()
            _, d = await pide("GET", A + "/api/estado")
            por = {f["carta"]: f for f in d["lista"]}
            fg, kt = por["Fierce Guardianship"], por["Ketria Triome"]
            check("Fierce Guardianship con tope 55: 'arriba de tu precio', no 'sin stock'",
                  fg["estado"] == "arriba_precio" and fg["mas_barata"] == 57.95 and fg["exceso"] == 2.95
                  and not fg["copias"])
            check("y enseña todas sus opciones de menor a mayor precio",
                  [(o["numero"], o["precio"], o["dentro"]) for o in fg["opciones"]]
                  == [("35", 57.95, False), ("307", 65.95, False)])
            check("Ketria Triome: disponible con sus dos impresiones, la de The List incluida",
                  kt["estado"] == "completa"
                  and [(o["edicion"], o["numero"], o["precio"], o["cantidad"]) for o in kt["opciones"]]
                  == [("Ikoria Lair of Behemoths", "250", 16.95, 12), ("The List", "IKO-250", 16.95, 2)])
            ana_pedido = next(p for p in d["pedido"]["personas"] if p["nombre"] == "Ana")
            check("reemplazar la lista saca del pedido lo de la lista vieja, y lo nuevo no entra solo",
                  ana_pedido["cartas"] == [])
            fili = por["Fíli and Kíli, Joyous"]
            check("sin ninguna copia con existencia: 'sin stock'",
                  fili["estado"] == "sin_stock" and not fili["opciones"] and fili["exceso"] is None)

            print("   · avisos dentro del pedido")
            ana_sol = por["Sol Ring"]["id"]
            await pide("POST", A + "/api/pedido", {"deseo": ana_sol, "sku": sku_sol, "cantidad": 2})
            kt_iko = next(o for o in kt["opciones"] if o["edicion"] == "Ikoria Lair of Behemoths")
            kt_list = next(o for o in kt["opciones"] if o["edicion"] == "The List")
            await pide("POST", A + "/api/pedido", {"deseo": kt["id"], "sku": kt_iko["sku"], "cantidad": 1})
            await pide("POST", A + "/api/pedido", {"deseo": kt["id"], "sku": kt_list["sku"], "cantidad": 2})
            st, _ = await pide("POST", A + "/api/pedido", {"deseo": fg["id"], "sku": fg["opciones"][0]["sku"], "cantidad": 1})
            check("una copia arriba de tu tope también se puede agregar si la eliges", st == 200)
            # en la tienda: la copia de The List se agota, Sol Ring baja a 1 y sube de precio
            busq = wl.busquedas()
            kt_b = busq["mtg|ketria triome"]
            wl.guardar_busqueda("mtg|ketria triome", "mtg", "Ketria Triome",
                                [o for o in kt_b["ofertas"] if o["sku"] != kt_list["sku"]], None)
            sol_b = busq["mtg|sol ring"]
            wl.guardar_busqueda("mtg|sol ring", "mtg", "Sol Ring",
                                [{**o, "cantidad": 1, "precio": 2.95} if o["sku"] == sku_sol else o
                                 for o in sol_b["ofertas"]], None)
            _, d = await pide("GET", A + "/api/estado")
            ana_pedido = next(g for g in d["pedido"]["personas"] if g["nombre"] == "Ana")
            por_sku = {r["sku"]: r for r in ana_pedido["cartas"]}
            agotada, sol_r = por_sku.get(kt_list["sku"]), por_sku.get(sku_sol)
            check("una carta agotada sigue en el pedido, marcada, y no suma al subtotal",
                  agotada is not None and agotada["agotada"] and agotada["avisos"][0]["tipo"] == "agotada"
                  and ana_pedido["subtotal"] == round(2.95 * 2 + 16.95 + 57.95, 2), str(ana_pedido["subtotal"]))
            check("si baja el stock y cambia el precio, sigue en el pedido con los dos avisos",
                  sol_r is not None and sol_r["cantidad"] == 2 and sol_r["precio"] == 2.95
                  and {a["tipo"] for a in sol_r["avisos"]} == {"stock", "precio"}
                  and "Solo quedan 1 (pediste 2)" in sol_r["avisos"][0]["texto"])
            mias = {f["carta"]: f for f in d["lista"]}
            check("el dueño ve los avisos en 'Mi lista'",
                  any(r["agotada"] for r in mias["Ketria Triome"]["pedidas"])
                  and mias["Sol Ring"]["pedidas"][0]["avisos"])
            check("y el grupo cuenta los avisos", d["pedido"]["avisos"] == 2)

            print("   · copiar y marcar como comprado (solo admin)")
            await pide("POST", B + "/api/pedido", {"deseo": beto_fow, "sku": "ALL_54_NM_EN_false", "cantidad": 1})
            st, _ = await pide("GET", A + "/api/pedido/texto")
            st2, _ = await pide("POST", A + "/api/pedido/comprado", {})
            check("un amigo no puede copiar ni marcar el pedido como comprado", st == 403 and st2 == 403)
            Y = "/a/" + yo["token"]
            _, d = await pide("GET", Y + "/api/estado")
            check("el admin es admin en su vista", d["yo"]["es_admin"] and d["compras"] == [])
            st, d = await pide("GET", Y + "/api/pedido/texto")
            texto = d.get("texto", "")
            print("      " + texto.replace("\n", "\n      "))
            check("'Copiar pedido': texto plano por persona con cantidad, nombre, edición, número, condición y precio",
                  st == 200 and texto.startswith("Pedido del grupo · 7 cartas · $")
                  and "\nAna (6 cartas · $" in texto and "\nBeto (1 carta · $79.95)" in texto
                  and "2 Sol Ring · Commander 2014 (C14) #270 · SP · $2.95 c/u  [solo quedan 1]" in texto
                  and "1 Ketria Triome · Ikoria Lair of Behemoths (IKO) #250 · SP · $16.95" in texto
                  and "[AGOTADA]" in texto and "1 Force of Will · Alliances (ALL) #28 · " in texto, texto)
            st, _ = await pide("GET", "/api/amigos/pedido-tienda")
            check("sin la contraseña del panel no se puede exportar el pedido para la tienda", st == 401)
            st, d = await pide("GET", "/api/amigos/pedido-tienda", headers=admin)
            tt = d.get("texto", "")
            print("      " + tt.replace("\n", "\n      "))
            check("'Exportar para la tienda': todo junto, sin nombres ni avisos, con set, número, condición y total",
                  st == 200 and tt.startswith("Lista de cartas (")
                  and "Ana" not in tt and "Beto" not in tt and "[" not in tt
                  and "1 × Ketria Triome · Ikoria Lair of Behemoths (IKO) #250 · SP · $16.95" in tt
                  and "Total: " in tt and tt.endswith(f"· ${d['total']:.2f} USD"), tt)
            check("deja fuera lo agotado y no pide más de lo que hay",
                  d["agotadas"] >= 1 and d["recortadas"] >= 1
                  and "1 × Sol Ring · Commander 2014 (C14) #270 · SP · $2.95" in tt
                  and d["total"] == round(2.95 * 1 + 16.95 + 57.95 + 79.95, 2), str(d))
            filas = d["csv"].strip().split("\r\n")
            check("el CSV trae encabezados, una fila por carta y el total",
                  filas[0].startswith("Cantidad,Carta,Set,Código,Número,Condición")
                  and len(filas) == tt.count(" × ") + 2 and filas[-1].endswith(f"{d['total']:.2f}"), d["csv"])
            from flipwatch.wishlist import lista_tienda
            ren = lambda n: {"sku": "S1", "carta": "Sol Ring", "edicion": "Commander 2014", "codigo": "C14",  # noqa: E731
                             "numero": "270", "condicion": "SP", "precio": 2.95, "hay": 5, "cantidad": n, "agotada": False}
            junta = lista_tienda({"personas": [{"cartas": [ren(2)]}, {"cartas": [ren(1)]}]})
            check("la misma copia pedida por dos amigos sale en una sola línea",
                  len(junta["lineas"]) == 1 and junta["lineas"][0]["cantidad"] == 3
                  and junta["total"] == 8.85 and junta["recortadas"] == 0, str(junta))
            antes_kt = wl.deseo(kt["id"], ana["id"])["cantidad"]
            st, d = await pide("POST", Y + "/api/pedido/comprado", {})
            compra = d.get("compra", {})
            check("'Marcar como comprado' guarda el total sin lo agotado",
                  st == 200 and compra["total"] == round(2.95 * 2 + 16.95 + 57.95 + 79.95, 2) and compra["copias"] == 5,
                  str(compra))
            _, d = await pide("GET", Y + "/api/estado")
            check("y vacía el pedido", d["pedido"]["copias"] == 0 and all(not g["cartas"] for g in d["pedido"]["personas"]))
            check("quita de cada wishlist lo comprado",
                  wl.deseo(ana_sol, ana["id"]) is None and wl.deseo(beto_fow, beto["id"]) is None
                  and wl.deseo(fg["id"], ana["id"]) is None)
            check("lo agotado no se cuenta: Ketria Triome (quería 1, llegó 1 de IKO) sale; Sol Ring de Beto queda",
                  antes_kt == 1 and wl.deseo(kt["id"], ana["id"]) is None
                  and wl.deseo(beto_sol, beto["id"])["cantidad"] == 5)
            check("historial simple: fecha, cartas por persona y total",
                  len(d["compras"]) == 1 and d["compras"][0]["total"] == compra["total"]
                  and [g["nombre"] for g in d["compras"][0]["personas"]] == ["Ana", "Beto"]
                  and d["compras"][0]["fecha"] > 0)
            _, d = await pide("GET", A + "/api/estado")
            check("los amigos no reciben el historial", "compras" not in d)
            st, d = await pide("POST", Y + "/api/pedido/comprado", {})
            check("con el pedido vacío no hay nada que marcar", st == 400)

            _, d = await pide("GET", "/api/amigos", headers=admin)
            check("el panel de admin ve amigos, intervalo y total",
                  d["intervalo_min"] == 45 and len(d["personas"]) == 3 and d["total"] == 0 and "avisos" in d)
            st, _ = await pide("POST", "/api/amigos/intervalo", {"minutos": 90}, admin)
            check("el intervalo se puede cambiar", st == 200 and wl.intervalo_min == 90)

            # ---------------- subastas de cada amigo ----------------
            print("\n13b) Subastas: alertas de eBay de cada amigo")
            os.environ.update(EBAY_CLIENT_ID="id", EBAY_CLIENT_SECRET="secret",
                              EBAY_API_HOST="http://127.0.0.1:8899", NTFY_SERVER="http://127.0.0.1:8899")
            st, d = await pide("GET", A + "/api/subastas")
            check("el amigo ve su sección de subastas", st == 200 and d["ebay_listo"] and d["alertas"] == [])
            st, _ = await pide("POST", A + "/api/avisos", {"tema": "tema con espacios"})
            check("un tema de ntfy inválido se rechaza", st == 400)
            await pide("POST", A + "/api/avisos", {"tema": "ana-avisos"})
            st, d = await pide("POST", A + "/api/subastas", {"carta": "sword of light and shadow", "precio_max": 200,
                                                             "aviso_min": 10, "excluir": "proxy"})
            check("crea la alerta con el nombre canónico", st == 200 and d.get("carta") == "Sword of Light and Shadow")
            ana_alerta = d.get("id")
            await pide("POST", B + "/api/subastas", {"carta": "Sword of Light and Shadow", "precio_max": 200})
            motor = wl_app["panel"].engine
            cierre = _dt.datetime.now(_dt.timezone.utc) + _dt.timedelta(minutes=40)
            EBAY_LISTINGS[:] = [{
                "itemId": "v1|777|0", "title": "MTG Sword of Light and Shadow Darksteel LP",
                "price": {"value": "90.00", "currency": "USD"},
                "currentBidPrice": {"value": "30.00", "currency": "USD"},
                "shippingOptions": [{"shippingCost": {"value": "4.00"}}],
                "buyingOptions": ["AUCTION"], "bidCount": 7,
                "itemEndDate": cierre.isoformat().replace("+00:00", "Z"),
                "seller": {"username": "cardguy"}, "itemWebUrl": "https://ebay.test/777",
                "image": {"imageUrl": "https://i.ebayimg.com/images/g/zz/s-l225.jpg"},
            }]
            check("cada alerta es un monitor más del motor",
                  len([t for t in motor.targets if t["name"].startswith("amigo:")]) == 2)
            antes = len(NTFY_INBOX)
            eventos = await motor.run_once()
            check("dos amigos con la misma subasta reciben cada uno su aviso",
                  len(eventos) == 2 and len({e.offer.key for e in eventos}) == 2)
            check("el aviso va solo al ntfy de quien puso su tema",
                  [m["topic"] for m in NTFY_INBOX[antes:]] == ["ana-avisos"])
            _, d = await pide("GET", A + "/api/subastas")
            res = (d["alertas"][0]["resultados"] if d["alertas"] else [])
            check("Ana ve la subasta con puja, cierre y vendedor",
                  len(res) == 1 and res[0]["pujas"] == 7 and res[0]["termina"] and res[0]["vendedor"] == "cardguy")
            _, d = await pide("GET", "/api/estado", headers=admin)
            check("las subastas de amigos no se mezclan con el panel",
                  not any(v["clave"].startswith("amigo") for v in d["vigilado"])
                  and not any(a["clave"].startswith("amigo") for a in d["alertas"]))
            st, _ = await pide("POST", B + f"/api/subastas/{ana_alerta}/borrar", {})
            check("nadie puede borrar la alerta de otro", st == 404)
            st, _ = await pide("POST", A + "/api/avisos/probar", {})
            check("el aviso de prueba llega a su tema", st == 200 and NTFY_INBOX[-1]["topic"] == "ana-avisos")
            for _ in range(4):
                await pide("POST", A + "/api/subastas", {"carta": "Sol Ring"})
            st, _ = await pide("POST", A + "/api/subastas", {"carta": "Sol Ring"})
            check("hay un tope de alertas por persona", st == 400)
            await pide("POST", A + f"/api/subastas/{ana_alerta}/borrar", {})
            quedan = store.conn.execute("SELECT COUNT(*) FROM offer_state WHERE key LIKE ?",
                                        (f"amigo{ana['id']}-{ana_alerta}|%",)).fetchone()[0]
            check("borrar la alerta borra sus resultados", quedan == 0)
            _, d = await pide("GET", "/api/amigos", headers=admin)
            check("el admin ve cuántas alertas tiene cada quien",
                  {p["nombre"]: p["subastas"] for p in d["personas"]}.get("Ana") == 4)
            for k in ("EBAY_CLIENT_ID", "EBAY_CLIENT_SECRET", "EBAY_API_HOST", "NTFY_SERVER"):
                os.environ.pop(k, None)

            print("\n13c) Reiniciar las listas de todos")
            await pide("POST", A + "/api/deseos", {"juego": "mtg", "carta": "Sol Ring"})
            await pide("POST", B + "/api/deseos", {"juego": "mtg", "carta": "Sol Ring"})
            wl.conn.execute("INSERT INTO wl_pedido (persona_id, deseo_id, sku, cantidad, precio, copia, creado)"
                            " SELECT persona_id, id, 'sku-x', 2, 1.0, '{}', 0 FROM wl_deseos LIMIT 1")
            wl.conn.commit()
            st, _ = await pide("POST", "/api/amigos/reiniciar", {"confirmar": "BORRAR"})
            check("sin contraseña no se reinician las listas", st == 401)
            st, _ = await pide("POST", "/api/amigos/reiniciar", {"confirmar": "si"}, admin)
            check("sin escribir BORRAR no se reinicia nada", st == 400
                  and wl.conn.execute("SELECT COUNT(*) FROM wl_deseos").fetchone()[0] > 0)
            n_compras = len(wl.compras())
            st, d = await pide("POST", "/api/amigos/reiniciar", {"confirmar": "borrar"}, admin)
            check("reiniciar vacía las listas y el pedido de todos",
                  st == 200 and d["borradas"]["cartas"] >= 2 and d["borradas"]["pedido"] == 2
                  and wl.conn.execute("SELECT COUNT(*) FROM wl_deseos").fetchone()[0] == 0
                  and wl.conn.execute("SELECT COUNT(*) FROM wl_pedido").fetchone()[0] == 0)
            check("reiniciar deja amigos, subastas e historial",
                  len(d["personas"]) == 3 and {p["nombre"]: p["subastas"] for p in d["personas"]}.get("Ana") == 4
                  and len(wl.compras()) == n_compras)
            st, html = await pide("GET", "/admin", None, admin)
            check("el panel tiene el botón para reiniciar", "am-reiniciar" in html)
        await wl_runner.cleanup()

        print("   · de cuándo son los datos de 95 GC que se ven")
        import sqlite3
        cx = sqlite3.connect(":memory:")
        cx.row_factory = sqlite3.Row
        cx.executescript("CREATE TABLE wl_busquedas (clave TEXT PRIMARY KEY, juego TEXT NOT NULL,"
                         " carta TEXT NOT NULL, ofertas TEXT NOT NULL DEFAULT '[]', revisado REAL, error TEXT);"
                         "INSERT INTO wl_busquedas VALUES ('mtg|a','mtg','A','[]',100,NULL);"
                         "INSERT INTO wl_busquedas VALUES ('mtg|b','mtg','B','[]',200,'falló');")
        wl2 = Wishlists(cx)
        b = wl2.busquedas()
        check("migración: lo guardado sin error queda actualizado cuando se revisó; con error, sin fecha",
              b["mtg|a"]["actualizado"] == 100 and b["mtg|b"]["actualizado"] is None)
        oferta = {"sku": "X_1_MT_EN_false", "carta": "Top", "edicion": "E", "codigo": "E", "numero": "1",
                  "condicion": "NM", "foil": False, "idioma": "EN", "cantidad": 3, "precio": 9.95, "imagen": None}
        wl2.guardar_busqueda("mtg|top", "mtg", "Top", [oferta], None)
        bien = wl2.busquedas()["mtg|top"]
        check("una revisión que sale bien marca los datos como de ahora",
              bien["error"] is None and bien["actualizado"] == bien["revisado"])
        wl2.guardar_busqueda("mtg|top", "mtg", "Top", [], "95 Game Center no respondió")
        caida = wl2.busquedas()["mtg|top"]
        check("si la revisión falla, se conservan las ofertas con su fecha original",
              caida["ofertas"] and caida["error"] and caida["actualizado"] == bien["actualizado"]
              and caida["revisado"] >= bien["revisado"])
        wl2.guardar_busqueda("mtg|top", "mtg", "Top", [oferta], "algunos precios viejos", datos_de=50.0)
        check("con fichas reutilizadas, la fecha es la de la ficha más vieja",
              wl2.busquedas()["mtg|top"]["actualizado"] == 50.0)
        p_id = wl2.crear("Eva")
        wl2.agregar(p_id, {"carta": "Top", "juego": "mtg", "cantidad": 1})
        fila = next(f for f in wl2.pedido(None)["filas"] if f["carta"] == "Top")
        check("la fila de Mi lista lleva error y fecha de los datos, sin dejar de mostrar las opciones",
              fila["actualizado"] == 50.0 and fila["error"] and fila["estado"] != "error" and fila["opciones"])
        amigo_html = (Path(__file__).resolve().parent.parent / "flipwatch" / "static" / "amigo.html").read_text(encoding="utf-8")
        check("Mi lista dice cuándo se revisó 95 GC y marca el dato anterior",
              "revisionTiendaHtml(f)" in amigo_html and "Dato anterior" in amigo_html)

        # ---------------- panel en la nube ----------------
        print("\n14) Panel protegido con contraseña")
        from flipwatch.cli import CONFIG_MINIMA
        from flipwatch.web import create_app
        carpeta = Path(tempfile.mkdtemp())
        (carpeta / "config.yaml").write_text(CONFIG_MINIMA, encoding="utf-8")
        panel_engine = Engine({}, fetcher, store, [])
        panel_app = create_app(str(carpeta / "config.yaml"), str(carpeta / ".env"),
                               store, panel_engine, clave="clave-de-prueba")
        panel_runner = web.AppRunner(panel_app)
        await panel_runner.setup()
        await web.TCPSite(panel_runner, "127.0.0.1", 8898).start()
        base = "http://127.0.0.1:8898"
        import base64

        def basic(usuario: str, clave: str) -> dict[str, str]:
            return {"Authorization": "Basic " + base64.b64encode(f"{usuario}:{clave}".encode()).decode()}

        buena, mala = basic("flipwatch", "clave-de-prueba"), basic("x", "otra")
        async with aiohttp.ClientSession() as s:
            async with s.get(f"{base}/salud") as r:
                check("/salud responde sin contraseña", r.status == 200)
            async with s.get(f"{base}/_fuentes/ibm-plex-sans-latin.woff2") as r:
                check("las fuentes propias se sirven sin contraseña y se guardan un año",
                      r.status == 200 and r.headers.get("Content-Type") == "font/woff2"
                      and "immutable" in r.headers.get("Cache-Control", ""))
            for ruta in ("/_fuentes/%2e%2e", "/_fuentes/%2E%2E%2Fweb.py", "/_fuentes/no-existe.woff2"):
                async with s.get(URL(f"{base}{ruta}", encoded=True)) as r:
                    check(f"/_fuentes no deja leer otra cosa: {ruta}", r.status == 404)
            for pagina in ("amigo.html", "login.html", "panel.html"):
                html = (Path(__file__).resolve().parents[1] / "flipwatch" / "static" / pagina).read_text(encoding="utf-8")
                check(f"{pagina} no le pide nada a Google Fonts", "fonts.googleapis" not in html and "/_fuentes/" in html)
            async with s.get(f"{base}/api/estado") as r:
                check("sin contraseña, el panel pide una",
                      r.status == 401 and "Basic" in r.headers.get("WWW-Authenticate", ""))
            async with s.get(f"{base}/api/estado", headers=mala) as r:
                check("contraseña equivocada no entra", r.status == 401)
            async with s.get(f"{base}/api/estado", headers=buena) as r:
                check("contraseña correcta entra", r.status == 200)
                vistos = {v["clave"]: v for v in (await r.json())["vigilado"]}
                foto = vistos.get("ebay:v1|111|0", {})
                check("el panel recibe la miniatura y las fotos grandes",
                      foto.get("imagen", "").endswith("/abc/s-l500.jpg")
                      and len(foto.get("fotos", [])) == 2
                      and all(u.endswith("s-l1600.jpg") for u in foto["fotos"]))
            async with s.post(f"{base}/api/monitor/eliminar", json={"nombre": "x"},
                              headers={**buena, "Sec-Fetch-Site": "cross-site"}) as r:
                check("otra página no puede mandar órdenes al panel", r.status == 403)
            async with s.post(f"{base}/api/monitor/eliminar", json={"nombre": "x"},
                              headers={**buena, "Sec-Fetch-Site": "same-origin"}) as r:
                check("el propio panel sí puede", r.status == 404)
        await panel_runner.cleanup()

    store.close()
    await runner.cleanup()
    print(f"\n{'TODO OK' if not failures else 'FALLAS: ' + json.dumps(failures)}")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
