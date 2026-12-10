Respuestas reales de shop.95gamecenter.com capturadas el 2026-09-25 (UTC) para
Fierce Guardianship y Ketria Triome:

- `kiosk_detail_<marcador>.html`: respuesta de `php/kiosk_detail.php` (precio de
  venta y existencia por SKU; `null` si no hay stock).
- `sku_master_extracto.js`: las entradas de esas impresiones en `jsons/sku-master-*.js`,
  copiadas tal cual (su `price` es el de lista, no el de venta).
- `kiosk_changes_extracto.html`: el cambio del día para esas impresiones (la copia
  NM de Commander 2020 #35 se vendió esa mañana).
- `catalogo_extracto.json`: sus filas del catálogo (`cards-*.js`) y ediciones
  (`set-master-*.js`), en el formato de la caché del adaptador.
- `kiosko_ficha_con_guiones_TLE_307.html`: `kyosk_item_js` tal como lo deja el kiosko
  en el navegador, con las filas que muestra como "---" (`wish: true`, precio 0).
