"""Pruebas de configuración que comparten la terminal y el panel."""
from __future__ import annotations

from typing import Any

from . import adapters
from .fetch import Fetcher
from .models import Event, Offer
from .notifiers import build_notifiers, fan_out


def _paso(nombre: str, ok: bool, detalle: str = "") -> dict[str, Any]:
    return {"paso": nombre, "ok": ok, "detalle": detalle}


def _huella(valor: str) -> str:
    """Describe un secreto sin revelarlo: sirve para detectar recortes al pegar."""
    if not valor:
        return "vacío"
    inicio = valor[:4]
    return f"{len(valor)} caracteres, empieza con «{inicio}» y termina en «{valor[-4:]}»"


async def probar_ebay(target: dict[str, Any], fetcher: Fetcher) -> list[dict[str, Any]]:
    """Token, búsqueda, filtros. Cada paso dice si pasó y por qué no."""
    pasos: list[dict[str, Any]] = []
    target = dict(target, enabled=True)
    entorno = target.get("environment", "production")
    cid = target.get("client_id") or ""
    secret = target.get("client_secret") or ""

    if not cid or not secret:
        return [_paso("Llaves", False, "Falta el App ID o el Cert ID de eBay en Ajustes.")]
    if "-SBX-" in cid and entorno == "production":
        return [_paso("Llaves", False, "Esas llaves son de sandbox (llevan -SBX-) y el monitor está en producción.")]
    if "-PRD-" in cid and entorno == "sandbox":
        return [_paso("Llaves", False, "Esas llaves son de producción y el monitor está en sandbox.")]
    pasos.append(_paso("Llaves", True, f"App ID {cid[:12]}…, entorno {entorno}"))
    esperado = "PRD-" if entorno == "production" else "SBX-"
    pasos.append(_paso(
        "Cert ID guardado",
        secret.startswith(esperado),
        f"{_huella(secret)}. "
        + ("Correcto: los Cert ID empiezan con ese prefijo."
           if secret.startswith(esperado)
           else f"Un Cert ID de {entorno} normalmente empieza con «{esperado}». "
                "Revisa que no hayas pegado el Dev ID ni el de otro keyset, "
                "y que no se haya cortado al copiar."),
    ))

    adapter = adapters.build("ebay", target, fetcher)
    token = await adapter._token(force=True)
    if not token:
        detalle = adapter.ultimo_error_token or "sin respuesta"
        if "invalid_client" in detalle or "authentication failed" in detalle:
            detalle += (". eBay rechaza el par App ID + Cert ID. Causas, en orden de "
                        "frecuencia: el Cert ID es de otro keyset o está incompleto; "
                        "se pegó el Dev ID en lugar del Cert ID; o el keyset de producción "
                        "aún no está habilitado porque falta completar la verificación de "
                        "la cuenta en developer.ebay.com.")
        pasos.append(_paso("Token", False, detalle))
        return pasos
    pasos.append(_paso("Token", True, "eBay aceptó las llaves"))

    status, data = await adapter._search(token)
    if status != 200:
        pasos.append(_paso("Búsqueda", False, f"eBay respondió HTTP {status}"))
        return pasos
    crudos = (data or {}).get("itemSummaries") or []
    pasos.append(_paso("Búsqueda", True, f"{len(crudos)} resultado(s) sin filtrar"))

    ofertas = await adapter.poll()
    detalle = "; ".join(f"{o.title[:50]} ({o.price_str()})" for o in ofertas[:3])
    if crudos and not ofertas:
        detalle = "La API respondió, pero tus filtros descartaron todo: revisa palabras, exclusiones y precio máximo."
    elif not crudos and entorno == "sandbox":
        detalle = "Normal en sandbox: casi no tiene listados reales."
    elif not ofertas:
        detalle = "Sin resultados para esa búsqueda ahora mismo."
    pasos.append(_paso("Filtros", bool(ofertas) or not crudos, f"{len(ofertas)} después de filtrar. {detalle}"))
    return pasos


async def probar_notificaciones(configs: list[dict[str, Any]], fetcher: Fetcher) -> list[dict[str, Any]]:
    canales = [n for n in build_notifiers(configs, fetcher) if n.name != "console"]
    if not canales:
        return [_paso("Canales", False, "No hay ningún canal configurado con llave.")]
    demo = Offer(
        key="demo:prueba", title="Prueba de KartonBarato: si ves esto, las alertas llegan.",
        url="https://ntfy.sh", retailer="Prueba", market="US", in_stock=True,
        price=12.34, currency="USD",
    )
    await fan_out(canales, Event("restock", demo, "prueba"))
    return [_paso("Envío", True, f"Enviado a {', '.join(c.name for c in canales)}. Revisa tu teléfono.")]
