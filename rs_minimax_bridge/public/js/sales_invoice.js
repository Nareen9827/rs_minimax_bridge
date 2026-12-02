frappe.ui.form.on("Sales Invoice", {
    refresh(frm) {
        if (frm.doc.minimax_invoice_id) {
            const parts = [
                `ID: ${frappe.utils.escape_html(frm.doc.minimax_invoice_id)}`,
                `Status: <b>${frappe.utils.escape_html(frm.doc.custom_minimax_doc_status || "Nacrt (Draft)")}</b>`,
            ];
            if (frm.doc.custom_minimax_doc_number) {
                parts.push(`Broj: <b>${frappe.utils.escape_html(frm.doc.custom_minimax_doc_number)}</b>`);
            }
            if (frm.doc.custom_minimax_sef_status) {
                parts.push(`SEF: <b>${frappe.utils.escape_html(frm.doc.custom_minimax_sef_status)}</b>`);
            }
            frm.dashboard.set_headline_alert(
                `<div class="text-info"><b>Minimax RS:</b> ${parts.join(" | ")}</div>`
            );
        }

        if (frm.is_new() || frm.doc.docstatus === 2) {
            return;
        }

        const hasId = Boolean(frm.doc.minimax_invoice_id);
        const isIzdat = frm.doc.custom_minimax_doc_status === "Izdat";

        if (frm.doc.docstatus === 0 && !isIzdat) {
            const label = hasId ? __("Ažuriraj nacrt u Minimax") : __("Pošalji nacrt u Minimax");
            frm.add_custom_button(label, () => {
                const sendDraft = () => {
                    frappe.call({
                        method: "rs_minimax_bridge.api.sync.push_draft_to_minimax",
                        args: { sinv_name: frm.doc.name, force_update: hasId ? 1 : 0 },
                        freeze: true,
                        freeze_message: __("Sinhronizacija nacrta sa Minimax..."),
                        callback(r) {
                            if (r.message) {
                                frappe.show_alert({
                                    message: __("Nacrt u Minimax (ID: {0})", [r.message.minimax_invoice_id]),
                                    indicator: "blue",
                                });
                                frm.reload_doc();
                            }
                        },
                    });
                };

                if (frm.is_dirty()) {
                    frm.save().then(sendDraft);
                } else {
                    sendDraft();
                }
            }, __("Minimax RS"));
        }

        if (hasId) {
            frm.add_custom_button(__("Proveri status i Submit"), () => {
                frappe.call({
                    method: "rs_minimax_bridge.api.sync.check_and_submit_invoice",
                    args: { sinv_name: frm.doc.name },
                    freeze: true,
                    freeze_message: __("Provera statusa u Minimax..."),
                    callback(r) {
                        const res = r.message || {};
                        if (res.submitted) {
                            frappe.show_alert({
                                message: __("Dokument je Izdat i uradjen je Submit!"),
                                indicator: "green",
                            });
                        } else {
                            frappe.msgprint(
                                __("Status u Minimax: <b>{0}</b>. Submit se radi samo kada je status <b>Izdat</b>.", [
                                    res.doc_status || "-",
                                ])
                            );
                        }
                        frm.reload_doc();
                    },
                });
            }, __("Minimax RS"));
        }
    },
});
