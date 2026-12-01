frappe.ui.form.on("Quotation", {
    refresh(frm) {
        if (frm.doc.minimax_sync_status === "Greška" && frm.doc.minimax_sync_error) {
            frm.dashboard.set_headline_alert(
                `<div class="text-danger"><b>Greška slanja Predračuna u Minimax RS:</b> ${frappe.utils.escape_html(frm.doc.minimax_sync_error)}</div>`
            );
        } else if (frm.doc.minimax_predracun_id) {
            const parts = [`ID: ${frappe.utils.escape_html(frm.doc.minimax_predracun_id)}`];
            if (frm.doc.custom_minimax_doc_number) {
                parts.push(`Broj: <b>${frappe.utils.escape_html(frm.doc.custom_minimax_doc_number)}</b>`);
            }
            if (frm.doc.custom_minimax_doc_status) {
                parts.push(`Status: ${frappe.utils.escape_html(frm.doc.custom_minimax_doc_status)}`);
            }
            frm.dashboard.set_headline_alert(
                `<div class="text-success"><b>Minimax Predračun:</b> ${parts.join(" | ")}</div>`
            );
        }

        if (!frm.is_new() && frm.doc.docstatus < 2 && frm.doc.quotation_to === "Customer") {
            const hasId = Boolean(frm.doc.minimax_predracun_id);
            const isDraftInMinimax = !frm.doc.custom_minimax_doc_status || frm.doc.custom_minimax_doc_status.includes("Nacrt");

            if (!hasId || isDraftInMinimax) {
                const label = hasId ? __("Ažuriraj Predračun u Minimax RS") : __("Pošalji Predračun u Minimax RS");
                frm.add_custom_button(label, () => {
                    frappe.call({
                        method: "rs_minimax_bridge.api.sync.push_quotation",
                        args: { qtn_name: frm.doc.name, force_update: hasId ? 1 : 0 },
                        freeze: true,
                        freeze_message: __("Sinhronizacija predračuna sa Minimax RS..."),
                        callback(r) {
                            if (r.message) {
                                frappe.msgprint(__("Minimax Predračun: {0} (ID: {1})", [r.message.status, r.message.minimax_predracun_id]));
                                frm.reload_doc();
                            }
                        },
                        error() {
                            frm.reload_doc();
                        },
                    });
                }, __("Minimax RS"));
            }

            if (hasId) {
                frm.add_custom_button(__("Osveži status iz Minimax"), () => {
                    frappe.call({
                        method: "rs_minimax_bridge.api.sync.sync_quotation_status",
                        args: { qtn_name: frm.doc.name },
                        freeze: true,
                        freeze_message: __("Preuzimanje statusa iz Minimax RS..."),
                        callback(r) {
                            if (r.message) {
                                frappe.show_alert({
                                    message: __("Broj: {0} | Status: {1}", [r.message.doc_number || "-", r.message.doc_status]),
                                    indicator: "green",
                                });
                                frm.reload_doc();
                            }
                        },
                    });
                }, __("Minimax RS"));
            }
        }
    },
});
