frappe.ui.form.on("Payment Entry", {
	refresh(frm) {
		if (
			frm.doc.docstatus !== 1
			|| frm.doc.payment_type !== "Receive"
			|| frm.doc.party_type !== "Customer"
		) {
			return;
		}

		const syncState = frm.doc.minimax_sync_state;
		const syncWarning = frm.doc.minimax_sync_warning;
		const isFailed = ["Sync Failed", "Retry Scheduled"].includes(syncState);
		if (
			[
				"Amount Mismatch",
				"Cancelled in ERPNext (Issued in Minimax)",
				"Draft Deleted in Minimax",
				"Sync Failed",
			].includes(syncState)
		) {
			frm.dashboard.set_headline_alert(__(syncWarning || syncState), "red");
		} else if (["Draft Modified in Minimax", "Retry Scheduled"].includes(syncState)) {
			const fallbackMsg =
				syncState === "Retry Scheduled"
					? "Minimax sync failed and a retry is scheduled."
					: "Draft was modified in Minimax. Review before issuing.";
			frm.dashboard.set_headline_alert(__(syncWarning || fallbackMsg), "orange");
		} else if (syncState === "Draft in Minimax" && frm.doc.minimax_id) {
			frm.dashboard.set_headline_alert(
				__("Minimax Advance Draft #{0} awaiting accountant review & issue.", [frm.doc.minimax_id]),
				"blue"
			);
		}

		const enqueueManual = () => {
			frappe.call({
				method: "rs_minimax_bridge_v2.services.outbound.enqueue_advance_payment_entry_manual",
				args: { payment_entry_name: frm.doc.name },
			}).then((r) => {
				if (r.message) {
					frm.reload_doc();
					frappe.show_alert({
						message: __("Queued in Minimax Outbox: {0}", [r.message.outbox_name]),
						indicator: "blue",
					});
				}
			});
		};

		if (frm.doc.minimax_id && frm.doc.minimax_status !== "DELETED") {
			if (frm.doc.minimax_status === "O") {
				frm.add_custom_button(__("Issue Draft in Minimax"), () => {
					frappe.confirm(
						__(
							"Issuing this Advance Invoice (AV-) in Minimax will assign an official number and "
							+ "automatically send an e-Racun to SEF if the customer is configured as Ponudnik. Continue?"
						),
						() => {
							frappe.call({
								method: "rs_minimax_bridge_v2.services.outbound.issue_minimax_draft_manual",
								args: {
									sales_invoice_name: frm.doc.name,
									reference_doctype: "Payment Entry",
								},
								freeze: true,
								freeze_message: __("Issuing Advance Invoice in Minimax..."),
							}).then((r) => {
								if (r.message) {
									frm.reload_doc();
									frappe.show_alert({
										message: __("Issued in Minimax: {0}", [
											r.message.minimax_display_number || r.message.status,
										]),
										indicator: "green",
									});
								}
							});
						}
					);
				}, __("Minimax"));
			}
			if (frm.doc.minimax_status === "I") {
				frm.add_custom_button(__("Attach Minimax PDF"), () => {
					frappe.call({
						method: "rs_minimax_bridge_v2.services.outbound.attach_minimax_pdf",
						args: {
							sales_invoice_name: frm.doc.name,
							reference_doctype: "Payment Entry",
						},
						freeze: true,
						freeze_message: __("Downloading PDF from Minimax..."),
					}).then((r) => {
						if (r.message) {
							frm.reload_doc();
							frappe.show_alert({
								message: __("Attached {0}", [r.message.file_name]),
								indicator: "green",
							});
						}
					});
				}, __("Minimax"));
			}
			frm.add_custom_button(__("Refresh Minimax Status"), () => {
				frappe.call({
					method: "rs_minimax_bridge_v2.services.outbound.refresh_invoice_status_from_minimax",
					args: {
						sales_invoice_name: frm.doc.name,
						reference_doctype: "Payment Entry",
					},
					freeze: true,
					freeze_message: __("Refreshing status from Minimax..."),
				}).then((r) => {
					if (r.message) {
						frm.reload_doc();
						frappe.show_alert({
							message: __("Minimax Advance status: {0}", [
								r.message.minimax_status || "-",
							]),
							indicator: "blue",
						});
					}
				});
			}, __("Minimax"));
			if (isFailed) {
				frm.add_custom_button(__("Retry Minimax Sync"), enqueueManual, __("Minimax"));
			}
		} else {
			const label = isFailed
				? __("Retry Minimax Sync")
				: (frm.doc.minimax_status === "DELETED"
					? __("Re-send Advance Invoice (AV-)")
					: __("Create Advance Invoice (AV-)"));
			frm.add_custom_button(label, enqueueManual, __("Minimax"));
		}
	},
});
