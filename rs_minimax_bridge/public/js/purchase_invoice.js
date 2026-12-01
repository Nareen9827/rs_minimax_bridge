frappe.ui.form.on("Purchase Invoice", {
    refresh(frm) {
        if (frm.doc.docstatus === 1 && frm.doc.custom_jci_number && (frm.doc.custom_jci_duty_rsd > 0 || frm.doc.custom_jci_vat_rsd > 0)) {
            frm.add_custom_button(__("Proknjiži JCI (Carina i uvozni PDV)"), () => {
                frappe.call({
                    method: "rs_minimax_bridge.localization.jci.register_jci_declaration",
                    args: {
                        company: frm.doc.company,
                        jci_number: frm.doc.custom_jci_number,
                        posting_date: frm.doc.posting_date,
                        customs_duty_rsd: frm.doc.custom_jci_duty_rsd || 0,
                        import_vat_rsd: frm.doc.custom_jci_vat_rsd || 0,
                        purchase_invoice: frm.doc.name,
                    },
                    freeze: true,
                    callback(r) {
                        if (r.message) {
                            frappe.msgprint(__("JCI dokumenti kreirani: {0}", [JSON.stringify(r.message)]));
                        }
                    },
                });
            }, __("Carina / JCI"));
        }
    },
});
