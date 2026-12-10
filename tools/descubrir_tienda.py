"""Descubre qué API usa por dentro una tienda hecha en JavaScript.

Abre la página con un navegador real, busca una carta y guarda todas las
peticiones Fetch/XHR que hizo la página: URL, método, cabeceras, cuerpo y un
trozo de la respuesta. Marca como candidatas las que devuelven el texto
buscado, que casi siempre son el endpoint de búsqueda.

    pip install playwright && python -m playwright install chromium
    python tools/descubrir_tienda.py "https://shop.95gamecenter.com/app.php?soft_mode=kyosk" "Sol Ring"

Deja el informe en descubrimiento.json. No compra, no inicia sesión y no
guarda el valor de las cookies, solo su nombre y caducidad.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from typing import Any

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")

#: dónde suele estar la caja de búsqueda, de más a menos específico
BUSCADORES = [
    "input[type=search]",
    "input[placeholder*='earch' i]",
    "input[placeholder*='uscar' i]",
    "input[name*='search' i]",
    "input[name*='query' i]",
    "input[name='q']",
    "input[id*='search' i]",
    "input[type=text]",
]
SENSIBLES = {"cookie", "authorization", "x-csrf-token", "x-xsrf-token"}


def _recorta(texto: str, n: int = 3000) -> str:
    return texto if len(texto) <= n else texto[:n] + f"… ({len(texto)} caracteres)"


def _claves(texto: str) -> Any:
    """Estructura de un JSON (claves, no valores) para ver de un vistazo qué trae."""
    try:
        data = json.loads(texto)
    except ValueError:
        return None

    def forma(v: Any, nivel: int = 0) -> Any:
        if nivel > 3:
            return type(v).__name__
        if isinstance(v, dict):
            return {k: forma(x, nivel + 1) for k, x in list(v.items())[:40]}
        if isinstance(v, list):
            return [forma(v[0], nivel + 1)] if v else []
        return type(v).__name__

    return forma(data)


async def descubrir(url: str, busqueda: str, salida: str, visible: bool) -> int:
    from playwright.async_api import async_playwright

    registro: list[dict[str, Any]] = []

    async def al_responder(resp) -> None:
        req = resp.request
        if req.resource_type not in ("xhr", "fetch"):
            return
        try:
            cuerpo = await resp.text()
        except Exception:
            cuerpo = ""
        cabeceras = {k: ("<oculto>" if k.lower() in SENSIBLES else v)
                     for k, v in (await req.all_headers()).items()}
        registro.append({
            "metodo": req.method, "url": req.url, "estado": resp.status,
            "tipo": resp.headers.get("content-type", ""),
            "cabeceras_peticion": cabeceras,
            "cuerpo_peticion": req.post_data,
            "contiene_busqueda": busqueda.lower() in cuerpo.lower(),
            "estructura": _claves(cuerpo),
            "respuesta": _recorta(cuerpo),
        })

    async with async_playwright() as p:
        lanzar: dict[str, Any] = {"headless": not visible}
        if ruta := os.environ.get("CHROMIUM_PATH"):
            lanzar["executable_path"] = ruta
        navegador = await p.chromium.launch(**lanzar)
        contexto = await navegador.new_context(user_agent=UA, locale="en-US")
        pagina = await contexto.new_page()
        pagina.on("response", lambda r: asyncio.ensure_future(al_responder(r)))

        print(f"Abriendo {url}")
        await pagina.goto(url, wait_until="networkidle", timeout=60_000)
        caja = None
        for selector in BUSCADORES:
            candidata = pagina.locator(selector).first
            if await candidata.count() and await candidata.is_visible():
                caja, usado = candidata, selector
                break
        if caja is None:
            print("No encontré la caja de búsqueda. Corre con --visible y búscala a mano;"
                  " se registra igual durante 60 s.", file=sys.stderr)
            await pagina.wait_for_timeout(60_000 if visible else 3_000)
        else:
            print(f"Buscando «{busqueda}» en {usado}")
            await caja.fill(busqueda)
            await caja.press("Enter")
            try:
                await pagina.wait_for_load_state("networkidle", timeout=20_000)
            except Exception:
                pass
            await pagina.wait_for_timeout(3_000)

        cookies = [{"nombre": c["name"], "dominio": c["domain"], "caduca": c.get("expires"),
                    "httpOnly": c.get("httpOnly")} for c in await contexto.cookies()]
        await navegador.close()

    informe = {"pagina": url, "busqueda": busqueda, "cookies": cookies, "peticiones": registro}
    with open(salida, "w", encoding="utf-8") as fh:
        json.dump(informe, fh, ensure_ascii=False, indent=2)

    candidatas = [r for r in registro if r["contiene_busqueda"]]
    print(f"\n{len(registro)} peticiones Fetch/XHR; {len(candidatas)} devuelven «{busqueda}».")
    for r in candidatas:
        print(f"  ★ {r['metodo']} {r['estado']} {r['url']}")
    print(f"\nInforme completo en {salida}")
    return 0 if candidatas else 1


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("url")
    ap.add_argument("busqueda", nargs="?", default="Sol Ring")
    ap.add_argument("--salida", default="descubrimiento.json")
    ap.add_argument("--visible", action="store_true", help="ver el navegador (para buscar a mano)")
    a = ap.parse_args()
    return asyncio.run(descubrir(a.url, a.busqueda, a.salida, a.visible))


if __name__ == "__main__":
    raise SystemExit(main())
