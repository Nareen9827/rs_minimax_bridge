# Сырые JSON-примеры из Minimax RS API (Org 94400)

Ниже приведены **реальные неизменённые фрагменты ответов** Minimax RS API организации `94400` (`VIENTRA SYSTEMS DOO`), извлечённые из боевых выгрузок. Документ содержит только фактические структуры данных без интерпретаций и правил обработки.

---

## 1. Список исходящих документов (`GET /api/orgs/94400/issuedinvoices`)

Пример структуры элемента из `issuedinvoices_list.json`:

```json
{
  "Rows": [
    {
      "IssuedInvoiceId": 24489951,
      "InvoiceType": "R",
      "Year": 2026,
      "InvoiceNumber": 1,
      "Numbering": "IF-",
      "DocumentNumbering": {
        "ID": 76526,
        "Name": "IF-",
        "ResourceUrl": "/api/orgs/94400/document-numbering/76526"
      },
      "Customer": {
        "ID": 9630725,
        "Name": "BRANISLAV KATANIĆ PR MONTAŽA INDUSTRIJSKIH MAŠINA I OPREME METAL PRO KATANIĆ ARANĐELOVAC",
        "ResourceUrl": "/api/orgs/94400/customers/9630725"
      },
      "DateIssued": "2026-10-06T00:00:00",
      "DateTransaction": "2026-10-05T00:00:00",
      "DateDue": "2026-10-05T00:00:00",
      "Currency": {
        "ID": 2,
        "Name": "RSD",
        "ResourceUrl": "/api/orgs/94400/currencies/2"
      },
      "Analytics": null,
      "Status": "I",
      "PaymentStatus": "Placan",
      "InvoiceValue": 40556.16,
      "PaidValue": 40556.16,
      "RecordDtModified": "2026-10-07T12:50:57.043",
      "RowVersion": "AAAAA84HFVU="
    }
  ],
  "TotalRows": 60,
  "CurrentPageNumber": 1,
  "PageSize": 5
}
```

---

## 2. Детальные карточки исходящих документов (`GET /api/orgs/94400/issuedinvoices/{id}`)

### 2.1. Обычный счёт `IF-` (оплачен, со скидкой 10%) — `ID: 24489951`

```json
{
  "IssuedInvoiceId": 24489951,
  "Year": 2026,
  "InvoiceNumber": 1,
  "DocumentNumbering": { "ID": 76526, "Name": "IF-", "ResourceUrl": "/api/orgs/94400/document-numbering/76526" },
  "Customer": { "ID": 9630725, "Name": "BRANISLAV KATANIĆ PR MONTAŽA INDUSTRIJSKIH MAŠINA I OPREME METAL PRO KATANIĆ ARANĐELOVAC", "ResourceUrl": "/api/orgs/94400/customers/9630725" },
  "DateIssued": "2026-10-06T00:00:00",
  "DateTransaction": "2026-10-05T00:00:00",
  "DateTransactionFrom": "2026-10-05T00:00:00",
  "DateDue": "2026-10-05T00:00:00",
  "DateCreditNote": null,
  "BusinessProcess": null,
  "AddresseeName": "BRANISLAV KATANIĆ PR MONTAŽA INDUSTRIJSKIH MAŠINA I OPREME METAL PRO KATANIĆ ARANĐELOVAC",
  "AddresseeAddress": "DIMITRIJA TUCOVIĆA 22",
  "AddresseePostalCode": "34300",
  "AddresseeCity": "Aranđelovac",
  "AddresseeCountryName": "",
  "AddresseeCountry": { "ID": 3, "Name": "RS", "ResourceUrl": "/api/orgs/94400/countries/3" },
  "AddresseeGLN": "",
  "RecipientName": "",
  "RecipientAddress": "",
  "RecipientPostalCode": "",
  "RecipientCity": "",
  "RecipientCountryName": "",
  "RecipientCountry": null,
  "RecipientGLN": "",
  "Rabate": 0.0,
  "ExchangeRate": 1.0,
  "DocumentReference": "",
  "PaymentReference": "0120261",
  "Currency": { "ID": 2, "Name": "RSD", "ResourceUrl": "/api/orgs/94400/currencies/2" },
  "Analytic": null,
  "Document": { "ID": 145952539, "Name": "Izdat račun br:IF-2026-1", "ResourceUrl": "/api/orgs/94400/documents/145952539" },
  "IssuedInvoiceReportTemplate": { "ID": 1507807, "Name": "Standardno - Izdat račun", "ResourceUrl": "/api/orgs/94400/report-templates/1507807" },
  "DeliveryNoteReportTemplate": { "ID": 1507810, "Name": "Standardno - Otpremnica1", "ResourceUrl": "/api/orgs/94400/report-templates/1507810" },
  "Status": "I",
  "Notes": null,
  "Employee": null,
  "PricesOnInvoice": "N",
  "RecurringInvoice": "N",
  "InvoiceForPeriod": "N",
  "InvoiceAttachment": { "ID": 175068397, "Name": "IF-2026-1.pdf", "ResourceUrl": "/api/orgs/94400/attachments/175068397" },
  "EInvoiceAttachment": { "ID": 175068398, "Name": "IF-2026-1-Eracun.xml", "ResourceUrl": "/api/orgs/94400/attachments/175068398" },
  "InvoiceType": "R",
  "OriginalDocumentType": null,
  "OriginalDocumentDate": null,
  "ForwardToCRF": "N",
  "ForwardToSEF": "Eracun",
  "ReverseReason": null,
  "OptionalCustumerDataType": null,
  "OptionalCustumerData": null,
  "CustomerIDType": null,
  "CustomerID": null,
  "PurposeCode": null,
  "PaymentStatus": "Placan",
  "InvoiceValue": 40556.16,
  "PaidValue": 40556.16,
  "AssociationWithStock": "N",
  "DebitNote": "N",
  "DebitNoteBasis": null,
  "DebitNoteBasisDate": null,
  "IssuedInvoiceRows": [
    {
      "IssuedInvoiceRowId": 53670981,
      "IssuedInvoice": { "ID": 24489951, "Name": "IF-2026-1", "ResourceUrl": "/api/orgs/94400/issuedinvoices/24489951" },
      "Item": { "ID": 13348169, "Name": "ROTACIONI INDIKATOR NIVOA 115/230V AC", "ResourceUrl": "/api/orgs/94400/items/13348169" },
      "ItemName": "ROTACIONI INDIKATOR NIVOA 115/230V AC",
      "RowNumber": 1,
      "ItemCode": "18",
      "SerialNumber": "",
      "BatchNumber": "",
      "Description": "Rotacioni nivometar sa standardnom dužinom sonde na 230V AC\nROTATING LEVEL IND. 115/230 VAC\n",
      "Quantity": 2.0,
      "UnitOfMeasurement": "kom",
      "Mass": 0.0,
      "Price": 18776.0,
      "PriceWithVAT": 22531.2,
      "VATPercent": 20.0,
      "Discount": 0.0,
      "DiscountPercent": 10.0,
      "Value": 33796.8,
      "VatRate": { "ID": 4, "Name": "S", "ResourceUrl": "/api/orgs/94400/vatrates/4" },
      "VatRatePercentage": null,
      "Warehouse": { "ID": 48874, "Name": "VIENTRA SYSTEMS DOO ", "ResourceUrl": "/api/orgs/94400/warehouses/48874" },
      "AdditionalWarehouse": null,
      "TaxFreeValue": 0.0,
      "TaxExemptionValue": 0.0,
      "OtherTaxesAndDuties": "N",
      "VatAccountingType": "3.2",
      "TaxExemptionReasonCode": null,
      "Analytic": null,
      "AdvancePaymentIssuedInvoiceRow": null,
      "RecordDtModified": "2026-10-06T01:51:00.807",
      "RowVersion": "AAAAA8xtM7k="
    }
  ],
  "IssuedInvoicePaymentMethods": [
    {
      "IssuedInvoicePaymentMethodId": 28461260,
      "IssuedInvoice": { "ID": 24489951, "Name": "IF-2026-1", "ResourceUrl": "/api/orgs/94400/issuedinvoices/24489951" },
      "PaymentMethod": { "ID": 614369, "Name": "Tekući račun", "ResourceUrl": "/api/org/94400/paymentMethod/614369" },
      "IssuedInvoiceCancellation": null,
      "CashRegister": null,
      "Revenue": null,
      "RevenueDate": null,
      "Amount": 40556.16,
      "AmountInDomesticCurrency": 40556.16,
      "AlreadyPaid": "N",
      "RecordDtModified": "0001-01-01T00:00:00",
      "RowVersion": null
    }
  ],
  "IssuedInvoiceAdditionalSourceDocument": [],
  "RecordDtModified": "2026-10-07T12:50:57.043",
  "RowVersion": "AAAAA84HFVU="
}
```

### 2.2. Обычный счёт `IF-` (неоплаченный просроченный) — `ID: 25097112`

```json
{
  "IssuedInvoiceId": 25097112,
  "Year": 2026,
  "InvoiceNumber": 9,
  "DocumentNumbering": { "ID": 76526, "Name": "IF-", "ResourceUrl": "/api/orgs/94400/document-numbering/76526" },
  "Customer": { "ID": 10019240, "Name": "ČEDOMIR ĐORĐEVIĆ PR KONSULTANTSKE AKTIVNOSTI U VEZI S POSLOVANJEM I OSTALIM UPRAVLJANJEM INFOSTREAM.STUDIO BEOGRAD (ZVEZDARA)", "ResourceUrl": "/api/orgs/94400/customers/10019240" },
  "DateIssued": "2026-12-07T00:00:00",
  "DateTransaction": "2026-11-05T00:00:00",
  "DateDue": "2026-11-05T00:00:00",
  "PaymentReference": "0120269",
  "Currency": { "ID": 2, "Name": "RSD", "ResourceUrl": "/api/orgs/94400/currencies/2" },
  "Status": "I",
  "InvoiceType": "R",
  "ForwardToCRF": "N",
  "ForwardToSEF": "Eracun",
  "PaymentStatus": "NeplacanZapadel",
  "InvoiceValue": 11412.0,
  "PaidValue": 0.0,
  "RecordDtModified": "2026-12-07T09:50:46.47",
  "RowVersion": "AAAAA+fJ99w="
}
```

### 2.3. Авансовый счёт `AV-` — `ID: 24716385`

```json
{
  "IssuedInvoiceId": 24716385,
  "Year": 2026,
  "InvoiceNumber": 1,
  "DocumentNumbering": { "ID": 77060, "Name": "AV-", "ResourceUrl": "/api/orgs/94400/document-numbering/77060" },
  "Customer": { "ID": 9651396, "Name": "PROIZVODNO TRGOVINSKO DRUŠTVO CEMPROM  DOO PRELJINA", "ResourceUrl": "/api/orgs/94400/customers/9651396" },
  "DateIssued": "2026-10-17T00:00:00",
  "DateTransaction": "2026-10-09T00:00:00",
  "DateDue": "2026-10-09T00:00:00",
  "PaymentReference": "0320261",
  "Currency": { "ID": 2, "Name": "RSD", "ResourceUrl": "/api/orgs/94400/currencies/2" },
  "IssuedInvoiceReportTemplate": { "ID": 1571453, "Name": "Avansni Račun", "ResourceUrl": "/api/orgs/94400/report-templates/1571453" },
  "Status": "I",
  "InvoiceAttachment": { "ID": 176923951, "Name": "AV-2026-1.pdf", "ResourceUrl": "/api/orgs/94400/attachments/176923951" },
  "EInvoiceAttachment": { "ID": 176923952, "Name": "AV-2026-1-Eracun.xml", "ResourceUrl": "/api/orgs/94400/attachments/176923952" },
  "InvoiceType": "R",
  "ForwardToCRF": "N",
  "ForwardToSEF": "Eracun",
  "PaymentStatus": "Avans",
  "InvoiceValue": 0.0,
  "PaidValue": 467107.2,
  "IssuedInvoiceRows": [
    {
      "IssuedInvoiceRowId": 54192771,
      "Item": { "ID": 13389958, "Name": "Avans", "ResourceUrl": "/api/orgs/94400/items/13389958" },
      "ItemName": "Avans 100% po Predračunu PF-2026-4",
      "RowNumber": 1,
      "ItemCode": "66",
      "Quantity": 1.0,
      "UnitOfMeasurement": "kom",
      "Price": 389256.0,
      "PriceWithVAT": 467107.2,
      "VATPercent": 20.0,
      "Discount": 0.0,
      "DiscountPercent": 0.0,
      "Value": 389256.0,
      "VatRate": { "ID": 4, "Name": "S", "ResourceUrl": "/api/orgs/94400/vatrates/4" },
      "Warehouse": null,
      "VatAccountingType": "3.9",
      "AdvancePaymentIssuedInvoiceRow": null
    }
  ],
  "IssuedInvoicePaymentMethods": [
    {
      "IssuedInvoicePaymentMethodId": 28725753,
      "PaymentMethod": { "ID": 614369, "Name": "Tekući račun", "ResourceUrl": "/api/org/94400/paymentMethod/614369" },
      "Amount": 467107.2,
      "AmountInDomesticCurrency": 467107.2,
      "AlreadyPaid": "D"
    }
  ],
  "RecordDtModified": "2026-11-25T09:12:05.887",
  "RowVersion": "AAAAA+KBH9U="
}
```

### 2.4. Финальный счёт `IF-` с частичным зачётом аванса (30%) — `ID: 25344183`

```json
{
  "IssuedInvoiceId": 25344183,
  "Year": 2026,
  "InvoiceNumber": 14,
  "DocumentNumbering": { "ID": 76526, "Name": "IF-", "ResourceUrl": "/api/orgs/94400/document-numbering/76526" },
  "Customer": { "ID": 9675320, "Name": "CERTEX TRGOVINSKO DRUŠTVO DOO, TABANOVIĆ", "ResourceUrl": "/api/orgs/94400/customers/9675320" },
  "DateIssued": "2026-11-20T00:00:00",
  "DateTransaction": "2026-11-20T00:00:00",
  "DateDue": "2026-11-20T00:00:00",
  "DocumentReference": "PF-2026-5",
  "PaymentReference": "01202614",
  "OriginalDocumentType": "AAB",
  "OriginalDocumentDate": "2026-10-12T00:00:00",
  "Status": "I",
  "InvoiceType": "R",
  "ForwardToCRF": "N",
  "ForwardToSEF": "Eracun",
  "PaymentStatus": "DelnoPlacanZapadel",
  "InvoiceValue": 542456.4,
  "PaidValue": 162736.92,
  "IssuedInvoiceRows": [
    {
      "IssuedInvoiceRowId": 55645911,
      "Item": { "ID": 13384412, "Name": "Set kertridža KFEW1001PHVE", "ResourceUrl": "/api/orgs/94400/items/13384412" },
      "RowNumber": 1,
      "ItemCode": "61",
      "Quantity": 1.0,
      "UnitOfMeasurement": "set",
      "Price": 17911.0,
      "PriceWithVAT": 21493.2,
      "VATPercent": 20.0,
      "Value": 17911.0,
      "VatRate": { "ID": 4, "Name": "S", "ResourceUrl": "/api/orgs/94400/vatrates/4" },
      "Warehouse": { "ID": 48874, "Name": "VIENTRA SYSTEMS DOO ", "ResourceUrl": "/api/orgs/94400/warehouses/48874" },
      "VatAccountingType": "3.2",
      "AdvancePaymentIssuedInvoiceRow": null
    },
    {
      "IssuedInvoiceRowId": 55645916,
      "Item": { "ID": 13389958, "Name": "Avans", "ResourceUrl": "/api/orgs/94400/items/13389958" },
      "ItemName": "Avans 30% po Predračunu PF-2026-5",
      "RowNumber": 6,
      "ItemCode": "66",
      "Description": "Veza za avans broj: AV-2026-2\n",
      "Quantity": -1.0,
      "UnitOfMeasurement": "kom",
      "Price": 135614.1,
      "PriceWithVAT": 162736.92,
      "VATPercent": 20.0,
      "Value": -135614.1,
      "VatRate": { "ID": 4, "Name": "S", "ResourceUrl": "/api/orgs/94400/vatrates/4" },
      "Warehouse": null,
      "VatAccountingType": "3.9",
      "AdvancePaymentIssuedInvoiceRow": {
        "ID": 54193245,
        "Name": "AV-2026-2 - 1 (Avans 30% po Predračunu PF-2026-5)",
        "ResourceUrl": "/api/orgs/94400/issuedinvoices/24716589"
      }
    }
  ],
  "IssuedInvoicePaymentMethods": [
    {
      "IssuedInvoicePaymentMethodId": 29472526,
      "PaymentMethod": { "ID": 614369, "Name": "Tekući račun", "ResourceUrl": "/api/org/94400/paymentMethod/614369" },
      "Amount": 379719.48,
      "AmountInDomesticCurrency": 379719.48,
      "AlreadyPaid": "N"
    }
  ],
  "RecordDtModified": "2026-11-20T14:38:24.51",
  "RowVersion": "AAAAA+EKXBU="
}
```

### 2.5. Финальный счёт `IF-` со 100% зачётом аванса — `ID: 24993713`

*(Ключевые отличия: `IssuedInvoicePaymentMethods: []`, `PaymentStatus: "Placan"`, `InvoiceValue == PaidValue == 116472.0`)*

```json
{
  "IssuedInvoiceId": 24993713,
  "Year": 2026,
  "InvoiceNumber": 8,
  "DocumentNumbering": { "ID": 76526, "Name": "IF-" },
  "DocumentReference": "PF-2026-11",
  "OriginalDocumentType": "AAB",
  "OriginalDocumentDate": "2026-10-26T00:00:00",
  "Status": "I",
  "InvoiceType": "R",
  "ForwardToSEF": "Eracun",
  "PaymentStatus": "Placan",
  "InvoiceValue": 116472.0,
  "PaidValue": 116472.0,
  "IssuedInvoicePaymentMethods": []
}
```

### 2.6. Предрачун `PF-` (с товаром и услугой доставки) — `ID: 24703408`

```json
{
  "IssuedInvoiceId": 24703408,
  "Year": 2026,
  "InvoiceNumber": 7,
  "DocumentNumbering": { "ID": 76527, "Name": "PF-", "ResourceUrl": "/api/orgs/94400/document-numbering/76527" },
  "Customer": { "ID": 9699245, "Name": "BDI DRUŠTVO SA OGRANIČENOM ODGOVORNOŠĆU BEOGRAD (ZEMUN)", "ResourceUrl": "/api/orgs/94400/customers/9699245" },
  "DateIssued": "2026-10-16T00:00:00",
  "DateTransaction": null,
  "DateTransactionFrom": null,
  "DateDue": "2026-10-31T00:00:00",
  "PaymentReference": null,
  "IssuedInvoiceReportTemplate": { "ID": 1507808, "Name": "Standardno - Predračun", "ResourceUrl": "/api/orgs/94400/report-templates/1507808" },
  "Status": "I",
  "InvoiceAttachment": { "ID": 176836830, "Name": "PF-2026-7.pdf", "ResourceUrl": "/api/orgs/94400/attachments/176836830" },
  "EInvoiceAttachment": null,
  "InvoiceType": "P",
  "ForwardToCRF": "N",
  "ForwardToSEF": null,
  "PaymentStatus": null,
  "InvoiceValue": 35615.46,
  "PaidValue": 0.0,
  "IssuedInvoiceRows": [
    {
      "IssuedInvoiceRowId": 54161681,
      "Item": { "ID": 13348241, "Name": "Električni vibromotor MVE 90/15E 220-380V 50Hz" },
      "RowNumber": 1,
      "ItemCode": "26",
      "Quantity": 1.0,
      "UnitOfMeasurement": "kom",
      "Price": 30189.0,
      "PriceWithVAT": 36226.8,
      "VATPercent": 20.0,
      "DiscountPercent": 5.0,
      "Value": 28679.55,
      "VatRate": { "ID": 4, "Name": "S" },
      "Warehouse": { "ID": 48874, "Name": "VIENTRA SYSTEMS DOO " },
      "VatAccountingType": "3.2"
    },
    {
      "IssuedInvoiceRowId": 54161885,
      "Item": { "ID": 13401937, "Name": "Transport na skladište kupca" },
      "RowNumber": 2,
      "ItemCode": "69",
      "Quantity": 1.0,
      "UnitOfMeasurement": "kom",
      "Price": 1000.0,
      "PriceWithVAT": 1200.0,
      "VATPercent": 20.0,
      "DiscountPercent": 0.0,
      "Value": 1000.0,
      "VatRate": { "ID": 4, "Name": "S" },
      "Warehouse": null,
      "VatAccountingType": "3.2"
    }
  ],
  "IssuedInvoicePaymentMethods": [
    {
      "PaymentMethod": { "ID": 614369, "Name": "Tekući račun" },
      "Amount": 35615.46,
      "AmountInDomesticCurrency": 35615.46,
      "AlreadyPaid": "N"
    }
  ]
}
```

---

## 3. Контрагенты (`GET /customers` vs `GET /customers/{id}`)

### 3.1. Элемент списка (`customers_list.json`)

```json
{
  "CustomerId": 9644517,
  "Code": null,
  "Name": "29. FEBRUAR DOO NOVI SAD",
  "Address": "SVETISLAVA IVANA PETROVIĆA 8",
  "PostalCode": "21000",
  "City": "Novi Sad",
  "Country": { "ID": 3, "Name": "RS", "ResourceUrl": "/api/orgs/94400/countries/3" },
  "TaxNumber": "105583761",
  "Usage": "D"
}
```

### 3.2. Детальные карточки (`customers_details_all.json`) — 4 наблюдаемых варианта

```json
[
  {
    "CustomerId": 9644517,
    "Code": null,
    "Name": "29. FEBRUAR DOO NOVI SAD",
    "Address": "SVETISLAVA IVANA PETROVIĆA 8",
    "PostalCode": "21000",
    "City": "Novi Sad",
    "Country": { "ID": 3, "Name": "RS", "ResourceUrl": "/api/orgs/94400/countries/3" },
    "CountryName": null,
    "TaxNumber": "105583761",
    "RegistrationNumber": "20417056",
    "VATIdentificationNumber": null,
    "SubjectToVAT": "D",
    "ConsiderCountryForBookkeeping": "N",
    "Currency": { "ID": 2, "Name": "RSD", "ResourceUrl": "/api/orgs/94400/currencies/2" },
    "ExpirationDays": 0,
    "RebatePercent": 0.0,
    "WebSiteURL": null,
    "EInvoiceIssuing": "Ponudnik",
    "InternalCustomerNumber": "",
    "GLN": null,
    "BudgetUserNumber": null,
    "Usage": "D",
    "AssociationType": null,
    "RecordDtModified": "2026-12-01T17:42:47.867",
    "RowVersion": "AAAAA+WAl1c="
  },
  {
    "CustomerId": 9117940,
    "Name": "Akcionarsko društvo Elektroprivreda Srbije, Beograd",
    "Address": "BALKANSKA 13",
    "PostalCode": "11000",
    "City": "Beograd",
    "Country": { "ID": 3, "Name": "RS", "ResourceUrl": "/api/orgs/94400/countries/3" },
    "CountryName": null,
    "TaxNumber": "103920327",
    "RegistrationNumber": "20053658",
    "SubjectToVAT": "D",
    "Currency": { "ID": 2, "Name": "RSD", "ResourceUrl": "/api/orgs/94400/currencies/2" },
    "EInvoiceIssuing": "Ponudnik",
    "BudgetUserNumber": "83175",
    "Usage": "D"
  },
  {
    "CustomerId": 10019240,
    "Name": "ČEDOMIR ĐORĐEVIĆ PR KONSULTANTSKE AKTIVNOSTI U VEZI S POSLOVANJEM I OSTALIM UPRAVLJANJEM INFOSTREAM.STUDIO BEOGRAD (ZVEZDARA)",
    "Address": "VLADISLAVA BAJČEVIĆA 1",
    "PostalCode": "11160",
    "City": "Beograd - Zvezdara",
    "Country": { "ID": 3, "Name": "RS", "ResourceUrl": "/api/orgs/94400/countries/3" },
    "CountryName": null,
    "TaxNumber": "115229184",
    "RegistrationNumber": "68199603",
    "SubjectToVAT": "M",
    "Currency": { "ID": 2, "Name": "RSD", "ResourceUrl": "/api/orgs/94400/currencies/2" },
    "EInvoiceIssuing": "Ponudnik",
    "BudgetUserNumber": null,
    "Usage": "D"
  },
  {
    "CustomerId": 9574592,
    "Name": "WAM Adria DOO",
    "Address": "Hum Breznički 7/A",
    "PostalCode": "10000",
    "City": "Zagreb",
    "Country": { "ID": 1066, "Name": "HR", "ResourceUrl": "/api/orgs/94400/countries/1066" },
    "CountryName": "HRVATSKA",
    "TaxNumber": null,
    "RegistrationNumber": null,
    "VATIdentificationNumber": null,
    "SubjectToVAT": "D",
    "Currency": { "ID": 9, "Name": "EUR", "ResourceUrl": "/api/orgs/94400/currencies/9" },
    "EInvoiceIssuing": "SeNePripravlja",
    "BudgetUserNumber": null,
    "Usage": "D"
  }
]
```

---

## 4. Номенклатура (`GET /items/{id}`) — 4 наблюдаемых типа (`items_details_all.json`)

```json
[
  {
    "ItemId": 13348169,
    "Name": "ROTACIONI INDIKATOR NIVOA 115/230V AC",
    "Code": "18",
    "EANCode": "ILTC0",
    "Description": "Rotacioni nivometar sa standardnom dužinom sonde na 230V AC\nROTATING LEVEL IND. 115/230 VAC\n",
    "ItemType": "B",
    "StocksManagedOnlyByQuantity": "N",
    "CalculationOfConsumptionTax": "N",
    "UnitOfMeasurement": "kom",
    "MassPerUnit": 0.0,
    "VatRate": { "ID": 4, "Name": "S", "ResourceUrl": "/api/orgs/94400/vatrates/4" },
    "Price": 0.0,
    "RebatePercent": 0.0,
    "Usage": "D",
    "Currency": { "ID": 2, "Name": "RSD", "ResourceUrl": "/api/orgs/94400/currencies/2" },
    "SerialNumbers": "N",
    "BatchNumbers": "N",
    "RevenueAccountDomestic": { "ID": 262471290, "Name": "6040 - Prihodi od prodaje robe na veliko", "ResourceUrl": "/api/orgs/94400/accounts/262471290" },
    "RevenueAccountEU": null,
    "RevenueAccountOutsideEU": { "ID": 262471294, "Name": "6050 - Prihodi od samostalne prodaje robe na inostranom tržištu", "ResourceUrl": "/api/orgs/94400/accounts/262471294" },
    "StocksAccount": { "ID": 262467589, "Name": "1320 - Roba u prometu na veliko u skladištu", "ResourceUrl": "/api/orgs/94400/accounts/262467589" },
    "Composite": []
  },
  {
    "ItemId": 13063261,
    "Name": "DF16-A-3B industrijski konektor",
    "Code": "1",
    "EANCode": "",
    "ItemType": "M",
    "UnitOfMeasurement": "kom",
    "VatRate": { "ID": 4, "Name": "S", "ResourceUrl": "/api/orgs/94400/vatrates/4" },
    "Currency": { "ID": 2, "Name": "RSD", "ResourceUrl": "/api/orgs/94400/currencies/2" },
    "RevenueAccountDomestic": { "ID": 262471290, "Name": "6040 - Prihodi od prodaje robe na veliko" },
    "RevenueAccountOutsideEU": { "ID": 262471294, "Name": "6050 - Prihodi od samostalne prodaje robe na inostranom tržištu" },
    "StocksAccount": { "ID": 262469904, "Name": "1010 - Sirovine i osnovni materijal" },
    "Usage": "D"
  },
  {
    "ItemId": 13401937,
    "Name": "Transport na skladište kupca",
    "Code": "69",
    "EANCode": "USL69",
    "ItemType": "S",
    "UnitOfMeasurement": "kom",
    "VatRate": { "ID": 4, "Name": "S", "ResourceUrl": "/api/orgs/94400/vatrates/4" },
    "Currency": { "ID": 2, "Name": "RSD", "ResourceUrl": "/api/orgs/94400/currencies/2" },
    "RevenueAccountDomestic": { "ID": 262471301, "Name": "6142 - Prihodi od prodaje usluga" },
    "RevenueAccountOutsideEU": { "ID": 262471305, "Name": "6152 - Prihodi od izvršenih usluga na inostranom tržištu" },
    "StocksAccount": null,
    "Usage": "D"
  },
  {
    "ItemId": 13389958,
    "Name": "Avans",
    "Code": "66",
    "EANCode": "",
    "ItemType": "A",
    "UnitOfMeasurement": "kom",
    "VatRate": { "ID": 4, "Name": "S", "ResourceUrl": "/api/orgs/94400/vatrates/4" },
    "Currency": null,
    "RevenueAccountDomestic": null,
    "RevenueAccountEU": null,
    "RevenueAccountOutsideEU": null,
    "StocksAccount": null,
    "Usage": "D"
  }
]
```

---

## 5. План счетов, валюты, аналитика, open items (примеры структур)

### 5.1. `accounts.json` (пример группового и рабочего счёта)

```json
[
  {
    "AccountId": 262469263,
    "Code": "204",
    "Name": "Kupci u zemlji",
    "AllowedPosting": "N",
    "InvoiceAccounting": "N",
    "AnalyticsEntry": "N",
    "EmployeeEntry": "N",
    "CustomerEntry": "N",
    "NonTaxable": "N",
    "Application": "N",
    "ValidFromYear": 2014,
    "ValidToYear": 2099
  },
  {
    "AccountId": 262469264,
    "Code": "2040",
    "Name": "Kupci u zemlji - privrednih društava u zemlji",
    "AllowedPosting": "V",
    "InvoiceAccounting": "B",
    "AnalyticsEntry": "V",
    "EmployeeEntry": "N",
    "CustomerEntry": "D",
    "NonTaxable": "N",
    "Application": "N",
    "ValidFromYear": 2014,
    "ValidToYear": 2099
  }
]
```

### 5.2. `currencies.json` (примеры записей)

```json
[
  { "CurrencyId": 2, "Code": "RSD", "Name": "Srpski dinar" },
  { "CurrencyId": 9, "Code": "EUR", "Name": "Evro " },
  { "CurrencyId": 18, "Code": "USD", "Name": "Američki dolar " },
  { "CurrencyId": 6, "Code": "CHF", "Name": "Švajcarski franak " },
  { "CurrencyId": 10, "Code": "GBP", "Name": "Funta sterlinga " },
  { "CurrencyId": 20, "Code": "BAM", "Name": "Konvertibilna marka " }
]
```

### 5.3. `analytics.json` и `customers_open_items.json`

```json
// analytics.json
{ "Rows": [], "TotalRows": 0, "CurrentPageNumber": 1, "PageSize": 100 }

// customers_open_items.json
{ "_error": "HTTP 400: Bad Request" }
```