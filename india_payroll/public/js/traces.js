frappe.provide("india_payroll.tds");

// TRACES calls need a login with the deductor's password, which lasts up to 2 hours. When
// there is none, or the password was wrong, ask for it and repeat the call that needed it.
window.india_payroll.tds.with_traces_credentials = function (company, call) {
	return call().then((result) => {
		if (!result || !result.credentials_required) return result;

		return new Promise((resolve) => {
			ask_for_password(company, result.message, () =>
				resolve(window.india_payroll.tds.with_traces_credentials(company, call))
			);
		});
	});
};

function ask_for_password(company, message, logged_in) {
	frappe.prompt(
		[
			{
				fieldname: "password",
				fieldtype: "Password",
				label: __("TRACES Password"),
				reqd: 1,
				description: message,
			},
		],
		(values) =>
			frappe
				.call({
					method: "india_payroll.india_payroll.tds.challans.login_to_traces",
					args: { company, password: values.password },
					freeze: true,
					freeze_message: __("Logging in to TRACES..."),
				})
				.then((r) => {
					const result = r.message || {};
					if (result.credentials_required)
						ask_for_password(company, result.message, logged_in);
					else logged_in();
				}),
		__("TRACES Login"),
		__("Continue")
	);
}
