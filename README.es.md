# batch-slippage-bybit

**¿Cuánto cuesta de verdad esta orden, en este par, con este tamaño — y en cuántas
órdenes hijas me obliga a partirla Bybit? Una sola llamada responde a las dos
cosas, para doce pares y ocho tamaños a la vez.**

Dimensionar una orden en una bolsa real no es una pregunta sino cinco, y cada una
se esconde dentro de la anterior:

1. **¿Dónde se acaba el libro?** Un ticker es un precio suelto, sin tamaño detrás.
   Este servidor recorre los niveles reales, así que un tamaño que solo cabe en los
   primeros 0,01 BTC del libro informa del precio que de verdad pagaría.
2. **¿Acepta la cantidad la bolsa?** Bybit redondea *hacia abajo* toda cantidad a
   1e-6 BTC en BTC/USDT, rechaza lo que valga menos de 5 USDT y limita una orden a
   mercado a 120 BTC — mientras que ese mismo par admite 230 BTC como orden límite.
3. **¿Cuánto es comisión y cuánto es deslizamiento?** Son números distintos y aquí
   nunca se mezclan: `slippage_bps` es el libro, `fee_bps` es por lado,
   `total_cost_bps` es la suma.
4. **¿En cuántas órdenes tengo que repartir esto?** El techo es por orden, así que
   una compra de 1 M USD no puede ser una sola orden. `plan_slices` devuelve las
   hijas, cada una topada en el techo y cada una valorada contra la profundidad que
   dejaron las anteriores.
5. **¿Puedo preguntarlo para cien pares antes de comprometerme?** Sí — esa es toda
   la gracia de una llamada por lotes.

```text
batch_slippage(["BTC/USDT","ETH/USDT"], [1_000, 10_000, 100_000])  → 6 filas, una llamada
plan_slices("BTC/USDT", target_usd=1_000_000, budget_bps=20)       → 5 órdenes hijas
check_order("BTC/USDT", quantity=200)                              → rechazada: techo 120
list_instruments(search="BTC", min_turnover_24h=10_000_000)        → 18 pares líquidos de 466
list_venues(probe=True)                                            → latencia y número de pares
```

- **Sin clave de API.** Solo datos públicos de mercado. Nada que registrar, nada
  que filtrar.
- **Solo lectura.** Ninguna herramienta coloca, cancela, firma ni mueve nada. Nunca.
- **La bolsa es un parámetro, no un repositorio.** Todas las herramientas aceptan
  `venue`; hoy hay un adaptador (Bybit spot), y añadir un segundo cuesta una clase
  y una línea, sin tocar un solo parámetro ni campo de respuesta.
- **Falla suave.** Un par cuyo libro expire se nombra en `unavailable` mientras los
  demás pares siguen respondiendo, con una `partial_note` que dice qué falta.
- **Inglés, español, ruso** — incluidas las descripciones de herramientas que lee el
  modelo. Se configura con `MCP_LOCALE`; por defecto, inglés.

[English](README.md) · [Русский](README.ru.md)

---

## La única aritmética que importa

Los precios son cotización por base. El deslizamiento se mide contra el **precio
medio** y siempre se informa como **coste** — positivo es peor, sea cual sea el
lado. La comisión se cobra **por lado**, así que una ida y vuelta cuesta el doble de
`fee_bps`.

| Paso | Fórmula | Ejemplo (BTC/USDT, compra de 100 000 USD) |
| --- | --- | --- |
| Medio | `(mejor_bid + mejor_ask) / 2` | 60 825,05 |
| Precio medio ejecutado | `spent_usd / cantidad_base`, recorriendo los asks | 60 832,47 |
| Deslizamiento | `(vwap − medio) / medio × 10 000` | **1,22 bps** |
| Comisión, un lado | `fee_bps` | **10 bps** |
| Coste total | `deslizamiento + comisión` | **11,22 bps** |
| Ida y vuelta | `deslizamiento + 2 × comisión` | 21,22 bps |

Esa última fila es la razón por la que un "spread" de 0,008 bps no es una operación.
En BTC/USDT el primer nivel cuesta **0,008 bps** de deslizamiento y 10 bps de
comisión, y la comisión es toda la pregunta.

## Qué significa cada número

| Campo | Significado |
| --- | --- |
| `vwap` | Precio medio sobre los niveles realmente consumidos. No el primer nivel, no el ticker. |
| `slippage_bps` | `vwap` contra el medio, en puntos básicos. Siempre positivo en ambos lados. |
| `fee_bps` | Tu comisión *por lado*. Por defecto 10 (0,10 %), la taker estándar de Bybit spot. |
| `total_cost_bps` | `slippage_bps + fee_bps`. El coste de *esta* orden. |
| `fee_bps_round_trip` | `2 × fee_bps`. El listón que cualquier estrategia tiene que superar. |
| `quantity` | Unidades base, redondeadas hacia abajo al paso de lote de la bolsa. |
| `filled_usd` | `quantity × vwap`. Algo menos que el tamaño pedido, por el redondeo. |
| `complete` | `false` cuando el libro se acabó antes que el tamaño. Los números cubren entonces lo que había. |
| `reject` | La primera regla de la bolsa que rompe esta orden — `zero_qty`, `below_min_qty`, `above_max_qty`, `below_min_amount`, `above_max_amount` — o `null`. |
| `capacity_usd` | El mayor tamaño cuyo *peor* nivel sigue dentro de `budget_bps`. |

## Los techos son por par, no por activo

Esta es la parte que pilla a la gente. `list_instruments` sobre la bolsa real, con
un minuto de diferencia:

| Par | Techo a mercado | Techo límite | Orden mínima |
| --- | --- | --- | --- |
| `BTC/USDT` | 120 BTC | 230 BTC | 5 USDT |
| `BTC/USDC` | 24 BTC | 230 BTC | 5 USDT |
| `WBTC/USDT` | 0,3659 WBTC | 230 WBTC | 5 USDT |
| `BTC/USD` | 0,5327 BTC | 230 BTC | 5 USDT |

Mismo activo, cuatro techos, y el de mercado no es el de límite. Una compra de
200 BTC es una orden límite perfectamente válida y una orden a mercado rechazada:

```json
{ "accepted": false, "reject": "above_max_qty",
  "hint": "La cantidad supera el techo de 120; divide la orden." }
```

Cualquier calculadora que dé por hecho "BTC tiene techo 230" se equivoca en tres de
esas cuatro filas.

---

## Instalación

```bash
pip install mcp-batch-slippage-bybit
```

O desde este repositorio:

```bash
git clone https://github.com/tordagaz-ops/batch-slippage-bybit
cd batch-slippage-bybit
python -m venv .venv
.venv\Scripts\activate          # Windows
source .venv/bin/activate       # macOS / Linux
pip install -e ".[dev]"
```

Python 3.10+. Las únicas dependencias son `mcp` y `httpx`.

## Ejecución

```bash
python -m mcp_batch_slippage          # stdio, para un cliente MCP
MCP_LOCALE=es python -m mcp_batch_slippage
```

Configuración del cliente:

```json
{
  "mcpServers": {
    "batch-slippage-bybit": {
      "command": "python",
      "args": ["-m", "mcp_batch_slippage"],
      "env": { "MCP_LOCALE": "es" }
    }
  }
}
```


## Desplegar en Render (gratis)

El repositorio incluye un Blueprint `render.yaml`, así que el servidor funciona en
una URL HTTPS pública sin clave de API, sin tarjeta y sin Docker.

1. Abre el panel de Render y pulsa **New -> Blueprint**
   (<https://dashboard.render.com/blueprints>).
2. Conecta GitHub y da a Render acceso a este repositorio.
3. Selecciona el repositorio y pulsa **Apply**. Render lee `render.yaml`:
   compila con `pip install .`, arranca con `python -m mcp_batch_slippage` y comprueba
   `/health`.
4. Cuando termine la primera compilación (2-4 minutos), abre la URL que muestra
   Render: `https://batch-slippage-bybit.onrender.com`.

Esa página es la vista humana del servidor: enumera todas las herramientas. El
punto de entrada MCP es `https://batch-slippage-bybit.onrender.com/mcp` (Streamable HTTP), y una
entrada de cliente queda así:

```json
{"mcpServers": {"batch-slippage-bybit": {"url": "https://batch-slippage-bybit.onrender.com/mcp"}}}
```

`curl https://batch-slippage-bybit.onrender.com/health` responde con el número de herramientas, la
forma más rápida de comprobar que el despliegue está vivo.

Notas del plan gratuito: la instancia se duerme tras 15 minutos sin tráfico, así que
la siguiente petición tarda unos 50 segundos; 512 MB son suficientes. Si cambias el
nombre del servicio o añades un dominio, actualiza también `MCP_PUBLIC_HOST` en
`render.yaml`, o la comprobación de Host responderá `421`.

## Docker

```bash
docker build -t batch-slippage-bybit .
docker run -i --rm batch-slippage-bybit                     # stdio
docker run -p 8000:8000 -e MCP_TRANSPORT=http -i batch-slippage-bybit
```

---

## Las cinco herramientas

Todas responden con un dict. Un fallo es `{"error": "<código>", "message":
"<texto localizado>"}`; una respuesta parcial lleva `unavailable` y `partial_note`.

### `batch_slippage` — muchos pares, muchos tamaños, una llamada

La estrella. Hasta 12 pares × 8 tamaños = 96 filas con el coste de una sola tanda
de peticiones: una llamada de instrumentos de todo el mercado (en caché diez
minutos) más un libro por par, descargados en paralelo con un presupuesto de seis
segundos.

```json
batch_slippage(
  symbols=["BTC/USDT","ETH/USDT","SOL/USDT","XRP/USDT","DOGE/USDT","PEPE/USDT"],
  sizes_usd=[1000, 10000, 100000],
  side="buy", fee_bps=10
)
```

Medido el 2026-11-26, 18 filas, todas completas, en una llamada:

| Par | 1 000 USD | 10 000 USD | 100 000 USD |
| --- | --- | --- | --- |
| BTC/USDT | 0,008 bps (1 nivel) | 0,008 bps (1) | 1,220 bps (20 niveles) |
| ETH/USDT | 0,029 | 0,127 (5) | 3,650 (40) |
| SOL/USDT | 0,705 | 0,705 (1) | 4,068 (5) |
| XRP/USDT | 0,526 | 3,102 (5) | 6,958 (9) |
| DOGE/USDT | 2,634 (2) | 4,719 (4) | 9,293 (9) |
| PEPE/USDT | 2,846 | 5,263 (2) | 11,956 (7) |

Súmale los 10 bps de comisión y la peor fila de esa tabla es **21,956 bps** — 2,2
dólares de coste en una orden de 100 000 dólares en PEPE, de los cuales 2 dólares son
comisión.

Cada fila lleva el veredicto de la bolsa al lado del precio:

```json
{
  "symbol": "BTC/USDT", "requested_usd": 1000.0,
  "vwap": 60825.1, "quantity": 0.01644, "quantity_sent": 0.016665,
  "filled_usd": 999.94, "slippage_bps": 0.008, "fee_bps": 10.0,
  "total_cost_bps": 10.008, "levels_used": 1, "complete": true,
  "reject": null, "qty_step": 1e-06, "min_qty": 1e-06, "min_amount": 5.0
}
```

`quantity_sent` es lo que quería recorrer el libro; `quantity` es lo que Bybit
aceptaría tras redondear al paso de lote. Difieren en el sexto decimal en BTC y son
la razón de que `filled_usd` sea 999,94 y no 1 000,00.

### `plan_slices` — una orden, varias hijas

Con un objetivo y un presupuesto de coste, ¿cómo se hace de verdad? Las hijas van en
secuencia contra el mismo libro, así que la hija *k* solo ve lo que dejaron las
hijas 1…*k*−1 — que es exactamente lo que hace una serie de órdenes a mercado.

```json
plan_slices("BTC/USDT", target_usd=1_000_000, budget_bps=20, max_slices=5)
```

Medido: 5 hijas de 200 000 USD, todas dentro del presupuesto de 20 bps, medio
60 825,05, spread 0,016 bps.

| Hija | Tamaño | Precio medio | Esta hija | Acumulado |
| --- | --- | --- | --- | --- |
| 1 | 200 000 | 60 834,67 | 1,582 bps | 1,585 bps |
| 2 | 200 000 | 60 841,93 | 2,776 | 2,181 |
| 3 | 200 000 | 60 850,56 | 4,194 | 2,852 |
| 4 | 200 000 | 60 855,42 | 4,993 | 3,388 |
| 5 | 200 000 | 60 859,68 | 5,694 | **3,850** |

Dos cosas que notar. Las hijas empeoran según avanzan — eso es el libro, no un
artefacto de redondeo. Y la columna *acumulada* es la que decide si el plan merece
ejecutarse: 3,85 bps de deslizamiento sobre 1 M son 385 USD, frente a 2 000 USD de
comisiones.

El mismo par, el mismo minuto, con dos tamaños:

| Tamaño | Deslizamiento | Niveles consumidos | Completa |
| --- | --- | --- | --- |
| 1 000 000 USD | 3,847 bps | 76 | sí |
| 5 000 000 USD | 11,099 bps | 192 | sí |

Con 5 M el libro tiene 192 niveles de profundidad y el coste se ha triplicado.
`capacity_usd` informó **4 723 813 USD** como el mayor tamaño que sigue dentro de
20 bps — la respuesta a "cuánto puedo hacer antes de que el coste cambie de
naturaleza".

### `check_order` — ¿lo aceptará la bolsa?

Una cantidad, un precio, todas las reglas aplicadas en el orden en que las aplica la
bolsa. Una orden rechazada es una *respuesta*, no un error: la herramienta devuelve
`accepted: false` con la regla y una frase que la explica.

```json
check_order("BTC/USDT", quantity=0.00005)
→ { "accepted": false, "reject": "below_min_amount",
    "notional_usd": 3.04,
    "hint": "La orden vale menos que el mínimo de 5.0 USDT de la bolsa.",
    "notes": ["La orden más pequeña que la bolsa acepta en este par es 5.0 USDT, unos 0.000083 del activo base."] }
```

```json
check_order("BTC/USDT", quantity=0.05)
→ { "accepted": true, "price": 60825.1, "price_source": "ask", "notional_usd": 3041.26 }
```

`price_source` es `ask` para una compra a mercado, `bid` para una venta a mercado,
`mid` para una orden límite y `caller` cuando tú diste el precio. Valorar una compra
a mercado al precio medio subestimaría su tamaño en medio spread — exactamente el
error que este servidor existe para evitar.

### `list_instruments` — qué merece la pena dimensionar

466 pares spot con sus filtros y su volumen de 24 horas, ordenados por volumen. En
la bolsa real, **18 de 466** pares superaron 10 M USD de volumen diario; el resto son
pares a los que nunca enviarías una orden a mercado.

```json
list_instruments(search="BTC", limit=3)
→ BTC/USDT   volumen 1 446 233 773   spread 0,016 bps   techo 120   mín 5 USDT
  BTC/USDC   volumen   141 006 947   spread 0,016 bps   techo  24   mín 5 USDT
  BTCRL/USD  volumen     1 230 005   spread 5,020 bps   techo   3   mín 5 USDT
```

### `list_venues` — quién responde

```json
list_venues()
→ { "default": "bybit", "count": 1,
    "venues": [{ "name": "bybit", "depth_limit": 200,
                 "probe": { "ok": true, "latency_ms": 807,
                            "pairs": 466, "instruments": 466 } }] }
```

---

## Por qué Bybit, y por qué `venue` sigue siendo un parámetro

El producto de este servidor es el dimensionado de órdenes de *una* bolsa: su tope de
200 niveles de profundidad, sus filtros de lote por par, su suelo de 5 USDT y su
separación entre techos de límite y de mercado. Esas reglas **son** la respuesta, así
que una calculadora genérica multi-bolsa tendría que aplanarlas en algo más débil — y
la versión aplanada se equivoca en tres de las cuatro filas de BTC de arriba.

El contrato, sin embargo, nunca dice "bybit". Todas las herramientas aceptan `venue`
y lo validan contra `VENUE_NAMES`. Añadir una bolsa es una clase adaptadora (tres
endpoints públicos: tickers, instruments, orderbook) y una línea en esa tupla, sin
tocar un solo parámetro ni campo de respuesta. Un adaptador hoy, nunca un repositorio
por bolsa.

## Errores

| Código | Cuándo |
| --- | --- |
| `empty_symbols`, `empty_symbol`, `invalid_symbol` | No se pasó nada utilizable como par. |
| `too_many_symbols` | Más de 12 pares en un lote. |
| `empty_sizes`, `too_many_sizes`, `bad_size` | La lista de tamaños está vacía, pasa de 8 o no es positiva. |
| `invalid_number`, `invalid_limit` | Un número que no es número, o fuera de su rango. |
| `bad_side`, `invalid_order_type`, `invalid_sort` | Una opción fuera del conjunto permitido. |
| `unknown_venue` | Una `venue` para la que este servidor no tiene adaptador. |
| `unknown_symbol` | La bolsa no lista el par para spot. |
| `no_data` | Ningún par del lote produjo una respuesta utilizable. |
| `no_book`, `no_instrument` | El par no tiene profundidad, o no publica filtros de lote. |
| `timeout`, `network_error`, `upstream_unavailable`, `upstream_rejected`, `bad_payload` | La bolsa falló. La petición era correcta. |

Un fallo de la bolsa nunca lanza excepción: aterriza en `unavailable` con su código y
su detalle, y el resto del lote se devuelve.

## Tests

```bash
pytest                # 256 tests offline, sin red
pytest -m live        # 12 tests contra la API real de Bybit spot
```

Cinco capas, y cada una caza lo que la de arriba no puede:

| Capa | Qué demuestra | Cuántos |
| --- | --- | --- |
| `test_unit.py` | La aritmética sobre un libro construido a mano cuyo medio es exactamente 60 000, el reductor de reglas de lote, el adaptador contra una grabación real, el catálogo en tres idiomas | 110 |
| `test_tools.py` | Cada herramienta a través del transporte en memoria del SDK: forma del payload, validación, resultados parciales, idiomas, concurrencia | 78 |
| `test_e2e.py` | El proceso real por stdio: handshake, `tools/list`, anotaciones en el cable, payloads de error, `MCP_LOCALE`, un transporte basura | 26 |
| `test_hosting.py` | El puerto que asigna la plataforma, `/health`, la página de inicio y MCP por HTTP | 41 |
| `test_live.py` | La API real: 466 pares, un lote de 3 pares, coste monótono con el tamaño, polvo rechazado, 200 BTC rechazados como orden a mercado y como límite de 12 M | 12 |

`tests/fixtures/venues.json` es una grabación real, recortada a seis pares y cuarenta
niveles por lado para que quepa en el repositorio. `_record.py` la refresca.

## Notas de diseño

- **Las cantidades se redondean hacia abajo, nunca hacia arriba.** Redondear hacia
  arriba es lo único que una bolsa rechaza; `Decimal` con `ROUND_DOWN` hace que eso
  sea estructural, no una convención.
- **El deslizamiento siempre es positivo como coste.** Una compra por encima del
  medio y una venta por debajo se informan las dos como un número positivo de puntos
  básicos, así que los dos lados de un libro son comparables.
- **Los precios se redondean a diez dígitos significativos, no a seis decimales.**
  PEPE cotiza cerca de 0,0000041; seis decimales convertirían su precio en 0,000004,
  un 3 % de error en el número por el que llamó el usuario.
- **Un solo presupuesto de recogida, no uno por llamada.** `GATHER_TIMEOUT = 6 s`
  cubre el lote entero, así que una llamada de doce pares no puede tardar doce veces
  más que una de un par. Los libros se descargan de cuatro en cuatro.
- **Los instrumentos se cachean diez minutos, los libros dos segundos.** Los filtros
  de lote cambian cuando un par se retira; la profundidad cambia cada bloque.
- **Una orden rechazada no es un error.** Que `check_order` responda `accepted: false`
  es una respuesta completa a la pregunta hecha.

## Idiomas

| `MCP_LOCALE` | Efecto |
| --- | --- |
| `en` (por defecto) | Títulos, descripciones, notas y errores de las herramientas en inglés. |
| `es` | Español. |
| `ru` | Ruso. |

Los tres catálogos tienen el mismo conjunto de claves — un test falla si se separan —
y un idioma desconocido cae a inglés en vez de fallar.

## Gratis, y se agradecen las donaciones

Este servidor es gratuito: todas las herramientas se pueden llamar sin pago, sin
registro y sin clave de API. Si te ahorra tiempo o dinero, puedes enviar una
donación -- llega directamente al desarrollador, sin plataforma de por medio.

| Red | Activo | Dirección |
| --- | --- | --- |
| Base | USDC / ETH | `0x832e9e0FC60c35A07cf80846A9eD27aa7cb4F637` |
| Ethereum | ETH | `0x832e9e0FC60c35A07cf80846A9eD27aa7cb4F637` |

Nada en el código depende de las donaciones: sin telemetría, sin comprobación de
licencia, sin demo que caduque. Todo el código está bajo licencia MIT.

## Licencia

MIT. Ver [LICENSE](LICENSE).
