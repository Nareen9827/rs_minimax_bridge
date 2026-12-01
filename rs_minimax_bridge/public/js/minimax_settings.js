frappe.ui.form.on("Minimax Settings", {
    refresh(frm) {
        if (frm.doc.custom_environment === "Production") {
            frm.dashboard.set_headline_alert(
                `<div class="text-danger"><b>PRODUCTION OKRUŽENJE:</b> Svi zahtevi idu na produkcionu firmu (Org ID: ${frappe.utils.escape_html(frm.doc.organisation_id || "-")}).</div>`
            );
        } else {
            frm.dashboard.set_headline_alert(
                `<div class="text-info"><b>TEST OKRUŽENJE:</b> Povezano na testnu organizaciju (Org ID: ${frappe.utils.escape_html(frm.doc.organisation_id || "-")}).</div>`
            );
        }

        frm.add_custom_button(__("Prikaži PDV stope iz Minimax"), () => {
            frappe.call({
                method: "rs_minimax_bridge.api.sync.get_minimax_vat_rates",
                freeze: true,
                freeze_message: __("Učitavanje PDV stopa iz Minimax RS..."),
                callback(r) {
                    const rows = r.message || [];
                    if (!rows.length) {
                        frappe.msgprint(__("Nema PDV stopa u odgovoru Minimax API."));
                        return;
                    }
                    let html = `<table class="table table-bordered table-sm">
                        <thead><tr><th>VatRate ID</th><th>Code</th><th>Naziv</th><th>%</th></tr></thead><tbody>`;
                    rows.forEach((x) => {
                        html += `<tr>
                            <td><b>${x.VatRateId}</b></td>
                            <td>${frappe.utils.escape_html(x.Code || "")}</td>
                            <td>${frappe.utils.escape_html(x.Name || "")}</td>
                            <td>${x.Percent}</td>
                        </tr>`;
                    });
                    html += "</tbody></table>";
                    frappe.msgprint({ title: __("PDV stope u Minimax RS"), message: html, wide: true });
                },
            });
        }, __("Minimax RS"));

        frm.add_custom_button(__("Preuzmi srednji kurs NBS (danas)"), () => {
            frappe.call({
                method: "rs_minimax_bridge.localization.nbs_rates.fetch_nbs_exchange_rates",
                freeze: true,
                freeze_message: __("Preuzimanje srednjeg kursa NBS..."),
                callback(r) {
                    const rates = (r.message && r.message.rates) || [];
                    const summary = rates.map((x) => `${x.currency}/RSD = <b>${x.exchange_rate}</b> (${x.date}, ${x.action})`).join("<br>");
                    frappe.msgprint({
                        title: __("Srednji kurs NBS"),
                        message: summary || __("Nema ažuriranih kurseva (proveri da li su EUR/USD/RSD aktivni u Currency)."),
                    });
                },
            });
        }, __("Minimax RS"));

        frm.add_custom_button(__("Osveži statuse otvorenih faktura"), () => {
            frappe.call({
                method: "rs_minimax_bridge.api.sync.sync_open_invoices_status",
                freeze: true,
                freeze_message: __("Sinhronizacija statusa i SEF brojeva iz Minimax RS..."),
                callback(r) {
                    if (r.message) {
                        const errHtml = (r.message.errors || []).length
                            ? `<br><br><b>Greške:</b><br>${r.message.errors.join("<br>")}`
                            : "";
                        frappe.msgprint(__("Ažurirano faktura: {0}{1}", [r.message.updated, errHtml]));
                    }
                },
            });
        }, __("Minimax RS"));
    },
});
