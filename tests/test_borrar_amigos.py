"""Botón "Borrar a todos menos a mí" del panel de admin, sin internet.

Comprueba que sin confirmar solo cuenta, que con BORRAR se van las cuentas de los
amigos (y las pendientes) con su lista, su pedido, sus sesiones y sus subastas con
sus avisos e historial, y que el admin, su lista, sus subastas y el historial de
compras se quedan. El contador de registros libres vuelve a cero.

    python tests/test_borrar_amigos.py
"""
from __future__ import annotations

import json
import sqlite3
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from flipwatch.state import Store  # noqa: E402
from flipwatch.subastas_amigos import SubastasAmigos, prefijo  # noqa: E402
from flipwatch.wishlist import Wishlists  # noqa: E402

failures: list[str] = []


def check(nombre: str, ok: bool, detalle: str = "") -> None:
    print(("  ok   " if ok else "  FALLA ") + nombre + ("" if ok else f"  ({detalle})"))
    if not ok:
        failures.append(nombre)


def main() -> int:
    store = Store(":memory:")
    conn: sqlite3.Connection = store.conn
    wl, sub = Wishlists(conn), SubastasAmigos(conn)
    yo = conn.execute("SELECT id FROM wl_personas WHERE es_admin=1").fetchone()["id"]
    ana = wl.crear("Ana")
    beto, _ = wl.registrar("beto", "clave-segura-1")
    wl.fijar("registros_libres", 10)
    pend, aprobada = wl.registrar("caro", "clave-segura-2")
    check("con 10 registros usados, la cuenta nueva queda pendiente", not aprobada)

    ahora = time.time()
    for pid in (yo, ana, beto):
        conn.execute("INSERT INTO wl_deseos (persona_id, juego, carta, creado) VALUES (?,?,?,?)",
                     (pid, "mtg", "Sol Ring", ahora))
        did = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.execute("INSERT INTO wl_pedido (persona_id, deseo_id, sku, cantidad, precio, copia, creado)"
                     " VALUES (?,?,?,?,?,?,?)", (pid, did, f"sku{pid}", 2, 1.5, "{}", ahora))
        aid = sub.agregar(pid, {"carta": "Black Lotus"})
        conn.execute("INSERT INTO offer_state (key, in_stock, first_seen, updated) VALUES (?,?,?,?)",
                     (prefijo(pid, aid) + "x", 1, ahora, ahora))
        wl.nueva_sesion(pid)
    conn.execute("INSERT INTO wl_compras (fecha, detalle, total) VALUES (?,?,?)",
                 (ahora, json.dumps([{"nombre": "Ana"}]), 3.0))
    conn.commit()

    vista = wl.borrar_amigos(confirmar=False)
    check("sin confirmar solo cuenta", vista == {"personas": 3, "pendientes": 1, "cartas": 2, "pedido": 4,
                                                 "subastas": 2}, json.dumps(vista))
    check("sin confirmar no borra nada",
          conn.execute("SELECT COUNT(*) FROM wl_personas").fetchone()[0] == 4)

    wl.borrar_amigos(confirmar=True)
    quedan = [dict(r) for r in conn.execute("SELECT id, es_admin FROM wl_personas")]
    check("solo queda el admin", quedan == [{"id": yo, "es_admin": 1}], json.dumps(quedan))
    for tabla in ("wl_deseos", "wl_pedido", "wl_sesiones", "wl_subastas"):
        ids = {r[0] for r in conn.execute(f"SELECT persona_id FROM {tabla}")}
        check(f"{tabla}: solo quedan filas del admin", ids == {yo}, str(ids))
    claves = [r[0] for r in conn.execute("SELECT key FROM offer_state")]
    check("resultados de subastas: solo los del admin",
          claves and all(k.startswith(f"amigo{yo}-") for k in claves), str(claves))
    check("el historial de compras se queda", conn.execute("SELECT COUNT(*) FROM wl_compras").fetchone()[0] == 1)
    check("el contador de registros libres vuelve a cero", wl.ajuste("registros_libres", 0) == 0)
    _, aprobada = wl.registrar("caro", "clave-segura-2")
    check("después, el mismo usuario se puede volver a registrar y entra directo", aprobada)
    check("con solo el admin, no hay nada más que borrar",
          wl.borrar_amigos(confirmar=False)["personas"] == 1)

    print(f"\n{'TODO OK' if not failures else 'FALLAS: ' + json.dumps(failures, ensure_ascii=False)}")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
