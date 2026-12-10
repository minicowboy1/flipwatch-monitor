Respuestas reales capturadas el 2026-09-25 (UTC) para Ketria Triome y Fierce Guardianship:

- `scryfall_<carta>.json`: `GET api.scryfall.com/cards/search?q=!"<carta>" game:paper&unique=prints`
  (todas las impresiones en papel, con los precios de mercado de TCGplayer en `prices`).
- `scg_<carta>.json`: respuestas de `POST starcitygames.com/graphql` (API GraphQL de la
  tienda, BigCommerce) con la consulta `CONSULTA_SCG` de `flipwatch/precios.py`, buscando
  `"<carta>"`. Trae todos los idiomas; el código se queda con los de inglés.
- `mtgjson_<EDICIÓN>.json.gz`: extracto de `mtgjson.com/api/v5/<EDICIÓN>.json.gz` con solo las
  cartas de esas dos (objetos completos, tal cual).
- `mtgjson_AllPricesToday_extracto.json.gz`: extracto de `AllPricesToday.json.gz` del mismo día
  con las entradas de esas impresiones, más tres entradas ajenas del principio del archivo
  para que el lector tenga que saltarlas.

El token de SCG no se guarda: las pruebas usan uno inventado.
