# Решения по проекту (журнал)

Формат: дата — решение — обоснование / последствия. Новые решения добавляются вниз; устаревшие помечаются как отменённые последующим решением.

## 2026-12-08

### D1. Объём документооборота Minimax ↔ ERPNext
- **Исходящие (ERPNext → Minimax):** предрачун (`PF-`, `InvoiceType = "P"`), авансовый счёт (`AV-`), обычный и финальный счёт с зачётом аванса (`IF-`, `InvoiceType = "R"`), валютный/экспортный счёт (`Ino IF-`), кредит-ноты / сторно (`Sales Invoice is_return=1`; оформление в Minimax пока ручное, т.к. `copytocreditnote` вне allowlist D3).
- **Otpremnica (отгрузочная накладная):** по умолчанию выпускается Minimax автоматически по факту издания счёта `IF-` (`DeliveryNoteReportTemplate` + `Warehouse` на товарных строках `ItemType = "B"/"M"`). Отдельный ресурс `GET/POST stockentry` подключается только опционально, если компания включает складской учёт `is_stock_item = 1` в ERPNext.
- **Входящие (Minimax → ERPNext):** входящие фактуры → `Purchase Invoice (Draft)` с обогащением из SEF UBL 2.1 XML, журнала `PR` и вложением PDF.
- **Справочники:** контрагенты (`Customer` / `Supplier` + `Party Link`), номенклатура (`Item`), валюты (`Currency`), ставки НДС (`VatRate`).

### D2. Submit асинхронный
`Submit` документа в ERPNext проходит сразу, без сетевых запросов в транзакции. Создание и издание документа в Minimax выполняет фоновая очередь (`Minimax Outbox`), номер Minimax появляется позже. Ошибки видны в Outbox и на исходном документе, есть повтор.

### D3. Безопасность SEF на уровне транспорта
Действие `sendEInvoice` и любые пишущие обращения к `efaktura` / `outbox` запрещены на уровне транспорта (`minimax/transport.py`). Allowlist разрешённых действий на `issuedinvoices`: `issue`, `issueAndGeneratepdf`, `generatepdf`. Изменяется только отдельным решением в этом файле.

### D4. (Отменено решением D6)
*Историческая заметка от 2026-12-08 о неподключённом Demo SEF закрыта и заменена фактами и правилами D6.*

### D5. Оплаты → Payment Entry, единый источник (`PaymentSource`)
- `Payment Entry` в ERPNext нужен для актуальной дебиторки/кредиторки и проводок.
- **Для каждого документа ровно один активный источник оплат** (`none` / `minimax` / `bank_statement`), чтобы не задвоить `Payment Entry`.
- Авансовые счета (`AV-`, `PaymentStatus = "Avans"`) **никогда** не порождают повторный `Payment Entry` при синхронизации статусов.

## 2026-12-10

### D6. Переключатель режима отправки (`draft_only` / `auto_issue`) и защита от рассинхрона
- **Факт из Demo SEF (орг `99835`):** при вызове `PUT .../actions/issue` на счёте с `ForwardToSEF = "Eracun"` для клиента с `EInvoiceIssuing = "Ponudnik"` Minimax **автоматически и синхронно** формирует XML (`EInvoiceAttachment`), создаёт запись в `outbox` и отправляет e-račun в SEF. Отдельной настройки отключения автоотправки в SEF при `issue` в Minimax нет.
- **Режимы в `Minimax Settings`:**
  - `outbound_mode = "draft_only"` (по умолчанию, безопасно для SEF): при `Submit` интеграция создаёт черновик (`POST /issuedinvoices`) и фиксирует `RowVersion` (`GET /issuedinvoices/{id}`, **2 запроса**, `PUT .../actions/issue` не вызывается, статус Outbox = `DRAFT_AWAITING_ISSUE`). Бухгалтер проверяет и издаёт вручную в Minimax (или кнопкой **Issue Draft in Minimax** в ERPNext с подтверждением и pre-issue проверкой сумм).
  - `outbound_mode = "auto_issue"`: создаёт и сразу издаёт документ (**3 запроса**, автоотправка в SEF для клиентов `Ponudnik`).
  - `auto_issue_proforma = 1` (по умолчанию в `draft_only`): предрачуны `InvoiceType = "P"` издаются сразу (в SEF не отправляются).
  - `delete_draft_on_cancel = 1` (по умолчанию в `draft_only`): при `Cancel` удаляет неопубликованный черновик (`GET` проверки → `DELETE`, только если `Status == "O"`).
- **Защита от рассинхрона:**
  - Двухпроходный `sync_status`: `1` запрос `GET ?Status=I`, и только при наличии открытых черновиков в ERPNext — `GET ?Status=O` + детальный `GET /issuedinvoices/{id}` только при изменении `RowVersion`.
  - При `Amount Mismatch` авто-создание `Payment Entry` и ручное доиздание блокируются до устранения расхождения.
  - Признак сформированного e-računa — `Status = "I"` + `EInvoiceAttachment != null` (`EInvoiceAttachmentSefDetector`); точный внешний статус SEF (`Poslato` / `Odobreno` / `Odbijeno`) публичный REST API Minimax в `issuedinvoices` и `outbox` не отдаёт.

### D7. Потоковая архитектура (`Document Flows`) и приоритет штатных инструментов ERPNext
Чтобы убрать перегрузку `Sales Invoice` десятками флагов и не ломать Главную книгу ERPNext, интеграция строится как **единое ядро (`transport`, `Minimax Outbox`, `MasterdataResolver`, `Minimax Mapping`) + изолированные алгоритмы (Flows) под каждый вид документа**:

1. **`Predračun (PF-)` = `Quotation`:**
   - Вместо `Sales Invoice` используется штатный `Quotation` (0 проводок в GL, нативный срок действия `valid_till → DateDue`).
   - Отправка в Minimax (`InvoiceType = "P"`, `auto_issue`) срабатывает автоматически при `Submit` `Quotation` (для `quotation_to == "Customer"`, если не отмечен `Skip Minimax Sync`).
   - Дальнейшая воронка всегда стандартная ERPNext-цепочка **`Quotation → Sales Order → Sales Invoice`** (без прямого шортката `Quotation → Sales Invoice`), что сохраняет трекинг авансов, отгрузок и закупок.
2. **`Avansni račun (AV-)` = авансовый `Payment Entry`:**
   - Авансы учитываются нативно в ERPNext на счёте `4300 Primljeni avansi` (опция компании `Book Advance Payments in Separate Party Account`).
   - Создание `AV-` в Minimax запускается **явной кнопкой** на проведённом авансовом `Payment Entry` (`ItemType = "A"`, `VatAccountingType = "3.9"`, `AlreadyPaid = "D"`), сохраняя `IssuedInvoiceRowId` строки аванса.
   - Финальный `Sales Invoice` подхватывает зачтённые авансы из штатной таблицы `si.advances` (`Get Advances Received`) и формирует отрицательную строку `-1` (`3.9`, `AdvancePaymentIssuedInvoiceRow`), а также ссылку `AAB` на `PF-` из связанного `Sales Order → Quotation`.
3. **Налоги и SEF-коды через `Item Tax Template` + `Tax Rule`:**
   - Ставка ПДВ, `0% VAT Code (O/N/R)`, `VatAccountingType` и `TaxExemptionReasonCode` задаются на штатном `Item Tax Template` (и автоподставляются через `Tax Rule`), а не вводятся вручную на каждом счёте.
4. **Запрет прямого `Cancel` для изданных счетов (`Status = "I"`):**
   - Хук `before_cancel` блокирует отмену `Sales Invoice`, если документ уже издан в Minimax (`minimax_status == "I"`, кроме явного административного override), направляя пользователя в штатный `Create → Return / Credit Note`.
5. **Валютные счета (`Ino IF-`) и контрагенты:**
   - Строгий резолв валюты из `Minimax Mapping` / кэша `reference_catalog_json` (запрет тихого фолбэка в `RSD`).
   - Единая синхронизация контрагентов (`sync_customers_from_minimax`) обогащает и `Customer`, и `Supplier` + при включённом `Enable Common Party Accounting` создаёт штатный `Party Link`.
6. **Входящие счета в 3 явных ветках (`sef_xml` / `domestic_journal` / `foreign_import`):**
   - `Draft Purchase Invoice` дообогащается счетами затрат (`5xxx`/`13xx`) и вычитаемым `27xx` ПДВ при появлении проводки в журнале `PR` (смена `RowVersion`).
7. **Внедрение:** выполняется строго поэтапно (**Phase 0 → Phase 1 → Phase 2 → Phase 3 → Phase 4**) с обязательными offline-тестами `FakeTransport` на каждом этапе.
