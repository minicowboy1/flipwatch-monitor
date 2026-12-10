"""Rutas de las wishlists.

Dos mundos separados:
  * /api/amigos/...  administración (alta, nombre, activar, token, intervalo).
                     Detrás de la contraseña del panel, como todo lo demás.
  * /, /entrar       login de amigos con usuario y contraseña.
  * /registro        registro abierto: la cuenta queda pendiente hasta que el
                     admin la aprueba. También se crea desde su link (/api/cuenta).
  * /<Nombre>/...    link corto: lo mismo que /a/<token>/... de esa persona.
  * /a/<token>/...   lo que ve cada amigo con su link. No pide contraseña: el
                     token es la llave, y solo da acceso a SU lista y al
                     pedido del grupo. Nada de monitores, eBay ni ajustes.
"""
from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any, Awaitable, Callable
from urllib.parse import quote

from aiohttp import web

from .models import Event, Offer
from .notifiers import build_notifiers, fan_out
from .subastas_amigos import INTERVALO, MAX_POR_PERSONA, SubastasAmigos, canal, nombre_target, prefijo
from .wishlist import (CONDICIONES, NOMBRES_JUEGO, Revisor, Wishlists, clave_busqueda,
                       exportar, leer_lista, texto_pedido, validar,
                       lista_tienda, texto_tienda, csv_tienda)

STATIC = Path(__file__).parent / "static"
PREFIJO = "/a/"
#: nombre de la ruta del link corto, para que el panel no le pida contraseña
RUTA_CORTA = "amigo_corto"
#: cookie de sesión de los amigos; "recordar" la guarda un año en ese dispositivo
COOKIE = "karton_sesion"
UN_ANO = 365 * 24 * 3600
#: cabeceras para las páginas con token: que el link no se filtre por el Referer
#: ni quede en cachés o buscadores
PRIVADAS = {"Referrer-Policy": "no-referrer", "Cache-Control": "no-store",
            "X-Robots-Tag": "noindex, nofollow"}
MAX_LINEAS = 400


def _error(msg: str, status: int = 400) -> web.Response:
    return web.json_response({"error": msg}, status=status, headers=PRIVADAS)


def _ok(data: Any) -> web.Response:
    return web.json_response(data, headers=PRIVADAS)


def _es_https(r: web.Request) -> bool:
    return r.secure or r.headers.get("X-Forwarded-Proto", "").split(",")[0].strip() == "https"


async def _cuerpo(r: web.Request) -> dict[str, Any]:
    try:
        data = await r.json()
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


class RutasWishlist:
    def __init__(self, wl: Wishlists, revisor: Revisor, fetcher: Any,
                 subastas: SubastasAmigos | None = None, engine: Any = None, comparador: Any = None,
                 polar: Any = None):
        self.wl = wl
        self.comparador = comparador
        self.polar = polar
        self.revisor = revisor
        self.fetcher = fetcher
        self.subastas = subastas or SubastasAmigos(wl.conn)
        self.engine = engine

    # ================= administración (con contraseña) =================

    def _personas(self) -> list[dict[str, Any]]:
        subastas, cortos = self.subastas.conteos(), self.wl.cortos()
        return [{"id": p["id"], "nombre": p["nombre"], "token": p["token"], "corto": cortos.get(p["id"]),
                 "usuario": p["usuario"] if p["clave_hash"] else None, "pendiente": bool(p["pendiente"]), "creado": p["creado"],
                 "activo": bool(p["activo"]),
                 "es_admin": bool(p["es_admin"]), "deseos": p["deseos"], "visita": p["visita"],
                 "subastas": subastas.get(p["id"], 0)}
                for p in self.wl.personas()]

    async def admin_estado(self, _r: web.Request) -> web.Response:
        pedido = self.wl.pedido(None)
        return _ok({"personas": self._personas(), "intervalo_min": self.wl.intervalo_min,
                    "progreso": self.revisor.progreso.a_dict(), "total": pedido["total"],
                    "busquedas": len(self.wl.claves_activas()), "conflictos": pedido["conflictos"],
                    "avisos": pedido["avisos"], "copias": pedido["copias"]})

    async def _admin(self, r: web.Request, accion: Callable[[dict[str, Any]], Any]) -> web.Response:
        d = await _cuerpo(r)
        try:
            extra = accion(d)
        except (ValueError, KeyError) as exc:
            return _error(str(exc).strip("'"))
        return _ok({"ok": True, **(extra or {}), "personas": self._personas()})

    async def crear(self, r: web.Request) -> web.Response:
        return await self._admin(r, lambda d: {"id": self.wl.crear(d.get("nombre"))})

    async def renombrar(self, r: web.Request) -> web.Response:
        return await self._admin(r, lambda d: self.wl.renombrar(int(d.get("id", 0)), d.get("nombre")))

    async def activo(self, r: web.Request) -> web.Response:
        return await self._admin(r, lambda d: self.wl.activar(int(d.get("id", 0)), bool(d.get("activo"))))

    async def token(self, r: web.Request) -> web.Response:
        return await self._admin(r, lambda d: {"token": self.wl.regenerar_token(int(d.get("id", 0)))})

    async def aprobar(self, r: web.Request) -> web.Response:
        return await self._admin(r, lambda d: self.wl.aprobar(int(d.get("id", 0))))

    async def rechazar(self, r: web.Request) -> web.Response:
        return await self._admin(r, lambda d: self.wl.rechazar(int(d.get("id", 0))))

    async def intervalo(self, r: web.Request) -> web.Response:
        def fijar(d: dict[str, Any]) -> None:
            try:
                minutos = int(float(d.get("minutos")))
            except (TypeError, ValueError):
                raise ValueError("Escribe los minutos con número.") from None
            if not 5 <= minutos <= 24 * 60:
                raise ValueError("El intervalo va de 5 minutos a 24 horas.")
            self.wl.fijar("intervalo_min", minutos)
            self.revisor._hay_trabajo.set()            # que el revisor recalcule su espera
        return await self._admin(r, fijar)

    async def pedido_tienda(self, _r: web.Request) -> web.Response:
        """El pedido junto, sin nombres ni avisos, para mandárselo a la tienda."""
        lista = lista_tienda(self.wl.pedido(None))
        return _ok({"texto": texto_tienda(lista) if lista["lineas"] else "", "csv": csv_tienda(lista),
                    "copias": lista["copias"], "total": lista["total"],
                    "agotadas": lista["agotadas"], "recortadas": lista["recortadas"]})

    async def reiniciar(self, r: web.Request) -> web.Response:
        def vaciar(d: dict[str, Any]) -> dict[str, Any]:
            if (d.get("confirmar") or "").strip().upper() != "BORRAR":
                raise ValueError("Para reiniciar escribe BORRAR.")
            return {"borradas": self.wl.reiniciar_listas()}
        return await self._admin(r, vaciar)

    async def borrar_amigos(self, r: web.Request) -> web.Response:
        """Sin `confirmar` devuelve cuántos se borrarían; con BORRAR, los borra."""
        def borrar(d: dict[str, Any]) -> dict[str, Any]:
            texto = (d.get("confirmar") or "").strip().upper()
            if not texto:
                return {"vista": self.wl.borrar_amigos(confirmar=False)}
            if texto != "BORRAR":
                raise ValueError("Para borrar escribe BORRAR.")
            return {"borrados": self.wl.borrar_amigos(confirmar=True)}
        return await self._admin(r, borrar)

    async def revisar(self, _r: web.Request) -> web.Response:
        n = self.revisor.encolar_todo()
        return _ok({"ok": True, "encoladas": n, "progreso": self.revisor.progreso.a_dict()})

    # ================= login de amigos =================

    def _link(self, persona) -> str:
        corto = self.wl.cortos().get(persona["id"])
        return "/" + quote(corto) if corto else PREFIJO + persona["token"]

    def _con_sesion(self, r: web.Request, resp: web.Response, pid: int, recordar: bool = True) -> web.Response:
        """Abre sesión en este dispositivo. Sin 'recordar', dura hasta cerrar el navegador."""
        resp.set_cookie(COOKIE, self.wl.nueva_sesion(pid), max_age=UN_ANO if recordar else None, path="/",
                        httponly=True, samesite="Lax", secure=_es_https(r))
        return resp

    async def login(self, r: web.Request) -> web.Response:
        # si este dispositivo ya tiene sesión, directo a su página
        persona, pedido = self.wl.por_sesion(r.cookies.get(COOKIE, "")), r.query.get("u", "")
        if persona is not None and (not pedido or self._link(persona).lower() == "/" + quote(pedido).lower()):
            raise web.HTTPFound(self._link(persona), headers=PRIVADAS)
        return web.FileResponse(STATIC / "login.html", headers={"Cache-Control": "no-store"})

    async def entrar(self, r: web.Request) -> web.Response:
        d = await _cuerpo(r)
        persona = self.wl.entrar(str(d.get("usuario") or ""), str(d.get("clave") or ""))
        if persona is None:
            await asyncio.sleep(1)                     # frena a quien pruebe contraseñas a lo bruto
            if self.wl.pendiente(str(d.get("usuario") or "")):
                return _error("Tu cuenta todavía está esperando aprobación.", 403)
            return _error("Usuario o contraseña incorrectos.", 401)
        return self._con_sesion(r, _ok({"ok": True, "ir": self._link(persona)}), persona["id"],
                                d.get("recordar", True) is not False)

    async def registro(self, r: web.Request) -> web.Response:
        d = await _cuerpo(r)
        try:
            pid, aprobada = self.wl.registrar(d.get("usuario"), d.get("clave"))
        except ValueError as exc:
            return _error(str(exc))
        if not aprobada:
            return _ok({"ok": True, "pendiente": True})
        return self._con_sesion(r, _ok({"ok": True, "ir": self._link(self.wl.persona(pid))}), pid,
                                d.get("recordar", True) is not False)

    async def salir(self, r: web.Request) -> web.Response:
        self.wl.cerrar_sesion(r.cookies.get(COOKIE, ""))
        resp = _ok({"ok": True})
        resp.del_cookie(COOKIE, path="/")
        return resp

    # ================= amigos (con token) =================

    def _con_token(handler: Callable[..., Awaitable[web.Response]]):   # noqa: N805
        """Resuelve el link (token largo o nombre corto). Si no vale, no se distingue por qué: 404 y ya."""
        async def envoltura(self: "RutasWishlist", r: web.Request) -> web.Response:
            if "nombre" in r.match_info:               # /David: solo entre amigos, el nombre es la llave
                persona = self.wl.por_corto(r.match_info["nombre"])
            else:
                persona = self.wl.por_token(r.match_info.get("token", ""))
            if persona is None:
                await asyncio.sleep(0.5)              # frena a quien pruebe tokens al azar
                if r.path.count("/") <= 2:
                    return web.Response(status=404, text="Este link no es válido o fue desactivado.",
                                        headers=PRIVADAS)
                return _error("Este link no es válido o fue desactivado.", 404)
            # con cuenta, el link corto pide sesión; el largo (secreto) sigue sirviendo como llave
            if "nombre" in r.match_info and persona["clave_hash"]:
                sesion = self.wl.por_sesion(r.cookies.get(COOKIE, ""))
                if sesion is None or sesion["id"] != persona["id"]:
                    if r.path.count("/") <= 1:
                        raise web.HTTPFound("/?u=" + quote(persona["usuario"] or ""), headers=PRIVADAS)
                    return _error("Inicia sesión otra vez.", 401)
            return await handler(self, r, persona)
        return envoltura

    @_con_token
    async def pagina(self, _r: web.Request, persona) -> web.Response:
        self.wl.registrar_visita(persona["id"])
        return web.Response(text=(STATIC / "amigo.html").read_text(encoding="utf-8"),
                            content_type="text/html", headers=PRIVADAS)

    @_con_token
    async def estado(self, _r: web.Request, persona) -> web.Response:
        visita_previa = self.wl.persona(persona["id"])["visita_previa"]
        pedido = self.wl.pedido(visita_previa)
        mias = [f for f in pedido.pop("filas") if f["persona_id"] == persona["id"]]
        self._comparar(mias)                           # la comparación solo va en "Mi lista"
        self._polar(mias)
        # en el pedido del grupo, cada quien ve primero su sección
        pedido["personas"].sort(key=lambda g: g["id"] != persona["id"])
        es_admin = bool(persona["es_admin"])
        return _ok({
            "yo": {"id": persona["id"], "nombre": persona["nombre"], "es_admin": es_admin,
                   "usuario": persona["usuario"] if persona["clave_hash"] else None},
            "lista": mias, "pedido": pedido, "progreso": self.revisor.progreso.a_dict(),
            "intervalo_min": self.wl.intervalo_min, "juegos": NOMBRES_JUEGO,
            "condiciones": CONDICIONES, "ahora": time.time(),
            **({"compras": self.wl.compras()} if es_admin else {}),
        })

    def _comparar(self, filas: list[dict[str, Any]]) -> None:
        """Cada carta de Magic lleva su fila de comparación contra TCGplayer, Card Kingdom y SCG:
        la copia que la persona puso en el pedido (o la más barata) y, sin copia en la
        tienda, la impresión más barata como referencia."""
        if self.comparador is None:
            return
        foto = self.comparador.instantanea()
        for f in filas:
            if f["juego"] != "mtg":
                continue
            copia = next((r for r in f.get("pedidas", []) if not r["agotada"]), None) \
                or (f["opciones"] or [None])[0]
            if copia is not None and "hay" in copia:
                copia = {**copia, "cantidad": copia["hay"]}      # existencia, no lo pedido
            f["comparacion"] = (foto.de_copia(f["carta"], copia) if copia is not None
                                else foto.de_referencia(f["carta"], f["ediciones"]))

    def _polar(self, filas: list[dict[str, Any]]) -> None:
        """Cada carta de Magic lleva lo que hay en Polar Jogos (en USD) contra SCG NM."""
        if self.polar is None:
            return
        foto = self.polar.instantanea()
        precios = self.comparador.instantanea() if self.comparador is not None else None
        for f in filas:
            if f["juego"] == "mtg":
                f["polar"] = foto.de_deseo(f, precios)

    # ---------- pedido del grupo ----------

    @_con_token
    async def pedir(self, r: web.Request, persona) -> web.Response:
        d = await _cuerpo(r)
        try:
            self.wl.pedir(persona["id"], int(d.get("deseo") or 0), d.get("sku"), d.get("cantidad"))
        except KeyError as exc:
            return _error(str(exc).strip("'"), 404)
        except (ValueError, TypeError) as exc:
            return _error(str(exc))
        return _ok({"ok": True})

    @_con_token
    async def quitar_pedido(self, r: web.Request, persona) -> web.Response:
        try:
            self.wl.quitar_pedido(persona["id"], int(r.match_info["id"]))
        except KeyError as exc:
            return _error(str(exc).strip("'"), 404)
        return _ok({"ok": True})

    @_con_token
    async def pedido_texto(self, _r: web.Request, persona) -> web.Response:
        if not persona["es_admin"]:
            return _error("Solo el administrador puede copiar el pedido.", 403)
        return _ok({"texto": texto_pedido(self.wl.pedido(None))})

    @_con_token
    async def pedido_comprado(self, _r: web.Request, persona) -> web.Response:
        if not persona["es_admin"]:
            return _error("Solo el administrador puede marcar el pedido como comprado.", 403)
        try:
            compra = self.wl.marcar_comprado()
        except ValueError as exc:
            return _error(str(exc))
        return _ok({"ok": True, "compra": compra})

    async def _validar_uno(self, juego: str, carta: str) -> str:
        lineas, _ = leer_lista(f"1 {carta}")
        if not lineas:
            raise ValueError("Falta el nombre de la carta.")
        await validar(self.fetcher, lineas, juego)
        if lineas[0].estado == "no_reconocida":
            raise ValueError(f"No encontré «{carta}» en {NOMBRES_JUEGO.get(juego, juego)}. Revisa el nombre.")
        return lineas[0].nombre

    @_con_token
    async def agregar(self, r: web.Request, persona) -> web.Response:
        d = await _cuerpo(r)
        try:
            d["carta"] = await self._validar_uno(d.get("juego") or "mtg", d.get("carta") or "")
            did, clave = self.wl.agregar(persona["id"], d)
        except (ValueError, RuntimeError) as exc:
            return _error(str(exc))
        self.revisor.encolar(self.wl.sin_revisar([clave]))
        if self.comparador is not None:
            self.comparador.despertar()
        if self.polar is not None:
            self.polar.despertar()
        return _ok({"ok": True, "id": did, "carta": d["carta"]})

    @_con_token
    async def editar(self, r: web.Request, persona) -> web.Response:
        try:
            self.wl.editar(int(r.match_info["id"]), persona["id"], await _cuerpo(r))
        except KeyError as exc:
            return _error(str(exc).strip("'"), 404)
        except ValueError as exc:
            return _error(str(exc))
        return _ok({"ok": True})

    @_con_token
    async def borrar(self, r: web.Request, persona) -> web.Response:
        try:
            self.wl.borrar(int(r.match_info["id"]), persona["id"])
        except KeyError as exc:
            return _error(str(exc).strip("'"), 404)
        return _ok({"ok": True})

    @_con_token
    async def previa(self, r: web.Request, persona) -> web.Response:
        d = await _cuerpo(r)
        juego = d.get("juego") or "mtg"
        if juego not in NOMBRES_JUEGO:
            return _error("Juego desconocido.")
        lineas, ignoradas = leer_lista(str(d.get("texto") or ""))
        if not lineas:
            return _error("No encontré ninguna carta en el texto.")
        if len(lineas) > MAX_LINEAS:
            return _error(f"Son {len(lineas)} cartas; el máximo por importación es {MAX_LINEAS}.")
        try:
            await validar(self.fetcher, lineas, juego)
        except RuntimeError as exc:
            return _error(str(exc), 502)
        return _ok({"lineas": [ln.a_dict() for ln in lineas], "ignoradas": ignoradas})

    @_con_token
    async def guardar_lote(self, r: web.Request, persona) -> web.Response:
        d = await _cuerpo(r)
        items = [i for i in (d.get("items") or []) if isinstance(i, dict)][:MAX_LINEAS]
        if not items and d.get("modo") != "reemplazar":
            return _error("No hay cartas para guardar.")
        try:
            claves = self.wl.importar(persona["id"], items, d.get("juego") or "mtg",
                                      d.get("modo") == "reemplazar",
                                      {"condiciones": d.get("condiciones"), "precio_max": d.get("precio_max")})
        except ValueError as exc:
            return _error(str(exc))
        nuevas = self.revisor.encolar(self.wl.sin_revisar(claves))
        if self.comparador is not None:
            self.comparador.despertar()
        if self.polar is not None:
            self.polar.despertar()
        return _ok({"ok": True, "guardadas": len(items), "a_revisar": nuevas,
                    "progreso": self.revisor.progreso.a_dict()})

    @_con_token
    async def exportar(self, _r: web.Request, persona) -> web.Response:
        filas = [f for f in self.wl.pedido(None)["filas"] if f["persona_id"] == persona["id"]]
        return _ok({"texto": exportar(filas)})

    @_con_token
    async def sugerencias(self, r: web.Request, _persona) -> web.Response:
        q = (r.query.get("q") or "").strip()
        if len(q) < 2:
            return _ok({"nombres": []})
        from .wishlist import SCRYFALL
        data = await self.fetcher.json(f"{SCRYFALL}/cards/autocomplete?q={quote(q)}", api=True)
        return _ok({"nombres": (data or {}).get("data", [])[:15]})

    @_con_token
    async def cuenta(self, r: web.Request, persona) -> web.Response:
        d = await _cuerpo(r)
        try:
            usuario = self.wl.crear_cuenta(persona["id"], d.get("usuario"), d.get("clave"))
        except ValueError as exc:
            return _error(str(exc))
        # quien crea su cuenta desde su link queda con sesión en ese dispositivo
        return self._con_sesion(r, _ok({"ok": True, "usuario": usuario, "ir": "/" + quote(usuario)}),
                                persona["id"])

    # ---------- subastas de eBay de cada amigo ----------

    def _alerta(self, a, pid: int) -> dict[str, Any]:
        nombre = nombre_target(pid, a["id"])
        pre = prefijo(pid, a["id"])
        store = self.engine.store if self.engine else None
        resultados = [store.vista(row) for row in store.tracked() if row["key"].startswith(pre)] if store else []
        resultados.sort(key=lambda i: (i["termina"] or float("inf"), i["precio"] or 0))
        return {
            "id": a["id"], "carta": a["carta"], "precio_max": a["precio_max"], "aviso_min": a["aviso_min"],
            "excluir": json.loads(a["excluir"] or "[]"), "solo_usa": bool(a["solo_usa"]),
            "activo": bool(a["activo"]),
            "ultima": self.engine.last_run.get(nombre) if self.engine else None,
            "error": self.engine.last_error.get(nombre) if self.engine else None,
            "resultados": resultados,
        }

    @_con_token
    async def subastas_estado(self, _r: web.Request, persona) -> web.Response:
        pid = persona["id"]
        return _ok({
            "tema": self.subastas.tema(pid), "ebay_listo": self.subastas.ebay_listo(),
            "maximo": MAX_POR_PERSONA, "intervalo_min": INTERVALO // 60,
            "alertas": [self._alerta(a, pid) for a in self.subastas.de(pid)], "ahora": time.time(),
        })

    @_con_token
    async def subastas_agregar(self, r: web.Request, persona) -> web.Response:
        d = await _cuerpo(r)
        try:
            # mismo nombre canónico que exige el monitor en el título del listado
            carta = (d.get("carta") or "").strip()
            if carta:
                try:
                    d["carta"] = await self._validar_uno("mtg", carta)
                except RuntimeError:
                    pass                               # Scryfall caído: se usa tal cual
            aid = self.subastas.agregar(persona["id"], d)
        except ValueError as exc:
            return _error(str(exc))
        return _ok({"ok": True, "id": aid, "carta": d["carta"]})

    @_con_token
    async def subastas_activo(self, r: web.Request, persona) -> web.Response:
        d = await _cuerpo(r)
        try:
            self.subastas.activar(int(r.match_info["id"]), persona["id"], bool(d.get("activo")))
        except KeyError as exc:
            return _error(str(exc).strip("'"), 404)
        return _ok({"ok": True})

    @_con_token
    async def subastas_borrar(self, r: web.Request, persona) -> web.Response:
        try:
            self.subastas.borrar(int(r.match_info["id"]), persona["id"])
        except KeyError as exc:
            return _error(str(exc).strip("'"), 404)
        return _ok({"ok": True})

    @_con_token
    async def avisos_tema(self, r: web.Request, persona) -> web.Response:
        try:
            self.subastas.fijar_tema(persona["id"], (await _cuerpo(r)).get("tema") or "")
        except ValueError as exc:
            return _error(str(exc))
        return _ok({"ok": True, "tema": self.subastas.tema(persona["id"])})

    @_con_token
    async def avisos_probar(self, _r: web.Request, persona) -> web.Response:
        tema = self.subastas.tema(persona["id"])
        if not tema:
            return _error("Primero guarda tu tema de ntfy.")
        demo = Offer(key="demo:amigo", title=f"Prueba de KartonBarato para {persona['nombre']}: si ves esto, los avisos llegan.",
                     url="", retailer="KartonBarato", market="US", in_stock=True)
        await fan_out(build_notifiers([canal(tema)], self.fetcher),
                      Event("new_listing", demo, "prueba"))
        return _ok({"ok": True})

    del _con_token

    # ================= registro =================

    def registrar(self, app: web.Application) -> None:
        app.router.add_get("/api/amigos", self.admin_estado)
        app.router.add_post("/api/amigos/crear", self.crear)
        app.router.add_post("/api/amigos/renombrar", self.renombrar)
        app.router.add_post("/api/amigos/activo", self.activo)
        app.router.add_post("/api/amigos/token", self.token)
        app.router.add_post("/api/amigos/aprobar", self.aprobar)
        app.router.add_post("/api/amigos/rechazar", self.rechazar)
        app.router.add_post("/api/amigos/intervalo", self.intervalo)
        app.router.add_post("/api/amigos/revisar", self.revisar)
        app.router.add_post("/api/amigos/reiniciar", self.reiniciar)
        app.router.add_post("/api/amigos/borrar-todos", self.borrar_amigos)
        app.router.add_get("/api/amigos/pedido-tienda", self.pedido_tienda)
        self._amigo(app, PREFIJO + "{token}")

    def registrar_cortos(self, app: web.Application) -> None:
        """/David sirve la misma página que /a/<token>, y la barra se queda en /David.
        Va al final: cualquier ruta de la app gana sobre un nombre."""
        self._amigo(app, "/{nombre:[^/]+}", RUTA_CORTA)

    def _amigo(self, app: web.Application, a: str, nombre: str | None = None) -> None:
        rutas = [
            ("GET", "", self.pagina),
            ("GET", "/api/estado", self.estado),
            ("POST", "/api/deseos", self.agregar),
            ("POST", "/api/deseos/{id:\\d+}", self.editar),
            ("POST", "/api/deseos/{id:\\d+}/borrar", self.borrar),
            ("POST", "/api/importar/previa", self.previa),
            ("POST", "/api/importar/guardar", self.guardar_lote),
            ("GET", "/api/exportar", self.exportar),
            ("GET", "/api/sugerencias", self.sugerencias),
            ("GET", "/api/subastas", self.subastas_estado),
            ("POST", "/api/subastas", self.subastas_agregar),
            ("POST", "/api/subastas/{id:\\d+}/activo", self.subastas_activo),
            ("POST", "/api/subastas/{id:\\d+}/borrar", self.subastas_borrar),
            ("POST", "/api/avisos", self.avisos_tema),
            ("POST", "/api/avisos/probar", self.avisos_probar),
            ("POST", "/api/cuenta", self.cuenta),
            ("POST", "/api/pedido", self.pedir),
            ("POST", "/api/pedido/{id:\\d+}/quitar", self.quitar_pedido),
            ("GET", "/api/pedido/texto", self.pedido_texto),
            ("POST", "/api/pedido/comprado", self.pedido_comprado),
        ]
        for i, (metodo, ruta, handler) in enumerate(rutas):
            app.router.add_route(metodo, a + ruta, handler, name=f"{nombre}.r{i}" if nombre else None)


__all__ = ["RutasWishlist", "PREFIJO", "RUTA_CORTA", "clave_busqueda"]
