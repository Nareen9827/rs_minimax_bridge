# База проверенных фактов Minimax RS API и пробелы (`PROBE_RUNBOOK`)

Инструмент живой проверки: [scripts/minimax_probe.py](../scripts/minimax_probe.py) (stdlib, Python ≥ 3.9). Все сохранённые ответы лежат в `tests/fixtures/` и `tests/fixtures/test_org/`.

---

## 1. Закрытые факты API (Verified — повторно НЕ проверять)

| Область | Проверенный факт | Фикстуры |
|---|---|---|
| **Auth & квоты** | OAuth2 password grant (`scope=minimax.rs`, TTL ~3600s). Лимит: 3 req/s, 1 000/24ч, 20 000/мес. Запись возвращает `201` с `Location: .../resource/{id}?id={id}`. | `t1_token_meta.json`, `t3_post_response.json` |
| **Справочники** | `items` лист отдаёт `Title`, detail — `Name`; `ItemType`: `B` (товар), `M` (материал), `S` (услуга), `A` (аванс); возможны `\b` и пробелы. `customers` — общий справочник покупателей/поставщиков. `paymentmethods` — `Type="T"` (`Tekući račun`). | `t2_customers.json`, `t2_items.json`, `t2_vatrates.json`, `t2_payment_methods.json`, `t2_report_templates.json`, `t2_document_numbering.json`, `t2_warehouses.json`, `t20_currencies_all.json` |
| **Черновики и издание** | `POST /issuedinvoices` создаёт `Status="O"`. Для `PUT .../actions/issue` обязателен актуальный `RowVersion`. Ошибка устаревшего `RowVersion` → `HTTP 409`. Удаление черновика `Status="O"` через `DELETE /issuedinvoices/{id}` → `200 []`, последующий `GET` → `404`. | `t3_draft.json`, `t4_issue.json`, `t4_issued.json`, `t9_stale_rowversion.json`, `t9_not_found.json`, `t21_delete_draft.json` |
| **Demo SEF (D6)** | На орг с SEF пропуск `ForwardToSEF` на `R`-счёте с НДС → `409`. При `ForwardToSEF="Eracun"` и клиенте `Ponudnik` вызов `PUT .../actions/issue` **автоматически** формирует `EInvoiceAttachment` (`*-Eracun.xml`) и отправляет в SEF (`Poslato`). Клиент `SeNePripravlja` XML не создаёт и в SEF не уходит. Внешний статус SEF через `issuedinvoices` / `outbox` API не возвращается. | `t20_1a_v2_issue.json`, `t20_1b_v2_issue.json`, `t20_1b_after_sef.json`, `t20_outbox_after_sef.json`, `t20_org_settings.json` |
| **Даты и ссылки** | `DateTransaction != DateIssued` работает для `R`. `InvoiceForPeriod="D"` и `DateTransactionFrom != DateTransaction` разрешены **только** для кредит-/дебит-нот. `OriginalDocumentType="AAB"` + `OriginalDocumentDate` + `DocumentReference` работает. На `P` (Predračun) `DateTransaction = null` и `ForwardToSEF` не передаётся. | `t20_2a_issue.json`, `t20_2a_v2_issue.json`, `t20_2c_issue.json`, `t20_3b_pf_issue.json`, `issued_invoice_proforma.json` |
| **0% НДС (PDV 2027)** | Ставка `N` (`VATPercent=0`) **запрещает** `TaxExemptionReasonCode`. Ставка `O` принимает `PDV-RS-*`. Ставка `R` (reverse charge) требует согласованного `VatAccountingType`. `VATPercent` обязателен даже при указанном `VatRate.ID`. | `t20_2b_issue.json`, `t20_2b_v2_issue.json` |
| **Валютные счета** | В `EUR`-счёте строки и `IssuedInvoicePaymentMethods[].Amount` идут в `EUR`, а `InvoiceValue` и `AmountInDomesticCurrency` — в `RSD` (`ExchangeRate` на курсе оборота). | `t20_3a_issue.json` |
| **Авансы и зачёт** | Авансовый счёт (`AV-`) обязан иметь позицию `ItemType="A"` и `VatAccountingType="3.9"`, `AlreadyPaid="D"`, `PaymentStatus="Avans"`, `InvoiceValue=0.0` после издания. В финальном счёте зачёт аванса — отрицательная строка (`Quantity=-1`, `VatAccountingType="3.9"`, `AdvancePaymentIssuedInvoiceRow={"ID": row_id}`), а `InvoiceValue` равен полной сумме до вычета аванса; при 100% зачёте `IssuedInvoicePaymentMethods = []`. | `t20_3b_av_v2_issue.json`, `issued_invoice_advance.json`, `issued_invoice_final_advance_partial.json`, `issued_invoice_final_advance_full.json` |
| **Оплаты и PDF** | Список `GET issuedinvoices?Status=I` возвращает `PaymentStatus`, `PaidValue`, `RowVersion` (достаточно для sync без детальных GET). `PUT .../actions/generatepdf` возвращает Base64 PDF. | `t6_list_partial.json`, `t7_filter_status.json`, `t12_generatepdf.json` |
| **Входящие и журнал** | `GET receivedinvoices/{id}/attachments` отдаёт inline Base64 (SEF UBL 2.1 `DocumentEnvelope` → `Invoice`/`CreditNote` и PDFs) за 1 запрос. `GET journals/journal-entries?PageSize=1000` отдаёт проводки `PR` (матчинг по `Description.startswith(f"{Year}-{InvoiceNumber};")`). | `t8_list.json`, `t8_detail.json`, `t8_cand_rows.json`, `t8_cand_expenses.json` |
| **Otpremnica & Stock** | В Minimax на каждый `IssuedInvoice` задаётся `DeliveryNoteReportTemplate` (`DisplayType="DO"`), а товарные строки `B`/`M` несут `Warehouse` — при издании счёта `IF-` Otpremnica формируется в Minimax автоматически (печатная форма отгрузки к счёту, даже при `AssociationWithStock="N"`). Отдельный ресурс `GET stockentry` существует (`StockEntryType`/`StockEntrySubtype` `('I','S')`, `('P','S')`, `('Z','P')`). | `issued_invoice_regular_paid.json`, `t2_cand_stockentry.json` |

---

## 2. Открытые пробелы (проверять только когда понадобится реализация)

| ID | Что не проверено | Когда проверять |
|---|---|---|
| **G17** | **Кредит-ноты и дебит-ноты через API:** `POST /issuedinvoices` с `OriginalDocumentType="IV"` дал `409` (`Unet referentni dokument ne postoji`); действие `copytocreditnote` сейчас вне allowlist D3; поля `DateCreditNote`, `ReverseReason`, `DebitNote` не проверены на живом `POST`. | При автоматизации кредит-нот (после отдельного решения по D3). |
| **G19** | **Складская Otpremnica и отдельный PDF отпремницы:** неизвестен эндпоинт скачивания PDF именно по `DeliveryNoteReportTemplate` (без PDF самого счёта), а также схема `POST stockentry`. | При включении `is_stock_item = 1` в ERPNext или потребности в отдельном PDF отпремницы. |

---

## 3. Памятка по `scripts/minimax_probe.py`
- Перед работой: скопировать `.env.probe.example` → `.env.probe` с данными **тестовой** организации (`94400` заблокирована на уровне скрипта).
- Перед любым запросом запускать `--dry-run`; пишущие команды требуют флаг `--yes`.
- Лог расхода квоты пишется в `.probe/request_log.jsonl`, ответы сохраняются в `tests/fixtures/test_org/`.
