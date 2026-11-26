"""Message catalogue: English, Spanish and Russian, English by default.

Every user-facing string in this server lives here, in three tables with the same
key set (a test enforces that). Nothing is ever interpolated with ``str.format``
on untrusted text: only numbers and pair names come in, and a broken template
falls back to the raw text instead of raising.
"""

from __future__ import annotations

import os
import re
from typing import Any, Iterable

__all__ = ["DEFAULT_LOCALE", "Locale", "MESSAGES", "SUPPORTED_LOCALES", "detect_locale"]

DEFAULT_LOCALE = "en"
SUPPORTED_LOCALES = ("en", "es", "ru")

MESSAGES: dict[str, dict[str, str]] = {
    # ---------------------------------------------------------------- English
    "en": {
        "server.instructions": (
            "Bybit spot order sizing. batch_slippage prices many pairs at many dollar "
            "sizes in one call, walking the live book and applying the venue's lot "
            "filters to every row. plan_slices cuts one large order into child orders "
            "that stay inside a cost budget and inside Bybit's market-order ceiling. "
            "check_order tells you whether the venue would accept a given quantity. "
            "list_instruments finds pairs and their filters. Every tool is read-only: "
            "nothing here places, cancels or signs an order."
        ),
        "tool.batch_slippage.title": "Size many pairs at once",
        "tool.batch_slippage.description": (
            "Prices a grid of pairs by dollar sizes: every pair against every size, in "
            "one call. Each row walks the real order book for that size, then applies "
            "Bybit's quantity step, minimum and maximum before reporting. Use it to "
            "find how far a size can grow on each pair before the cost bites."
        ),
        "tool.plan_slices.title": "Split a big order into child orders",
        "tool.plan_slices.description": (
            "Cuts one parent order into sequential child orders, each priced against "
            "the depth the previous children left behind, and each capped by the "
            "venue's market-order ceiling. Reports the cost of every child and the "
            "cumulative cost of the whole plan, plus the size that fits the budget."
        ),
        "tool.check_order.title": "Check an order against the venue rules",
        "tool.check_order.description": (
            "Applies Bybit's per-pair rules to one quantity and price: lot step, "
            "minimum quantity, maximum quantity (limit and market), minimum and "
            "maximum order value. Returns the quantity the venue would actually "
            "accept and the first rule the order breaks, if any."
        ),
        "tool.list_instruments.title": "List pairs and their filters",
        "tool.list_instruments.description": (
            "Lists Bybit spot pairs with their lot filters and 24-hour turnover, "
            "ranked by turnover. Filter by a name substring or a turnover floor to "
            "find what is worth sizing at all."
        ),
        "tool.list_venues.title": "Venues and health",
        "tool.list_venues.description": (
            "Lists the venues this server can read and, with probe=true, measures one "
            "round trip to each and counts the pairs it lists. Today the only adapter "
            "is Bybit spot."
        ),
        "param.symbol": "Pair in any spelling: 'BTC/USDT', 'BTCUSDT' or 'btc-usdt'.",
        "param.symbols": "Pairs to size in one pass. Up to 12 pairs, one order book each.",
        "param.sizes_usd": (
            "Dollar sizes to price, in USDT. Up to 8 sizes; every pair is priced at "
            "every size."
        ),
        "param.side": "'buy' walks the asks, 'sell' walks the bids.",
        "param.fee_bps": (
            "Taker fee in basis points, per side; a round trip costs twice this. "
            "Default 10 (0.10%), Bybit's standard spot taker fee. Put in your own "
            "tier's number if it differs."
        ),
        "param.venue": "Venue to read. Default 'bybit', the only adapter so far.",
        "param.levels": "Depth levels per side to request. Default 200, the venue maximum.",
        "param.target_usd": "Total dollar amount to place.",
        "param.budget_bps": (
            "Cost ceiling against the mid, in basis points. Slices whose cumulative "
            "cost passes it are flagged, not dropped."
        ),
        "param.max_slices": "Maximum child orders. Default 8, maximum 20.",
        "param.size_usd": "Notional per child order. Omit to split the target evenly.",
        "param.quantity": "Base-asset quantity to validate, in the pair's base coin.",
        "param.price": "Price to value the order at. Omit to use the mid of the book.",
        "param.order_type": (
            "'market' (default) or 'limit'. Bybit publishes a tighter quantity "
            "ceiling for market orders."
        ),
        "param.search": "Substring to match against the pair name, case-insensitive.",
        "param.limit": "How many rows to return. Default 20, maximum 100.",
        "param.sort": "Order: 'turnover' (default), 'slippage' or 'symbol'.",
        "param.min_turnover_24h": (
            "Keep only pairs whose 24-hour turnover reaches this many USDT. Default 0."
        ),
        "param.probe": (
            "If true (default), measure one round trip to the venue so the answer "
            "carries real latency and pair counts."
        ),
        "err.bad_payload": "The venue returned an unexpected response.",
        "err.unknown_venue": "Unknown venue '{value}'. Supported: {supported}.",
        "err.invalid_number": "{name} must be a number, got '{value}'.",
        "err.invalid_limit": "{name} must be an integer between {minimum} and {maximum}.",
        "err.invalid_sort": "sort must be one of: {options}.",
        "err.invalid_order_type": "order_type must be one of: {options}, got '{value}'.",
        "err.invalid_symbol": (
            "'{value}' does not look like a trading pair. Use 'BTC/USDT' or 'BTCUSDT'."
        ),
        "err.bad_side": "side must be 'buy' or 'sell', got '{value}'.",
        "err.empty_symbol": "Name a pair, for example 'BTC/USDT'.",
        "err.empty_symbols": (
            "Name at least one pair, or pass a list such as ['BTC/USDT', 'ETH/USDT']."
        ),
        "err.too_many_symbols": (
            "A batch takes at most {maximum} pairs; {count} were given. Split the batch."
        ),
        "err.empty_sizes": "Give at least one size in USDT, for example [1000, 10000].",
        "err.too_many_sizes": "A batch takes at most {maximum} sizes; {count} were given.",
        "err.bad_size": "{name} must be greater than zero, got '{value}'.",
        "err.unknown_symbol": "{symbol} is not listed for spot trading on {venue}.",
        "err.no_data": "The venue answered without usable prices for this pair.",
        "err.no_book": "The order book for {symbol} is empty; the pair may be halted.",
        "err.timeout": "The venue did not answer in time.",
        "err.network_error": "Could not reach the venue.",
        "err.upstream_rejected": "The venue rejected the request.",
        "err.upstream_unavailable": "The venue is temporarily unavailable.",
        "err.no_instrument": "{symbol} has no lot filters published; it may be delisted.",
        "msg.depth_capped": (
            "Bybit publishes at most {maximum} levels per side; a deeper request was "
            "trimmed to that, so sizes beyond it are priced as if the book ended there."
        ),
        "msg.partial": (
            "Did not answer ({count}): {symbols}. The rest of the batch is complete."
        ),
        "msg.book_short": (
            "The book ran out before the requested size: this fill is incomplete and "
            "covers only what rested there."
        ),
        "msg.reject_zero_qty": (
            "After rounding down to the lot step the quantity is zero: the size is "
            "smaller than one step."
        ),
        "msg.reject_below_min_qty": "The quantity is below the venue minimum of {minimum}.",
        "msg.reject_above_max_qty": (
            "The quantity is above the venue ceiling of {maximum}; split the order."
        ),
        "msg.reject_below_min_amount": (
            "The order is worth less than the venue minimum of {minimum} USDT."
        ),
        "msg.reject_above_max_amount": (
            "The order is worth more than the venue ceiling of {maximum} USDT."
        ),
        "msg.market_ceiling": (
            "Bybit allows at most {max_market_qty} of the base coin in one market "
            "order on this pair, so each child order is capped there."
        ),
        "msg.slices_truncated": (
            "The plan covers {covered_usd} of {target_usd} USD: the book or the slice "
            "cap ran out first."
        ),
        "msg.slices_over_budget": (
            "Slices from {first_over} on leave the {budget_bps} bps budget: their "
            "cumulative cost already reaches {cumulative_bps} bps."
        ),
        "msg.plan_fits": (
            "The whole order fits in {count} child orders; the plan costs "
            "{cumulative_bps} bps against the mid."
        ),
        "msg.capacity_zero": (
            "Nothing fits inside {budget_bps} bps on this side: the spread alone is "
            "{spread_bps} bps."
        ),
        "msg.fee_hint": (
            "Fees are per side; a round trip costs twice {fee_bps} bps, so a 10 bps "
            "fee means 20 bps before the first dollar of slippage."
        ),
        "msg.ticker_lag": (
            "Sizes are priced off the live book, not the ticker: a ticker can lag its "
            "own book by 10-60 bps on volatile pairs."
        ),
        "msg.no_instruments": (
            "No pair matched. Try a shorter search or a lower min_turnover_24h."
        ),
        "msg.order_ok": (
            "The venue would accept this order: {quantity} at about {price}."
        ),
        "msg.min_order_hint": (
            "The smallest order the venue accepts on this pair is {min_amount} USDT, "
            "about {min_qty} of the base coin."
        ),
        "msg.rounded_qty": (
            "The quantity was rounded down to the lot step {qty_step}: {requested} "
            "became {quantity}."
        ),
    },
    # ---------------------------------------------------------------- Español
    "es": {
        "server.instructions": (
            "Dimensionamiento de órdenes en Bybit spot. batch_slippage valora muchos "
            "pares a muchos tamaños en una sola llamada, recorriendo el libro real y "
            "aplicando los filtros de lote de la bolsa a cada fila. plan_slices divide "
            "una orden grande en órdenes hijas que respetan un presupuesto de coste y "
            "el techo de orden a mercado de Bybit. check_order dice si la bolsa "
            "aceptaría una cantidad. list_instruments encuentra pares y sus filtros. "
            "Todas las herramientas son de solo lectura: nada aquí coloca, cancela ni "
            "firma una orden."
        ),
        "tool.batch_slippage.title": "Dimensionar muchos pares a la vez",
        "tool.batch_slippage.description": (
            "Valora una rejilla de pares por tamaños en dólares: cada par contra cada "
            "tamaño, en una sola llamada. Cada fila recorre el libro real para ese "
            "tamaño y luego aplica el paso de cantidad, el mínimo y el máximo de Bybit "
            "antes de responder. Sirve para ver cuánto puede crecer un tamaño en cada "
            "par antes de que el coste muerda."
        ),
        "tool.plan_slices.title": "Dividir una orden grande en órdenes hijas",
        "tool.plan_slices.description": (
            "Divide una orden padre en órdenes hijas secuenciales, cada una valorada "
            "contra la profundidad que dejaron las anteriores y limitada por el techo "
            "de orden a mercado de la bolsa. Informa el coste de cada hija y el coste "
            "acumulado del plan completo, más el tamaño que cabe en el presupuesto."
        ),
        "tool.check_order.title": "Validar una orden contra las reglas de la bolsa",
        "tool.check_order.description": (
            "Aplica las reglas de Bybit por par a una cantidad y un precio: paso de "
            "lote, cantidad mínima, cantidad máxima (límite y mercado), valor mínimo y "
            "máximo de la orden. Devuelve la cantidad que la bolsa aceptaría de verdad "
            "y la primera regla que la orden rompe, si la hay."
        ),
        "tool.list_instruments.title": "Listar pares y sus filtros",
        "tool.list_instruments.description": (
            "Lista los pares spot de Bybit con sus filtros de lote y su volumen a 24 "
            "horas, ordenados por volumen. Filtra por parte del nombre o por un mínimo "
            "de volumen para ver qué merece la pena dimensionar."
        ),
        "tool.list_venues.title": "Bolsas y estado",
        "tool.list_venues.description": (
            "Lista las bolsas que este servidor puede leer y, con probe=true, mide un "
            "viaje de ida y vuelta a cada una y cuenta sus pares. Hoy el único "
            "adaptador es Bybit spot."
        ),
        "param.symbol": "Par en cualquier forma: 'BTC/USDT', 'BTCUSDT' o 'btc-usdt'.",
        "param.symbols": "Pares a valorar en una pasada. Hasta 12 pares, un libro cada uno.",
        "param.sizes_usd": (
            "Tamaños en dólares a valorar, en USDT. Hasta 8 tamaños; cada par se valora "
            "en todos los tamaños."
        ),
        "param.side": "'buy' recorre las ventas, 'sell' recorre las compras.",
        "param.fee_bps": (
            "Comisión de taker en puntos básicos, por lado; una ida y vuelta cuesta el "
            "doble. Por defecto 10 (0,10 %), la comisión taker estándar de spot en "
            "Bybit. Pon la de tu nivel si es distinta."
        ),
        "param.venue": "Bolsa a leer. Por defecto 'bybit', el único adaptador por ahora.",
        "param.levels": "Niveles de profundidad por lado. Por defecto 200, el máximo de la bolsa.",
        "param.target_usd": "Importe total en dólares a colocar.",
        "param.budget_bps": (
            "Techo de coste frente al precio medio, en puntos básicos. Las órdenes "
            "hijas cuyo coste acumulado lo supera se marcan, no se descartan."
        ),
        "param.max_slices": "Máximo de órdenes hijas. Por defecto 8, máximo 20.",
        "param.size_usd": "Importe por orden hija. Omítelo para repartir el total por igual.",
        "param.quantity": "Cantidad en el activo base a validar.",
        "param.price": "Precio con el que valorar la orden. Omítelo para usar el precio medio.",
        "param.order_type": (
            "'market' (por defecto) o 'limit'. Bybit publica un techo de cantidad más "
            "ajustado para las órdenes a mercado."
        ),
        "param.search": "Texto a buscar en el nombre del par, sin distinguir mayúsculas.",
        "param.limit": "Cuántas filas devolver. Por defecto 20, máximo 100.",
        "param.sort": "Orden: 'turnover' (por defecto), 'slippage' o 'symbol'.",
        "param.min_turnover_24h": (
            "Conserva solo los pares cuyo volumen a 24 horas llega a estos USDT. Por "
            "defecto 0."
        ),
        "param.probe": (
            "Si es true (por defecto), mide un viaje de ida y vuelta a la bolsa para "
            "que la respuesta lleve latencia y recuento reales."
        ),
        "err.bad_payload": "La bolsa devolvió una respuesta inesperada.",
        "err.unknown_venue": "Bolsa desconocida '{value}'. Admitidas: {supported}.",
        "err.invalid_number": "{name} debe ser un número, llegó '{value}'.",
        "err.invalid_limit": "{name} debe ser un entero entre {minimum} y {maximum}.",
        "err.invalid_sort": "sort debe ser uno de: {options}.",
        "err.invalid_order_type": "order_type debe ser uno de: {options}, llegó '{value}'.",
        "err.invalid_symbol": (
            "'{value}' no parece un par. Usa 'BTC/USDT' o 'BTCUSDT'."
        ),
        "err.bad_side": "side debe ser 'buy' o 'sell', llegó '{value}'.",
        "err.empty_symbol": "Indica un par, por ejemplo 'BTC/USDT'.",
        "err.empty_symbols": (
            "Indica al menos un par, o pasa una lista como ['BTC/USDT', 'ETH/USDT']."
        ),
        "err.too_many_symbols": (
            "Un lote admite como máximo {maximum} pares; llegaron {count}. Divide el lote."
        ),
        "err.empty_sizes": "Da al menos un tamaño en USDT, por ejemplo [1000, 10000].",
        "err.too_many_sizes": "Un lote admite como máximo {maximum} tamaños; llegaron {count}.",
        "err.bad_size": "{name} debe ser mayor que cero, llegó '{value}'.",
        "err.unknown_symbol": "{symbol} no cotiza al contado en {venue}.",
        "err.no_data": "La bolsa respondió sin precios utilizables para este par.",
        "err.no_book": "El libro de {symbol} está vacío; el par puede estar suspendido.",
        "err.timeout": "La bolsa no respondió a tiempo.",
        "err.network_error": "No se pudo contactar con la bolsa.",
        "err.upstream_rejected": "La bolsa rechazó la petición.",
        "err.upstream_unavailable": "La bolsa no está disponible temporalmente.",
        "err.no_instrument": "{symbol} no publica filtros de lote; puede estar retirado.",
        "msg.depth_capped": (
            "Bybit publica como máximo {maximum} niveles por lado; se recortó la "
            "petición a ese límite, así que los tamaños mayores se valoran como si el "
            "libro terminara ahí."
        ),
        "msg.partial": (
            "Sin respuesta ({count}): {symbols}. El resto del lote está completo."
        ),
        "msg.book_short": (
            "El libro se agotó antes del tamaño pedido: esta ejecución es incompleta y "
            "cubre solo lo que estaba ahí."
        ),
        "msg.reject_zero_qty": (
            "Tras redondear al paso de lote la cantidad es cero: el tamaño es menor que "
            "un paso."
        ),
        "msg.reject_below_min_qty": "La cantidad está por debajo del mínimo de {minimum}.",
        "msg.reject_above_max_qty": (
            "La cantidad supera el techo de {maximum}; divide la orden."
        ),
        "msg.reject_below_min_amount": (
            "La orden vale menos que el mínimo de {minimum} USDT de la bolsa."
        ),
        "msg.reject_above_max_amount": (
            "La orden vale más que el techo de {maximum} USDT de la bolsa."
        ),
        "msg.market_ceiling": (
            "Bybit permite como máximo {max_market_qty} del activo base en una orden a "
            "mercado en este par, así que cada hija se limita ahí."
        ),
        "msg.slices_truncated": (
            "El plan cubre {covered_usd} de {target_usd} USD: se acabó antes el libro o "
            "el límite de órdenes hijas."
        ),
        "msg.slices_over_budget": (
            "Desde la orden {first_over} se sale del presupuesto de {budget_bps} bps: el "
            "coste acumulado ya llega a {cumulative_bps} bps."
        ),
        "msg.plan_fits": (
            "La orden completa cabe en {count} órdenes hijas; el plan cuesta "
            "{cumulative_bps} bps frente al precio medio."
        ),
        "msg.capacity_zero": (
            "Nada cabe dentro de {budget_bps} bps por este lado: el diferencial por sí "
            "solo es {spread_bps} bps."
        ),
        "msg.fee_hint": (
            "Las comisiones son por lado; una ida y vuelta cuesta el doble de "
            "{fee_bps} bps, así que 10 bps de comisión son 20 bps antes del primer "
            "dólar de deslizamiento."
        ),
        "msg.ticker_lag": (
            "Los tamaños se valoran con el libro real, no con el ticker: un ticker "
            "puede ir 10-60 bps por detrás de su propio libro en pares volátiles."
        ),
        "msg.no_instruments": (
            "Ningún par coincide. Prueba una búsqueda más corta o un min_turnover_24h "
            "más bajo."
        ),
        "msg.order_ok": "La bolsa aceptaría esta orden: {quantity} a unos {price}.",
        "msg.min_order_hint": (
            "La orden más pequeña que la bolsa acepta en este par es {min_amount} USDT, "
            "unos {min_qty} del activo base."
        ),
        "msg.rounded_qty": (
            "La cantidad se redondeó hacia abajo al paso de lote {qty_step}: {requested} "
            "pasó a {quantity}."
        ),
    },
    # ---------------------------------------------------------------- Русский
    "ru": {
        "server.instructions": (
            "Расчёт объёмов на Bybit spot. batch_slippage считает множество пар на "
            "множестве размеров за один вызов: обходит живой стакан и применяет "
            "фильтры лота биржи к каждой строке. plan_slices разбивает крупную заявку "
            "на дочерние, укладывающиеся в бюджет потерь и в лимит рыночной заявки "
            "Bybit. check_order говорит, примет ли биржа заявку с таким количеством. "
            "list_instruments находит пары и их фильтры. Все инструменты только "
            "читают данные: здесь ничего не выставляется, не отменяется и не "
            "подписывается."
        ),
        "tool.batch_slippage.title": "Расчёт множества пар за раз",
        "tool.batch_slippage.description": (
            "Считает сетку пар по размерам в долларах: каждая пара на каждый размер, "
            "за один вызов. Каждая строка обходит реальный стакан для этого размера, "
            "а затем применяет шаг количества, минимум и максимум Bybit. Помогает "
            "понять, насколько можно растить размер на каждой паре, прежде чем "
            "издержки станут заметными."
        ),
        "tool.plan_slices.title": "Разбить крупную заявку на дочерние",
        "tool.plan_slices.description": (
            "Разбивает родительскую заявку на последовательные дочерние: каждая "
            "считается по той глубине, которую оставили предыдущие, и ограничена "
            "лимитом рыночной заявки биржи. Показывает потери каждой дочерней, "
            "накопленные потери всего плана и размер, который укладывается в бюджет."
        ),
        "tool.check_order.title": "Проверить заявку по правилам биржи",
        "tool.check_order.description": (
            "Применяет правила Bybit для пары к заданному количеству и цене: шаг "
            "лота, минимальное и максимальное количество (лимитная и рыночная), "
            "минимальная и максимальная стоимость заявки. Возвращает количество, "
            "которое биржа действительно примет, и первое нарушенное правило, если "
            "оно есть."
        ),
        "tool.list_instruments.title": "Список пар и их фильтров",
        "tool.list_instruments.description": (
            "Перечисляет спотовые пары Bybit с фильтрами лота и оборотом за 24 часа, "
            "сортирует по обороту. Фильтр по части имени или по минимуму оборота "
            "показывает, что вообще имеет смысл считать."
        ),
        "tool.list_venues.title": "Биржи и состояние",
        "tool.list_venues.description": (
            "Перечисляет биржи, которые сервер умеет читать, а при probe=true "
            "измеряет время отклика каждой и считает её пары. Сейчас единственный "
            "адаптер — Bybit spot."
        ),
        "param.symbol": "Пара в любом написании: 'BTC/USDT', 'BTCUSDT' или 'btc-usdt'.",
        "param.symbols": "Пары для расчёта за один проход. До 12 пар, по одному стакану на каждую.",
        "param.sizes_usd": (
            "Размеры в долларах для расчёта, в USDT. До 8 размеров: каждая пара "
            "считается на все размеры."
        ),
        "param.side": "'buy' идёт по аскам, 'sell' — по бидам.",
        "param.fee_bps": (
            "Комиссия тейкера в базисных пунктах, за сторону; круг стоит вдвое "
            "дороже. По умолчанию 10 (0,10 %) — стандартная спотовая комиссия "
            "тейкера на Bybit. Подставьте свою, если на вашем уровне она другая."
        ),
        "param.venue": "Биржа для чтения. По умолчанию 'bybit', пока единственный адаптер.",
        "param.levels": "Глубина стакана на сторону. По умолчанию 200 — максимум биржи.",
        "param.target_usd": "Общая сумма в долларах для выставления.",
        "param.budget_bps": (
            "Потолок издержек относительно середины, в базисных пунктах. Дочерние "
            "заявки, накопленные потери которых его превышают, помечаются, но не "
            "выбрасываются."
        ),
        "param.max_slices": "Максимум дочерних заявок. По умолчанию 8, максимум 20.",
        "param.size_usd": "Сумма на одну дочернюю заявку. Не указывайте, чтобы делить поровну.",
        "param.quantity": "Количество в базовой монете для проверки.",
        "param.price": "Цена для оценки заявки. Не указывайте, чтобы взять середину стакана.",
        "param.order_type": (
            "'market' (по умолчанию) или 'limit'. Для рыночных заявок Bybit "
            "публикует более строгий лимит количества."
        ),
        "param.search": "Подстрока для поиска по имени пары, без учёта регистра.",
        "param.limit": "Сколько строк вернуть. По умолчанию 20, максимум 100.",
        "param.sort": "Порядок: 'turnover' (по умолчанию), 'slippage' или 'symbol'.",
        "param.min_turnover_24h": (
            "Оставить только пары, у которых оборот за 24 часа не меньше этого числа "
            "USDT. По умолчанию 0."
        ),
        "param.probe": (
            "Если true (по умолчанию), измеряется один запрос к бирже, чтобы в ответе "
            "были реальная задержка и число пар."
        ),
        "err.bad_payload": "Биржа вернула неожиданный ответ.",
        "err.unknown_venue": "Неизвестная биржа '{value}'. Поддерживаются: {supported}.",
        "err.invalid_number": "{name} должно быть числом, получено '{value}'.",
        "err.invalid_limit": "{name} должно быть целым от {minimum} до {maximum}.",
        "err.invalid_sort": "sort должен быть одним из: {options}.",
        "err.invalid_order_type": "order_type должен быть одним из: {options}, получено '{value}'.",
        "err.invalid_symbol": (
            "'{value}' не похоже на торговую пару. Используйте 'BTC/USDT' или 'BTCUSDT'."
        ),
        "err.bad_side": "side должен быть 'buy' или 'sell', получено '{value}'.",
        "err.empty_symbol": "Укажите пару, например 'BTC/USDT'.",
        "err.empty_symbols": (
            "Укажите хотя бы одну пару или передайте список вида ['BTC/USDT', 'ETH/USDT']."
        ),
        "err.too_many_symbols": (
            "Пакет принимает не более {maximum} пар; передано {count}. Разделите пакет."
        ),
        "err.empty_sizes": "Укажите хотя бы один размер в USDT, например [1000, 10000].",
        "err.too_many_sizes": "Пакет принимает не более {maximum} размеров; передано {count}.",
        "err.bad_size": "{name} должно быть больше нуля, получено '{value}'.",
        "err.unknown_symbol": "{symbol} не торгуется на споте {venue}.",
        "err.no_data": "Биржа ответила без пригодных цен по этой паре.",
        "err.no_book": "Стакан {symbol} пуст; пара может быть остановлена.",
        "err.timeout": "Биржа не ответила вовремя.",
        "err.network_error": "Не удалось связаться с биржей.",
        "err.upstream_rejected": "Биржа отклонила запрос.",
        "err.upstream_unavailable": "Биржа временно недоступна.",
        "err.no_instrument": "У {symbol} не опубликованы фильтры лота; пара может быть снята.",
        "msg.depth_capped": (
            "Bybit публикует не более {maximum} уровней на сторону; запрос урезан до "
            "этого, поэтому размеры сверх этой глубины считаются так, будто стакан "
            "там закончился."
        ),
        "msg.partial": "Не ответили ({count}): {symbols}. Остальная часть пакета полная.",
        "msg.book_short": (
            "Стакан закончился раньше запрошенного размера: исполнение неполное и "
            "покрывает только то, что там стояло."
        ),
        "msg.reject_zero_qty": (
            "После округления вниз до шага лота количество равно нулю: размер меньше "
            "одного шага."
        ),
        "msg.reject_below_min_qty": "Количество ниже минимума биржи {minimum}.",
        "msg.reject_above_max_qty": (
            "Количество выше лимита биржи {maximum}; разделите заявку."
        ),
        "msg.reject_below_min_amount": (
            "Заявка стоит меньше минимума биржи {minimum} USDT."
        ),
        "msg.reject_above_max_amount": (
            "Заявка стоит больше лимита биржи {maximum} USDT."
        ),
        "msg.market_ceiling": (
            "Bybit разрешает не более {max_market_qty} базовой монеты в одной рыночной "
            "заявке по этой паре, поэтому каждая дочерняя ограничена этим числом."
        ),
        "msg.slices_truncated": (
            "План покрывает {covered_usd} из {target_usd} USD: раньше закончился "
            "стакан или лимит числа дочерних заявок."
        ),
        "msg.slices_over_budget": (
            "Начиная с дочерней {first_over} план выходит из бюджета {budget_bps} б.п.: "
            "накопленные потери уже достигают {cumulative_bps} б.п."
        ),
        "msg.plan_fits": (
            "Вся заявка укладывается в {count} дочерних; потери плана — "
            "{cumulative_bps} б.п. от середины стакана."
        ),
        "msg.capacity_zero": (
            "В {budget_bps} б.п. на этой стороне не влезает ничего: один спред уже "
            "{spread_bps} б.п."
        ),
        "msg.fee_hint": (
            "Комиссия берётся за сторону; круг стоит вдвое дороже {fee_bps} б.п., то "
            "есть при комиссии 10 б.п. это 20 б.п. ещё до первого доллара "
            "проскальзывания."
        ),
        "msg.ticker_lag": (
            "Размеры считаются по живому стакану, а не по тикеру: на волатильных парах "
            "тикер может отставать от собственного стакана на 10-60 б.п."
        ),
        "msg.no_instruments": (
            "Ни одна пара не подошла. Попробуйте более короткий поиск или меньший "
            "min_turnover_24h."
        ),
        "msg.order_ok": "Биржа примет такую заявку: {quantity} примерно по {price}.",
        "msg.min_order_hint": (
            "Минимальная заявка, которую биржа принимает по этой паре, — {min_amount} "
            "USDT, это около {min_qty} базовой монеты."
        ),
        "msg.rounded_qty": (
            "Количество округлено вниз до шага лота {qty_step}: {requested} стало "
            "{quantity}."
        ),
    },
}

_LOCALE_RE = re.compile(r"^([a-z]{2,3})")


def detect_locale(candidates: Iterable[str | None] | str | None = None) -> str:
    """Resolve the requested locale, defaulting to English.

    Accepts values such as ``ru_RU.UTF-8``, ``es-419`` or ``EN`` and reduces them
    to a supported two-letter code.
    """
    if candidates is None:
        candidates = (
            os.getenv("MCP_LOCALE"),
            os.getenv("LANGUAGE"),
            os.getenv("LANG"),
        )
    elif isinstance(candidates, str):
        # A bare string is a single candidate, not a sequence of characters.
        candidates = (candidates,)
    for raw in candidates:
        if not raw:
            continue
        match = _LOCALE_RE.match(raw.strip().lower())
        if match and match.group(1) in SUPPORTED_LOCALES:
            return match.group(1)
    return DEFAULT_LOCALE


class Locale:
    """Lookup helper that never raises: falls back to English, then to the key."""

    def __init__(self, code: str | None = None) -> None:
        if code in SUPPORTED_LOCALES:
            self.code = code
        elif code:
            self.code = detect_locale((code,))
        else:
            self.code = detect_locale()
        self._table = MESSAGES[self.code]
        self._fallback = MESSAGES[DEFAULT_LOCALE]

    def t(self, key: str, **kwargs: Any) -> str:
        template = self._table.get(key) or self._fallback.get(key) or key
        if not kwargs:
            return template
        try:
            return template.format(**kwargs)
        except (KeyError, IndexError, ValueError):
            return template

    def has(self, key: str) -> bool:
        return key in self._table or key in self._fallback
