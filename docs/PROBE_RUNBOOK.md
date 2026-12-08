# Runbook: живые проверки Minimax RS API на тестовой организации

Цель — закрыть пробелы в фактах (G1–G19) минимальным числом запросов и сохранить каждый ответ как фикстуру для автотестов. Инструмент — [scripts/minimax_probe.py](../scripts/minimax_probe.py) (stdlib, Python ≥ 3.9).

## 0. Подготовка (один раз)
```bash
cd apps/rs_minimax_bridge_v2
cp .env.probe.example .env.probe        # заполнить данными ТЕСТОВОЙ организации
python3 scripts/minimax_probe.py --dry-run recon   # проверка без сети: покажет, какие запросы уйдут
```
Гарантии скрипта: организация `94400` заблокирована полностью; разрешены только действия `issue`, `issueAndGeneratepdf`, `generatepdf` (никакого `sendEInvoice`); пишущие команды требуют `--yes`; лимит ≤ 2.5 запроса/с; каждый запрос пишется в `.probe/request_log.jsonl` (`quota` показывает расход).

Ответы сохраняются в `tests/fixtures/test_org/<имя>.json` в формате `{"_probe": {url, status, headers, ...}, "body": ...}`. Если файл уже есть, новый получает суффикс с временем — ничего не перезаписывается.

## 1. Последовательность

| Шаг | Команда | Запросов | Закрывает |
|---|---|---|---|
| **T1** токен | `python3 scripts/minimax_probe.py token` | 1 | G13 (срок жизни токена, заголовки) |
| **T2** разведка | `python3 scripts/minimax_probe.py recon` | 13 | G9, G11, G12, кандидаты G3/G19 |
| ⏸ | Прислать агенту результат `recon` (вывод в терминале). Агент заполнит payload для T3 из фикстур `t2_*`. | 0 | |
| **T3** черновик | `python3 scripts/minimax_probe.py post issuedinvoices --payload scripts/payloads/t3_issued_invoice_min.local.json --save t3_post_response --yes` | 1 | G1, G5, G7 |
| | `python3 scripts/minimax_probe.py get issuedinvoices/<ID> --save t3_draft` | 1 | G1, G6 (пересчёт сумм) |
| **T4** издание | `python3 scripts/minimax_probe.py action <ID> issue --save t4_issue --yes` | 2 | G2, G5 |
| | `python3 scripts/minimax_probe.py get issuedinvoices/<ID> --save t4_issued` | 1 | |
| | `python3 scripts/minimax_probe.py diff tests/fixtures/test_org/t3_draft.json tests/fixtures/test_org/t4_issued.json` | 0 | что меняет издание |
| **T6** оплата | Отметить в UI Minimax частичную оплату → `get issuedinvoices --save t6_list_partial -q PageSize=100`; затем полную → `--save t6_list_paid`; плюс `get issuedinvoices/<ID> --save t6_paid_detail` | 3 | G8, G10, G14 |
| **T7** фильтры | `get issuedinvoices --save t7_filter_status -q Status=I -q PageSize=5`; ещё 1–2 варианта (дата изменения, мусорный параметр `-q Foo=bar`) | 3 | G9 |
| **T8** входящие | Создать входящий счёт в UI Minimax → `get receivedinvoices --save t8_list -q PageSize=100` → `get receivedinvoices/<ID> --save t8_detail` | 2 | G11 |
| **T9** ошибки | `post` с заведомо битым payload; `action <ID> issue --row-version AAAAAAAAAAA= ...`; `get issuedinvoices/1 --save t9_not_found` | 3 | G13 |
| **T10** справочники | `post customers` / `post items` с минимальными payload (агент подготовит) | 2–4 | G16 |
| **T11** идемпотентность | Найти черновик по маркеру `Notes = ERPNEXT-PROBE-T3` через список (параметры по итогам T7) | 1–2 | G7 |
| **T12** Otpremnica | По итогам T2 (ресурс `stockentry` или иной) + `generatepdf` у издатого счёта | 2–4 | G19 |
| **T13** виды исходящих | Предрачун (`InvoiceType P`), авансовый, финальный с зачётом аванса, сторно — по одному черновику + издание (payload готовит агент по итогам T3/T4) | ~12 | D1 |

**Итого ≈ 45–55 запросов.** После каждого шага достаточно показать агенту вывод терминала — все детали он прочитает из фикстур.

## 2. SEF: что можно доказать без подключённого SEF (D4)

Тестовая организация к SEF не подключена, поэтому:
- **G2 «issue не отправляет в SEF»** на тестовой организации подтвердить нельзя: там отправлять некуда. Мы зафиксируем только, что `issue` ставит `Status = I`, выдаёт номер и какие поля меняет (`ForwardToSEF`, `EInvoiceAttachment` и т.д.).
- **G3 «по какому полю видно, что бухгалтер отправил в SEF»** на тестовой организации не наблюдаем вообще.

Варианты закрыть пробел (нужно решение):
1. **Подключить тестовую организацию к демо-среде SEF** (отдельная тестовая система Минфина без юридических последствий; нужен отдельный API-ключ демо-SEF). Это единственный способ доказать G2 и G3 экспериментально без риска. *Существование и условия демо-среды уточнить у бухгалтера / поддержки Minimax.*
2. **Письменный вопрос в поддержку Minimax**: (а) отправляет ли `PUT .../actions/issue` документ в SEF автоматически при каких-либо настройках организации; (б) каким полем / ресурсом API видно, что документ отправлен в SEF и с каким статусом.
3. **Наблюдение на боевой организации, только чтение**: 2–4 GET-запроса до и после того, как бухгалтер вручную отправит обычный счёт в SEF. Сейчас probe это запрещает (правило AGENTS.md); разрешить можно только отдельным решением в `docs/DECISIONS.md`.
4. **Проверить настройки 94400 в UI** («Podešavanje organizacije → e-računi»): есть ли опция автоматической отправки при издании и как она выставлена.

Независимо от варианта, гарантия «не отправлять в SEF» в коде держится на allowlist действий транспорта (D3) и тесте на него.
