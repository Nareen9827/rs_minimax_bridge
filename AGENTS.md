# AGENTS.md — rs_minimax_bridge_v2

Правила для любого AI-агента и разработчика в этом репозитории. Читать перед любой правкой.

## Что это
Кастомное приложение Frappe / ERPNext **v16**: двусторонний документооборот с сербской бухгалтерией **Minimax RS API** (`https://moj.minimax.rs/RS/API`). Пишется с нуля (v2). Решения по объёму — в [docs/DECISIONS.md](docs/DECISIONS.md). План проверок API — в [docs/PROBE_RUNBOOK.md](docs/PROBE_RUNBOOK.md).

## Окружения и организации Minimax
| Org | Что это | Что можно |
|---|---|---|
| `94400` (VIENTRA SYSTEMS DOO) | **Боевая** | Только эталон структур JSON. Никаких запросов из разработки и тестов. |
| тестовая (например, `99835`) | Песочница, **SEF отключён** | Все живые проверки и пишущие запросы. |

- **Никогда не хардкодить ID справочников** (`DocumentNumbering`, `ReportTemplate`, `Warehouse`, `PaymentMethod`, `VatRate`, `CustomerId`, `ItemId`, `AccountId`). Они берутся из `Minimax Settings` / маппингов, которые заполняются из API нужной организации. ID из `94400` допустимы только внутри фикстур `tests/fixtures/`.
- Запись в организацию `94400` возможна только при явном флаге в настройках; по умолчанию транспорт её блокирует.

## Жёсткие правила по SEF (D3)
- Интеграция только создаёт и **издаёт** документ (`Status = "I"`). В SEF отправляет бухгалтер вручную.
- Действие `sendEInvoice` и любые другие, ведущие в SEF, **запрещены** — транспорт пропускает только действия из allowlist. Allowlist меняется только отдельным решением в `docs/DECISIONS.md`.

## Квоты Minimax RS API
- 3 запроса/с, 1 000 / 24 ч, 20 000 / месяц (≈ **666/сутки в среднем — планировать от этой цифры**).
- Никаких сетевых запросов в циклах по документам, если тот же результат даёт один запрос списка.
- Каждый новый сценарий описывается вместе с ценой в запросах («Submit = 3 запроса», «sync N неизменённых = 1 запрос»), и это проверяется тестом через счётчик `FakeTransport`.
- Никаких сетевых запросов внутри транзакций `validate` / `on_submit` — только постановка в очередь (D2).

## Источник истины о поведении API
1. Сырые JSON-ответы в `tests/fixtures/` (боевой эталон — корень папки, тестовая организация — `tests/fixtures/test_org/`).
2. Результаты проверок по [docs/PROBE_RUNBOOK.md](docs/PROBE_RUNBOOK.md).

**Не додумывать поведение API по памяти или документации.** Предположение без фикстуры помечается в коде как `# UNVERIFIED:` и заносится в runbook как пробел. Известные причуды API (обрабатывать в парсере, а не «исправлять»): `Analytics` vs `Analytic`, `OptionalCustumerData` (опечатка API), `/api/org/.../paymentMethod/` в единственном числе, управляющие символы (`\b`) и хвостовые пробелы в строках, `UnitOfMeasurement: ""`, HTML в `DescriptionAbove/Below`, неизвестные значения enum.

## Архитектура (слои, зависимости только вниз)
```
rs_minimax_bridge_v2/
  minimax/transport.py   # единственное место с HTTP: OAuth, rate limit (Redis), учёт квоты, allowlist действий, guard организации
  minimax/schemas.py     # терпимые DTO на dataclasses, нормализация строк
  minimax/api.py         # тонкие функции эндпоинтов, transport передаётся явно
  domain/                # чистая логика БЕЗ import frappe: маппинг, статусы, сверка сумм
  services/              # оркестрация на Frappe: outbound, status sync, inbound, masterdata
  <module>/doctype/      # Minimax Settings, Minimax Mapping, Minimax Outbox, Minimax API Log
```
- `domain/` не импортирует `frappe` и сеть — тестируется обычным `unittest`/`pytest`.
- Новые внешние зависимости — только с обоснованием (по умолчанию stdlib + то, что уже есть во Frappe).

## Тесты
- Все автотесты работают с **0 запросов к живому API** (`FakeTransport` + фикстуры).
- Арифметика из реальных счетов (`Value`, `PriceWithVAT` до скидки, `InvoiceValue` до вычета аванса, `PaidValue` включая зачтённый аванс) — golden-тесты.
- Тест-сторож: в `rs_minimax_bridge_v2/` нет числовых ID организации `94400`.

## Стиль
- Ruff по `pyproject.toml`: **табы**, двойные кавычки, `line-length = 110`, target py314 (код приложения). Скрипты в `scripts/` совместимы с Python **3.9** (запускаются на хосте macOS).
- Pre-commit: ruff, eslint, prettier, pyupgrade.
- Коммиты: conventional commits (`feat:`, `fix:`, `chore:`, `test:`, `docs:`).

## Секреты и персональные данные
- Учётные данные Minimax — только в переменных окружения / `.env.probe` (в `.gitignore`) или в Password-полях `Minimax Settings`. Никогда в git, логах и фикстурах.
- Токены и пароли маскируются в сохраняемых ответах.
- Персональные данные (сотрудники, ЕМБГ, даты рождения) в фикстуры не добавлять.

## Среда разработки
- Bench в Docker (`frappe_docker/development`). Команды bench выполняются внутри контейнера; агент запускает их только по просьбе пользователя.
