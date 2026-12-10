# Minimax RS Bridge (`rs_minimax_bridge_v2`)

Кастомное приложение для **Frappe / ERPNext v16**, обеспечивающее двусторонний документооборот с сербской бухгалтерией **Minimax RS API** (`https://moj.minimax.rs/RS/API`).

## Документация
- [AGENTS.md](AGENTS.md) — правила разработки, слои архитектуры, SEF-безопасность, квоты и стиль кода.
- [docs/DECISIONS.md](docs/DECISIONS.md) — журнал архитектурных решений (D1–D7, включая потоковую модель Document Flows).
- [docs/PROBE_RUNBOOK.md](docs/PROBE_RUNBOOK.md) — база проверенных фактов Minimax RS API и оставшиеся пробелы.

## Установка (Bench)
```bash
cd $PATH_TO_YOUR_BENCH
bench get-app https://github.com/Nareen9827/rs_minimax_bridge.git --branch v.1
bench install-app rs_minimax_bridge_v2
```

## Offline-тесты и проверка стиля
Все автотесты работают без сетевых запросов к Minimax API (`FakeTransport` + JSON-фикстуры):
```bash
python3 -m unittest discover -s tests
ruff check rs_minimax_bridge_v2 tests
```

## Лицензия
MIT
