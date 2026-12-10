"""Corrida real de la comparación de precios, sin tocar tu base de datos.

Consulta 95 Game Center, Scryfall (TCGplayer), MTGJSON (Card Kingdom) y
Star City Games para las cartas que le pases y muestra la fila de
comparación de cada copia con existencia en 95 GC.

    python tools/comparar_precios.py "Ketria Triome" "Fierce Guardianship"
"""
from __future__ import annotations

import asyncio
import os
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from flipwatch.adapters.gamecenter95 import GameCenter95Adapter  # noqa: E402
from flipwatch.fetch import Fetcher  # noqa: E402
from flipwatch.precios import Comparador  # noqa: E402
from flipwatch.wishlist import oferta_a_dict  # noqa: E402


def linea(fila: dict) -> str:
    celdas = []
    for f in fila["fuentes"]:
        if f["precio"] is None:
            celdas.append(f"{f['nombre']}: — ({f.get('nota', 'sin precio')})")
            continue
        extra = f["cond"] + (" agotado" if f["agotado"] else "")
        celdas.append(f"{'★ ' if f['barata'] else ''}{f['nombre']}: ${f['precio']:.2f} {extra}")
    out = f"  {fila['impresion']}{' ' + fila['acabado'] if fila['acabado'] else ''}\n    " + " | ".join(celdas)
    if fila["texto"]:
        out += f"\n    → {fila['texto']}"
    for n in fila["notas"]:
        out += f"\n    · {n}"
    return out


async def main(cartas: list[str]) -> int:
    with tempfile.TemporaryDirectory() as tmp:
        os.environ.setdefault("FLIPWATCH_DATA", tmp)
        conn = sqlite3.connect(os.path.join(tmp, "precios.db"))
        conn.row_factory = sqlite3.Row
        async with Fetcher(user_agent="FlipWatchBot/0.1 (monitor personal de stock)",
                           host_intervals={"api.scryfall.com": 0.15}) as f:
            copias: dict[str, list[dict]] = {}
            for carta in cartas:
                ad = GameCenter95Adapter({"name": carta, "card_name": carta, "game": "mtg"}, f)
                copias[carta] = [oferta_a_dict(o) for o in await ad.poll() if o.in_stock]
                print(f"95 Game Center: {carta}: {len(copias[carta])} copias con existencia")
            comp = Comparador(conn, f, nombres=lambda: cartas,
                              copias=lambda: [c for cs in copias.values() for c in cs])
            t = time.time()
            await comp.ciclo()
            print(f"Fuentes consultadas en {time.time() - t:.0f} s: {comp.estado()}\n")
            foto = comp.instantanea()
            for carta in cartas:
                print(carta)
                for c in copias[carta] or [None]:
                    fila = foto.de_copia(carta, c) if c else foto.de_referencia(carta)
                    print(linea(fila) if fila else "  sin datos")
                print()
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main(sys.argv[1:] or ["Ketria Triome", "Fierce Guardianship"])))
