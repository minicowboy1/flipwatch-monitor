"""Ritmo con Scryfall, sin internet: un servidor local hace de api.scryfall.com.

Scryfall limita /cards/search, /cards/named y /cards/collection a 2 por segundo y,
si recibe un 429, bloquea 30 s. Comprueba:
  1. dos POST a /cards/collection salen separados al menos 0.5 s (el resto del host, a su ritmo);
  2. un 429 al agregar una carta no da error: se espera el castigo y se reintenta;
  3. durante el castigo nadie más toca el host (ni un GET de otra ruta);
  4. si Scryfall de verdad no responde, el mensaje dice por qué.

    python tests/test_scryfall_ritmo.py
"""
from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from aiohttp import web  # noqa: E402

from flipwatch import fetch  # noqa: E402
from flipwatch.fetch import Fetcher  # noqa: E402
from flipwatch.wishlist import leer_lista, validar_magic  # noqa: E402

failures: list[str] = []


def check(nombre: str, ok: bool) -> None:
    print(("  ok   " if ok else "  FALLA ") + nombre)
    if not ok:
        failures.append(nombre)


ESTADO = {"429": 0, "500": 0, "llamadas": []}


async def coleccion(r: web.Request) -> web.Response:
    ESTADO["llamadas"].append(("collection", time.monotonic()))
    if ESTADO["429"]:
        ESTADO["429"] -= 1
        return web.json_response({"object": "error", "status": 429}, status=429)
    if ESTADO["500"]:
        ESTADO["500"] -= 1
        return web.json_response({"object": "error", "status": 500}, status=500)
    nombres = [i["name"] for i in (await r.json())["identifiers"]]
    return web.json_response({"object": "list", "not_found": [],
                              "data": [{"name": "Sensei's Divining Top"} for _ in nombres]})


async def sets(_r: web.Request) -> web.Response:
    ESTADO["llamadas"].append(("sets", time.monotonic()))
    return web.json_response({"object": "list", "data": []})


async def main() -> int:
    app = web.Application()
    app.router.add_post("/cards/collection", coleccion)
    app.router.add_get("/sets", sets)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    host = f"127.0.0.1:{port}"
    base = f"http://{host}"

    fetch.LIMITES_RUTA.clear()
    fetch.LIMITES_RUTA[f"{host}/cards/collection"] = 0.55
    fetch.CASTIGO_429[host] = 1.5

    async with Fetcher(host_intervals={host: 0.05}) as f:
        import flipwatch.wishlist as wlmod
        wlmod.SCRYFALL = base

        print("1. ritmo por ruta")
        for _ in range(2):
            await f.post_json_datos(f"{base}/cards/collection", {"identifiers": [{"name": "x"}]})
        t = [m for k, m in ESTADO["llamadas"] if k == "collection"]
        check("dos /cards/collection separados >= 0.5 s", t[1] - t[0] >= 0.5)
        ESTADO["llamadas"].clear()
        await f.json(f"{base}/sets")
        await f.json(f"{base}/sets")
        t = [m for k, m in ESTADO["llamadas"] if k == "sets"]
        check("otras rutas del host no esperan medio segundo", t[1] - t[0] < 0.5)

        print("2. un 429 al agregar una carta")
        ESTADO["llamadas"].clear()
        ESTADO["429"] = 1
        lineas, _ = leer_lista("Sensei's Divining Top")
        try:
            await validar_magic(f, lineas)
            ok = lineas[0].estado == "ok"
        except Exception as exc:
            print("    ", exc)
            ok = False
        check("se reintenta y la carta queda reconocida", ok)
        t = [m for k, m in ESTADO["llamadas"] if k == "collection"]
        check("el reintento espera el castigo del 429", len(t) == 2 and t[1] - t[0] >= 1.5)

        print("3. durante el castigo nadie toca el host")
        ESTADO["llamadas"].clear()
        ESTADO["429"] = 1
        await f.post_json_datos(f"{base}/cards/collection", {"identifiers": [{"name": "x"}]}, retries=0)
        await f.json(f"{base}/sets")
        t = dict(ESTADO["llamadas"])
        check("un GET a otra ruta espera a que pase el castigo", t["sets"] - t["collection"] >= 1.5)

        print("4. si no responde, el mensaje dice por qué")
        ESTADO["500"] = 5
        lineas, _ = leer_lista("Sensei's Divining Top")
        try:
            await validar_magic(f, lineas)
            msg = ""
        except RuntimeError as exc:
            msg = str(exc)
        check("error con el código HTTP", "HTTP 500" in msg)
        ESTADO["500"] = 0

    await runner.cleanup()
    print(f"\n{'TODO OK' if not failures else 'FALLAS: ' + json.dumps(failures, ensure_ascii=False)}")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
