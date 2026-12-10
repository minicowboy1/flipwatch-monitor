"""Capa HTTP compartida.

Reglas de la casa:
  * Se respeta robots.txt. Si un path está prohibido, no se consulta. Punto.
  * Rate limit por host, con jitter, para no parecer un ataque.
  * User-Agent identificable y de contacto. Nada de fingir ser un navegador
    ni de rotar proxies para evadir defensas: esto es un monitor, no un bot
    de checkout.
"""
from __future__ import annotations

import asyncio
import logging
import random
import time
import urllib.robotparser
from typing import Any, Optional
from urllib.parse import urlparse

import aiohttp

log = logging.getLogger("flipwatch.fetch")

DEFAULT_UA = "FlipWatchBot/0.1 (monitor de stock; contacto: tu-correo@ejemplo.com)"


#: límites duros que Scryfall publica por ruta (https://scryfall.com/docs/api/rate-limits).
#: El resto de la API admite 10/s y eso lo sigue fijando `host_intervals`.
LIMITES_RUTA: dict[str, float] = {
    "api.scryfall.com/cards/search": 0.55,
    "api.scryfall.com/cards/named": 0.55,
    "api.scryfall.com/cards/random": 0.55,
    "api.scryfall.com/cards/collection": 0.55,
}
#: Scryfall bloquea 30 s a quien recibe un 429; reintentar antes solo alarga el castigo.
CASTIGO_429 = {"api.scryfall.com": 31.0}


class HostLimiter:
    """Garantiza un intervalo mínimo entre peticiones al mismo host y, si el host
    lo pide, también por ruta (cada ruta lleva su propio turno además del del host)."""

    def __init__(self, min_interval: float = 1.5, overrides: dict[str, float] | None = None,
                 rutas: dict[str, float] | None = None):
        self.min_interval = min_interval
        self.overrides = overrides or {}
        self.rutas = dict(LIMITES_RUTA if rutas is None else rutas)
        self._last: dict[str, float] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._pausa_hasta: dict[str, float] = {}

    def _ruta(self, url: str) -> Optional[str]:
        u = urlparse(url) if "://" in url else None
        if u is None:
            return None
        clave = u.netloc + u.path
        return next((r for r in self.rutas if clave == r or clave.startswith(r + "/")), None)

    async def _turno(self, clave: str, interval: float) -> None:
        lock = self._locks.setdefault(clave, asyncio.Lock())
        async with lock:
            elapsed = time.monotonic() - self._last.get(clave, 0.0)
            delay = interval - elapsed
            if delay > 0:
                await asyncio.sleep(delay + random.uniform(0, 0.4))
            self._last[clave] = time.monotonic()

    async def wait(self, url_o_host: str) -> None:
        """Acepta el host ("api.scryfall.com") o la URL completa (para el límite por ruta)."""
        host = urlparse(url_o_host).netloc if "://" in url_o_host else url_o_host
        falta = self._pausa_hasta.get(host, 0.0) - time.monotonic()
        if falta > 0:
            log.info("%s pidió bajar el ritmo; espero %.0f s", host, falta)
            await asyncio.sleep(falta)
        await self._turno(host, self.overrides.get(host, self.min_interval))
        if ruta := self._ruta(url_o_host):
            await self._turno(ruta, self.rutas[ruta])

    def castigar(self, host: str, segundos: float) -> None:
        """Tras un 429: nadie vuelve a tocar el host hasta que pase el castigo."""
        self._pausa_hasta[host] = max(self._pausa_hasta.get(host, 0.0), time.monotonic() + segundos)


def _espera_429(resp: aiohttp.ClientResponse, host: str) -> float:
    try:
        pedida = float(resp.headers.get("Retry-After", ""))
    except ValueError:
        pedida = 0.0
    return max(pedida, CASTIGO_429.get(host, 5.0))


class Fetcher:
    def __init__(
        self,
        user_agent: str = DEFAULT_UA,
        timeout: float = 15.0,
        min_host_interval: float = 1.5,
        respect_robots: bool = True,
        host_intervals: dict[str, float] | None = None,
    ):
        self.user_agent = user_agent
        self.timeout = aiohttp.ClientTimeout(total=timeout)
        # algunos hosts piden explícitamente un ritmo distinto (Scryfall: ~100 ms)
        self.limiter = HostLimiter(min_host_interval, host_intervals)
        self.respect_robots = respect_robots
        self._session: Optional[aiohttp.ClientSession] = None
        self._robots: dict[str, urllib.robotparser.RobotFileParser | None] = {}

    async def __aenter__(self) -> "Fetcher":
        self._session = aiohttp.ClientSession(
            timeout=self.timeout,
            # algunas tiendas exigen su cookie de sesión; `unsafe` la acepta también
            # de hosts con IP (servidores locales, pruebas)
            cookie_jar=aiohttp.CookieJar(unsafe=True),
            headers={"User-Agent": self.user_agent, "Accept": "application/json, text/*"},
        )
        return self

    async def __aexit__(self, *exc: Any) -> None:
        if self._session:
            await self._session.close()

    async def _allowed(self, url: str) -> bool:
        if not self.respect_robots:
            return True
        parsed = urlparse(url)
        root = f"{parsed.scheme}://{parsed.netloc}"
        if root not in self._robots:
            rp = urllib.robotparser.RobotFileParser()
            try:
                assert self._session is not None
                async with self._session.get(f"{root}/robots.txt") as resp:
                    if resp.status == 200:
                        rp.parse((await resp.text()).splitlines())
                    else:
                        rp = None  # sin robots.txt => sin restricciones declaradas
            except Exception:
                rp = None
            self._robots[root] = rp
        rp = self._robots[root]
        return True if rp is None else rp.can_fetch(self.user_agent, url)

    async def get(
        self, url: str, *, retries: int = 2, api: bool = False, **kwargs: Any
    ) -> Optional[aiohttp.ClientResponse]:
        # `api=True` para endpoints oficiales con llave: robots.txt regula el
        # rastreo de un sitio, no el acceso a una API bajo sus propios términos.
        if not api and not await self._allowed(url):
            log.warning("robots.txt prohíbe %s — se omite", url)
            return None
        host = urlparse(url).netloc
        assert self._session is not None
        for attempt in range(retries + 1):
            await self.limiter.wait(url)
            try:
                resp = await self._session.get(url, **kwargs)
                if resp.status == 429:
                    self.limiter.castigar(host, _espera_429(resp, host))
                if resp.status == 429 or resp.status >= 500:
                    await resp.release()
                    raise aiohttp.ClientResponseError(
                        resp.request_info, resp.history, status=resp.status, message="reintentable"
                    )
                return resp
            except Exception as exc:
                if attempt == retries:
                    log.warning("fallo al consultar %s: %s", url, exc)
                    return None
                await asyncio.sleep(2 ** attempt + random.uniform(0, 1))   # (y el castigo, si hubo 429)
        return None

    async def json(self, url: str, **kwargs: Any) -> Optional[Any]:
        resp = await self.get(url, **kwargs)
        if resp is None:
            return None
        async with resp:
            if resp.status != 200:
                log.debug("HTTP %s en %s", resp.status, url)
                return None
            try:
                return await resp.json(content_type=None)
            except Exception as exc:
                log.debug("respuesta no-JSON en %s: %s", url, exc)
                return None

    async def text(self, url: str, **kwargs: Any) -> Optional[str]:
        resp = await self.get(url, **kwargs)
        if resp is None:
            return None
        async with resp:
            return await resp.text() if resp.status == 200 else None

    async def post_form(
        self, url: str, data: dict[str, str], *, auth: Any = None, headers: Any = None
    ) -> tuple[int, Any]:
        """POST con cuerpo form-urlencoded (OAuth, fichas de tiendas). Respeta el ritmo por host."""
        assert self._session is not None
        await self.limiter.wait(url)
        try:
            async with self._session.post(url, data=data, auth=auth, headers=headers) as resp:
                try:
                    body = await resp.json(content_type=None)
                except Exception:
                    body = await resp.text()
                return resp.status, body
        except Exception as exc:                      # sin red, DNS caído, host mal escrito
            log.warning("no se pudo contactar %s: %s", url, exc)
            return 0, {"error": str(exc)}

    async def post_json_datos(self, url: str, payload: Any, *, retries: int = 2,
                              **kwargs: Any) -> tuple[int, Any]:
        """POST con cuerpo JSON a una API (con ritmo por host y por ruta) y su respuesta
        decodificada. Reintenta como `get` si hay un 429, un 5xx o un fallo de red."""
        assert self._session is not None
        host = urlparse(url).netloc
        status, body = 0, None
        for attempt in range(retries + 1):
            await self.limiter.wait(url)
            try:
                async with self._session.post(url, json=payload, **kwargs) as resp:
                    status = resp.status
                    if status == 429:
                        self.limiter.castigar(host, _espera_429(resp, host))
                    try:
                        body = await resp.json(content_type=None)
                    except Exception:
                        body = await resp.text()
            except Exception as exc:
                log.warning("no se pudo contactar %s: %s", url, exc)
                status, body = 0, None
            if status != 429 and status < 500 and status != 0:
                return status, body
            if attempt < retries:
                log.info("%s respondió %s; reintento", url, status or "sin conexión")
                await asyncio.sleep(2 ** attempt + random.uniform(0, 1))
        return status, body

    async def post_json(self, url: str, payload: Any, **kwargs: Any) -> int:
        """Salida (webhooks de notificación). No pasa por robots.txt."""
        assert self._session is not None
        try:
            async with self._session.post(url, json=payload, **kwargs) as resp:
                await resp.read()
                return resp.status
        except Exception as exc:
            log.warning("no se pudo notificar a %s: %s", url, exc)
            return 0
