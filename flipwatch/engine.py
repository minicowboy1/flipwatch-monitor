"""Motor: un worker independiente por target, con jitter e intervalo propio.

`run_forever` es un supervisor: cada pocos segundos compara los targets que
hay en la configuración con los workers que están corriendo, y arranca o
detiene lo que haga falta. Así el panel puede agregar y quitar monitores sin
reiniciar el programa.
"""
from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import random
import time
from typing import Any, Callable

from . import adapters
from .fetch import Fetcher
from .models import Event
from .notifiers import Notifier, build_notifiers, fan_out
from .state import Store

log = logging.getLogger("flipwatch.engine")


def _huella(target: dict[str, Any]) -> str:
    return json.dumps(target, sort_keys=True, default=str)


class Engine:
    def __init__(
        self,
        config: dict[str, Any],
        fetcher: Fetcher,
        store: Store,
        notifiers: list[Notifier],
        dry_run: bool = False,
    ):
        self.config = config
        self.fetcher = fetcher
        self.store = store
        self.notifiers = notifiers
        self.dry_run = dry_run
        self._stop = asyncio.Event()
        self._workers: dict[str, tuple[str, asyncio.Task]] = {}   # nombre -> (huella, tarea)
        self.last_run: dict[str, float] = {}
        self.last_error: dict[str, str] = {}
        #: monitores que no viven en config.yaml (las subastas de los amigos)
        self.extra_targets: Callable[[], list[dict[str, Any]]] | None = None

    # ---- configuración viva ----

    @property
    def defaults(self) -> dict[str, Any]:
        return self.config.get("defaults", {})

    @property
    def targets(self) -> list[dict[str, Any]]:
        propios = [t for t in self.config.get("targets", []) if t.get("enabled", True)]
        return propios + (self.extra_targets() if self.extra_targets else [])

    def _opt(self, target: dict[str, Any], key: str, fallback: Any) -> Any:
        return target.get(key, self.defaults.get(key, fallback))

    # ---- un ciclo ----

    async def poll_target(self, target: dict[str, Any]) -> list[Event]:
        name = target.get("name", target.get("type"))
        try:
            adapter = adapters.build(target["type"], target, self.fetcher)
            offers = await adapter.poll()
            self.last_error.pop(name, None)
        except Exception as exc:
            log.error("[%s] error al consultar: %s", name, exc)
            self.last_error[name] = str(exc)
            return []
        finally:
            self.last_run[name] = time.time()

        log.debug("[%s] %d ofertas devueltas", name, len(offers))
        if prefijo := target.get("key_prefix"):
            # cada dueño lleva su propio estado aunque vigile lo mismo que otro
            offers = [dataclasses.replace(o, key=prefijo + o.key) for o in offers]
        if adapter.nuevos_avisan:
            # lo nuevo avisa, salvo en la primera pasada: el alert_on_new de
            # `defaults` (pensado para eBay) no debe anunciar todo lo que ya había
            alert_on_new = bool(target.get("alert_on_new")) or self.store.target_conocido(name)
        else:
            alert_on_new = self._opt(target, "alert_on_new", False)
        events: list[Event] = []
        ahora = time.time()
        for offer in offers:
            # una subasta que ya terminó no es noticia aunque eBay la siga devolviendo
            ends_at = offer.extra.get("ends_at")
            if ends_at and ends_at <= ahora:
                self.store.marcar_terminada(offer.key, ends_at)
                continue
            event = self.store.diff(
                offer,
                name,
                price_drop_pct=self._opt(target, "price_drop_pct", 10.0),
                alert_on_new=alert_on_new,
                alert_on_sold_out=self._opt(target, "alert_on_sold_out", False),
                best_price_days=self._opt(target, "best_price_days", 90),
                best_price_min_samples=self._opt(target, "best_price_min_samples", 5),
                best_price_min_age_days=self._opt(target, "best_price_min_age_days", 3.0),
                ending_soon_minutes=self._opt(target, "ending_soon_minutes", 0.0),
            )
            if event is None:
                continue
            cooldown = 7 * 86400.0 if event.kind == "ending_soon" \
                else self._opt(target, "cooldown", 900.0)
            if not self.store.should_send(event, cooldown):
                log.debug("[%s] alerta suprimida por cooldown: %s", name, offer.key)
                continue
            events.append(event)
        self.store.marcar_target(name)
        self.store.purgar_subastas()

        # un monitor con canales propios avisa solo ahí, no a los del administrador
        notifiers = self.notifiers if "notify" not in target \
            else build_notifiers(target["notify"], self.fetcher)
        for event in events:
            if self.dry_run:
                print(f"[DRY-RUN] {event.headline} · {event.offer.title} · {event.offer.price_str()}")
            else:
                await fan_out(notifiers, event)
        if events:
            log.info("[%s] %d alerta(s) enviada(s)", name, len(events))
        return events

    async def _worker(self, target: dict[str, Any], primera_espera: float) -> None:
        interval = float(self._opt(target, "interval", 60))
        jitter = float(self._opt(target, "jitter", 0.25))
        await asyncio.sleep(primera_espera)
        while not self._stop.is_set():
            started = time.monotonic()
            await self.poll_target(target)
            wait = max(1.0, interval - (time.monotonic() - started))
            wait *= random.uniform(1 - jitter, 1 + jitter)
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=wait)
            except asyncio.TimeoutError:
                pass

    # ---- ejecución ----

    async def run_once(self) -> list[Event]:
        results = await asyncio.gather(*(self.poll_target(t) for t in self.targets))
        return [e for group in results for e in group]

    def _reconciliar(self) -> None:
        deseados = {t.get("name", t["type"]): t for t in self.targets}
        for name in list(self._workers):
            huella, tarea = self._workers[name]
            if name not in deseados or _huella(deseados[name]) != huella:
                tarea.cancel()
                del self._workers[name]
                log.info("monitor detenido: %s", name)
        for name, target in deseados.items():
            if name not in self._workers:
                espera = random.uniform(0, 5)
                tarea = asyncio.create_task(self._worker(target, espera))
                self._workers[name] = (_huella(target), tarea)
                log.info("monitor iniciado: %s", name)

    async def run_forever(self) -> None:
        log.info("supervisor en marcha — Ctrl-C para detener")
        try:
            while not self._stop.is_set():
                self._reconciliar()
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=5)
                except asyncio.TimeoutError:
                    pass
        except asyncio.CancelledError:
            pass
        finally:
            for _, tarea in self._workers.values():
                tarea.cancel()

    def stop(self) -> None:
        self._stop.set()
