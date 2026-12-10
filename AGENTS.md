# AGENTS.md — rs_minimax_bridge_v2

Правила для любого AI-агента и разработчика в этом репозитории. Читать перед любой правкой.

## Что это
Кастомное приложение Frappe / ERPNext **v16**: двусторонний документооборот с сербской бухгалтерией **Minimax RS API** (`https://moj.minimax.rs/RS/API`). Архитектурные решения — в [docs/DECISIONS.md](docs/DECISIONS.md). Закрытые факты API и открытые пробелы — в [docs/PROBE_RUNBOOK.md](docs/PROBE_RUNBOOK.md).

## Главные принципы проектирования (D7)
- **Универсальный продукт для любого бизнеса в Сербии (multi-company):** ноль хардкодов компаний, их названий, PIB и числовых ID справочников (`DocumentNumbering`, `ReportTemplate`, `Warehouse`, `PaymentMethod`, `VatRate`, `CustomerId`, `ItemId`, `AccountId`). Безопасность записи обеспечивается общим флагом `allow_write` в `Minimax Settings` (по умолчанию `0`).
- **Максимум штатного ERPNext, минимум кастомного кода:** всё, что ERPNext v16 умеет нативно (`Quotation.valid_till`, воронка `Quotation → Sales Order → Payment Entry / Delivery Note → Sales Invoice`, учёт авансов на `4300` через `Book Advance Payments in Separate Party Account`, `Item Tax Template` + `Tax Rule`, `Payment Terms Template`, `Party Link`, `Landed Cost Voucher`, `Workspace`), настраивается в ERPNext, а не дублируется кодом.
- **Потоковая модель (Document Flows):** единое ядро (`transport`, `Minimax Outbox`, `MasterdataResolver`, `Minimax Mapping`), но **отдельный изолированный алгоритм (Flow)** под каждый вид бизнес-документа:
  - `Predračun (PF-)` ← `Quotation` (auto-submit в Minimax для `Customer`, `InvoiceType="P"`, `auto_issue`, 0 проводок в ERPNext; дальнейшая цепочка всегда `Quotation → Sales Order → Sales Invoice`).
  - `Avansni račun (AV-)` ← авансовый `Payment Entry` (на счёте `4300`, явная кнопка, `ItemType="A"`, `VatAccountingType="3.9"`, `AlreadyPaid="D"`, сохраняет `IssuedInvoiceRowId`).
  - `Redovni / Konačni račun (IF-, RSD)` ← `Sales Invoice` (авто-подхват ссылки `AAB` из `Quotation` через `Sales Order` и отрицательных строк зачёта аванса `3.9` из `si.advances`; прямой `Cancel` при `Status="I"` запрещён — только `Return / Credit Note`).
  - `Ino račun (IF-, EUR/USD)` ← `Sales Invoice` (строгий резолв валюты без фолбэка в `RSD`, курс, 0% ПДВ по ст. 24 `O` или ст. 12 `N`, `SeNePripravlja`).
  - `Otpremnica` ← при `is_stock_item=0` выпускается Minimax автоматически по факту издания счёта `IF-` через `DeliveryNoteReportTemplate` + `Warehouse` на товарных строках (`ItemType="B"/"M"`); отдельный `stockentry` — только опционально при складском учёте.
  - `Primljeni računi` → `Purchase Invoice (Draft)` в 3 ветках (`sef_xml` / `domestic_journal` / `foreign_import`) с дообогащением `Draft` при появлении `PR`-журнала.

## Жёсткие правила по SEF (D3 / D6)
- Действие `sendEInvoice` и любые пишущие запросы в `efaktura` / `outbox` **запрещены на уровне транспорта** (allowlist: `issue`, `issueAndGeneratepdf`, `generatepdf`). Allowlist меняется только отдельным решением в [docs/DECISIONS.md](docs/DECISIONS.md).
- Так как `PUT .../actions/issue` в Minimax при подключённом SEF **автоматически** отправляет e-račun в SEF для клиентов `Ponudnik`, режим по умолчанию для `R`-счетов — **`outbound_mode = "draft_only"`** (`POST` + `GET` = 2 запроса, черновик `Status="O"` издаёт бухгалтер в Minimax или по явной кнопке с подтверждением). `Proforma (P)` авто-издаётся (в SEF не идёт).

## Квоты Minimax RS API
- 3 запроса/с, 1 000 / 24 ч, 20 000 / месяц (≈ **666/сутки — планировать от этой цифры**). Фоновые джобы стопятся на 70% суточной квоты.
- Никаких сетевых запросов в циклах по документам и внутри транзакций `validate` / `on_submit` — только постановка в `Minimax Outbox` (D2).
- Каждый новый сценарий имеет тест с подсчётом вызовов `FakeTransport`.

## Источник истины и известные ограничения (API + Frappe v16)
1. Сырые JSON-ответы в `tests/fixtures/` (`tests/fixtures/test_org/`).
2. Закрытые факты и открытые пробелы в [docs/PROBE_RUNBOOK.md](docs/PROBE_RUNBOOK.md).

**Не додумывать поведение API по памяти или документации.** Предположение без фикстуры помечается `# UNVERIFIED:` и заносится в runbook как пробел.
- **Причуды API (обрабатывать в парсере):** `Analytics` vs `Analytic`, `OptionalCustumerData` (опечатка API), `/api/org/.../paymentMethod/` в единственном числе, управляющие символы (`\b`) и хвостовые пробелы, `UnitOfMeasurement: ""`, HTML в `DescriptionAbove/Below`, `Title` vs `Name` в `/items`, неизвестные значения enum.
- **Ограничения Frappe v16:** `Data`-поля ≤ 140 символов (`truncate_data_field`), валютный `Purchase Invoice` требует `credit_to` с `root_type="Liability"`, `account_type="Payable"` и совпадением `account_currency`.

## Архитектура (слои, зависимости только вниз)
```
rs_minimax_bridge_v2/
  minimax/               # transport.py (HTTP/OAuth/rate limit/quota/allowlist), schemas.py, api.py
  domain/                # чистая логика БЕЗ import frappe: flows.py, invoice_mapper.py, invoice_math.py, status_sync.py, inbound_mapper.py, ubl_parser.py
  services/              # оркестрация на Frappe: outbound.py, inbound.py, sync_status.py, masterdata.py, runtime.py
  bridge_new_version/doctype/  # Minimax Settings, Minimax Mapping, Minimax Outbox, Minimax API Log
  public/js/             # клиентские скрипты форм и списков ERPNext
```
- `domain/` не импортирует `frappe` и сеть — тестируется обычным `unittest`.
- Новые внешние зависимости — только с обоснованием (по умолчанию stdlib + то, что уже есть во Frappe).

## Тесты, стиль, секреты, Docker
- **Тесты:** все автотесты работают с **0 запросов к живому API** (`FakeTransport` + фикстуры). Тест-сторож проверяет отсутствие захардкоженных ID из фикстур в `rs_minimax_bridge_v2/`.
- **Стиль:** Ruff по `pyproject.toml`: **табы**, двойные кавычки, `line-length = 110`, target py314 (`scripts/` совместимы с Python 3.9). Pre-commit: ruff, eslint, prettier, pyupgrade. Коммиты: conventional commits (`feat:`, `fix:`, `chore:`, `test:`, `docs:`).
- **Секреты и ПДн:** учётные данные только в `.env.probe` (в `.gitignore`) или Password-полях `Minimax Settings`; токены/пароли маскируются; ЕМБГ и ПДн в фикстуры не добавлять.
- **Среда разработки:** Bench в Docker (`frappe_docker/development`). Команды bench внутри контейнера агент запускает только по просьбе пользователя.
