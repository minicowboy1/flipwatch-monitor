"""Canales de salida. Un Event entra, se abanica a todos los canales activos."""
from __future__ import annotations

import asyncio
import logging
from typing import Any

from ..fetch import Fetcher
from ..models import Event, foto_ebay

log = logging.getLogger("flipwatch.notify")

def _envio(offer: Any) -> str:
    """Deja claro si la cifra ya trae el envío o no."""
    if offer.extra.get("shipping_known") is None:
        return ""
    if not offer.extra.get("shipping_known"):
        return "solo el artículo: eBay no informó el envío"
    envio = offer.extra.get("shipping")
    if not envio:
        return "envío gratis"
    return f"incluye {envio:,.2f} de envío"


def _vendedor(offer: Any) -> str:
    """Vendedor con sus reseñas, para meterlo en una línea de la alerta."""
    nombre = offer.extra.get("seller")
    if not nombre:
        return ""
    partes = [nombre]
    if (n := offer.extra.get("seller_score")) is not None:
        partes.append(f"{n:,} reseñas")
    if (p := offer.extra.get("seller_pct")) is not None:
        partes.append(f"{p}% positivas")
    return ", ".join(partes)


COLORS = {"restock": 0x2ECC71, "price_drop": 0xF1C40F, "new_listing": 0x3498DB,
          "back_out": 0xE74C3C, "ending_soon": 0xE67E22, "bid_up": 0x9B59B6,
          "best_price": 0x16A085}


class Notifier:
    name = "base"

    def __init__(self, config: dict[str, Any], fetcher: Fetcher):
        self.config = config
        self.fetcher = fetcher
        #: si se define, este canal solo recibe eventos de estos mercados/tipos
        self.markets: list[str] = config.get("markets", [])
        self.kinds: list[str] = config.get("kinds", [])

    def wants(self, event: Event) -> bool:
        if self.markets and event.offer.market not in self.markets:
            return False
        if self.kinds and event.kind not in self.kinds:
            return False
        return True

    async def send(self, event: Event) -> None:
        raise NotImplementedError


class ConsoleNotifier(Notifier):
    name = "console"

    async def send(self, event: Event) -> None:
        o = event.offer
        bits = [b for b in (event.restante, _envio(o), _vendedor(o), event.delta_str, event.note) if b]
        if event.score is not None:
            bits.append(f"score {event.score}/100")
        extra = f"  ({' · '.join(bits)})" if bits else ""
        print(f"[{event.headline}] {o.title} · {o.price_str()}{extra}\n    {o.url}")


class DiscordNotifier(Notifier):
    """Webhook de Discord. Un webhook por canal: MX, US, alta prioridad, etc."""

    name = "discord"

    async def send(self, event: Event) -> None:
        o = event.offer
        fields = [
            {"name": "Precio", "value": o.price_str() + (f" ({_envio(o)})" if _envio(o) else ""), "inline": True},
            {"name": "Mercado", "value": o.market, "inline": True},
            {"name": "Retailer", "value": o.retailer, "inline": True},
        ]
        if event.delta_str:
            fields.append({"name": "Cambio", "value": event.delta_str, "inline": False})
        if o.sku:
            fields.append({"name": "SKU", "value": str(o.sku), "inline": True})
        if vend := _vendedor(o):
            fields.append({"name": "Vendedor", "value": vend, "inline": False})
        payload: dict[str, Any] = {
            "username": self.config.get("username", "KartonBarato"),
            "embeds": [{
                "title": o.title[:250] or "(sin título)",
                "url": o.url or None,
                "description": event.headline,
                "color": COLORS.get(event.kind, 0x95A5A6),
                "fields": fields,
                "thumbnail": {"url": o.image} if o.image else None,
                "footer": {"text": f"KartonBarato · {event.target_name}"},
            }],
        }
        if role := self.config.get("mention_role_id"):
            payload["content"] = f"<@&{role}>"
        status = await self.fetcher.post_json(self.config["webhook_url"], payload)
        if status >= 300:
            log.warning("Discord respondió %s", status)


class TelegramNotifier(Notifier):
    name = "telegram"

    async def send(self, event: Event) -> None:
        o = event.offer
        text = (
            f"*{event.headline}*\n{o.title}\n{o.price_str()}"
            + (f"\n_{event.delta_str}_" if event.delta_str else "")
            + (f"\n{o.url}" if o.url else "")
        )
        url = f"https://api.telegram.org/bot{self.config['bot_token']}/sendMessage"
        await self.fetcher.post_json(url, {
            "chat_id": self.config["chat_id"],
            "text": text,
            "parse_mode": "Markdown",
            "disable_web_page_preview": False,
        })


class NtfyNotifier(Notifier):
    """Push al teléfono vía ntfy.sh (o tu propio servidor ntfy).

    Para uso personal es lo más práctico: instalas la app, te suscribes a un
    topic privado y no necesitas ni servidor de Discord ni bot.
    """

    name = "ntfy"

    PRIORITY = {"restock": 5, "ending_soon": 5, "best_price": 4, "price_drop": 3,
                "new_listing": 3, "bid_up": 2, "back_out": 2}
    TAGS = {
        "restock": ["rotating_light"], "best_price": ["trophy"],
        "price_drop": ["chart_with_downwards_trend"], "new_listing": ["new"],
        "back_out": ["x"], "ending_soon": ["hourglass_flowing_sand"], "bid_up": ["hammer"],
    }

    async def send(self, event: Event) -> None:
        o = event.offer
        lines = [o.title, o.price_str()]
        if event.restante:
            lines.append(event.restante)
        if o.extra.get("bids") is not None:
            lines.append(f"{o.extra['bids']} puja(s)")
        if envio := _envio(o):
            lines.append(envio)
        if vend := _vendedor(o):
            lines.append(vend)
        if event.delta_str:
            lines.append(event.delta_str)
        if event.note:
            lines.append(event.note)
        if event.score is not None:
            lines.append(f"Más barato que el {event.score}% del historial")
        payload: dict[str, Any] = {
            "topic": self.config["topic"],
            "title": event.headline,
            "message": "\n".join(lines),
            "priority": self.config.get("priority") or self.PRIORITY.get(event.kind, 3),
            "tags": self.TAGS.get(event.kind, []),
        }
        if o.image:
            # la app de ntfy muestra la foto dentro de la notificación
            payload["attach"] = foto_ebay(o.image, 1600)
        if o.url:
            payload["click"] = o.url
            payload["actions"] = [{"action": "view", "label": "Abrir", "url": o.url}]
        server = self.config.get("server", "https://ntfy.sh").rstrip("/")
        status = await self.fetcher.post_json(server, payload)
        if status >= 300:
            log.warning("ntfy respondió %s", status)


class WebhookNotifier(Notifier):
    """JSON crudo hacia tu propio backend, app móvil o cola de push."""

    name = "webhook"

    async def send(self, event: Event) -> None:
        o = event.offer
        await self.fetcher.post_json(self.config["url"], {
            "kind": event.kind,
            "target": event.target_name,
            "offer": {
                "key": o.key, "title": o.title, "url": o.url, "retailer": o.retailer,
                "market": o.market, "in_stock": o.in_stock, "price": o.price,
                "currency": o.currency, "image": o.image, "sku": o.sku,
            },
            "previous_price": event.previous_price,
        })


NOTIFIERS: dict[str, type[Notifier]] = {
    c.name: c
    for c in (ConsoleNotifier, DiscordNotifier, NtfyNotifier, TelegramNotifier, WebhookNotifier)
}


REQUIRED = {"discord": "webhook_url", "ntfy": "topic", "telegram": "bot_token", "webhook": "url"}


def build_notifiers(configs: list[dict[str, Any]], fetcher: Fetcher) -> list[Notifier]:
    """Construye los canales; los que están sin llave se omiten en silencio."""
    out = []
    for cfg in configs:
        kind = cfg.get("type", "console")
        if kind not in NOTIFIERS:
            raise KeyError(f"notificador desconocido: {kind}. Disponibles: {sorted(NOTIFIERS)}")
        campo = REQUIRED.get(kind)
        if campo and not cfg.get(campo):
            log.debug("canal %s sin '%s': se omite hasta que lo configures", kind, campo)
            continue
        out.append(NOTIFIERS[kind](cfg, fetcher))
    return out


async def fan_out(notifiers: list[Notifier], event: Event) -> None:
    tasks = [n.send(event) for n in notifiers if n.wants(event)]
    for result in await asyncio.gather(*tasks, return_exceptions=True):
        if isinstance(result, Exception):
            log.warning("fallo al notificar: %s", result)
