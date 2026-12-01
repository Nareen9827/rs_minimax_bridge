(function () {
    const RS_CHART_NAME = "Serbia - Kontni okvir RS";

    function inject_serbian_coa(frm) {
        if (!frm || !frm.is_new()) return;
        if ((frm.doc.country || "").trim().toLowerCase() !== "serbia") return;

        if (!frm.doc.create_chart_of_accounts_based_on) {
            frm.set_value("create_chart_of_accounts_based_on", "Standard Template");
        }

        frappe.call({
            method: "rs_minimax_bridge.localization.coa.get_charts_for_country",
            args: { country: frm.doc.country, with_standard: 1 },
            callback(r) {
                let opts = Array.isArray(r.message) ? r.message.slice() : [];
                if (!opts.includes(RS_CHART_NAME)) {
                    opts.unshift(RS_CHART_NAME);
                }
                frm.set_df_property("chart_of_accounts", "options", [""].concat(opts).join("\n"));
                if (!frm.doc.chart_of_accounts || frm.doc.chart_of_accounts === "Standard") {
                    frm.set_value("chart_of_accounts", RS_CHART_NAME);
                }
                frm.refresh_field("chart_of_accounts");
            },
        });
    }

    frappe.ui.form.on("Company", {
        refresh(frm) {
            setTimeout(() => inject_serbian_coa(frm), 400);
        },
        country(frm) {
            setTimeout(() => inject_serbian_coa(frm), 400);
        },
        create_chart_of_accounts_based_on(frm) {
            setTimeout(() => inject_serbian_coa(frm), 200);
        },
    });
})();
