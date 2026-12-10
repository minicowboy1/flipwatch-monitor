# FlipWatch — monitores, subastas y pedidos de cartas

*English: [README.md](README.md).*

El lanzador para mi grupo se llama **KartonBarato** (`KartonBarato.bat`) y con ese nombre aparece en el panel; el código y el paquete de Python se llaman `flipwatch`.

## Qué hace

Núcleo de un servicio tipo FlipFlip: detecta restocks y bajas de precio en
retailers de México y Estados Unidos, y los manda a Discord, Telegram o tu
propio backend. Sin auto-checkout: esto detecta y avisa, la compra la hace
una persona.

## Puesta en marcha (Windows)

1. Descarga el proyecto (botón verde **Code → Download ZIP**) y descomprímelo donde quieras.
2. Doble clic en **KartonBarato.bat**. La primera vez instala lo necesario
   (tarda un minuto) y luego abre el panel en tu navegador.
3. En el panel, sección Ajustes: pon tu tema de ntfy y tus llaves de eBay,
   pulsa "Guardar ajustes" y prueba con los botones de al lado.
4. "Agregar un monitor" y listo. Deja la ventana negra abierta; para
   detenerlo, ciérrala.

¿No quieres dejar la PC prendida? Súbelo a un servidor: ver
[Correrlo en la nube](#correrlo-en-la-nube-sin-tu-pc).

Requiere Python 3.10 o superior instalado. Si no lo tienes, el .bat te lo
dice y te manda a python.org: al instalar, marca "Add python.exe to PATH".

Todo lo que sigue es para quien prefiera la terminal.

## Uso desde terminal

```bash
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt
python -m flipwatch web            # panel + monitores; crea config.yaml y .env si faltan
python -m flipwatch adapters       # qué hay disponible
python -m flipwatch dry-run        # un ciclo, imprime y no envía nada
python -m flipwatch test-notify    # alerta de prueba a tus canales reales
python -m flipwatch state          # qué se vigila y a qué precio
python -m flipwatch check-ebay     # comprobar que tus llaves de eBay sirven
python -m flipwatch -v run         # monitores sin panel (el -v va antes del comando)
python3 tests/test_engine.py       # prueba completa sin internet
```

## Arquitectura

```
config.yaml ──► Engine ──► Adapter.poll() ──► [Offer]
                  │                              │
                  │                        Store.diff()   ← SQLite
                  │                              │
                  └──────────────────────► [Event] ──► fan_out ──► Discord / Telegram / Webhook
```

- **Un worker asíncrono por target**, con su propio intervalo y jitter, de
  modo que un retailer lento no bloquea a los demás.
- **`Store.diff()`** compara contra el último estado conocido: solo un cambio
  real genera evento. El primer ciclo aprende el estado y no alerta.
- **Cooldown por `(oferta, tipo)`**: si un producto parpadea entre disponible
  y agotado, se avisa una vez cada 15 minutos, no cada 30 segundos. Esto es
  lo que decide si la gente deja el canal activado o lo silencia.
- **Enrutamiento por canal**: cada notificador puede filtrar por `markets`
  (MX/US) y por `kinds` (restock, price_drop…).
- **Historial de precios**: cada punto se guarda en `price_history`, así que
  además del `price_drop` por porcentaje hay un evento `best_price` ("no lo
  veíamos tan barato en 90 días") y un `score` de 0 a 100 en cada alerta.
  Un −10% sobre un precio inflado no vale nada; el percentil sí.

## Uso personal: decklists y presupuesto

`scryfall_deck` lee una decklist en formato Moxfield/MTGO, busca la impresión
más barata de cada carta y hace dos cosas:

- vigila el **total del mazo** contra un tope (`budget`) e ignora las tierras
  básicas si se lo pides, avisando cuando entra o sale del presupuesto;
- vigila **cartas sueltas** contra un precio objetivo (`card_targets`) y
  avisa cuando alguna llega a tu número.

```yaml
- name: "Mazo EDH · tope 80 USD"
  type: scryfall_deck
  decklist_file: "mazos/mi-mazo.txt"
  budget: 80
  ignore_basics: true
  interval: 21600
  card_targets:
    "Demonic Tutor": 18.00
```

## Nota sobre México

Mercado Libre cerró su endpoint de búsqueda pública (`/sites/MLM/search`):
devuelve 403 aunque uses token, y no publicaron un reemplazo. El adaptador
sigue en el código por si lo reabren, pero viene apagado. Para MX la vía que
sí funciona son las tiendas Shopify: abre la dirección de la tienda seguida de
`/products.json` y si ves JSON, el adaptador `shopify` la lee sin llaves.

## Vigilar a un vendedor en eBay

`ebay` usa la API oficial Browse con flujo `client_credentials`: la app pide un
token cada 2 h y lo renueva sola, sin que tú inicies sesión. Necesitas llaves
gratuitas de developer.ebay.com (App ID y Cert ID).

```yaml
- name: "eBay · vendedor favorito bajo 15 USD"
  type: ebay
  client_id: "${EBAY_CLIENT_ID}"
  client_secret: "${EBAY_CLIENT_SECRET}"
  query: "mtg demonic tutor"
  sellers: ["starcitygames"]
  max_price: 15
  buying_options: [fixed_price]
  include_shipping: true
  alert_on_new: true
  interval: 300
```

El envío se muestra siempre desglosado: "24.99 + 3.50 de envío", "envío
gratis" o "envío no informado". Cuando eBay no lo informa, el precio aparece
rayado en el panel para que no lo confundas con un total. Para que eBay
calcule el envío hay que decirle a dónde llega el paquete: se pone el código
postal en Ajustes y viaja en la cabecera `X-EBAY-C-ENDUSERCTX`. Con
`require_shipping_known: true` se descartan los listados sin envío informado.

Cada resultado trae el vendedor con su número de reseñas y su porcentaje de
valoraciones positivas, tanto en el panel como en las notificaciones. Con
`min_seller_score: 100` se descartan los vendedores por debajo de esas reseñas.

Dos detalles prácticos:

- `include_shipping: true` suma el envío antes de comparar contra `max_price`.
  Un listado de 9 USD con 6 de envío no es un listado de 9 USD.
- El grado de una carta (*Damaged*, *Heavily Played*) no viaja en los
  `conditionIds` de eBay, que solo distinguen nuevo/usado. Va en el título, así
  que se filtra con `keywords` y `exclude`.

El plan gratuito da 5,000 llamadas al día. Un target cada 5 minutos gasta 288.

### Comprobar las llaves

```bash
python -m flipwatch check-ebay
```

Pide un token, hace una búsqueda de prueba y aplica tus filtros, informando en
qué paso falla. Detecta el error más común: usar llaves de sandbox (llevan
`-SBX-`) con `environment: production`, o al revés.

### Subastas

```yaml
- name: "Subastas · Sword of Light and Shadow"
  type: ebay
  card_name: "Sword of Light and Shadow"   # exige MTG/Magic en el título
  auctions: true
  max_price: 60
  include_shipping: true
  exclude: [proxy, custom, altered, "lot of"]
  alert_on_new: true
  ending_soon_minutes: 15
```

Con `auctions: true` el precio que se compara es la **puja actual** más el
envío, no el "Buy It Now". Los eventos propios de subasta son `new_listing`
(apareció una), `bid_up` (alguien pujó) y `ending_soon` (le quedan N minutos,
suena una sola vez).

### Sobre pujar automáticamente

eBay permite el sniping, incluido el software que puja por ti. Lo que no está
al alcance de cualquiera es el **Offer API**, que es el único camino oficial
para poner una puja: funciona en sandbox para todos, pero en producción es de
acceso restringido y hay que pedirle aprobación a eBay presentando un caso de
negocio. Por eso este programa detecta y avisa, pero no puja.

## 95 Game Center

`gamecenter95` vigila una carta por nombre en shop.95gamecenter.com y avisa
cuando una impresión entra en existencia (o vuelve), o cuando baja de precio.
Se puede acotar por edición y por condición:

```yaml
- name: "95 Game Center · Sol Ring"
  type: gamecenter95
  card_name: "Sol Ring"
  game: mtg                       # mtg | pokemon | lorcana | star_wars | one_piece | riftbound
  sets: ["Commander 2014", "C16"] # opcional: nombre o código de la edición
  conditions: [NM, SP]            # opcional: como las muestra la tienda
  max_price: 5
  interval: 600
```

Cada resultado es una impresión en una condición: "Sol Ring · Commander 2014
#270 · SP · 4 disp.". La cantidad disponible es la real: la tienda la manda
en sus datos aunque su página no la muestre (el "0" junto al carrito es lo
que vas a comprar). Lo agotado también se guarda, plegado en el panel, para
avisar el día que vuelva; y una impresión que la tienda nunca había tenido
avisa en cuanto llega.

Cómo funciona por dentro. Su kiosko es una aplicación en JavaScript que, al
abrirla, baja el catálogo y el inventario completos (la pantalla de carga de
unos 30 segundos) y busca en el navegador. El adaptador lee esos mismos
archivos sin navegador:

- **Catálogo** (unos 12 MB comprimidos): se baja la primera vez, se guarda en
  `cache_95gamecenter.json.gz` junto a la base y solo se renuevan los
  archivos que la tienda cambia. La primera revisión tarda cerca de un
  minuto; las demás, menos de uno.
- **Inventario** (unos 3 MB): se baja cuando la tienda lo regenera (una vez
  al día). Entre tanto, cada ciclo pide solo los cambios del día (unos
  25 KB). Varios monitores de esta tienda comparten la misma consulta.
- **Precio de venta**: el `price` del inventario es el de lista; el kiosko
  cobra otro, menor (57.95 donde el inventario dice 64.95). Por eso precio y
  existencia de cada impresión con stock salen de su ficha
  (`php/kiosk_detail.php`, lo mismo que ves al tocar la carta), que se vuelve
  a pedir cuando cambia su inventario o cada hora. Nunca se suma envío: con
  `shipping: 4.50` en el monitor se muestra aparte.

Detalles que conviene saber:

- La tienda guarda como `NM` lo que enseña como **SP**, y como `MT` lo que
  enseña como **NM**. En `conditions` se escribe lo que ves en la tienda.
- Los precios están en dólares y el enlace abre el kiosko: la tienda no tiene
  direcciones por carta. Las fotos son las de Scryfall (solo Magic).
- El servidor rechaza cualquier User-Agent que no empiece con
  `Mozilla/5.0`. El adaptador usa la forma de los rastreadores,
  `Mozilla/5.0 (compatible; FlipWatchBot/…)`, igual que Googlebot: pasa el
  filtro sin hacerse pasar por un navegador.

## Amigos: Subastas y Stock USA

Cada amigo entra con un link personal y elige arriba entre dos secciones:

- **Subastas**: sus propias alertas de subastas de eBay (ver abajo).
- **Stock USA**: su wishlist y el pedido grupal a 95 Game Center.

El botón con su nombre, arriba a la derecha, abre su cuenta: crear o cambiar
usuario y contraseña, y cerrar sesión en ese dispositivo. Mientras no tenga
usuario, un aviso discreto le sugiere crearlo.

Las páginas no cargan nada de Google ni de otros sitios: las tipografías
(IBM Plex Sans y Zilla Slab, licencia OFL) van en `flipwatch/static/fuentes`
y se sirven desde `/_fuentes/`, y los íconos son de Phosphor (MIT), dentro de
cada página.

### Subastas de cada amigo

Cada quien crea hasta 5 alertas: la carta de Magic (se valida contra
Scryfall y se exige exacta en el título), el precio máximo con envío, cuántos
minutos antes del cierre avisar, palabras a descartar y si solo quiere
artículos en Estados Unidos. Ve las subastas encontradas con su foto, puja,
tiempo restante, vendedor y envío, y puede pausar o borrar cada alerta.

Los avisos llegan al **ntfy de esa persona**: pone su propio tema en
"Avisos a tu teléfono" y prueba con un botón. Nunca van a tus canales, y sus
resultados no se mezclan con tus monitores aunque vigilen la misma carta.

Usan tus llaves de eBay. Cada alerta se revisa cada 10 minutos (144 llamadas
al día); el plan gratuito de eBay da 5,000 al día, así que caben unas 30
alertas entre todos además de tus monitores. El panel muestra el total.

### Stock USA: wishlists y pedido grupal

Para un grupo que hace pedidos juntos a 95 Game Center. El panel sigue siendo
solo tuyo (con `FLIPWATCH_PASSWORD`); cada amigo entra con un link personal
`https://tu-app/a/<token>`, sin contraseña ni registro.

1. En el panel, abre **Amigos: subastas y Stock USA**, escribe el nombre y pulsa
   **Dar de alta**. El link se copia solo; también está el botón **Copiar
   link** en cada persona.
2. **Nuevo link** invalida el anterior (por si se filtra). **Desactivar**
   corta el acceso y saca a esa persona del pedido sin borrar su lista.
3. **Mi página de amigo** abre tu propia página, que funciona igual que
   la de los demás.

Con su link, cada quien agrega cartas (juego, nombre y, si quiere, ediciones,
condiciones, precio máximo y cantidad), las edita o las quita. Solo puede
tocar su propia lista. También puede pegar una lista de Moxfield o texto
plano ("1 Nombre", "1x Nombre", "1 Sol Ring (C14) 270"): antes de guardar ve
una vista previa con los nombres corregidos por Scryfall y lo que no se
reconoció marcado para corregir o descartar. Puede agregarla a su lista o
reemplazarla, con condiciones y precio máximo para todo el lote. **Exportar
lo disponible** devuelve lo que hay en la tienda en el mismo formato.

Cada carta de la lista ocupa una línea con su estado, el precio más barato
en la tienda y cuánto cuesta contra el NM más barato de otras tiendas:

- **Disponible**: hay copias dentro de tu precio máximo.
- **Arriba de tu precio**: hay, pero todo pasa de tu tope (igual se puede pedir).
- **Sin stock**, **Revisando la tienda** o **No se pudo revisar**.

Al tocarla se despliega: todas las copias con existencia, de la más barata a
la más cara, cada una con su botón **Pedir**; las que ya están en tu pedido
muestran cuántas llevas, con botones para sumar o restar. Debajo van los
avisos de lo que pediste (se agotó, quedan menos, cambió de precio o hay
conflicto) con un botón para aceptar lo que hay ahora, la comparación de
precios y los botones para editar o quitar la carta. Con cinco cartas o más
aparecen filtros (Disponibles, En mi pedido, Con avisos, Sin stock) y con
ocho, un buscador. Abajo, la barra **Tu pedido** dice cuántas cartas llevas
y cuánto suman, y lleva al pedido del grupo.

La pestaña **Pedido del grupo** (la ven todos los que tienen link) junta lo
que cada quien confirmó con **Pedir**: edición, número, condición, precio y
cantidad, con subtotal por persona y total del grupo; tu sección sale
primero y abierta. Si varias personas piden la misma copia y no alcanza, se
marca **Conflicto**. Lo que apareció desde la última visita de cada quien
sale como **Nuevo**.

Todas las listas se consolidan en una búsqueda por carta y juego, con el
adaptador `gamecenter95`; los filtros de cada persona se aplican después.
Las búsquedas van a una cola con una pausa entre consultas y el avance se ve
en la página ("Revisando 12 de 45"). Se revisa todo cada 45 minutos
(cámbialo en el panel); una carta nueva se revisa en cuanto se agrega.

## Comparación de precios (Magic)

Cada carta de Magic en las wishlists, el pedido del grupo y los monitores de
95 Game Center trae una fila con cuatro precios de la misma impresión
(edición + número): 95 GC con su condición, TCGplayer (mercado), Card Kingdom
(NM) y Star City Games (por condición, aunque esté agotado). Se resalta la más
barata que se puede comprar y dice cuánto ahorras o cuánto de más cuesta 95 GC.

| Fuente | De dónde | Se actualiza |
|---|---|---|
| TCGplayer | precios de Scryfall (`usd`, `usd_foil`, `usd_etched`) | cada 24 h por carta |
| Card Kingdom | `AllPricesToday.json.gz` de MTGJSON, leído en streaming | una vez al día |
| Star City Games | API GraphQL de su tienda (BigCommerce), token público de su portada | cada 12 h por carta, en cola con ~6-9 s entre consultas |

Solo se buscan cartas que están en alguna wishlist o monitor. Si SCG falla se
muestra "SCG no disponible por ahora" y se reintenta en el siguiente ciclo
(cada 30 min). Prueba en vivo: `python tools/comparar_precios.py "Sol Ring"`.

## Polar Jogos (Brasil) en "Mi lista"

Cada carta de Magic de "Mi lista" muestra también lo que hay en
[Polar Jogos](https://www.polarjogos.com.br/), convertido a dólares, y cada copia
contra el NM de Star City Games de la misma impresión (`flipwatch/polar.py`).

- La tienda corre en la plataforma de LigaMagic y no tiene API: se lee el HTML
  de su búsqueda (`?view=ecom/itens&busca=<carta>`), que redirige a la página de
  la carta con todas sus copias (edición, idioma, condición, extras, existencia y
  precio en reales). Si da una lista, se repite con `searchExactMatch=1`.
- Su robots.txt pide `Crawl-delay: 360`: se busca **una carta cada 6 minutos**,
  en cola (primero las nuevas) y cada resultado se guarda 24 h. Si bloquea o
  falla, se conserva el último dato y se reintenta a los 30 min.
- Reales a dólares con el **dólar PTAX de venta del Banco Central do Brasil**
  (API pública Olinda), el último día publicado, guardado 12 h. Sin envío ni impuestos.
- Polar no publica número de colección: la impresión se empata por edición. LigaMagic
  pone las variantes en su propia edición (p. ej. `CIKO`, `BFCMM`), así que la
  edición simple es la impresión base; si una variante es ambigua se marca "aprox.".
- Los filtros de cada persona (ediciones, condiciones, precio máximo en USD) aplican igual.
- Prueba sin internet: `python tests/test_polar.py`.

## Notificaciones sin Discord

Para uso personal el canal `ntfy` es el más cómodo: instalas la app, te
suscribes a un topic privado y recibes push con botón directo al producto.
Sin bots, sin servidor, sin cuentas.

```yaml
notifiers:
  - type: ntfy
    topic: "algo-largo-e-impredecible-42"
```

## Adaptadores incluidos

| Adaptador | Mercado | Fuente |
|---|---|---|
| `shopify` | MX / US | endpoint público `/products.json` (cientos de card shops) |
| `mercadolibre` | MX | API oficial — **bloqueada por ML desde 2025, devuelve 403** |
| `bestbuy` | US | API oficial de developer.bestbuy.com (requiere llave) |
| `json_api` | cualquiera | cualquier endpoint JSON, con mapeo configurable |
| `rss` | cualquiera | feeds de anuncios y lanzamientos |
| `scryfall_deck` | — | precios de cartas de MTG y total de un mazo (API oficial, sin llave) |
| `ebay` | US / MX | API oficial Browse: filtra por vendedor, precio, condición y país |
| `gamecenter95` | US | inventario de 95 Game Center (los archivos que carga su kiosko) |

### Agregar un retailer

Una subclase y ya. El motor no sabe nada de retailers:

```python
@register("mi_tienda")
class MiTiendaAdapter(Adapter):
    default_market = "MX"

    async def poll(self) -> list[Offer]:
        data = await self.fetcher.json(self.target["url"])
        return self.filter([
            Offer(key=f"mitienda:{i['id']}", title=i["nombre"], url=i["link"],
                  retailer="Mi Tienda", market="MX", in_stock=i["stock"] > 0,
                  price=i["precio"], currency="MXN")
            for i in data["items"]
        ])
```

## Límites deliberados

- `fetch.py` respeta `robots.txt` y aplica un intervalo mínimo por host. No
  rota proxies ni falsifica el User-Agent.
- No hay auto-checkout ni resolución de captchas. Los monitores de solo
  lectura son defendibles; automatizar compras viola los términos de todos
  los retailers, quema cuentas y tarjetas, y en el caso de boletos es
  ilegal en EE.UU. bajo la BOTS Act.
- Antes de agregar un retailer nuevo, revisa si tiene API oficial o programa
  de afiliados. Casi siempre lo hay, es más estable que raspar HTML y no te
  deja expuesto.

## Panel de control

El panel agrupa los resultados bajo el monitor que los encontró, así que las
búsquedas de cartas distintas no se mezclan. Al agregar un monitor de carta,
el nombre se autocompleta contra Scryfall y se guarda en su forma canónica,
que es la que después se exige en el título del listado.

Cada resultado lleva su foto. En eBay es la del propio listado (la API
Browse la trae junto con el precio, sin llamadas extra); al pulsarla se abre
en grande con las demás fotos del vendedor, para revisar el estado de la
carta antes de pujar. Con el botón "Fotos" la lista cambia a una cuadrícula.
Las cartas del adaptador `scryfall_deck` usan la imagen de Scryfall. La foto
también llega adjunta en la notificación de ntfy.

El panel sigue el modo claro u oscuro del sistema.


```bash
python -m flipwatch web
```

Abre http://localhost:8080/admin en el navegador y arranca los monitores en el mismo
proceso. Desde ahí ves los precios con su historial, enciendes y apagas
monitores, y fuerzas una revisión sin tocar la terminal. En tu PC escucha solo
en la máquina local: no queda expuesto a internet. En la nube sí queda
expuesto, y por eso ahí exige contraseña.

En Windows, `KartonBarato.bat` hace todo lo anterior con doble clic.

Al apagar o encender un monitor desde el panel se reescribe `config.yaml`, lo
que borra los comentarios del archivo. El original queda guardado como
`config.yaml.bak`.

## Correrlo en la nube (sin tu PC)

El mismo programa, con el mismo panel, corriendo en un servidor las 24 horas.
Tú entras al panel desde el navegador o el celular con una contraseña, y los
avisos te siguen llegando por ntfy aunque tu PC esté apagada.

Qué cambia respecto a la PC:

- **Contraseña obligatoria.** El panel queda en internet, así que no arranca
  si no defines `FLIPWATCH_PASSWORD`. El navegador te la pide al entrar
  (en "usuario" pon lo que quieras).
- **Disco persistente.** `config.yaml`, `.env` y el historial se guardan en
  `/data`. Si el servidor no tiene un volumen montado ahí, cada redespliegue
  borra tus monitores.
- Las llaves de ntfy y eBay se siguen poniendo en Ajustes del panel, igual
  que en la PC.

### Railway (todo desde el navegador)

Es la opción más sencilla: no hay que instalar nada y se actualiza sola cada
vez que subes un cambio a GitHub. Cobra por uso; un proceso pequeño como este
cabe en el plan Hobby (del orden de 5 USD al mes, revisa sus precios
actuales).

1. Entra a [railway.com](https://railway.com) con tu cuenta de GitHub.
2. **New Project → Deploy from GitHub repo** y elige este repositorio.
   Railway encuentra el `Dockerfile` y `railway.json` solo.
3. En el servicio, pestaña **Variables**, agrega
   `FLIPWATCH_PASSWORD` con una contraseña larga.
4. Clic derecho sobre el servicio → **Attach volume** (o Ctrl+K y escribe
   "volume"), con *mount path*
   `/data`. Este paso es el que evita perder todo al redesplegar.
5. **Settings → Networking → Generate Domain**. Abre esa dirección, pon la
   contraseña y ya estás en tu panel.
6. En Ajustes, pon tu tema de ntfy y tus llaves de eBay, y vuelve a crear tus
   monitores (los de la PC no se copian solos).

Cuando ya funcione en la nube, **deja de abrir KartonBarato.bat en la PC**: si
corren los dos, recibes cada alerta dos veces y gastas el doble de llamadas a
eBay.

### Cualquier otro servidor con Docker

El `Dockerfile` sirve igual en Fly.io, Render o un VPS. Lo único que necesita
es la variable `FLIPWATCH_PASSWORD` y un volumen en `/data`:

```bash
docker build -t flipwatch .
docker run -d --restart unless-stopped --name flipwatch \
  -p 8080:8080 -v flipwatch-datos:/data \
  -e FLIPWATCH_PASSWORD="una-contraseña-larga" flipwatch
```

En un VPS pon el panel detrás de HTTPS (por ejemplo con Caddy): la contraseña
viaja con cada petición y sin HTTPS iría en claro. En Railway, Fly.io y Render
el HTTPS ya viene incluido.

Evita los planes gratuitos que "duermen" el servicio cuando nadie lo visita:
un monitor dormido no avisa de nada.

### Variables de entorno

| Variable | Para qué |
|---|---|
| `FLIPWATCH_PASSWORD` | Contraseña del panel de admin. Obligatoria si escucha fuera de `127.0.0.1`. Los links de amigos (`/a/<token>`) no la piden. |
| `FLIPWATCH_DATA` | Carpeta de `config.yaml`, `.env` y la base (`/data` en Docker). |
| `FLIPWATCH_HOST` | Dónde escucha el panel. `0.0.0.0` en Docker; en la PC, `127.0.0.1`. |
| `PORT` | Puerto del panel (8080). Railway y otros lo ponen solos. |

La ruta `/salud` responde sin contraseña para que el servidor sepa que el
proceso sigue vivo.

### En tu propia Raspberry Pi

Sin panel, solo los monitores, como servicio de systemd:

```ini
# /etc/systemd/system/flipwatch.service
[Unit]
Description=KartonBarato
After=network-online.target

[Service]
WorkingDirectory=/home/pi/flipwatch
ExecStart=/usr/bin/python3 -m flipwatch run
Restart=always
RestartSec=10
EnvironmentFile=/home/pi/flipwatch/.env

[Install]
WantedBy=multi-user.target
```

## Siguientes pasos sugeridos

1. Dashboard local con gráficas del historial de precios.
2. Interruptor de hombre muerto: si un target lleva N horas sin responder,
   avisa. Los monitores fallan callados.
3. Inventario personal: qué tienes, a cuánto lo compraste, cuánto vale hoy.

## Mi papel

Diseñé y construí FlipWatch con Claude Code para mi grupo de amigos, que hace pedidos de cartas juntos: definí el problema y los requisitos, decidí qué tiendas y qué alertas importaban, probé cada versión con monitores reales y con el grupo, y decidí cada cambio.
