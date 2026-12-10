"""Polar Jogos con páginas reales guardadas (tests/fixtures/polarjogos), sin internet.

Un servidor local hace de Polar Jogos, del Banco Central do Brasil (dólar PTAX),
de Scryfall y de Star City Games. Comprueba:
  1. la página de una carta: edición y código, idioma, condición, extras, existencia, precio en reales;
  2. la búsqueda: carta directa (con redirección), lista -> búsqueda exacta, "no la maneja";
  3. reales -> dólares con el PTAX de venta, guardado 12 h;
  4. cada copia de Polar contra el NM de SCG de la misma impresión (por edición, sin número);
  5. la cola: una carta por turno, con la pausa de la tienda, 24 h de caché, y un bloqueo no borra lo último;
  6. el bloque llega a "Mi lista" con los filtros de la persona (ediciones, condiciones, tope en USD).

    python tests/test_polar.py
"""
from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
PUERTO = 8898
BASE = f"http://127.0.0.1:{PUERTO}"
os.environ["POLAR_URL"] = BASE + "/polar"
os.environ["BCB_URL"] = BASE
os.environ["SCRYFALL_BASE"] = BASE
os.environ["SCG_URL"] = BASE + "/scg"

from aiohttp import web  # noqa: E402

from flipwatch.fetch import Fetcher  # noqa: E402
from flipwatch.polar import BloqueoPolar, RevisorPolar, emparejar_polar, leer_carta, leer_lista, precio_brl  # noqa: E402
from flipwatch.precios import Comparador, impresion_scryfall  # noqa: E402
from flipwatch.wishlist import Wishlists  # noqa: E402
from flipwatch.wishlist_web import RutasWishlist  # noqa: E402

FIX = Path(__file__).parent / "fixtures" / "polarjogos"
FIX_PRECIOS = Path(__file__).parent / "fixtures" / "precios"
CUENTA: dict[str, int] = {}
ESTADO = {"polar_falla": False}
HORAS: list[float] = []


def _cuenta(clave: str) -> None:
    CUENTA[clave] = CUENTA.get(clave, 0) + 1


def ketria_con_stock() -> str:
    """La página real de Ketria Triome tenía todo agotado: aquí dos filas con existencia.

    Fila 1: IKO en español, NM, R$ 73,58 -> 2 unid.  Fila 3: CIKO (variantes) en inglés, NM, R$ 91,80 -> 1 unid.
    """
    t = (FIX / "item_ketria_triome.html").read_text(encoding="utf-8")
    partes = t.split('<div class="table-cards-row')
    partes[1] = partes[1].replace("0 unid.", "2 unid.", 1)
    partes[3] = partes[3].replace("0 unid.", "1 unid.", 1)
    return '<div class="table-cards-row'.join(partes)


async def robots(_r: web.Request) -> web.Response:
    # el de Polar: dos grupos para *, el segundo con Crawl-delay y rutas prohibidas
    return web.Response(text="User-agent: *\nAllow: /\n\nUser-agent: *\nCrawl-delay: 360\n"
                             "Disallow: /index.php\nDisallow: /*?view=user\n")


async def polar(r: web.Request) -> web.Response:
    q = r.query
    if q.get("view") == "ecom/itens":
        # la redirección a la página de la carta es parte de la misma consulta (como en un navegador)
        HORAS.append(time.monotonic())
    _cuenta("polar:" + q.get("busca", q.get("refid", "")) + (":exacta" if q.get("searchExactMatch") else ""))
    if ESTADO["polar_falla"]:
        return web.Response(status=403, text="<html>Attention Required! | Cloudflare</html>", content_type="text/html")
    if q.get("view") == "ecom/item":
        archivo = {"kt": None, "bolt": "item_lightning_bolt.html", "sol": "item_sol_ring.html"}[q["refid"]]
        texto = ketria_con_stock() if archivo is None else (FIX / archivo).read_text(encoding="utf-8")
        return web.Response(text=texto, content_type="text/html")
    busca = q.get("busca", "")
    exacta = bool(q.get("searchExactMatch"))
    # como la tienda real: con una sola carta posible, redirige a su página
    if busca == "Ketria Triome" and not exacta:
        raise web.HTTPFound("/polar/?view=ecom/item&refid=kt")
    if busca == "Lightning Bolt":
        if exacta:
            raise web.HTTPFound("/polar/?view=ecom/item&refid=bolt")
        return web.Response(text=(FIX / "lista_lightning_bol.html").read_text(encoding="utf-8"), content_type="text/html")
    if busca == "Black Lotus":
        # la búsqueda lleva a otra carta: no se acepta
        raise web.HTTPFound("/polar/?view=ecom/item&refid=sol")
    return web.Response(text=(FIX / "nada.html").read_text(encoding="utf-8"), content_type="text/html")


async def ptax(r: web.Request) -> web.Response:
    _cuenta("ptax")
    return web.Response(body=(FIX / "ptax.json").read_bytes(), content_type="application/json")


async def scryfall(r: web.Request) -> web.Response:
    _cuenta("scryfall")
    if "ketria triome" not in r.query.get("q", "").lower():
        return web.json_response({"object": "error"}, status=404)
    return web.Response(body=(FIX_PRECIOS / "scryfall_Ketria_Triome.json").read_bytes(), content_type="application/json")


def _token() -> str:
    import base64
    b64 = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).decode().rstrip("=")  # noqa: E731
    return f"{b64({'alg': 'none'})}.{b64({'eat': int(time.time()) + 3 * 86400})}.firma"


TOKEN = _token()


async def scg_portada(_r: web.Request) -> web.Response:
    return web.Response(text=f'<script>x("{{\\"bcStoreFrontToken\\":\\"{TOKEN}\\"}}")</script>', content_type="text/html")


async def scg_graphql(r: web.Request) -> web.Response:
    cuerpo = await r.json()
    if cuerpo["variables"]["q"].strip('"').lower() != "ketria triome":
        return web.json_response({"data": {"site": {"search": {"searchProducts": {"products": {
            "pageInfo": {"hasNextPage": False, "endCursor": None}, "edges": []}}}}}})
    return web.json_response(json.loads((FIX_PRECIOS / "scg_Ketria_Triome.json").read_text())["paginas"][0])


def checks_sin_red(check) -> None:
    check("precio en reales: 'R$ 7.499,88' -> 7499.88", precio_brl("R$ 7.499,88") == 7499.88)
    check("precio en reales: con precio anterior vale el último", precio_brl("<s>R$ 12,00</s> R$ 10,90") == 10.90)

    sol = leer_carta((FIX / "item_sol_ring.html").read_text(encoding="utf-8"))
    check("Sol Ring: nombres en inglés y portugués", (sol["nombre_en"], sol["nombre_pt"]) == ("Sol Ring", "Anel Solar"))
    c = sol["copias"][0]
    check("Sol Ring: primera copia BLC, EN, SP, 3 unid., R$ 10,90",
          (c["codigo"], c["edicion"], c["idioma"], c["condicion"], c["cantidad"], c["precio_brl"])
          == ("BLC", "Bloomburrow Commander", "EN", "SP", 3, 10.90), str(c))
    foil = next(x for x in sol["copias"] if x["codigo"] == "BFCMM")
    check("Sol Ring: CMM Borderless Frame Break es foil", foil["foil"] and foil["extras"] == ["Foil"])
    alfa = next(x for x in sol["copias"] if x["codigo"] == "AL")
    check("Sol Ring: Alpha 'M' (nueva) cuenta como NM y se recuerda la de la tienda",
          alfa["condicion"] == "NM" and alfa["condicion_tienda"] == "M" and alfa["precio_brl"] == 7499.88)
    check("Sol Ring: las agotadas vienen con 0", sum(1 for x in sol["copias"] if x["cantidad"] > 0) == 7)

    bolt = leer_carta((FIX / "item_lightning_bolt.html").read_text(encoding="utf-8"))
    etched = next(x for x in bolt["copias"] if x["codigo"] == "JPSTA")
    check("Lightning Bolt: 'Foil Especial / Foil Etched' es foil y etched", etched["foil"] and etched["etched"])

    lista = leer_lista((FIX / "lista_lightning_bol.html").read_text(encoding="utf-8"))
    check("lista de resultados: títulos y links",
          lista[0][0] == "Emeritus of Conflict // Lightning Bolt" and "view=ecom/item&refid=" in lista[0][1])
    check("una página sin resultados no es carta ni lista",
          leer_carta((FIX / "nada.html").read_text(encoding="utf-8")) is None
          and not leer_lista((FIX / "nada.html").read_text(encoding="utf-8")))

    kt = [impresion_scryfall(c) for c in json.loads((FIX_PRECIOS / "scryfall_Ketria_Triome.json").read_text())["data"]]
    imp, acabado, exacta = emparejar_polar(kt, {"codigo": "IKO", "edicion": "Ikoria: Terra de Colossos"}, 12.0)
    check("IKO (edición simple) -> iko #250, la impresión base, exacta",
          (imp["set"], imp["numero"], acabado, exacta) == ("iko", "250", "nonfoil", True))
    imp, _, exacta = emparejar_polar(kt, {"codigo": "CIKO", "edicion": "Ikoria: Terra de Colossos (Variantes)"}, 15.0)
    check("CIKO (variantes) -> iko #310, nunca la base", (imp["set"], imp["numero"], exacta) == ("iko", "310", True))
    imp, acabado, _ = emparejar_polar(kt, {"codigo": "IKO", "edicion": "x", "foil": True}, 20.0)
    check("IKO foil -> iko #250 foil", (imp["numero"], acabado) == ("250", "foil"))
    imp, _, _ = emparejar_polar(kt, {"codigo": "PLIST", "edicion": "The List"}, 14.0)
    check("PLIST -> plst IKO-250", (imp["set"], imp["numero"]) == ("plst", "IKO-250"))
    check("edición desconocida: sin empate", emparejar_polar(kt, {"codigo": "ZZZ", "edicion": "x"}, 1.0)[0] is None)


async def main() -> int:
    failures: list[str] = []

    def check(nombre: str, ok: bool, detalle: str = "") -> None:
        print(("  ✅ " if ok else "  ❌ ") + nombre + (f"  ({detalle})" if detalle and not ok else ""))
        if not ok:
            failures.append(nombre)

    checks_sin_red(check)

    app = web.Application()
    app.router.add_get("/robots.txt", robots)
    app.router.add_get("/polar/", polar)
    app.router.add_get("/olinda/servico/PTAX/versao/v1/odata/{resto:.*}", ptax)
    app.router.add_get("/cards/search", scryfall)
    app.router.add_get("/scg/", scg_portada)
    app.router.add_post("/scg/graphql", scg_graphql)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", PUERTO).start()

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    async with Fetcher(min_host_interval=0) as fetcher:
        wl = Wishlists(conn)
        pid = wl.crear("Ana")
        for carta, extra in [("Ketria Triome", {}), ("Lightning Bolt", {}), ("Fierce Guardianship", {}),
                             ("Black Lotus", {})]:
            wl.agregar(pid, {"juego": "mtg", "carta": carta, **extra})
        nombres = lambda: [c for _k, j, c in wl.claves_activas() if j == "mtg"]  # noqa: E731
        rev = RevisorPolar(conn, fetcher, nombres=nombres, pausa=0.3)
        comp = Comparador(conn, fetcher, nombres=lambda: ["Ketria Triome"], pausa_scg=0)
        await comp.revisar_scryfall(["Ketria Triome"])
        await comp.revisar_scg(["Ketria Triome"])

        check("la cola empieza por las que nunca se buscaron, en orden de la lista",
              rev.pendientes() == ["Ketria Triome", "Lightning Bolt", "Fierce Guardianship", "Black Lotus"])

        # ---- tipo de cambio ----
        await rev.revisar_cambio()
        cambio = rev.cambio()
        check("dólar PTAX: el último día publicado (2026-11-23, venta 5.9708)",
              cambio["tasa"] == 5.9708 and cambio["fecha"] == "2026-11-23", str(cambio))
        await rev.revisar_cambio()
        check("el dólar se guarda 12 h: una sola consulta", CUENTA.get("ptax") == 1)

        # ---- una carta por turno ----
        HORAS.clear()
        inicio = time.monotonic()
        while await rev.ciclo():
            pass
        check("cada carta se busca una sola vez", CUENTA.get("polar:Ketria Triome") == 1
              and CUENTA.get("polar:Fierce Guardianship") == 1, json.dumps(CUENTA))
        check("Lightning Bolt: la búsqueda simple da lista y se repite exacta",
              CUENTA.get("polar:Lightning Bolt") == 1 and CUENTA.get("polar:Lightning Bolt:exacta") == 1)
        brechas = [b - a for a, b in zip(HORAS, HORAS[1:])]
        check("nunca dos consultas a la tienda sin la pausa entre ellas",
              brechas and min(brechas) >= 0.29, str([round(b, 2) for b in brechas]))
        check("la pausa se respeta también dentro de una búsqueda (lista -> exacta)",
              len(HORAS) == 6 and time.monotonic() - inicio >= 0.3 * 5 - 0.05)
        check("sin pendientes después de la vuelta", rev.pendientes() == [])

        CUENTA.clear()
        await rev.ciclo()
        check("caché de 24 h: la segunda vuelta no consulta la tienda",
              not any(k.startswith("polar:") for k in CUENTA))

        # ---- lo que ve la persona en "Mi lista" ----
        rutas = RutasWishlist(wl, None, fetcher, comparador=comp, polar=rev)
        filas = wl.pedido(None)["filas"]
        rutas._polar(filas)
        por = {f["carta"]: f["polar"] for f in filas}
        kt = por["Ketria Triome"]
        check("Ketria Triome: dos copias en existencia, la más barata primero",
              kt["estado"] == "disponible" and [c["codigo"] for c in kt["copias"]] == ["IKO", "CIKO"], str(kt)[:300])
        iko, ciko = kt["copias"]
        check("IKO: R$ 73,58 / 5.9708 = $12.32", iko["precio"] == 12.32 and iko["precio_brl"] == 73.58)
        check("IKO contra SCG NM de iko #250 (22.99): 46% menos, $10.67 menos",
              (iko["scg"], iko["impresion"], iko["porcentaje"], iko["diferencia"]) == (22.99, "IKO #250", -46, -10.67),
              str({k: iko[k] for k in ("scg", "impresion", "porcentaje", "diferencia", "scg_nota")}))
        check("CIKO (variante) contra SCG de iko #310 (22.99)", ciko["impresion"] == "IKO #310" and ciko["scg"] == 22.99)
        check("Ketria: el link es la página de la carta en Polar", "refid=kt" in kt["url"])
        check("Ketria: el NM más barato de SCG en cualquier edición es 19.99 (The List)",
              kt["scg_minimo"]["precio"] == 19.99)
        check("Lightning Bolt: copias reales en existencia, sin empate con Scryfall (no está en el caché)",
              por["Lightning Bolt"]["estado"] == "disponible"
              and por["Lightning Bolt"]["copias"][0]["scg_nota"] == "Falta la lista de impresiones")
        check("Fierce Guardianship: Polar no la maneja", por["Fierce Guardianship"]["estado"] == "no_la_maneja")
        check("Black Lotus: la búsqueda llevó a otra carta (Sol Ring) y no se acepta",
              por["Black Lotus"]["estado"] == "no_la_maneja")

        # ---- filtros de la persona ----
        did = next(f["id"] for f in filas if f["carta"] == "Ketria Triome")
        wl.editar(did, pid, {"condiciones": ["NM"], "precio_max": 13, "ediciones": ["IKO"], "cantidad": 1})
        filas = wl.pedido(None)["filas"]
        rutas._polar(filas)
        kt = next(f["polar"] for f in filas if f["carta"] == "Ketria Triome")
        check("filtro de edición IKO: queda solo la copia IKO", [c["codigo"] for c in kt["copias"]] == ["IKO"]
              and kt["otras"] == 1)
        check("tope de $13 en USD: IKO a $12.32 está dentro", kt["copias"][0]["dentro"])
        wl.editar(did, pid, {"condiciones": ["HP"], "cantidad": 1})
        filas = wl.pedido(None)["filas"]
        rutas._polar(filas)
        kt = next(f["polar"] for f in filas if f["carta"] == "Ketria Triome")
        check("ninguna copia pasa el filtro: se dice que hay copias pero no de esas", kt["estado"] == "filtrada")

        # ---- una carta nueva y un bloqueo ----
        wl.agregar(pid, {"juego": "mtg", "carta": "Sol Ring"})
        filas = wl.pedido(None)["filas"]
        rutas._polar(filas)
        sol = next(f["polar"] for f in filas if f["carta"] == "Sol Ring")
        check("carta nueva: en cola, primera, con el tiempo estimado", sol["estado"] == "pendiente" and sol["posicion"] == 1)
        ESTADO["polar_falla"] = True
        conn.execute("UPDATE polar_busquedas SET revisado = revisado - 2 * 86400 WHERE nombre='ketria triome'")
        conn.commit()
        try:
            await rev.ciclo()
            error = None
        except Exception as exc:
            error = exc
        check("un 403 se reporta como bloqueo, con mensaje para la persona",
              isinstance(error, BloqueoPolar) and "bloquea las consultas automáticas" in str(error), repr(error))
        filas = wl.pedido(None)["filas"]
        rutas._polar(filas)
        kt = next(f["polar"] for f in filas if f["carta"] == "Ketria Triome")
        sol = next(f["polar"] for f in filas if f["carta"] == "Sol Ring")
        check("tras el bloqueo se conserva lo último que se supo, con el error",
              kt["revisado"] and kt["error"] and json.loads(conn.execute(
                  "SELECT copias FROM polar_busquedas WHERE nombre='ketria triome'").fetchone()[0]))
        check("con bloqueo, una carta que nunca se buscó dice por qué y cuándo se reintenta (no 'en cola')",
              sol["estado"] == "error" and "próximo intento en unas 6 h" in sol["error"] and sol["posicion"] is None,
              str({k: sol.get(k) for k in ("estado", "error", "posicion")}))
        CUENTA.clear()
        hay = await rev.ciclo()
        check("durante la espera del bloqueo no se vuelve a tocar la tienda",
              hay is False and not any(k.startswith("polar:") for k in CUENTA), json.dumps(CUENTA))
        check("con error se reintenta después: sigue en la cola", "Ketria Triome" in rev.pendientes())
        ESTADO["polar_falla"] = False
        rev._fijar("fuente", {**rev.estado(), "bloqueo_hasta": time.time() - 1})
        await rev.ciclo()
        check("pasada la espera, la siguiente consulta que funciona quita el bloqueo",
              rev.bloqueo() is None and not rev.estado().get("error"))
        ESTADO["polar_falla"] = False

    await runner.cleanup()
    print(f"\n{'TODO OK' if not failures else 'FALLAS: ' + json.dumps(failures, ensure_ascii=False)}")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
