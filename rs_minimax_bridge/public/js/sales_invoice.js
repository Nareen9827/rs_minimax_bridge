frappe.ui.form.on("Sales Invoice", {
    refresh(frm) {
        if (frm.doc.minimax_sync_status === "Greška" && frm.doc.minimax_sync_error) {
            frm.dashboard.set_headline_alert(
                `<div class="text-danger"><b>Greška slanja u Minimax RS:</b> ${frappe.utils.escape_html(frm.doc.minimax_sync_error)}</div>`
            );
        } else if (frm.doc.minimax_invoice_id) {
            const parts = [`ID: ${frappe.utils.escape_html(frm.doc.minimax_invoice_id)}`];
            if (frm.doc.custom_minimax_doc_number) {
                parts.push(`Broj: <b>${frappe.utils.escape_html(frm.doc.custom_minimax_doc_number)}</b>`);
            }
            if (frm.doc.custom_minimax_doc_status) {
                parts.push(`Minimax: <b>${frappe.utils.escape_html(frm.doc.custom_minimax_doc_status)}</b>`);
            }
            if (frm.doc.custom_minimax_sef_status) {
                parts.push(`SEF: <b>${frappe.utils.escape_html(frm.doc.custom_minimax_sef_status)}</b>`);
            }
            if (frm.doc.custom_minimax_payment_status) {
                parts.push(`Plaćanje: ${frappe.utils.escape_html(frm.doc.custom_minimax_payment_status)}`);
            }
            frm.dashboard.set_headline_alert(
                `<div class="text-success"><b>Minimax RS:</b> ${parts.join(" | ")}</div>`
            );
        }

        if (frm.is_new() || frm.doc.docstatus === 2) {
            return;
        }

        const hasId = Boolean(frm.doc.minimax_invoice_id);
        const docStatus = frm.doc.custom_minimax_doc_status || "";
        const isDraftInMinimax = !docStatus || docStatus.includes("Nacrt") || docStatus.includes("Obrisano");
        const wfState = frm.doc.workflow_state || "";

        const runWithSave = (fn) => {
            if (frm.is_dirty()) {
                frm.save().then(fn);
            } else {
                fn();
            }
        };

        const applyWorkflowAction = (actionName) => {
            runWithSave(() => {
                frappe.xcall("frappe.model.workflow.apply_workflow", {
                    doc: frm.doc,
                    action: actionName,
                }).then(() => {
                    frappe.show_alert({
                        message: __("Status ažuriran i poslat u Minimax RS."),
                        indicator: "green",
                    });
                    frm.reload_doc();
                });
            });
        };

        // Единая точка отправки: синхронизирована с Workflow
        if (frm.doc.docstatus === 0 && isDraftInMinimax) {
            if (wfState === "Nacrt") {
                frm.add_custom_button(__("Pošalji računovođi (Minimax)"), () => {
                    applyWorkflowAction("Pošalji na proveru");
                }, __("Minimax RS"));
            } else if (wfState === "Odbijeno / Za izmenu" || wfState === "Neslaganje iznosa") {
                frm.add_custom_button(__("Ispravi i ponovo pošalji (Minimax)"), () => {
                    applyWorkflowAction("Ispravi i ponovo pošalji");
                }, __("Minimax RS"));
            } else {
                const label = hasId ? __("Ažuriraj nacrt u Minimax RS") : __("Pošalji u Minimax RS");
                frm.add_custom_button(label, () => {
                    runWithSave(() => {
                        frappe.call({
                            method: "rs_minimax_bridge.api.sync.push_sales_invoice",
                            args: { sinv_name: frm.doc.name, force_update: hasId ? 1 : 0 },
                            freeze: true,
                            freeze_message: hasId ? __("Ažuriranje nacrta u Minimax RS...") : __("Slanje računa u Minimax RS..."),
                            callback(r) {
                                if (r.message) {
                                    frappe.show_alert({
                                        message: __("Minimax status: {0} (ID: {1})", [r.message.status, r.message.minimax_invoice_id]),
                                        indicator: "green",
                                    });
                                    frm.reload_doc();
                                }
                            },
                            error() {
                                frm.reload_doc();
                            },
                        });
                    });
                }, __("Minimax RS"));
            }
        }

        if (hasId) {
            frm.add_custom_button(__("Osveži status i SEF iz Minimax"), () => {
                frappe.call({
                    method: "rs_minimax_bridge.api.sync.sync_sales_invoice_status",
                    args: { sinv_name: frm.doc.name },
                    freeze: true,
                    freeze_message: __("Preuzimanje statusa iz Minimax RS..."),
                    callback(r) {
                        if (r.message) {
                            frappe.show_alert({
                                message: __("Broj: {0} | Minimax: {1} | SEF: {2}", [
                                    r.message.doc_number || "-",
                                    r.message.doc_status || "-",
                                    r.message.sef_status || "-",
                                ]),
                                indicator: "green",
                            });
                            frm.reload_doc();
                        }
                    },
                });
            }, __("Minimax RS"));
        }
    },
});
