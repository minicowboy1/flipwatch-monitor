"""Línea de comandos de KartonBarato."""
from __future__ import annotations

import argparse
import asyncio
import logging
import os
import re
import signal
import sys
import webbrowser
from typing import Any

import yaml

from . import adapters
from .engine import Engine
from .fetch import Fetcher
from .models import Offer
from .models import Event
from .notifiers import NOTIFIERS, build_notifiers
from .state import Store

ENV_RE = re.compile(r"\$\{([A-Z0-9_]+)\}")


def load_env(path: str = ".env") -> int:
    """Carga variables de un .env sin dependencias externas.

    Lo que ya esté en el entorno gana: así puedes sobrescribir algo puntual
    sin editar el archivo.
    """
    if not os.path.exists(path):
        return 0
    loaded = 0
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            key = key.strip().removeprefix("export ").strip()
            value = value.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = value
                loaded += 1
    return loaded


def _expand(value: Any) -> Any:
    """Sustituye ${VAR} por variables de entorno: nada de llaves en el YAML."""
    if isinstance(value, str):
        return ENV_RE.sub(lambda m: os.environ.get(m.group(1), ""), value)
    if isinstance(value, dict):
        return {k: _expand(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_expand(v) for v in value]
    return value


class ConfigMissing(Exception):
    pass


def carpeta_datos() -> str:
    """Dónde viven config.yaml, .env y la base.

    En la PC es la carpeta actual. En la nube, FLIPWATCH_DATA apunta al disco
    persistente: sin eso, cada reinicio del servidor borraría monitores e
    historial.
    """
    return os.environ.get("FLIPWATCH_DATA", "")


def ruta_env() -> str:
    return os.environ.get("FLIPWATCH_ENV") or os.path.join(carpeta_datos(), ".env")


def ruta_db(config: dict[str, Any], config_path: str) -> str:
    """La base va junto a config.yaml si la ruta es relativa."""
    db = config.get("database", "flipwatch.db")
    if os.path.isabs(db):
        return db
    return os.path.join(os.path.dirname(os.path.abspath(config_path)), db)


def _al_recibir_sigterm(detener) -> None:
    """Los servidores apagan con SIGTERM al redesplegar: salir sin cortar a medias."""
    try:
        asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, detener)
    except (NotImplementedError, RuntimeError):   # Windows no lo soporta
        pass


CONFIG_MINIMA = """\
# Configuración de KartonBarato. El panel la edita por ti; puedes tocarla a mano si quieres.
database: flipwatch.db

http:
  user_agent: "FlipWatchBot/0.1 (monitor personal de stock)"
  min_host_interval: 2.0
  respect_robots: true
  host_intervals:
    api.scryfall.com: 0.15

defaults:
  interval: 180
  jitter: 0.25
  cooldown: 900
  price_drop_pct: 10
  best_price_days: 90
  best_price_min_samples: 5
  best_price_min_age_days: 3
  alert_on_new: true

notifiers:
  - type: console
  - type: ntfy
    topic: "${NTFY_TOPIC}"

targets: []
"""


def asegurar_archivos(config_path: str, env_path: str) -> list[str]:
    """Crea config.yaml y .env si no existen. Devuelve lo que creó."""
    creados = []
    if not os.path.exists(config_path):
        with open(config_path, "w", encoding="utf-8") as fh:
            fh.write(CONFIG_MINIMA)
        creados.append(config_path)
    if not os.path.exists(env_path):
        with open(env_path, "w", encoding="utf-8") as fh:
            fh.write("# Llaves de KartonBarato. Se llenan desde el panel. No lo compartas.\n")
            fh.write("NTFY_TOPIC=\nEBAY_CLIENT_ID=\nEBAY_CLIENT_SECRET=\n")
        creados.append(env_path)
    return creados


def load_config(path: str) -> dict[str, Any]:
    load_env(ruta_env())
    if not os.path.exists(path):
        raise ConfigMissing(
            f"No encuentro '{path}'. Créalo copiando el ejemplo:\n"
            f"    copy config.example.yaml config.yaml      (Windows)\n"
            f"    cp config.example.yaml config.yaml        (Linux/macOS)"
        )
    with open(path, "r", encoding="utf-8") as fh:
        return _expand(yaml.safe_load(fh)) or {}


async def _run(args: argparse.Namespace) -> int:
    config = load_config(args.config)
    http = config.get("http", {})
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    store = Store(ruta_db(config, args.config))
    async with Fetcher(
        user_agent=http.get("user_agent", "FlipWatchBot/0.1"),
        min_host_interval=http.get("min_host_interval", 1.5),
        respect_robots=http.get("respect_robots", True),
        timeout=http.get("timeout", 15.0),
        host_intervals=http.get("host_intervals", {"api.scryfall.com": 0.15}),
    ) as fetcher:
        notifiers = [] if args.dry_run else build_notifiers(config.get("notifiers", []), fetcher)
        engine = Engine(config, fetcher, store, notifiers, dry_run=args.dry_run)
        if not engine.targets:
            print("No hay targets activos en la configuración.", file=sys.stderr)
            return 1
        for n in config.get("notifiers", []):
            for field in ("webhook_url", "topic", "bot_token", "url"):
                if field in n and not n[field]:
                    print(f"⚠️  El notificador '{n.get('type')}' tiene '{field}' vacío:"
                          f" ¿falta la variable en tu .env?", file=sys.stderr)
        if args.command == "once":
            events = await engine.run_once()
            print(f"\n{len(events)} evento(s). Estado: {store.stats()}")
        else:
            _al_recibir_sigterm(engine.stop)
            try:
                await engine.run_forever()
            except KeyboardInterrupt:
                engine.stop()
    store.close()
    return 0


async def _check_ebay(args: argparse.Namespace) -> int:
    from .diagnostics import probar_ebay

    config = load_config(args.config)
    objetivos = [t for t in config.get("targets", []) if t.get("type") == "ebay"]
    if not objetivos:
        print("No hay ningún monitor de tipo 'ebay' en config.yaml.", file=sys.stderr)
        return 1
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.ERROR,
                        format="%(levelname)s %(name)s: %(message)s")
    async with Fetcher() as fetcher:
        pasos = await probar_ebay(objetivos[0], fetcher)
    print()
    for p in pasos:
        print(f"  {'✓' if p['ok'] else '✗'} {p['paso']}: {p['detalle']}")
    print()
    return 0 if all(p["ok"] for p in pasos) else 1


async def _web(args: argparse.Namespace) -> int:
    from aiohttp import web as aioweb

    from .web import create_app

    load_env(ruta_env())
    expuesto = args.host not in ("127.0.0.1", "localhost", "::1")
    clave = os.environ.get("FLIPWATCH_PASSWORD", "")
    if expuesto and not clave:
        print("\n  El panel va a quedar abierto a internet y no tiene contraseña.\n"
              "  Define la variable FLIPWATCH_PASSWORD en tu servidor y vuelve a arrancar.\n",
              file=sys.stderr)
        return 1
    env_path = ruta_env()
    for creado in asegurar_archivos(args.config, env_path):
        print(f"  Creado {creado}")
    config = load_config(args.config)
    http = config.get("http", {})
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s", datefmt="%H:%M:%S",
    )
    store = Store(ruta_db(config, args.config))
    async with Fetcher(
        user_agent=http.get("user_agent", "FlipWatchBot/0.1"),
        min_host_interval=http.get("min_host_interval", 1.5),
        respect_robots=http.get("respect_robots", True),
        timeout=http.get("timeout", 15.0),
        host_intervals=http.get("host_intervals", {"api.scryfall.com": 0.15}),
    ) as fetcher:
        notifiers = build_notifiers(config.get("notifiers", []), fetcher)
        engine = Engine(config, fetcher, store, notifiers)
        app = create_app(args.config, env_path, store, engine, clave=clave)
        runner = aioweb.AppRunner(app, access_log=None)
        await runner.setup()
        await aioweb.TCPSite(runner, args.host, args.port).start()

        if expuesto:
            print(f"\n  Panel escuchando en {args.host}:{args.port}, protegido con contraseña.\n")
        else:
            url = f"http://localhost:{args.port}/admin"
            print(f"\n  Panel abierto en {url}")
            print("  Deja esta ventana abierta. Ctrl-C para detener.\n")
            try:
                webbrowser.open(url)
            except Exception:
                pass

        parada = asyncio.Event()

        def detener() -> None:
            engine.stop()
            parada.set()

        _al_recibir_sigterm(detener)
        # wishlists de amigos: su propia cola, con su propio intervalo
        revisor = app["revisor"]
        tarea_wishlists = asyncio.create_task(revisor.correr())
        # comparación de precios (TCGplayer, Card Kingdom, SCG): su propio ciclo, lento
        comparador = app["comparador"]
        tarea_precios = asyncio.create_task(comparador.correr())
        # Polar Jogos: su propia cola, una carta cada 6 min (lo pide su robots.txt)
        polar = app["polar"]
        tarea_polar = asyncio.create_task(polar.correr())
        try:
            if args.sin_monitor:
                await parada.wait()
            else:
                await engine.run_forever()
        except (KeyboardInterrupt, asyncio.CancelledError):
            pass
        finally:
            revisor.parar()
            comparador.parar()
            polar.parar()
            tarea_wishlists.cancel()
            tarea_precios.cancel()
            tarea_polar.cancel()
            await runner.cleanup()
    store.close()
    return 0


async def _test_notify(args: argparse.Namespace) -> int:
    config = load_config(args.config)
    demo = Offer(
        key="demo:1", title="Pokémon TCG · Elite Trainer Box (prueba)",
        url="https://example.com/producto", retailer="Prueba", market="MX",
        in_stock=True, price=1499.0, currency="MXN",
    )
    async with Fetcher() as fetcher:
        notifiers = build_notifiers(config.get("notifiers", []), fetcher)
        if not notifiers:
            print("No hay notificadores configurados.", file=sys.stderr)
            return 1
        from .notifiers import fan_out
        await fan_out(notifiers, Event("restock", demo, "prueba de configuración"))
    print(f"Enviado a {len(notifiers)} canal(es).")
    return 0


def _force_utf8() -> None:
    """En Windows la consola puede ir en cp1252 y reventar con los emojis."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except Exception:
            pass


def main(argv: list[str] | None = None) -> int:
    _force_utf8()
    parser = argparse.ArgumentParser(prog="flipwatch", description="Motor de monitores de stock y alertas")
    parser.add_argument("-c", "--config", default=os.path.join(carpeta_datos(), "config.yaml"))
    parser.add_argument("-v", "--verbose", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("run", help="monitorear en bucle continuo")
    sub.add_parser("once", help="un solo ciclo sobre todos los targets")
    sub.add_parser("test-notify", help="mandar una alerta de prueba a los canales")
    sub.add_parser("adapters", help="listar adaptadores y notificadores disponibles")
    sub.add_parser("state", help="ver qué se está vigilando y a qué precio")
    sub.add_parser("check-ebay", help="comprobar que tus llaves de eBay funcionan")
    p_web = sub.add_parser("web", help="abrir el panel de control en el navegador")
    p_web.add_argument("--host", default=os.environ.get("FLIPWATCH_HOST", "127.0.0.1"),
                       help="0.0.0.0 para aceptar conexiones de fuera (exige FLIPWATCH_PASSWORD)")
    p_web.add_argument("--port", type=int, default=int(os.environ.get("PORT", 8080)))
    p_web.add_argument("--sin-monitor", action="store_true",
                       help="solo el panel, sin correr los monitores en segundo plano")
    p_dry = sub.add_parser("dry-run", help="un ciclo sin enviar nada, solo imprimir")
    p_dry.set_defaults(dry_run=True)

    args = parser.parse_args(argv)
    args.dry_run = getattr(args, "dry_run", False)
    if carpeta_datos():
        os.makedirs(carpeta_datos(), exist_ok=True)

    if args.command == "adapters":
        print("Adaptadores:  " + ", ".join(sorted(adapters.REGISTRY)))
        print("Notificadores: " + ", ".join(sorted(NOTIFIERS)))
        return 0
    if args.command == "state":
        try:
            config = load_config(args.config)
        except ConfigMissing as exc:
            print(f"\n{exc}\n", file=sys.stderr)
            return 1
        store = Store(ruta_db(config, args.config))
        rows = store.tracked()
        if not rows:
            print("Todavía no hay nada vigilado. Corre 'dry-run' u 'once' primero.")
        else:
            width = min(max(len(r["title"] or r["key"]) for r in rows), 48)
            for r in rows:
                label = (r["title"] or r["key"])[:width].ljust(width)
                price = "—" if r["price"] is None else f"{r['price']:>10,.2f} {r['currency'] or ''}"
                mark = "✓" if r["in_stock"] else "·"
                hist = len(store.history(r["key"], days=3650))
                print(f" {mark} {label}  {price}   ({hist} pto{'s' if hist != 1 else ''} de historial)")
            print(f"\n{store.stats()}")
        store.close()
        return 0
    if args.command == "check-ebay":
        return _guarded(lambda: asyncio.run(_check_ebay(args)))
    if args.command == "web":
        return _guarded(lambda: asyncio.run(_web(args)))
    if args.command == "test-notify":
        return _guarded(lambda: asyncio.run(_test_notify(args)))
    if args.command == "dry-run":
        args.command = "once"
    return _guarded(lambda: asyncio.run(_run(args)))


def _guarded(fn, *a):
    try:
        return fn(*a)
    except ConfigMissing as exc:
        print(f"\n{exc}\n", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
