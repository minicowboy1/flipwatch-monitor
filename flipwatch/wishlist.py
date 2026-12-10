"""Wishlists de un grupo de amigos que hace pedidos juntos a 95 Game Center.

Cada persona tiene un link secreto (`/a/<token>`) con el que edita solo su
lista, y uno corto con su nombre (`/David`) que abre la misma página. Con una
cuenta que crea la propia persona desde su link (usuario + contraseña, guardada
con hash) entra desde el login de la raíz, y su usuario pasa a ser su link corto.
Con cuenta, el link corto pide iniciar sesión; el dispositivo puede recordarla. Todas las listas se consolidan en búsquedas únicas por (juego, carta):
si tres amigos quieren Sol Ring, la tienda se consulta una vez. Las búsquedas
usan el mismo adaptador `gamecenter95` que los monitores, sin filtros; los
filtros de cada persona (ediciones, condiciones, precio máximo) se aplican
después, al armar el pedido.

  Personas   wl_personas  nombre, token, activo, es_admin, visitas
  Deseos     wl_deseos    carta + juego + filtros + cantidad, de una persona
  Búsquedas  wl_busquedas resultado de la tienda por (juego, carta)
  SKUs       wl_skus      desde cuándo hay existencia de cada SKU ("nuevo")
  Pedido     wl_pedido    lo que cada persona confirmó: copia exacta (SKU), cantidad
                          y el precio que vio al agregarla
  Compras    wl_compras   historial: fecha, cartas por persona y total

Nada entra solo al pedido: cada persona elige en "Mi lista" la copia exacta y
la cantidad. Si después esa copia se agota, baja de existencia o cambia de
precio, sigue en el pedido con un aviso.
"""
from __future__ import annotations

import asyncio
import csv
import hashlib
import hmac
import io
import json
import logging
import os
import re
import secrets
import sqlite3
import time
import unicodedata
from dataclasses import dataclass, field
from typing import Any, Optional
from urllib.parse import quote

from .adapters.base import normalizar
from .adapters.gamecenter95 import JUEGOS, GameCenter95Adapter, nombre_en_catalogo

log = logging.getLogger("flipwatch.wishlist")

SCRYFALL = os.environ.get("SCRYFALL_BASE", "https://api.scryfall.com").rstrip("/")

SCHEMA = """
CREATE TABLE IF NOT EXISTS wl_personas (
    id            INTEGER PRIMARY KEY,
    nombre        TEXT NOT NULL,
    token         TEXT NOT NULL UNIQUE,
    activo        INTEGER NOT NULL DEFAULT 1,
    es_admin      INTEGER NOT NULL DEFAULT 0,
    creado        REAL NOT NULL,
    visita        REAL,
    visita_previa REAL
);
CREATE TABLE IF NOT EXISTS wl_deseos (
    id          INTEGER PRIMARY KEY,
    persona_id  INTEGER NOT NULL,
    juego       TEXT NOT NULL,
    carta       TEXT NOT NULL,
    ediciones   TEXT NOT NULL DEFAULT '[]',
    condiciones TEXT NOT NULL DEFAULT '[]',
    precio_max  REAL,
    cantidad    INTEGER NOT NULL DEFAULT 1,
    creado      REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_wl_deseos_persona ON wl_deseos(persona_id);
CREATE TABLE IF NOT EXISTS wl_busquedas (
    clave    TEXT PRIMARY KEY,
    juego    TEXT NOT NULL,
    carta    TEXT NOT NULL,
    ofertas  TEXT NOT NULL DEFAULT '[]',
    revisado REAL,
    error    TEXT,
    actualizado REAL
);
CREATE TABLE IF NOT EXISTS wl_skus (
    sku              TEXT PRIMARY KEY,
    cantidad         INTEGER NOT NULL,
    disponible_desde REAL
);
CREATE TABLE IF NOT EXISTS wl_sesiones (
    token_hash TEXT PRIMARY KEY,
    persona_id INTEGER NOT NULL,
    creado     REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS wl_ajustes (
    clave TEXT PRIMARY KEY,
    valor TEXT
);
CREATE TABLE IF NOT EXISTS wl_pedido (
    id         INTEGER PRIMARY KEY,
    persona_id INTEGER NOT NULL,
    deseo_id   INTEGER NOT NULL,
    sku        TEXT NOT NULL,
    cantidad   INTEGER NOT NULL,
    precio     REAL NOT NULL,
    copia      TEXT NOT NULL,
    creado     REAL NOT NULL,
    UNIQUE (deseo_id, sku)
);
CREATE TABLE IF NOT EXISTS wl_compras (
    id      INTEGER PRIMARY KEY,
    fecha   REAL NOT NULL,
    detalle TEXT NOT NULL,
    total   REAL NOT NULL
);
"""

#: juegos que se pueden elegir, con su nombre para la gente
NOMBRES_JUEGO = {
    "mtg": "Magic", "pokemon": "Pokémon", "lorcana": "Lorcana",
    "star_wars": "Star Wars Unlimited", "one_piece": "One Piece", "riftbound": "Riftbound",
}
CONDICIONES = ["NM", "SP", "LP", "MP", "HP", "D"]
INTERVALO_MIN = 45


def clave_busqueda(juego: str, carta: str) -> str:
    return f"{juego}|{normalizar(carta).strip()}"


def _lista(v: Any) -> list[str]:
    if isinstance(v, list):
        return [str(x).strip() for x in v if str(x).strip()]
    return [x.strip() for x in str(v or "").split(",") if x.strip()]


def _num(v: Any) -> Optional[float]:
    try:
        n = float(str(v).replace(",", ".").replace("$", "")) if v not in (None, "") else None
    except ValueError:
        raise ValueError(f"«{v}» no es un número") from None
    return n if n is None or n > 0 else None


def _cantidad(v: Any) -> int:
    try:
        n = int(float(v or 1))
    except (TypeError, ValueError):
        raise ValueError(f"«{v}» no es una cantidad") from None
    if not 1 <= n <= 99:
        raise ValueError("La cantidad va de 1 a 99.")
    return n


# ---------------------------------------------------------------------------
# Listas en texto (Moxfield, Archidekt, MTGO, Arena o una carta por renglón)
# ---------------------------------------------------------------------------

ENCABEZADOS = {
    "commander", "commanders", "deck", "decklist", "main", "mainboard", "main deck",
    "sideboard", "side", "maybeboard", "maybe", "considering", "companion", "companions",
    "tokens", "token", "lands", "land", "creatures", "creature", "instants", "instant",
    "sorceries", "sorcery", "artifacts", "artifact", "enchantments", "enchantment",
    "planeswalkers", "planeswalker", "battles", "battle", "other", "others", "about",
    "wishlist", "attractions", "stickers", "outside the game",
}
_CANTIDAD_RE = re.compile(r"^(\d+)\s*[xX]?\s+(.+)$")
_EDICION_RE = re.compile(r"\s+[(\[]([A-Za-z0-9]{2,6})[)\]](?:\s+([A-Za-z0-9★\-]+))?\s*$")
_MARCA_RE = re.compile(r"\s*\*[A-Za-z]{1,6}\*")
_ENCABEZADO_RE = re.compile(r"^(.+?)\s*(?:\(\d+\))?\s*:?$")


@dataclass
class Linea:
    numero: int                 # renglón en el texto original, empezando en 1
    texto: str
    cantidad: int = 1
    nombre: str = ""
    edicion: str = ""           # código de edición, si la línea lo trae: "C14"
    coleccion: str = ""         # número de colección: "270"
    estado: str = "pendiente"   # pendiente | ok | corregida | no_reconocida
    original: str = ""          # el nombre tal como venía

    def a_dict(self) -> dict[str, Any]:
        return {"numero": self.numero, "texto": self.texto, "cantidad": self.cantidad,
                "nombre": self.nombre, "edicion": self.edicion, "coleccion": self.coleccion,
                "estado": self.estado, "original": self.original}


def leer_lista(texto: str) -> tuple[list[Linea], int]:
    """Devuelve (líneas con carta, cuántas se ignoraron por ser encabezados o comentarios)."""
    lineas: list[Linea] = []
    ignoradas = 0
    for i, crudo in enumerate(texto.splitlines(), start=1):
        t = crudo.strip().lstrip("﻿")
        if not t:
            continue
        if t.startswith(("//", "#")):
            ignoradas += 1
            continue
        t = re.sub(r"^SB:\s*", "", t, flags=re.I)            # prefijo de sideboard de MTGO
        m = _CANTIDAD_RE.match(t)
        cantidad, resto = (int(m.group(1)), m.group(2)) if m else (1, t)
        if not m:
            enc = _ENCABEZADO_RE.match(t)
            if enc and enc.group(1).strip().lower() in ENCABEZADOS:
                ignoradas += 1
                continue
        resto = _MARCA_RE.sub("", resto).strip()               # *F*, *E*, *CMDR*…
        edicion = coleccion = ""
        if e := _EDICION_RE.search(resto):
            edicion, coleccion = e.group(1).upper(), e.group(2) or ""
            resto = resto[:e.start()].strip()
        resto = re.sub(r"\s*/{1,2}\s*", " // ", resto) if "/" in resto else resto
        if not resto or cantidad < 1:
            ignoradas += 1
            continue
        lineas.append(Linea(numero=i, texto=crudo.strip(), cantidad=min(cantidad, 99),
                            nombre=resto, original=resto, edicion=edicion, coleccion=coleccion))
    return lineas, ignoradas


async def validar_magic(fetcher, lineas: list[Linea]) -> None:
    """Nombre canónico en inglés vía Scryfall: /cards/collection de 75 en 75 y,
    para lo que no encuentre, /cards/named?fuzzy (corrige erratas)."""
    pendientes = [ln for ln in lineas if ln.estado == "pendiente"]
    for i in range(0, len(pendientes), 75):
        lote = pendientes[i:i + 75]
        status, data = await fetcher.post_json_datos(
            f"{SCRYFALL}/cards/collection", {"identifiers": [{"name": ln.nombre} for ln in lote]})
        if status != 200 or not isinstance(data, dict):
            log.warning("Scryfall /cards/collection: HTTP %s %s", status, str(data)[:200])
            detalle = {0: "sin conexión", 429: "pidió bajar el ritmo"}.get(status, f"HTTP {status}")
            raise RuntimeError(f"Scryfall no respondió ({detalle}); intenta de nuevo en un momento.")
        faltan = {normalizar(nf.get("name", "")) for nf in data.get("not_found", [])}
        encontradas = iter(data.get("data", []))
        for ln in lote:
            if normalizar(ln.nombre) in faltan:
                continue
            carta = next(encontradas, None)
            if carta:
                _resolver(ln, carta.get("name", ""))
    # lo que la colección no reconoce: búsqueda difusa, una por una (con tope)
    for ln in [x for x in lineas if x.estado == "pendiente"][:40]:
        data = await fetcher.json(f"{SCRYFALL}/cards/named?fuzzy={quote(ln.nombre)}", api=True)
        if data and data.get("name"):
            _resolver(ln, data["name"])
    for ln in lineas:
        if ln.estado == "pendiente":
            ln.estado = "no_reconocida"


def _resolver(ln: Linea, canonico: str) -> None:
    """Scryfall devuelve las dobles como "A // B": si la línea traía solo "A", vale igual.
    Una diferencia de acentos o mayúsculas ("Fili" por "Fíli") tampoco cuenta como corrección."""
    iguales = normalizar(ln.original) in (normalizar(canonico), normalizar(canonico.split(" // ")[0]))
    ln.nombre = canonico
    ln.estado = "ok" if iguales else "corregida"


async def validar_tienda(fetcher, lineas: list[Linea], juego: str) -> None:
    """Para juegos que Scryfall no cubre: el nombre debe existir en el catálogo de la tienda."""
    for ln in lineas:
        if ln.estado != "pendiente":
            continue
        nombre = await nombre_en_catalogo(fetcher, ln.nombre, juego)
        if nombre:
            ln.nombre, ln.estado = nombre, "ok"
        else:
            ln.estado = "no_reconocida"


async def validar(fetcher, lineas: list[Linea], juego: str) -> None:
    if juego == "mtg":
        await validar_magic(fetcher, lineas)
    else:
        await validar_tienda(fetcher, lineas, juego)


# ---------------------------------------------------------------------------
# Datos
# ---------------------------------------------------------------------------

class Wishlists:
    def __init__(self, conn: sqlite3.Connection, nombre_admin: str = "Yo"):
        self.conn = conn
        self.conn.executescript(SCHEMA)
        columnas = {c["name"] for c in self.conn.execute("PRAGMA table_info(wl_personas)")}
        for col, tipo in (("usuario", "TEXT"), ("clave_hash", "TEXT"), ("pendiente", "INTEGER NOT NULL DEFAULT 0")):
            if col not in columnas:
                self.conn.execute(f"ALTER TABLE wl_personas ADD COLUMN {col} {tipo}")
        if "actualizado" not in {c["name"] for c in self.conn.execute("PRAGMA table_info(wl_busquedas)")}:
            # cuándo se leyeron de la tienda las ofertas guardadas (distinto de `revisado`
            # cuando la última revisión falló y se muestra lo anterior)
            self.conn.execute("ALTER TABLE wl_busquedas ADD COLUMN actualizado REAL")
            self.conn.execute("UPDATE wl_busquedas SET actualizado=revisado WHERE error IS NULL")
        if self.ajuste("version_precios", 1) < 2:
            # antes se guardaba el precio de lista de la tienda, no el de venta:
            # se descarta lo guardado y el revisor vuelve a consultar todo al arrancar
            self.conn.execute("UPDATE wl_busquedas SET ofertas='[]', revisado=NULL")
            self.conn.execute("DELETE FROM wl_ajustes WHERE clave='ultima_revision'")
            self.fijar("version_precios", 2)
        if not self.conn.execute("SELECT 1 FROM wl_personas WHERE es_admin=1").fetchone():
            self.conn.execute(
                "INSERT INTO wl_personas (nombre, token, es_admin, creado) VALUES (?,?,1,?)",
                (nombre_admin, nuevo_token(), time.time()))
        self.conn.commit()

    # ---------- ajustes ----------

    def ajuste(self, clave: str, defecto: Any = None) -> Any:
        row = self.conn.execute("SELECT valor FROM wl_ajustes WHERE clave=?", (clave,)).fetchone()
        return json.loads(row["valor"]) if row else defecto

    def fijar(self, clave: str, valor: Any) -> None:
        self.conn.execute("INSERT INTO wl_ajustes (clave, valor) VALUES (?,?) ON CONFLICT(clave)"
                          " DO UPDATE SET valor=excluded.valor", (clave, json.dumps(valor)))
        self.conn.commit()

    @property
    def intervalo_min(self) -> int:
        return int(self.ajuste("intervalo_min", INTERVALO_MIN))

    # ---------- personas ----------

    def personas(self) -> list[sqlite3.Row]:
        return list(self.conn.execute(
            "SELECT p.*, (SELECT COUNT(*) FROM wl_deseos d WHERE d.persona_id=p.id) AS deseos"
            " FROM wl_personas p ORDER BY p.es_admin DESC, p.nombre COLLATE NOCASE"))

    def persona(self, pid: int) -> Optional[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM wl_personas WHERE id=?", (pid,)).fetchone()

    def por_token(self, token: str) -> Optional[sqlite3.Row]:
        if not token or len(token) < 20:
            return None
        row = self.conn.execute("SELECT * FROM wl_personas WHERE token=?", (token,)).fetchone()
        if row is None or not row["activo"] or not secrets.compare_digest(row["token"], token):
            return None
        return row

    def cortos(self) -> dict[int, str]:
        """Link corto de cada persona: su usuario si ya creó cuenta, si no su nombre.
        Si dos dan el mismo, ninguno tiene."""
        por_clave: dict[str, list[tuple[int, str]]] = {}
        for p in self.conn.execute("SELECT id, nombre, usuario FROM wl_personas"):
            corto = p["usuario"] or link_corto(p["nombre"])
            if corto and corto.lower() not in RESERVADOS:
                por_clave.setdefault(corto.lower(), []).append((p["id"], corto))
        return {g[0][0]: g[0][1] for g in por_clave.values() if len(g) == 1}

    def por_corto(self, texto: str) -> Optional[sqlite3.Row]:
        clave = link_corto(texto).lower()
        pid = next((i for i, c in self.cortos().items() if c.lower() == clave), None) if clave else None
        row = self.persona(pid) if pid is not None else None
        return row if row is not None and row["activo"] else None

    def _usuario_libre(self, usuario: Any, pid: int = 0) -> str:
        usuario = str(usuario or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9]{3,20}", usuario):
            raise ValueError("El usuario va de 3 a 20 letras o números, sin espacios ni acentos.")
        if usuario.lower() in RESERVADOS:
            raise ValueError("Ese usuario no se puede usar. Elige otro.")
        for p in self.conn.execute("SELECT nombre, usuario FROM wl_personas WHERE id<>?", (pid,)):
            if (p["usuario"] or link_corto(p["nombre"])).lower() == usuario.lower():
                raise ValueError("Ese usuario ya está ocupado. Elige otro.")
        return usuario

    def crear_cuenta(self, pid: int, usuario: str, clave: str) -> str:
        """Desde su link, la persona elige su usuario (que será su link corto) y su contraseña."""
        usuario = self._usuario_libre(usuario, pid)
        self._editar_persona(pid, "clave_hash", hash_clave(_clave_valida(clave)))
        self._editar_persona(pid, "usuario", usuario)
        return usuario

    def registrar(self, usuario: str, clave: str) -> tuple[int, bool]:
        """Registro abierto desde la página principal. Los primeros REGISTROS_LIBRES
        entran directo; los demás quedan pendientes hasta que el admin los aprueba.
        Devuelve (id, aprobada)."""
        usuario = self._usuario_libre(usuario)
        clave_hash = hash_clave(_clave_valida(clave))
        libres = int(self.ajuste("registros_libres", 0))
        aprobada = libres < REGISTROS_LIBRES
        if not aprobada and self.conn.execute(
                "SELECT COUNT(*) FROM wl_personas WHERE pendiente=1").fetchone()[0] >= MAX_PENDIENTES:
            raise ValueError("Hay muchas cuentas esperando aprobación. Inténtalo más tarde.")
        cur = self.conn.execute(
            "INSERT INTO wl_personas (nombre, token, activo, pendiente, usuario, clave_hash, creado)"
            " VALUES (?,?,?,?,?,?,?)",
            (usuario, nuevo_token(), int(aprobada), int(not aprobada), usuario, clave_hash, time.time()))
        if aprobada:
            self.fijar("registros_libres", libres + 1)
        self.conn.commit()
        return int(cur.lastrowid), aprobada

    # ---------- sesiones: el dispositivo recuerda a la persona ----------

    def nueva_sesion(self, pid: int) -> str:
        token = secrets.token_urlsafe(32)
        self.conn.execute("INSERT INTO wl_sesiones (token_hash, persona_id, creado) VALUES (?,?,?)",
                          (_hash_sesion(token), pid, time.time()))
        self.conn.commit()
        return token

    def por_sesion(self, token: str) -> Optional[sqlite3.Row]:
        if not token:
            return None
        row = self.conn.execute(
            "SELECT p.* FROM wl_sesiones s JOIN wl_personas p ON p.id=s.persona_id"
            " WHERE s.token_hash=? AND p.activo=1", (_hash_sesion(token),)).fetchone()
        return row

    def cerrar_sesion(self, token: str) -> None:
        self.conn.execute("DELETE FROM wl_sesiones WHERE token_hash=?", (_hash_sesion(token or ""),))
        self.conn.commit()

    def aprobar(self, pid: int) -> None:
        self.conn.execute("UPDATE wl_personas SET pendiente=0, activo=1 WHERE id=? AND pendiente=1", (pid,))
        self.conn.commit()

    def rechazar(self, pid: int) -> None:
        if self.conn.execute("DELETE FROM wl_personas WHERE id=? AND pendiente=1", (pid,)).rowcount:
            self.conn.execute("DELETE FROM wl_sesiones WHERE persona_id=?", (pid,))
        self.conn.commit()

    def pendiente(self, usuario: str) -> bool:
        return bool(self.conn.execute(
            "SELECT 1 FROM wl_personas WHERE pendiente=1 AND lower(usuario)=lower(?)", (str(usuario or "").strip(),)
        ).fetchone())

    def entrar(self, usuario: str, clave: str) -> Optional[sqlite3.Row]:
        """Usuario = su link corto (sin distinguir mayúsculas). None si no coincide."""
        persona = self.por_corto(usuario)
        if persona is None or not persona["clave_hash"] or not clave_valida(str(clave or ""), persona["clave_hash"]):
            return None
        return persona

    def crear(self, nombre: str) -> int:
        nombre = _nombre_valido(nombre)
        cur = self.conn.execute("INSERT INTO wl_personas (nombre, token, creado) VALUES (?,?,?)",
                                (nombre, nuevo_token(), time.time()))
        self.conn.commit()
        return int(cur.lastrowid)

    def renombrar(self, pid: int, nombre: str) -> None:
        self._editar_persona(pid, "nombre", _nombre_valido(nombre))

    def activar(self, pid: int, activo: bool) -> None:
        p = self.persona(pid)
        if p is not None and p["es_admin"] and not activo:
            raise ValueError("Tu propia lista no se puede desactivar.")
        self._editar_persona(pid, "activo", int(bool(activo)))

    def regenerar_token(self, pid: int) -> str:
        token = nuevo_token()
        self._editar_persona(pid, "token", token)
        return token

    def _editar_persona(self, pid: int, campo: str, valor: Any) -> None:
        cur = self.conn.execute(f"UPDATE wl_personas SET {campo}=? WHERE id=?", (valor, pid))
        self.conn.commit()
        if not cur.rowcount:
            raise KeyError("No existe esa persona.")

    def registrar_visita(self, pid: int) -> None:
        """Lo "nuevo" se mide contra la visita anterior; la primera no marca nada."""
        ahora = time.time()
        self.conn.execute("UPDATE wl_personas SET visita_previa=COALESCE(visita, ?), visita=? WHERE id=?",
                          (ahora, ahora, pid))
        self.conn.commit()

    # ---------- deseos ----------

    def deseos(self, pid: Optional[int] = None) -> list[dict[str, Any]]:
        sql = "SELECT * FROM wl_deseos" + (" WHERE persona_id=?" if pid is not None else "") + " ORDER BY id"
        return [_deseo(r) for r in self.conn.execute(sql, (pid,) if pid is not None else ())]

    def deseo(self, did: int, pid: int) -> Optional[dict[str, Any]]:
        """Solo lo encuentra si es de esa persona: así nadie toca la lista de otro."""
        r = self.conn.execute("SELECT * FROM wl_deseos WHERE id=? AND persona_id=?", (did, pid)).fetchone()
        return _deseo(r) if r else None

    def agregar(self, pid: int, d: dict[str, Any]) -> tuple[int, str]:
        juego = _juego(d.get("juego"))
        carta = (d.get("carta") or "").strip()
        if not carta:
            raise ValueError("Falta el nombre de la carta.")
        campos = _filtros(d)
        cur = self.conn.execute(
            "INSERT INTO wl_deseos (persona_id, juego, carta, ediciones, condiciones, precio_max,"
            " cantidad, creado) VALUES (?,?,?,?,?,?,?,?)",
            (pid, juego, carta, json.dumps(campos["ediciones"]), json.dumps(campos["condiciones"]),
             campos["precio_max"], campos["cantidad"], time.time()))
        self.conn.commit()
        return int(cur.lastrowid), clave_busqueda(juego, carta)

    def editar(self, did: int, pid: int, d: dict[str, Any]) -> None:
        if self.deseo(did, pid) is None:
            raise KeyError("Esa carta no está en tu lista.")
        campos = _filtros(d)
        self.conn.execute(
            "UPDATE wl_deseos SET ediciones=?, condiciones=?, precio_max=?, cantidad=?"
            " WHERE id=? AND persona_id=?",
            (json.dumps(campos["ediciones"]), json.dumps(campos["condiciones"]),
             campos["precio_max"], campos["cantidad"], did, pid))
        self.conn.commit()

    def borrar(self, did: int, pid: int) -> None:
        cur = self.conn.execute("DELETE FROM wl_deseos WHERE id=? AND persona_id=?", (did, pid))
        self.conn.execute("DELETE FROM wl_pedido WHERE deseo_id=? AND persona_id=?", (did, pid))
        self.conn.commit()
        if not cur.rowcount:
            raise KeyError("Esa carta no está en tu lista.")

    def importar(self, pid: int, items: list[dict[str, Any]], juego: str, reemplazar: bool,
                 lote: dict[str, Any]) -> list[str]:
        """Guarda un lote ya validado. Devuelve las claves de búsqueda que tocó."""
        juego = _juego(juego)
        base = _filtros({"condiciones": lote.get("condiciones"), "precio_max": lote.get("precio_max")})
        if reemplazar:
            self.conn.execute("DELETE FROM wl_deseos WHERE persona_id=?", (pid,))
            self.conn.execute("DELETE FROM wl_pedido WHERE persona_id=?", (pid,))
        existentes = {clave_busqueda(d["juego"], d["carta"]): d for d in self.deseos(pid)}
        claves = []
        for it in items:
            carta = (it.get("nombre") or "").strip()
            if not carta:
                continue
            n = _cantidad(it.get("cantidad"))
            ediciones = [it["edicion"]] if it.get("edicion") else []
            clave = clave_busqueda(juego, carta)
            if (prev := existentes.get(clave)) is not None:
                # la misma carta dos veces: se suma, y si ambas piden edición se aceptan las dos
                eds = prev["ediciones"] + [e for e in ediciones if e not in prev["ediciones"]] \
                    if prev["ediciones"] and ediciones else []
                prev["cantidad"] = min(99, prev["cantidad"] + n)
                prev["ediciones"] = eds
                self.conn.execute("UPDATE wl_deseos SET cantidad=?, ediciones=? WHERE id=?",
                                  (prev["cantidad"], json.dumps(eds), prev["id"]))
            else:
                cur = self.conn.execute(
                    "INSERT INTO wl_deseos (persona_id, juego, carta, ediciones, condiciones,"
                    " precio_max, cantidad, creado) VALUES (?,?,?,?,?,?,?,?)",
                    (pid, juego, carta, json.dumps(ediciones), json.dumps(base["condiciones"]),
                     base["precio_max"], n, time.time()))
                existentes[clave] = {"id": cur.lastrowid, "cantidad": n, "ediciones": ediciones}
            claves.append(clave)
        self.conn.commit()
        return claves

    # ---------- búsquedas ----------

    def claves_activas(self) -> list[tuple[str, str, str]]:
        """(clave, juego, carta) de todas las listas de personas activas, sin repetir."""
        vistas: dict[str, tuple[str, str, str]] = {}
        for r in self.conn.execute(
                "SELECT d.juego, d.carta FROM wl_deseos d JOIN wl_personas p ON p.id=d.persona_id"
                " WHERE p.activo=1 ORDER BY d.id"):
            vistas.setdefault(clave_busqueda(r["juego"], r["carta"]), (
                clave_busqueda(r["juego"], r["carta"]), r["juego"], r["carta"]))
        return list(vistas.values())

    def sin_revisar(self, claves: list[str]) -> list[str]:
        hechas = {r["clave"] for r in self.conn.execute("SELECT clave FROM wl_busquedas")}
        return [c for c in claves if c not in hechas]

    def busquedas(self) -> dict[str, dict[str, Any]]:
        return {r["clave"]: {"ofertas": json.loads(r["ofertas"]), "revisado": r["revisado"],
                             "error": r["error"], "actualizado": r["actualizado"]}
                for r in self.conn.execute("SELECT * FROM wl_busquedas")}

    def guardar_busqueda(self, clave: str, juego: str, carta: str, ofertas: list[dict[str, Any]],
                         error: Optional[str], datos_de: Optional[float] = None) -> None:
        """datos_de: cuándo se leyeron de verdad las ofertas, si son más viejas que
        esta revisión (la tienda no respondió alguna ficha y se usó la anterior)."""
        ahora = time.time()
        primera = self.conn.execute("SELECT revisado FROM wl_busquedas WHERE clave=?",
                                    (clave,)).fetchone() is None
        for o in ofertas:
            row = self.conn.execute("SELECT cantidad, disponible_desde FROM wl_skus WHERE sku=?",
                                    (o["sku"],)).fetchone()
            desde = row["disponible_desde"] if row else None
            if o["cantidad"] <= 0:
                desde = None
            elif desde is None:
                # la primera revisión de una carta solo aprende: lo que ya había no es "nuevo"
                desde = 0.0 if primera else ahora
            self.conn.execute(
                "INSERT INTO wl_skus (sku, cantidad, disponible_desde) VALUES (?,?,?)"
                " ON CONFLICT(sku) DO UPDATE SET cantidad=excluded.cantidad,"
                " disponible_desde=excluded.disponible_desde", (o["sku"], o["cantidad"], desde))
        con_stock = [o for o in ofertas if o["cantidad"] > 0]
        if error is not None and not ofertas:
            # un fallo de red no borra lo último que se supo
            self.conn.execute(
                "INSERT INTO wl_busquedas (clave, juego, carta, revisado, error) VALUES (?,?,?,?,?)"
                " ON CONFLICT(clave) DO UPDATE SET revisado=excluded.revisado, error=excluded.error",
                (clave, juego, carta, ahora, error))
        else:
            self.conn.execute(
                "INSERT INTO wl_busquedas (clave, juego, carta, ofertas, revisado, error, actualizado)"
                " VALUES (?,?,?,?,?,?,?) ON CONFLICT(clave) DO UPDATE SET ofertas=excluded.ofertas,"
                " revisado=excluded.revisado, error=excluded.error, actualizado=excluded.actualizado",
                (clave, juego, carta, json.dumps(con_stock, ensure_ascii=False), ahora, error,
                 datos_de or ahora))
        self.conn.commit()

    def desde_skus(self) -> dict[str, Optional[float]]:
        return {r["sku"]: r["disponible_desde"] for r in self.conn.execute(
            "SELECT sku, disponible_desde FROM wl_skus WHERE cantidad > 0")}

    # ---------- pedido: solo lo que cada persona confirma ----------

    def _oferta(self, d: dict[str, Any], sku: str) -> Optional[dict[str, Any]]:
        b = self.busquedas().get(clave_busqueda(d["juego"], d["carta"])) or {}
        return next((o for o in b.get("ofertas", []) if o.get("sku") == sku and o.get("cantidad", 0) > 0), None)

    def pedir(self, pid: int, did: int, sku: str, cantidad: Any) -> None:
        """Agrega (o actualiza) una copia exacta al pedido con el precio de ahora."""
        d = self.deseo(did, pid)
        if d is None:
            raise KeyError("Esa carta no está en tu lista.")
        o = self._oferta(d, str(sku or ""))
        if o is None:
            raise ValueError("Esa copia ya no está disponible en la tienda.")
        n = _cantidad(cantidad)
        if n > o["cantidad"]:
            raise ValueError(f"Solo hay {o['cantidad']} de esa copia en la tienda.")
        copia = {k: o.get(k) for k in ("carta", "edicion", "codigo", "numero", "condicion", "foil",
                                       "idioma", "imagen")}
        self.conn.execute(
            "INSERT INTO wl_pedido (persona_id, deseo_id, sku, cantidad, precio, copia, creado)"
            " VALUES (?,?,?,?,?,?,?) ON CONFLICT(deseo_id, sku) DO UPDATE SET cantidad=excluded.cantidad,"
            " precio=excluded.precio, copia=excluded.copia",
            (pid, did, o["sku"], n, o["precio"], json.dumps(copia, ensure_ascii=False), time.time()))
        self.conn.commit()

    def quitar_pedido(self, pid: int, rid: int) -> None:
        cur = self.conn.execute("DELETE FROM wl_pedido WHERE id=? AND persona_id=?", (rid, pid))
        self.conn.commit()
        if not cur.rowcount:
            raise KeyError("Esa carta no está en tu pedido.")

    def _renglones(self) -> list[dict[str, Any]]:
        return [{"id": r["id"], "persona_id": r["persona_id"], "deseo_id": r["deseo_id"], "sku": r["sku"],
                 "cantidad": r["cantidad"], "precio_pedido": r["precio"], **json.loads(r["copia"])}
                for r in self.conn.execute("SELECT * FROM wl_pedido ORDER BY id")]

    def pedido(self, visor_desde: Optional[float]) -> dict[str, Any]:
        """Las listas con lo que hay en la tienda, y el pedido del grupo.

        filas:    un deseo por renglón, con todas sus opciones en existencia (para "Mi lista")
                  y lo que esa persona ya puso en el pedido (`pedidas`).
        personas: el pedido de cada quien, un renglón por copia confirmada, con sus avisos:
                  agotada, queda menos de lo pedido, cambió de precio o conflicto (varias
                  personas piden la misma copia y no alcanza).
        """
        busq = self.busquedas()
        desde = self.desde_skus()
        personas = [p for p in self.personas() if p["activo"]]
        activos = {p["id"] for p in personas}
        nombres = {p["id"]: p["nombre"] for p in personas}
        filas: list[dict[str, Any]] = []
        por_deseo: dict[int, dict[str, Any]] = {}
        existencia: dict[str, dict[str, Any]] = {}
        for p in personas:
            for d in self.deseos(p["id"]):
                b = busq.get(clave_busqueda(d["juego"], d["carta"]))
                opciones, copias, faltan = _repartir(d, (b or {}).get("ofertas", []))
                for o in (b or {}).get("ofertas", []):
                    if o.get("cantidad", 0) > 0:
                        existencia[o["sku"]] = o
                for o in opciones:
                    ds = desde.get(o["sku"])
                    o["nuevo"] = bool(visor_desde and ds and ds > visor_desde)
                # completa / parcial: hay dentro del tope · arriba_precio: hay, pero
                # todo pasa del tope · sin_stock: ninguna copia con existencia
                estado = ("pendiente" if b is None or b["revisado"] is None
                          else "error" if b["error"] and not b["ofertas"]
                          else "completa" if copias and not faltan
                          else "parcial" if copias
                          else "arriba_precio" if opciones else "sin_stock")
                barata = opciones[0] if opciones else None
                exceso = round(barata["precio"] - d["precio_max"], 2) \
                    if estado == "arriba_precio" and d["precio_max"] is not None else None
                fila = {**d, "persona_id": p["id"], "opciones": opciones, "copias": copias,
                        "faltan": faltan, "estado": estado, "pedidas": [],
                        "mas_barata": barata["precio"] if barata else None, "exceso": exceso,
                        "error": (b or {}).get("error"), "revisado": (b or {}).get("revisado"),
                        "actualizado": (b or {}).get("actualizado")}
                filas.append(fila)
                por_deseo[d["id"]] = fila

        renglones = [r for r in self._renglones() if r["persona_id"] in activos and r["deseo_id"] in por_deseo]
        demanda: dict[str, list[dict[str, Any]]] = {}
        for r in renglones:
            demanda.setdefault(r["sku"], []).append(r)
        for r in renglones:
            fila = por_deseo[r["deseo_id"]]
            r["juego"] = fila["juego"]
            r["carta"] = fila["carta"]                 # el nombre de la lista, no el de la tienda
            actual = existencia.get(r["sku"])
            avisos = []
            r["agotada"] = actual is None
            r["hay"] = actual["cantidad"] if actual else 0
            r["precio"] = actual["precio"] if actual else r["precio_pedido"]
            if actual is None:
                avisos.append({"tipo": "agotada", "texto": "Se agotó en la tienda"})
            else:
                if actual["cantidad"] < r["cantidad"]:
                    avisos.append({"tipo": "stock", "texto": f"Solo quedan {actual['cantidad']} (pediste {r['cantidad']})"})
                if abs(actual["precio"] - r["precio_pedido"]) > 0.004:
                    avisos.append({"tipo": "precio", "texto": f"Cambió de precio: antes ${r['precio_pedido']:.2f},"
                                                              f" ahora ${actual['precio']:.2f}"})
                otros = demanda[r["sku"]]
                piden = sum(x["cantidad"] for x in otros)
                quienes = {x["persona_id"] for x in otros}
                if len(quienes) > 1 and piden > actual["cantidad"]:
                    r["conflicto"] = {"piden": piden, "hay": actual["cantidad"],
                                      "con": sorted({nombres[x["persona_id"]] for x in otros
                                                     if x["persona_id"] != r["persona_id"]})}
                    avisos.append({"tipo": "conflicto", "texto": f"Conflicto: piden {piden} y hay {actual['cantidad']}"
                                                                 f" (también {', '.join(r['conflicto']['con'])})"})
            r["avisos"] = avisos
            fila["pedidas"].append(r)

        grupo = []
        for p in personas:
            suyas = [r for r in renglones if r["persona_id"] == p["id"]]
            suyas.sort(key=lambda r: (r["carta"].lower(), r["id"]))
            grupo.append({
                "id": p["id"], "nombre": p["nombre"], "es_admin": bool(p["es_admin"]),
                "cartas": suyas,
                "copias": sum(r["cantidad"] for r in suyas),
                "subtotal": round(sum(r["precio"] * r["cantidad"] for r in suyas if not r["agotada"]), 2),
                "avisos": sum(1 for r in suyas if r["avisos"]),
                "conflictos": sum(1 for r in suyas if r.get("conflicto")),
            })
        return {"personas": grupo, "filas": filas,
                "total": round(sum(g["subtotal"] for g in grupo), 2),
                "copias": sum(g["copias"] for g in grupo),
                "avisos": sum(g["avisos"] for g in grupo),
                "conflictos": len({r["sku"] for r in renglones if r.get("conflicto")})}

    def marcar_comprado(self) -> dict[str, Any]:
        """Vacía el pedido, descuenta de cada wishlist lo comprado y guarda la compra en el historial.
        Lo agotado no se cuenta como comprado: sale del pedido, pero se queda en la lista."""
        pedido = self.pedido(None)
        if not any(g["cartas"] for g in pedido["personas"]):
            raise ValueError("El pedido está vacío.")
        detalle = []
        for g in pedido["personas"]:
            compradas = [r for r in g["cartas"] if not r["agotada"]]
            for r in compradas:
                self.conn.execute("UPDATE wl_deseos SET cantidad = cantidad - ? WHERE id=?", (r["cantidad"], r["deseo_id"]))
            if compradas:
                detalle.append({"nombre": g["nombre"], "subtotal": g["subtotal"],
                                "cartas": [{k: r.get(k) for k in ("cantidad", "carta", "edicion", "codigo", "numero",
                                                                  "condicion", "foil", "precio")} for r in compradas]})
        self.conn.execute("DELETE FROM wl_deseos WHERE cantidad <= 0")
        self.conn.execute("DELETE FROM wl_pedido")
        total = round(sum(g["subtotal"] for g in detalle), 2)
        ahora = time.time()
        self.conn.execute("INSERT INTO wl_compras (fecha, detalle, total) VALUES (?,?,?)",
                          (ahora, json.dumps(detalle, ensure_ascii=False), total))
        self.conn.commit()
        return {"fecha": ahora, "personas": detalle, "total": total,
                "copias": sum(c["cantidad"] for g in detalle for c in g["cartas"])}

    def reiniciar_listas(self) -> dict[str, int]:
        """Vacía Mi lista y el pedido de todos. No toca amigos, links, subastas ni el historial de compras."""
        cartas = self.conn.execute("SELECT COUNT(*) FROM wl_deseos").fetchone()[0]
        pedido = self.conn.execute("SELECT COALESCE(SUM(cantidad), 0) FROM wl_pedido").fetchone()[0]
        self.conn.execute("DELETE FROM wl_pedido")
        self.conn.execute("DELETE FROM wl_deseos")
        self.conn.commit()
        return {"cartas": cartas, "pedido": pedido}

    def borrar_amigos(self, confirmar: bool = False, reiniciar_registros: bool = True) -> dict[str, int]:
        """Borra a todas las personas menos el admin (es_admin=1), con su lista, su parte del
        pedido, sus sesiones y sus alertas de subastas (con sus avisos e historial). El historial
        de compras se queda. Sin `confirmar` solo cuenta lo que se borraría."""
        pids = [r["id"] for r in self.conn.execute("SELECT id FROM wl_personas WHERE es_admin=0")]
        marcas = ",".join("?" * len(pids))
        hay_subastas = self.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='wl_subastas'").fetchone()

        def contar(sql: str) -> int:
            return self.conn.execute(sql.format(marcas), pids).fetchone()[0] if pids else 0

        conteo = {
            "personas": len(pids),
            "pendientes": contar("SELECT COUNT(*) FROM wl_personas WHERE pendiente=1 AND id IN ({})"),
            "cartas": contar("SELECT COUNT(*) FROM wl_deseos WHERE persona_id IN ({})"),
            "pedido": contar("SELECT COALESCE(SUM(cantidad), 0) FROM wl_pedido WHERE persona_id IN ({})"),
            "subastas": contar("SELECT COUNT(*) FROM wl_subastas WHERE persona_id IN ({})") if hay_subastas else 0,
        }
        if not confirmar:
            return conteo
        try:
            for pid in pids:
                # resultados, historial y avisos de sus subastas: claves "amigo<pid>-<alerta>|…"
                for tabla in ("offer_state", "price_history", "alerts"):
                    if self.conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                                         (tabla,)).fetchone():
                        self.conn.execute(f"DELETE FROM {tabla} WHERE key LIKE ?", (f"amigo{pid}-%",))
            if pids:
                for tabla in ("wl_pedido", "wl_deseos", "wl_sesiones") + (("wl_subastas",) if hay_subastas else ()):
                    self.conn.execute(f"DELETE FROM {tabla} WHERE persona_id IN ({marcas})", pids)
            self.conn.execute("DELETE FROM wl_personas WHERE es_admin=0")
            if reiniciar_registros:
                self.conn.execute("DELETE FROM wl_ajustes WHERE clave='registros_libres'")
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise
        return conteo

    def compras(self, limite: int = 10) -> list[dict[str, Any]]:
        return [{"id": r["id"], "fecha": r["fecha"], "total": r["total"], "personas": json.loads(r["detalle"])}
                for r in self.conn.execute("SELECT * FROM wl_compras ORDER BY fecha DESC LIMIT ?", (limite,))]


def _repartir(d: dict[str, Any], ofertas: list[dict[str, Any]]
              ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int]:
    """(opciones, copias, faltan) de un deseo.

    opciones: TODO lo que hay en existencia con las ediciones y condiciones que
              acepta, de menor a mayor precio, dentro o fuera de su tope.
    copias:   las opciones que entran al pedido: las más baratas dentro del
              precio máximo, hasta cubrir la cantidad. Son los mismos objetos
              que en `opciones` (con `toma` > 0).
    faltan:   cuántas copias no se pudieron cubrir dentro del precio.
    """
    eds = {normalizar(e) for e in d["ediciones"]}
    conds = {c.upper() for c in d["condiciones"]}
    tope = d["precio_max"]
    opciones = sorted((
        {**o, "toma": 0, "dentro": tope is None or o["precio"] <= tope + 1e-9}
        for o in ofertas
        # las filas "---" (sin precio o sin existencia) no cuentan
        if isinstance(o.get("cantidad"), int) and o["cantidad"] > 0
        and isinstance(o.get("precio"), (int, float)) and o["precio"] > 0
        and (not eds or {normalizar(o["edicion"]), normalizar(o["codigo"])} & eds)
        and (not conds or o["condicion"] in conds)
    ), key=lambda o: (o["precio"], o["edicion"], o["numero"], o["sku"]))
    faltan = d["cantidad"]
    for o in opciones:
        if faltan <= 0 or not o["dentro"]:
            continue
        o["toma"] = min(faltan, o["cantidad"])
        faltan -= o["toma"]
    return opciones, [o for o in opciones if o["toma"]], faltan


def exportar(filas: list[dict[str, Any]]) -> str:
    """Lo disponible, en el mismo formato de lista: "1 Sol Ring (C14) 270"."""
    out = []
    for f in filas:
        for c in f["copias"]:
            # el nombre de la lista (canónico, con acentos), no el de la tienda
            linea = f"{c['toma']} {f['carta']}"
            if f["juego"] == "mtg" and c.get("codigo"):
                linea += f" ({c['codigo']}) {c['numero']}"
            if c.get("foil"):
                linea += " *F*"
            out.append(linea)
    return "\n".join(out)


def _renglon_texto(r: dict[str, Any]) -> str:
    edicion = r.get("edicion") or ""
    if r.get("codigo"):
        edicion += f" ({r['codigo']})"
    partes = [f"{r['cantidad']} {r['carta']}", f"{edicion} #{r.get('numero') or '?'}".strip(), r.get("condicion") or ""]
    if r.get("foil"):
        partes.append("Foil")
    if r.get("idioma") and r["idioma"] != "EN":
        partes.append(r["idioma"])
    precio = f"${r['precio']:.2f}" + (" c/u" if r["cantidad"] > 1 else "")
    linea = " · ".join(x for x in partes if x) + " · " + precio
    if r.get("agotada"):
        linea += "  [AGOTADA]"
    elif r.get("hay", 0) < r["cantidad"]:
        linea += f"  [solo quedan {r['hay']}]"
    if r.get("conflicto"):
        linea += f"  [conflicto: piden {r['conflicto']['piden']}, hay {r['conflicto']['hay']}]"
    return linea


def texto_pedido(pedido: dict[str, Any]) -> str:
    """El pedido del grupo en texto plano, por persona, para armar el carrito en la tienda."""
    cartas = lambda n: f"{n} carta" + ("" if n == 1 else "s")   # noqa: E731
    out = [f"Pedido del grupo · {cartas(pedido['copias'])} · ${pedido['total']:.2f}"]
    for g in pedido["personas"]:
        if not g["cartas"]:
            continue
        out += ["", f"{g['nombre']} ({cartas(g['copias'])} · ${g['subtotal']:.2f})"]
        out += [_renglon_texto(r) for r in g["cartas"]]
    return "\n".join(out)


def lista_tienda(pedido: dict[str, Any]) -> dict[str, Any]:
    """El pedido del grupo como lista para mandarle a la tienda (p. ej. pedir un descuento).

    Una línea por copia de la tienda (SKU): junta lo que piden varios amigos, sin nombres.
    Deja fuera lo agotado y no pide más de lo que hay. El precio es el actual de la tienda.
    """
    por_sku: dict[str, dict[str, Any]] = {}
    agotadas = recortadas = 0
    for g in pedido["personas"]:
        for r in g["cartas"]:
            if r.get("agotada"):
                agotadas += r["cantidad"]
                continue
            linea = por_sku.get(r["sku"])
            if linea is None:
                linea = por_sku[r["sku"]] = {
                    "sku": r["sku"], "carta": r["carta"], "edicion": r.get("edicion") or "",
                    "codigo": r.get("codigo") or "", "numero": r.get("numero") or "",
                    "condicion": r.get("condicion") or "", "foil": bool(r.get("foil")),
                    "idioma": r.get("idioma") or "", "precio": r["precio"],
                    "hay": r.get("hay", 0), "piden": 0}
            linea["piden"] += r["cantidad"]
    lineas = []
    for x in por_sku.values():
        piden = x.pop("piden")
        x["cantidad"] = min(piden, x.pop("hay"))
        recortadas += piden - x["cantidad"]
        if x["cantidad"] > 0:
            x["subtotal"] = round(x["precio"] * x["cantidad"], 2)
            lineas.append(x)
    lineas.sort(key=lambda x: (x["carta"].lower(), x["edicion"].lower(), x["numero"], x["sku"]))
    return {"lineas": lineas, "copias": sum(x["cantidad"] for x in lineas),
            "total": round(sum(x["subtotal"] for x in lineas), 2),
            "agotadas": agotadas, "recortadas": recortadas}


def texto_tienda(lista: dict[str, Any]) -> str:
    """La lista para la tienda en texto limpio, para pegar en un correo."""
    cartas = lambda n: f"{n} carta" + ("" if n == 1 else "s")   # noqa: E731
    out = [f"Lista de cartas ({cartas(lista['copias'])})", ""]
    for x in lista["lineas"]:
        edicion = x["edicion"] + (f" ({x['codigo']})" if x["codigo"] else "")
        set_num = f"{edicion} #{x['numero']}".strip() if x["numero"] else edicion
        partes = [f"{x['cantidad']} × {x['carta']}", set_num, x["condicion"]]
        if x["foil"]:
            partes.append("Foil")
        if x["idioma"] and x["idioma"] != "EN":
            partes.append(x["idioma"])
        if x["cantidad"] > 1:
            partes += [f"${x['precio']:.2f} c/u", f"${x['subtotal']:.2f}"]
        else:
            partes.append(f"${x['precio']:.2f}")
        out.append(" · ".join(p for p in partes if p))
    out += ["", f"Total: {cartas(lista['copias'])} · ${lista['total']:.2f} USD"]
    return "\n".join(out)


def csv_tienda(lista: dict[str, Any]) -> str:
    """La misma lista en CSV (coma y punto decimal), para abrirla en Excel."""
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\r\n")
    w.writerow(["Cantidad", "Carta", "Set", "Código", "Número", "Condición", "Foil", "Idioma",
                "Precio c/u (USD)", "Subtotal (USD)"])
    for x in lista["lineas"]:
        w.writerow([x["cantidad"], x["carta"], x["edicion"], x["codigo"], x["numero"], x["condicion"],
                    "Sí" if x["foil"] else "", x["idioma"], f"{x['precio']:.2f}", f"{x['subtotal']:.2f}"])
    w.writerow([lista["copias"], "Total", "", "", "", "", "", "", "", f"{lista['total']:.2f}"])
    return buf.getvalue()


def oferta_a_dict(o) -> dict[str, Any]:
    x = o.extra
    return {"sku": o.sku, "carta": x.get("card", ""), "edicion": x.get("set", ""),
            "codigo": x.get("set_code", ""), "numero": x.get("number", ""),
            "condicion": x.get("condition", ""), "foil": bool(x.get("foil")),
            "idioma": x.get("language", ""), "cantidad": int(x.get("quantity", 0)),
            "precio": o.price, "imagen": o.image}


#: nombres que no pueden ser link corto porque chocan con rutas de la app
RESERVADOS = {"a", "api", "salud", "admin", "entrar", "registro", "salir"}
#: los primeros registros desde la página principal no necesitan aprobación
REGISTROS_LIBRES = 10
#: tope de cuentas esperando aprobación, para que el registro abierto no se llene de basura
MAX_PENDIENTES = 20


def link_corto(nombre: str) -> str:
    """'José Luis' → 'JoseLuis': sin acentos, espacios ni signos."""
    sin_acentos = unicodedata.normalize("NFKD", str(nombre or "")).encode("ascii", "ignore").decode()
    return re.sub(r"[^A-Za-z0-9]", "", sin_acentos)


def _clave_valida(clave: Any) -> str:
    clave = str(clave or "")
    if len(clave) < 6:
        raise ValueError("La contraseña debe tener al menos 6 caracteres.")
    return clave


def _hash_sesion(token: str) -> str:
    """En la base solo queda el hash: quien la lea no puede hacerse pasar por nadie."""
    return hashlib.sha256(token.encode()).hexdigest()


def hash_clave(clave: str) -> str:
    sal = secrets.token_bytes(16)
    return "scrypt$" + sal.hex() + "$" + hashlib.scrypt(clave.encode(), salt=sal, n=2**14, r=8, p=1).hex()


def clave_valida(clave: str, guardado: str) -> bool:
    try:
        tipo, sal, esperado = guardado.split("$")
        dado = hashlib.scrypt(clave.encode(), salt=bytes.fromhex(sal), n=2**14, r=8, p=1).hex()
    except ValueError:
        return False
    return tipo == "scrypt" and hmac.compare_digest(dado, esperado)


def nuevo_token() -> str:
    return secrets.token_urlsafe(32)


def _nombre_valido(nombre: Any) -> str:
    nombre = str(nombre or "").strip()
    if not nombre:
        raise ValueError("Escribe un nombre.")
    return nombre[:40]


def _juego(j: Any) -> str:
    j = str(j or "mtg").strip().lower()
    if j not in NOMBRES_JUEGO:
        raise ValueError("Juego desconocido.")
    assert j in JUEGOS
    return j


def _filtros(d: dict[str, Any]) -> dict[str, Any]:
    conds = [c.upper() for c in _lista(d.get("condiciones"))]
    if malas := [c for c in conds if c not in CONDICIONES]:
        raise ValueError(f"Condición desconocida: {', '.join(malas)}. Usa {', '.join(CONDICIONES)}.")
    return {"ediciones": _lista(d.get("ediciones"))[:20], "condiciones": conds,
            "precio_max": _num(d.get("precio_max")), "cantidad": _cantidad(d.get("cantidad"))}


def _deseo(r: sqlite3.Row) -> dict[str, Any]:
    return {"id": r["id"], "juego": r["juego"], "carta": r["carta"],
            "ediciones": json.loads(r["ediciones"]), "condiciones": json.loads(r["condiciones"]),
            "precio_max": r["precio_max"], "cantidad": r["cantidad"]}


# ---------------------------------------------------------------------------
# Revisor: cola de búsquedas únicas, con pausa entre consultas
# ---------------------------------------------------------------------------

@dataclass
class Progreso:
    total: int = 0
    hechas: int = 0
    actual: str = ""
    ultima_revision: Optional[float] = None

    def a_dict(self) -> dict[str, Any]:
        return {"total": self.total, "hechas": self.hechas, "actual": self.actual,
                "activo": self.hechas < self.total, "ultima_revision": self.ultima_revision}


@dataclass
class Revisor:
    wl: Wishlists
    fetcher: Any
    pausa: float = 2.0
    cola: list[tuple[str, str, str]] = field(default_factory=list)
    progreso: Progreso = field(default_factory=Progreso)

    def __post_init__(self) -> None:
        self._hay_trabajo = asyncio.Event()
        self._parar = asyncio.Event()
        self.progreso.ultima_revision = self.wl.ajuste("ultima_revision")

    def encolar(self, claves: list[str]) -> int:
        """Agrega búsquedas a la cola sin repetir las que ya esperan. Devuelve cuántas entraron."""
        activas = {c: (c, j, n) for c, j, n in self.wl.claves_activas()}
        en_cola = {c for c, _, _ in self.cola}
        nuevas = [activas[c] for c in dict.fromkeys(claves) if c in activas and c not in en_cola]
        if not self.cola and self.progreso.hechas >= self.progreso.total:
            self.progreso.total = self.progreso.hechas = 0     # arranca una tanda nueva
        self.cola.extend(nuevas)
        self.progreso.total += len(nuevas)
        if nuevas:
            self._hay_trabajo.set()
        return len(nuevas)

    def encolar_todo(self) -> int:
        n = self.encolar([c for c, _, _ in self.wl.claves_activas()])
        self.progreso.ultima_revision = time.time()
        self.wl.fijar("ultima_revision", self.progreso.ultima_revision)
        return n

    async def buscar(self, clave: str, juego: str, carta: str) -> None:
        self.progreso.actual = carta
        adapter = GameCenter95Adapter({"name": f"wishlist · {carta}", "card_name": carta,
                                       "game": juego}, self.fetcher)
        try:
            ofertas = [oferta_a_dict(o) for o in await adapter.poll()]
            error = None
            if adapter.datos_de is not None:
                # la tienda no respondió alguna ficha: se muestra la anterior, pero se avisa
                error = "95 Game Center no respondió algunos precios; se muestran los de la última lectura."
        except Exception as exc:                      # nombre fuera del catálogo, tienda caída…
            ofertas, error = [], str(exc)
            log.warning("wishlist: %s: %s", carta, exc)
        self.wl.guardar_busqueda(clave, juego, carta, ofertas, error, adapter.datos_de)

    async def vaciar(self) -> None:
        while self.cola:
            clave, juego, carta = self.cola.pop(0)
            await self.buscar(clave, juego, carta)
            self.progreso.hechas += 1
            if self.cola:
                await asyncio.sleep(self.pausa)
        self.progreso.actual = ""

    async def correr(self) -> None:
        """Revisa todo cada `intervalo_min` minutos y atiende lo nuevo en cuanto llega."""
        while not self._parar.is_set():
            ultima = self.progreso.ultima_revision or 0
            falta = ultima + self.wl.intervalo_min * 60 - time.time()
            if falta <= 0:
                self.encolar_todo()
            if self.cola:
                await self.vaciar()
                continue
            self._hay_trabajo.clear()
            try:
                await asyncio.wait_for(self._hay_trabajo.wait(), timeout=max(5.0, min(falta, 300.0)))
            except asyncio.TimeoutError:
                pass

    def parar(self) -> None:
        self._parar.set()
        self._hay_trabajo.set()
