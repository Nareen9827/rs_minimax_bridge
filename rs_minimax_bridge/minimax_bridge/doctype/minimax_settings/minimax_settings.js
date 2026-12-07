frappe.ui.form.on("Minimax Settings", {
	refresh(frm) {
		frm.dashboard.clear_headline();

		const env = frm.doc.environment || "Test";
		const envColor = env === "Production" ? "red" : "orange";
		const twoSpeed = frm.doc.auto_issue_standard_rsd
			? __("Dvobrzinski rezim: AKTIVAN (tipski RSD -> Izdat + PDF, bez SEF)")
			: __("Samo nacrti (O)");

		frappe.call({
			method: "rs_minimax_bridge.api.client.get_api_quota_status",
			callback(r) {
				const q = r.message || { used: 0, limit: 1000, percent: 0 };
				const qColor = q.percent >= 80 ? "red" : envColor;
				frm.dashboard.set_headline_alert(
					`<b>${__("Okruzenje")}: ${frappe.utils.escape_html(env)}</b> | ` +
					`${twoSpeed} | ` +
					`<b>API Kvota (24h): ${q.used} / ${q.limit} (${q.percent}%)</b>`,
					qColor
				);
			},
		});

		frm.add_custom_button(__("Preuzmi PDV stope (Minimax)"), () => {
			frappe.call({
				method: "rs_minimax_bridge.api.master_data.get_minimax_vat_rates",
				freeze: true,
				callback(r) {
					const rows = r.message || [];
					const html = rows.length
						? `<table class="table table-bordered table-condensed">
							<thead><tr><th>VatRateId</th><th>Code</th><th>Percent</th><th>Name</th></tr></thead>
							<tbody>${rows.map(x => `<tr><td>${x.VatRateId}</td><td>${x.Code || ""}</td><td>${x.Percent}%</td><td>${frappe.utils.escape_html(x.Name || "")}</td></tr>`).join("")}</tbody>
						   </table>`
						: __("Nema podataka.");
					frappe.msgprint({ title: __("Minimax RS — PDV stope"), message: html });
				},
			});
		}, __("Minimax RS"));

		frm.add_custom_button(__("Obradi Sync Queue sada"), () => {
			frappe.call({
				method: "rs_minimax_bridge.api.outbox.run_sync_queue_now",
				freeze: true,
				callback(r) {
					frappe.msgprint(__("Rezultat obrade reda: {0}", [JSON.stringify(r.message)]));
				},
			});
		}, __("Minimax RS"));

		frm.add_custom_button(__("Pokreni Delta-polling sada"), () => {
			frappe.call({
				method: "rs_minimax_bridge.api.pull.poll_issued_invoices",
				freeze: true,
				callback(r) {
					frappe.msgprint(__("Delta-polling zavrsen: {0}", [JSON.stringify(r.message)]));
					frm.reload_doc();
				},
			});
		}, __("Minimax RS"));

		frm.add_custom_button(__("Preuzmi ulazne SEF racune (Draft)"), () => {
			frappe.call({
				method: "rs_minimax_bridge.api.inbound.poll_received_invoices",
				freeze: true,
				callback(r) {
					frappe.msgprint(__("Ulazni racuni: {0}", [JSON.stringify(r.message)]));
					frm.reload_doc();
				},
			});
		}, __("Minimax RS"));

		frm.add_custom_button(__("Mesecni zbirni nalog (Zarade/Amort.)"), () => {
			frappe.call({
				method: "rs_minimax_bridge.api.journals.pull_monthly_summary_journal",
				freeze: true,
				callback(r) {
					frappe.msgprint(__("Rezultat uvoza naloga: {0}", [JSON.stringify(r.message)]));
				},
			});
		}, __("Mesecno zatvaranje"));

		frm.add_custom_button(__("Proveri i pripremi COGS nalog (Dry-Run)"), () => {
			frappe.call({
				method: "rs_minimax_bridge.api.journals.push_monthly_cogs_journal",
				args: { dry_run: 1 },
				freeze: true,
				callback(r) {
					frappe.msgprint(__("COGS provera: {0}", [JSON.stringify(r.message)]));
				},
			});
		}, __("Mesecno zatvaranje"));

		frm.add_custom_button(__("Resetuj testne ID-jeve (Test -> Prod)"), () => {
			frappe.confirm(
				__("Ova akcija brise sva sacuvana minimax_*_id polja i Minimax Sync Queue zapise radi cistog prelaza na produkciju. Nastaviti?"),
				() => {
					frappe.call({
						method: "rs_minimax_bridge.api.client.reset_test_ids",
						args: { confirm: 1 },
						freeze: true,
						callback() {
							frappe.show_alert({ message: __("Testni Minimax ID-jevi su uspesno ocisceni."), indicator: "green" });
							frm.reload_doc();
						},
					});
				}
			);
		}, __("Administracija"));
	},
});
