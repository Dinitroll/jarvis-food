# Jarvis Food

Home Assistant app repository for the "Еда" meal planner.

## Цены (`prices`)

Downloads the public price files that Israeli supermarket chains must publish
under the price-transparency law and serves them on port 8099:

- Osher Ad — publishedprices FTP (user `osherad`, no password)
- Hazi Hinam — shop.hazi-hinam.co.il/Prices
- Manual prices (e.g. Mania) via `POST /api/manual`

Only stores in the configured cities (or explicit store ids) are loaded.
Refreshes nightly at `refresh_hour`.

| Method | Path | |
|---|---|---|
| GET | `/api/status` | last refresh, selected stores, errors |
| GET | `/api/search?q=חזה עוף&limit=15` | products with prices across stores, cheapest first |
| GET | `/api/stores?all=1` | all known stores (to pick ids) |
| POST | `/api/refresh` | refresh now |
| GET/POST/DELETE | `/api/manual` | manual prices `{store, name, price, unit}` |
