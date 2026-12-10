frappe.ui.form.on("Minimax Settings", {
	refresh(frm) {
		if (frm.is_new()) {
			return;
		}
		frm.add_custom_button(__("Test Connection"), () => {
			frm.call("test_connection").then((r) => {
				if (r.message) {
					frm.reload_doc();
					frappe.msgprint({
						title: __("Minimax Connection OK"),
						indicator: "green",
						message: __("Connected to organisation {0} ({1}). Quota 24h: {2}/{3}", [
							r.message.organisation_id,
							r.message.organisation_name || "-",
							r.message.quota_last_24h,
							r.message.daily_quota,
						]),
					});
				}
			});
		}, __("Minimax Actions"));

		frm.add_custom_button(__("Fetch Catalogs & Defaults"), () => {
			frm.call("sync_reference_data").then((r) => {
				if (r.message) {
					frm.reload_doc();
					frappe.show_alert({
						message: __("Minimax reference catalogs updated ({0} VAT rates, {1} templates).", [
							r.message.vat_rates_count,
							r.message.templates_count,
						]),
						indicator: "green",
					});
				}
			});
		}, __("Minimax Actions"));

		frm.add_custom_button(__("Sync Payment Statuses"), () => {
			frm.call("sync_statuses_now").then((r) => {
				if (r.message) {
					frappe.show_alert({
						message: __("Checked {0} issued invoices, updated {1}.", [
							r.message.checked,
							r.message.updated,
						]),
						indicator: "blue",
					});
				}
			});
		}, __("Minimax Actions"));

		frm.add_custom_button(__("Import Received Invoices"), () => {
			frm.call("import_received_now").then((r) => {
				if (r.message) {
					frappe.show_alert({
						message: __("Created {0} Draft Purchase Invoices, updated {1}.", [
							r.message.created,
							r.message.updated,
						]),
						indicator: "green",
					});
				}
			});
		}, __("Minimax Actions"));

		frm.add_custom_button(__("Sync Items from Minimax"), () => {
			frm.call("sync_items_now").then((r) => {
				if (r.message) {
					frappe.show_alert({
						message: __("Minimax Items synced: {0} created, {1} updated, {2} skipped.", [
							r.message.created,
							r.message.updated,
							r.message.skipped,
						]),
						indicator: "green",
					});
				}
			});
		}, __("Minimax Actions"));
	},
});
