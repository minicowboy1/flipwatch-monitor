"""Comparación de precios con respuestas reales guardadas (tests/fixtures/precios), sin internet.

Un servidor local hace de Scryfall, MTGJSON y Star City Games. Comprueba:
  1. TCGplayer sale de Scryfall para la impresión exacta (normal, foil, etched);
  2. Card Kingdom sale de MTGJSON leyendo el archivo en streaming, solo lo buscado;
  3. SCG: precio por condición y acabado, agotados incluidos, empatado por Scryfall ID;
  4. la comparación: 95 GC con su condición, las demás en NM, % y $ contra el NM más barato;
  5. cachés (24 h Scryfall, 12 h SCG, un día MTGJSON) y pausa entre consultas a SCG;
  6. si SCG falla: "SCG no disponible por ahora", nada se rompe y se reintenta;
  7. la fila llega a la wishlist, al pedido del grupo y a los monitores del panel.

    python tests/test_precios.py
"""
from __future__ import annotations

import asyncio
import base64
import gzip
import json
import os
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
PUERTO = 8897
BASE = f"http://127.0.0.1:{PUERTO}"
os.environ["SCRYFALL_BASE"] = BASE
os.environ["MTGJSON_BASE"] = BASE + "/api/v5"
os.environ["SCG_URL"] = BASE + "/scg"

from aiohttp import web  # noqa: E402

from flipwatch.fetch import Fetcher  # noqa: E402
from flipwatch.precios import (Comparador, LectorPrecios, cartas_de_set, emparejar,  # noqa: E402
                               impresion_scryfall, productos_scg)

FIX = Path(__file__).parent / "fixtures" / "precios"
CARTAS = {"ketria triome": "Ketria_Triome", "fierce guardianship": "Fierce_Guardianship"}
ESTADO = {"scg_falla": False}
CUENTA: dict[str, int] = {}

# copias reales de 95 Game Center (tests/fixtures/95gamecenter): C20 #35 a 57.95, que el
# kiosko muestra como SP; las demás con precios de ejemplo
COPIAS = {
    "c20": {"carta": "Fierce Guardianship", "codigo": "C20", "edicion": "Commander 2020", "numero": "35",
            "condicion": "SP", "foil": False, "precio": 57.95, "cantidad": 1},
    "iko": {"carta": "Ketria Triome", "codigo": "IKO", "edicion": "Ikoria Lair of Behemoths", "numero": "250",
            "condicion": "NM", "foil": False, "precio": 25.00, "cantidad": 2},
    "iko_foil": {"carta": "Ketria Triome", "codigo": "IKO", "edicion": "Ikoria Lair of Behemoths", "numero": "250",
                 "condicion": "HP", "foil": True, "precio": 12.00, "cantidad": 1},
    "cmm_etched": {"carta": "Fierce Guardianship", "codigo": "CMM", "edicion": "Commander Masters", "numero": "489",
                   "condicion": "NM", "foil": True, "precio": 115.00, "cantidad": 1},
    "list": {"carta": "Ketria Triome", "codigo": "pLIST", "edicion": "The List", "numero": "IKO-250",
             "condicion": "SP", "foil": False, "precio": 15.00, "cantidad": 1},
    "promo_foil": {"carta": "Ketria Triome", "codigo": "psIKO", "edicion": "Ikoria Lair of Behemoths Promos",
                   "numero": "250", "condicion": "NM", "foil": True, "precio": 30.00, "cantidad": 1},
    # el caso real que pidió Jose: 95 GC en SP a 16.95 contra SCG NM a 22.99
    "iko_sp": {"carta": "Ketria Triome", "codigo": "IKO", "edicion": "Ikoria Lair of Behemoths", "numero": "250",
               "condicion": "SP", "foil": False, "precio": 16.95, "cantidad": 12},
    "tle": {"carta": "Fierce Guardianship", "codigo": "TLE", "edicion": "Avatar The Last Airbender Eternal",
            "numero": "307", "condicion": "D", "foil": False, "precio": 40.00, "cantidad": 1},
}


def _cuenta(clave: str) -> None:
    CUENTA[clave] = CUENTA.get(clave, 0) + 1


def token_falso() -> str:
    b64 = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")  # noqa: E731
    return f"{b64({'alg': 'none'})}.{b64({'eat': int(time.time()) + 3 * 86400})}.firma"


TOKEN = token_falso()


async def robots(_r: web.Request) -> web.Response:
    return web.Response(text="User-agent: *\nDisallow: /search/\nDisallow: /cart.php\n")


async def scryfall(r: web.Request) -> web.Response:
    q = r.query.get("q", "")
    nombre = q.split('"')[1].lower() if '"' in q else ""
    _cuenta("scryfall")
    if nombre not in CARTAS:
        return web.json_response({"object": "error", "code": "not_found"}, status=404)
    return web.Response(body=(FIX / f"scryfall_{CARTAS[nombre]}.json").read_bytes(),
                        content_type="application/json")


async def mtgjson(r: web.Request) -> web.Response:
    archivo = r.match_info["archivo"]
    _cuenta("mtgjson:" + archivo)
    ruta = FIX / ("mtgjson_AllPricesToday_extracto.json.gz" if archivo == "AllPricesToday.json.gz"
                  else f"mtgjson_{archivo}")
    if not ruta.exists():
        return web.Response(status=404)
    return web.Response(body=ruta.read_bytes(), content_type="application/octet-stream")


async def scg_portada(_r: web.Request) -> web.Response:
    _cuenta("scg:portada")
    # así viene en el HTML real: dentro de un JSON escapado en un <script>
    return web.Response(text='<script>window.stencilBootstrap("page", "{\\"storeHash\\":\\"x\\",'
                             f'\\"bcStoreFrontToken\\":\\"{TOKEN}\\"}}");</script>', content_type="text/html")


async def scg_graphql(r: web.Request) -> web.Response:
    _cuenta("scg:graphql")
    if ESTADO["scg_falla"]:
        return web.Response(status=403, text="<html>Attention Required! | Cloudflare</html>", content_type="text/html")
    if r.headers.get("Authorization") != f"Bearer {TOKEN}":
        return web.Response(status=401)
    cuerpo = await r.json()
    nombre = cuerpo["variables"]["q"].strip('"').lower()
    ESTADO.setdefault("scg_horas", []).append(time.monotonic())
    if nombre not in CARTAS:
        return web.json_response({"data": {"site": {"search": {"searchProducts": {"products": {
            "pageInfo": {"hasNextPage": False, "endCursor": None}, "edges": []}}}}}})
    fixture = json.loads((FIX / f"scg_{CARTAS[nombre]}.json").read_text())
    return web.json_response(fixture["paginas"][0])


def main_sync_checks(check) -> None:
    """Lo que no necesita red: lectores y empates."""
    # ---- MTGJSON en streaming: trozos diminutos, mismo resultado ----
    texto = gzip.decompress((FIX / "mtgjson_AllPricesToday_extracto.json.gz").read_bytes()).decode()
    buscados = {"066e950f-2259-51b6-ab00-2fcd811dbb73", "d110dabf-b35c-5392-b1c8-bb2331a01148",
                "5f2d1478-f355-5f55-8da1-43cdf69a2361", "ffffffff-0000-0000-0000-000000000000"}
    lector = LectorPrecios(buscados)
    for i in range(0, len(texto), 7):
        lector.alimentar(texto[i:i + 7])
    lector.alimentar("", fin=True)
    check("MTGJSON en trozos de 7 caracteres: encuentra solo lo buscado",
          set(lector.encontrados) == buscados - {"ffffffff-0000-0000-0000-000000000000"})
    check("Card Kingdom de Fierce Guardianship C20 #35 = 84.99",
          lector.encontrados["066e950f-2259-51b6-ab00-2fcd811dbb73"]["normal"] == 84.99)
    check("Card Kingdom de Ketria Triome IKO #250: normal 23.99, foil 29.99",
          lector.encontrados["d110dabf-b35c-5392-b1c8-bb2331a01148"] == {"normal": 23.99, "foil": 29.99, "etched": None})
    check("Card Kingdom etched de CMM #489 = 149.99",
          lector.encontrados["5f2d1478-f355-5f55-8da1-43cdf69a2361"]["etched"] == 149.99)
    check("el búfer del lector no crece con el archivo", len(lector._buf) < 200)
    check("el lector toma la fecha del archivo", lector.fecha == "2026-09-25")

    set_iko = gzip.decompress((FIX / "mtgjson_IKO.json.gz").read_bytes()).decode()
    uuids = {c["identifiers"]["scryfallId"]: c["uuid"] for c in cartas_de_set(set_iko)}
    check("archivo de edición de MTGJSON: id de Scryfall -> uuid",
          uuids.get("a249b1f4-2b22-4b67-a207-e0c4ae95d2e1") == "d110dabf-b35c-5392-b1c8-bb2331a01148")

    # ---- Scryfall: empatar las impresiones de 95 Game Center ----
    kt = [impresion_scryfall(c) for c in json.loads((FIX / "scryfall_Ketria_Triome.json").read_text())["data"]]
    fg = [impresion_scryfall(c) for c in json.loads((FIX / "scryfall_Fierce_Guardianship.json").read_text())["data"]]
    imp, exacta = emparejar(kt, "IKO", "Ikoria Lair of Behemoths", "250")
    check("IKO #250 -> Scryfall iko 250, exacta", imp["set"] == "iko" and imp["numero"] == "250" and exacta)
    check("TCGplayer de IKO #250: normal 16.59, foil 19.05",
          imp["tcg"]["nonfoil"] == 16.59 and imp["tcg"]["foil"] == 19.05)
    imp, _ = emparejar(kt, "pLIST", "The List", "IKO-250")
    check("pLIST IKO-250 -> Scryfall plst IKO-250", imp["set"] == "plst" and imp["numero"] == "IKO-250")
    imp, exacta = emparejar(kt, "psIKO", "Ikoria Lair of Behemoths Promos", "250", foil=False)
    check("promo psIKO #250 no foil -> piko 250p (la única no foil)", imp["numero"] == "250p")
    imp, exacta = emparejar(kt, "psIKO", "Ikoria Lair of Behemoths Promos", "250", foil=True)
    check("promo psIKO #250 foil es ambigua (250p o 250s): se marca aproximada",
          imp["set"] == "piko" and not exacta)
    imp, exacta = emparejar(fg, "C20", "Commander 2020", "35")
    check("C20 #35 -> Scryfall c20 35 con TCGplayer 61.87",
          imp["set"] == "c20" and exacta and imp["tcg"]["nonfoil"] == 61.87)
    imp, _ = emparejar(fg, "CMM", "Commander Masters", "489", foil=True)
    check("CMM #489 foil de la tienda = etched en Scryfall (119.72)", imp["tcg"]["etched"] == 119.72)

    # ---- SCG: productos en inglés, con condición y existencia ----
    prods, siguiente = productos_scg(json.loads((FIX / "scg_Fierce_Guardianship.json").read_text())["paginas"][0],
                                     "Fierce Guardianship")
    c20 = next(p for p in prods if p["sku"] == "SGL-MTG-C20-035-ENN")
    check("SCG: solo inglés (los otros idiomas se descartan)", all(p["sku"].endswith(("ENN", "ENF")) for p in prods))
    check("SCG C20 #35: NM 69.99 con stock, PL 59.49 agotado, HP 47.25 agotado",
          [(v["cond"], v["precio"], v["stock"]) for v in c20["variantes"]]
          == [("NM", 69.99, True), ("PL", 59.49, False), ("HP", 47.25, False)])
    check("SCG trae el Scryfall ID de cada impresión", c20["scryfall_id"] == "4c5ffa83-c88d-4f5d-851e-a642b229d596")
    check("SCG: sin más páginas", siguiente is None)


async def main() -> int:
    failures: list[str] = []

    def check(nombre: str, ok: bool, detalle: str = "") -> None:
        print(("  ✅ " if ok else "  ❌ ") + nombre + (f"  ({detalle})" if detalle and not ok else ""))
        if not ok:
            failures.append(nombre)

    main_sync_checks(check)

    app = web.Application()
    app.router.add_get("/robots.txt", robots)
    app.router.add_get("/cards/search", scryfall)
    app.router.add_get("/api/v5/{archivo}", mtgjson)
    app.router.add_get("/scg/", scg_portada)
    app.router.add_post("/scg/graphql", scg_graphql)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", PUERTO).start()

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    nombres = ["Ketria Triome", "Fierce Guardianship"]
    async with Fetcher(user_agent="FlipWatchBot/prueba", min_host_interval=0) as f:
        comp = Comparador(conn, f, nombres=lambda: nombres, copias=lambda: COPIAS.values(), pausa_scg=0.4)
        t0 = time.monotonic()
        await comp.ciclo()
        check("un ciclo consulta Scryfall una vez por carta", CUENTA.get("scryfall") == 2, str(CUENTA))
        check("MTGJSON: baja solo las ediciones que hacen falta y el archivo de precios una vez",
              CUENTA.get("mtgjson:AllPricesToday.json.gz") == 1 and "mtgjson:IKO.json.gz" in CUENTA
              and "mtgjson:SLD.json.gz" not in CUENTA, str(sorted(CUENTA)))
        horas = ESTADO.get("scg_horas", [])
        check("SCG: una consulta por carta, con pausa entre ellas",
              len(horas) == 2 and horas[1] - horas[0] >= 0.4, str(horas))
        check("SCG: el token sale de la portada (una vez)", CUENTA.get("scg:portada") == 1)
        guardadas = {r["uuid"] for r in conn.execute("SELECT uuid FROM cmp_ck")}
        check("Card Kingdom: solo se guardan las cartas buscadas",
              guardadas and "0001e0d0-2dcd-5640-aadc-a84765cf5fc9" not in guardadas, str(guardadas))

        foto = comp.instantanea()
        def fila_de(k: str):
            fila = foto.de_copia(COPIAS[k]["carta"], COPIAS[k])
            return fila, {x["id"]: x for x in fila["fuentes"]}

        # ---- caso real: Ketria Triome IKO #250, 95 GC SP 16.95 contra SCG NM 22.99 ----
        fila, fu = fila_de("iko_sp")
        check("Ketria Triome IKO #250: 95 GC con su condición real (SP 16.95)",
              fu["95gc"]["precio"] == 16.95 and fu["95gc"]["cond"] == "SP")
        check("Ketria Triome IKO #250: las otras tiendas solo en NM (SCG NM 22.99 con stock, CK NM 23.99)",
              (fu["scg"]["cond"], fu["scg"]["precio"], fu["scg"]["agotado"]) == ("NM", 22.99, False)
              and (fu["ck"]["cond"], fu["ck"]["precio"]) == ("NM", 23.99))
        check("Ketria Triome IKO #250: TCGplayer mercado solo como referencia (16.59), fuera del resumen",
              fu["tcg"]["precio"] == 16.59 and fu["tcg"].get("referencia") and "TCGplayer" not in fila["texto"])
        check("Ketria Triome IKO #250: '95 GC (SP) está 26% debajo del NM más barato: $22.99 en SCG'",
              fila["texto"].startswith("95 GC (SP) está 26% debajo del NM más barato: $22.99 en SCG")
              and "$6.04 menos" in fila["texto"] and fila["diferencia"] == -6.04 and fila["porcentaje"] == -26,
              fila["texto"])
        check("sin avisos de equivalencias de condición", fila["notas"] == [], str(fila["notas"]))

        fila, fu = fila_de("c20")
        check("fila C20 #35 SP 57.95: SCG en NM 69.99 (no PL), CK NM 84.99, TCGplayer 61.87",
              (fu["scg"]["cond"], fu["scg"]["precio"]) == ("NM", 69.99) and fu["ck"]["precio"] == 84.99
              and fu["tcg"]["precio"] == 61.87 and "otras" not in fu["scg"])
        check("fila C20 #35: 17% debajo del NM más barato ($69.99 en SCG), $12.04 menos",
              "17% debajo del NM más barato: $69.99 en SCG ($12.04 menos)" in fila["texto"], fila["texto"])
        check("fila C20 #35: ninguna nota de SP contra PL ni de 'no hay SP'", fila["notas"] == [], str(fila["notas"]))

        fila, fu = fila_de("iko")
        check("fila IKO #250 NM a 25.00: 9% arriba del NM más barato, $2.01 más",
              fila["texto"] == "95 GC (NM) está 9% arriba del NM más barato: $22.99 en SCG ($2.01 más)"
              and fu["scg"]["barata"], fila["texto"])

        fila, fu = fila_de("iko_foil")
        check("fila IKO #250 foil HP: TCG foil 19.05, CK foil 29.99 y SCG NM foil (no HP)",
              fu["tcg"]["precio"] == 19.05 and fu["ck"]["precio"] == 29.99
              and fu["scg"]["cond"] == "NM" and fu["scg"]["precio"] == 24.99 and fila["acabado"] == "foil")

        fila, fu = fila_de("cmm_etched")
        check("fila CMM #489 etched: SCG NM 129.99 se muestra aunque esté agotado",
              fu["scg"]["precio"] == 129.99 and fu["scg"]["agotado"] and fila["acabado"] == "etched")
        check("un agotado no es el NM de referencia si hay otro con existencia (CK 149.99)",
              "$149.99 en Card Kingdom" in fila["texto"] and not fu["scg"]["barata"], fila["texto"])

        fila, fu = fila_de("list")
        check("fila The List IKO-250: SCG la encuentra por Scryfall ID y da su NM (19.99 con stock)",
              (fu["scg"]["cond"], fu["scg"]["precio"], fu["scg"]["agotado"]) == ("NM", 19.99, False))

        fila = foto.de_copia("Ketria Triome", COPIAS["promo_foil"])
        check("fila promo foil ambigua: lo dice", any("aproximada" in n for n in fila["notas"]))

        fila, fu = fila_de("tle")
        check("fila TLE #307 en D (SCG sin Scryfall ID): empata por edición y número, y compara NM",
              fu["scg"]["cond"] == "NM" and fu["scg"]["precio"] == 74.99 and fu["95gc"]["cond"] == "D"
              and fila["texto"].startswith("95 GC (D) está"), str(fu["scg"]))

        # solo agotados en NM: se usa el agotado y se dice
        from flipwatch.precios import comparar
        imp = {"set": "iko", "numero": "250", "tcg": {"nonfoil": 16.59}, "id": "x", "set_nombre": "Ikoria",
               "tcg_url": ""}
        scg = [{"acabado": "nonfoil", "scryfall_id": "x", "url": "u", "numero": "250", "set": "Ikoria",
                "variantes": [{"cond": "NM", "precio": 22.99, "stock": False}]}]
        fila = comparar({"precio": 16.95, "condicion": "SP", "cantidad": 3}, imp, True, "nonfoil", None, "", scg, None)
        check("si el único NM está agotado, se compara contra él y lo dice",
              fila["texto"].startswith("95 GC (SP) está 26% debajo del NM más barato: $22.99 en SCG (agotado)"),
              fila["texto"])

        ref = foto.de_referencia("Fierce Guardianship")
        check("sin copia en 95 GC: referencia con la impresión más barata en TCGplayer (C20 #35, 61.87)",
              ref["impresion"] == "C20 #35" and ref["fuentes"][0]["id"] == "tcg"
              and "No hay copia en 95 GC" in ref["texto"], str(ref and ref["impresion"]))

        # ---- cachés ----
        antes = dict(CUENTA)
        await comp.ciclo()
        check("segundo ciclo: nada se vuelve a consultar (cachés de 24 h, 12 h y un día)",
              CUENTA == antes, f"{antes} -> {CUENTA}")

        # ---- SCG falla ----
        conn.execute("UPDATE cmp_scg SET revisado = revisado - 13*3600")
        ESTADO["scg_falla"] = True
        await comp.revisar_scg(nombres)
        check("SCG bloqueado: se detiene al primer error, sin insistir",
              CUENTA["scg:graphql"] == antes["scg:graphql"] + 1)
        foto = comp.instantanea()
        fila = foto.de_copia("Ketria Triome", COPIAS["iko"])
        fu = {x["id"]: x for x in fila["fuentes"]}
        check("SCG bloqueado: se muestra el último dato marcado como anterior",
              fu["scg"]["precio"] == 22.99 and fu["scg"].get("viejo"))
        check("SCG bloqueado: TCGplayer y Card Kingdom siguen", fu["tcg"]["precio"] == 16.59 and fu["ck"]["precio"] == 23.99)
        conn.execute("DELETE FROM cmp_scg")
        conn.execute("INSERT INTO cmp_scg (nombre, error) VALUES ('fierce guardianship', 'SCG: HTTP 403 (bloqueo)')")
        foto = comp.instantanea()
        fu = {x["id"]: x for x in foto.de_copia("Fierce Guardianship", COPIAS["c20"])["fuentes"]}
        check("SCG sin datos y con error: 'SCG no disponible por ahora'",
              fu["scg"]["precio"] is None and fu["scg"]["nota"] == "SCG no disponible por ahora")
        check("SCG con error: se reintenta en el siguiente ciclo", "Fierce Guardianship" in comp.pendientes_scg(nombres))
        ESTADO["scg_falla"] = False
        await comp.revisar_scg(nombres)
        foto = comp.instantanea()
        fu = {x["id"]: x for x in foto.de_copia("Fierce Guardianship", COPIAS["c20"])["fuentes"]}
        check("SCG vuelve: el siguiente ciclo recupera el precio", fu["scg"]["precio"] == 69.99 and not fu["scg"].get("viejo"))

        # ---- la fila llega a la wishlist, al pedido y al panel ----
        from flipwatch.state import Store
        from flipwatch.wishlist import Wishlists
        from flipwatch.wishlist_web import RutasWishlist
        wl = Wishlists(conn)
        pid = wl.crear("David")
        wl.agregar(pid, {"juego": "mtg", "carta": "Fierce Guardianship", "cantidad": 1})
        wl.agregar(pid, {"juego": "mtg", "carta": "Ketria Triome", "cantidad": 1, "ediciones": "IKO"})
        wl.guardar_busqueda("mtg|fierce guardianship", "mtg", "Fierce Guardianship",
                            [{**COPIAS["c20"], "sku": "C20_101_NM_EN_false", "idioma": "EN", "imagen": None}], None)
        wl.guardar_busqueda("mtg|ketria triome", "mtg", "Ketria Triome", [], None)
        rutas = RutasWishlist(wl, revisor=None, fetcher=f, comparador=comp)
        pedido = wl.pedido(None)
        rutas._comparar(pedido["filas"])
        por_carta = {x["carta"]: x for x in pedido["filas"]}
        check("wishlist: la carta con copia en 95 GC trae su comparación",
              por_carta["Fierce Guardianship"]["comparacion"]["impresion"] == "C20 #35")
        check("wishlist: sin copia en 95 GC, la referencia respeta la edición pedida (IKO)",
              por_carta["Ketria Triome"]["comparacion"]["impresion"].startswith("IKO #"))
        grupo = next(p for p in pedido["personas"] if p["id"] == pid)
        check("pedido del grupo: sin comparación (solo va en 'Mi lista')",
              all("comparacion" not in r for r in grupo["cartas"]))
        # con la copia en el pedido, "Mi lista" compara esa copia
        fg_id = next(x["id"] for x in pedido["filas"] if x["carta"] == "Fierce Guardianship")
        wl.pedir(pid, fg_id, "C20_101_NM_EN_false", 1)
        pedido = wl.pedido(None)
        rutas._comparar(pedido["filas"])
        fila_fg = next(x for x in pedido["filas"] if x["carta"] == "Fierce Guardianship")
        grupo = next(p for p in pedido["personas"] if p["id"] == pid)
        check("Mi lista: compara la copia que está en el pedido",
              fila_fg["pedidas"] and fila_fg["comparacion"]["impresion"] == "C20 #35"
              and fila_fg["comparacion"]["texto"].startswith("95 GC (SP) está 17% debajo"))
        check("pedido del grupo: el renglón llega sin comparación",
              len(grupo["cartas"]) == 1 and "comparacion" not in grupo["cartas"][0])

        with tempfile.TemporaryDirectory() as tmp:
            store = Store(os.path.join(tmp, "p.db"))
            from flipwatch.models import Offer
            store.diff(Offer(key="95gc:C20_101_NM_EN_false", title="Fierce Guardianship · C20 #35 · SP",
                               url="", retailer="95 Game Center", market="US", in_stock=True, price=57.95,
                               sku="C20_101_NM_EN_false",
                               extra={"card": "Fierce Guardianship", "condition": "SP", "quantity": 1,
                                      "set": "Commander 2020", "set_code": "C20", "number": "35",
                                      "language": "EN", "foil": False, "game": "MTG"}), "95 Game Center: FG")
            vista = store.vista(store.tracked()[0])
            check("monitores: la vista del panel trae la copia para comparar",
                  vista["copia"] == {"carta": "Fierce Guardianship", "codigo": "C20", "edicion": "Commander 2020",
                                     "numero": "35", "condicion": "SP", "foil": False, "precio": 57.95, "cantidad": 1})
            fila = comp.instantanea().de_copia(vista["copia"]["carta"], vista["copia"])
            check("monitores: la comparación del panel sale igual", fila["diferencia"] == -12.04)
            store.close()

    await runner.cleanup()
    print(f"\n{'TODO OK' if not failures else 'FALLAS: ' + json.dumps(failures, ensure_ascii=False)}")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
