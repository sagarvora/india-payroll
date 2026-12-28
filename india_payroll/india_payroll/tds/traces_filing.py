"""Filing a return on TRACES, from the statement itself.

There is no CSI file, no FVU and no e-filing password: TRACES checks the statement and
matches it with the challans it has. It takes at most 200 deduction rows. The TAN's
authorised person confirms the filing with an Aadhaar OTP, so the form's dialog drives
these calls, with the TRACES session that checking challans uses too:

    POST /filings/requests              -> preparing, then ready
    POST /filings/requests/{id}/otp     -> awaiting_code, OTP sent
    POST /filings/requests/{id}/verify  -> succeeded, filed

If TRACES does not answer the submit, the request is `verifying` until the API sees on
TRACES whether the statement was filed. It never submits twice.

The OTP is only ever passed on: not stored, queued or logged.
"""

import json

import frappe
from frappe import _
from frappe.utils import cint, flt

from india_payroll import telemetry
from india_payroll.india_payroll.doctype.tds_challan.tds_challan import get_challans_for_period
from india_payroll.india_payroll.tds.api_client import TDSAPIError, TDSClient
from india_payroll.india_payroll.tds.challans import TracesCredentialsRequired, traces_request
from india_payroll.india_payroll.tds.efile import _get_return
from india_payroll.india_payroll.tds.filing import (
	NOT_SUBMITTED,
	SKIPPED_STATUS,
	STEP_SPECS,
	_attach,
	_check_precondition,
	_update_action,
	apply_job,
	as_job,
	check_supported,
	poll_return,
	refuse_second_filing,
	start_job,
	statement_fields,
)
from india_payroll.india_payroll.tds.statement import build_statement

STEP = "traces_file"
SPEC = STEP_SPECS[STEP]
MAX_ENTRIES = 200

# After a submit that TRACES did not answer, the API only looks, whatever the OTP is.
LOOK_UP_OTP = "000000"

# The parts of a request the dialog shows.
VIEW_FIELDS = (
	"status",
	"totals",
	"acknowledgement_number",
	"token_number",
	"receipt_status",
	"error",
)


def blocked_reason(doc) -> str | None:
	"""Why TRACES does not take this return, so that it needs an FVU and an e-filing, or None."""
	if len(doc.deductees) > MAX_ENTRIES:
		return _("It has {0} deduction rows, and TRACES takes at most {1}.").format(
			len(doc.deductees), MAX_ENTRIES
		)
	used = {row.challan for row in doc.deductees if row.challan}
	challans = get_challans_for_period(doc.company, doc.financial_year, doc.quarter) if used else []
	if any(challan.name in used and not flt(challan.deposit_amount) for challan in challans):
		return _("It has deductions on a nil challan, which TRACES does not take.")
	return None


def build_traces_statement(doc) -> dict:
	"""The statement without the challans it does not use: TRACES may have no unused amount on them."""
	statement = build_statement(doc)
	statement["challans"] = [
		challan
		for challan in statement["challans"]
		if challan["entries"] or any(challan[key] for key in ("interest", "fee", "others"))
	]
	return statement


@frappe.whitelist(methods=["POST"])
def start(return_name: str, confirmed_not_filed: bool | int | str = False) -> dict:
	"""Put the return on TRACES as the quarter's draft, and have TRACES check it."""
	doc = _get_return(return_name)
	check_supported(doc)
	if reason := blocked_reason(doc):
		frappe.throw(_("{0} Generate the FVU and e-file this return.").format(reason))
	_check_precondition(doc, STEP)
	refuse_second_filing(doc, confirmed_not_filed)

	statement = build_traces_statement(doc)
	fields = statement_fields(doc)
	del fields["tan"]  # the session has it
	client, log = TDSClient(), {"reference_doctype": doc.doctype, "reference_name": doc.name}
	try:
		request = traces_request(client, doc.tan, SPEC["path"], {**fields, "statement": statement}, **log)
	except TracesCredentialsRequired as e:
		return _credentials_required(e)

	# An error that TRACES finds names its place in this.
	_attach(doc, "sheet_json_file", "statement.json", json.dumps(statement).encode())
	doc.reload()
	job = as_job(request)
	start_job(doc, STEP, job)
	telemetry.on_filing_step_started(doc, STEP)
	return _view(apply_job(doc.name, client, job))


@frappe.whitelist(methods=["POST"])
def get_status(return_name: str) -> dict:
	doc = _get_return(return_name)
	if job := poll_return(doc.name):
		return _view(job)
	# The API gave no answer this time, or the scheduled poll has just closed the request.
	return {"status": "unknown" if _find_open_request(doc) else "closed"}


@frappe.whitelist(methods=["POST"])
def send_otp(return_name: str, consent: bool | int | str = False) -> dict:
	"""Have TRACES send an Aadhaar OTP to the authorised person. Again, to resend it."""
	if not cint(consent):
		frappe.throw(_("The authorised person has to agree before an OTP can be sent."))
	doc, client = _get_return(return_name), TDSClient()
	try:
		request = _call(doc, client, "/otp", {"consent": True})
	except TracesCredentialsRequired as e:
		return _credentials_required(e)
	return _view(apply_job(doc.name, client, request))


@frappe.whitelist(methods=["POST"])
def verify(return_name: str, otp: str) -> dict:
	"""Submit the statement with the OTP. This is what files the return."""
	frappe.form_dict.pop("otp", None)  # an Error Log entry shows the request's values
	doc, client = _get_return(return_name), TDSClient()
	if job := _find_open_request(doc):
		# So that nobody can cancel the filing here while TRACES is at it. Committed before the
		# call, because other requests have to see it before the return is submitted.
		_update_action(doc, job["row"], "verifying")
		doc.save(ignore_permissions=True)
		frappe.db.commit()  # nosemgrep
	try:
		request = _call(doc, client, "/verify", {"otp": otp.strip()})
	except TracesCredentialsRequired as e:
		return _credentials_required(e)
	except TDSAPIError as e:
		if e.status == 429 or not (e.temporary or e.status == 409):
			raise
		# It may have been submitted all the same. Read the request, and never send the OTP again.
		frappe.clear_last_message()
		return {**get_status(return_name), "message": str(e)}
	return _view(apply_job(doc.name, client, request))


@frappe.whitelist(methods=["POST"])
def look_up(return_name: str) -> dict:
	"""See on TRACES whether a submit without an answer filed the return. Needs an open login."""
	doc, client = _get_return(return_name), TDSClient()
	if (status := get_status(return_name))["status"] != "verifying":
		return status
	try:
		request = _call(doc, client, "/verify", {"otp": LOOK_UP_OTP})
	except TracesCredentialsRequired as e:
		return _credentials_required(e)
	return _view(apply_job(doc.name, client, request))


@frappe.whitelist(methods=["POST"])
def cancel(return_name: str) -> dict:
	"""Stop before the OTP. The draft stays on TRACES, where the next request replaces it."""
	is_verifying = _is_verifying(_get_return(return_name))
	status = get_status(return_name)
	if is_verifying or status["status"] not in NOT_SUBMITTED:
		return status

	doc = frappe.get_doc("TDS Return", return_name, for_update=True)
	job = _find_open_request(doc)
	if not job or _is_verifying(doc):
		return get_status(return_name)
	_update_action(doc, job["row"], "cancelled")
	doc.set_status(_status_before_filing(doc), save=False)
	doc.save(ignore_permissions=True)
	return {"status": "closed"}


# ----------------------------------------------------------------- helpers
def _find_open_request(doc) -> dict | None:
	job = doc.get_open_job()
	return job if job and job["request_type"] == SPEC["label"] else None


def _is_verifying(doc) -> bool:
	job = _find_open_request(doc)
	return bool(job) and any(
		row.name == job["row"] and row.status == "verifying" for row in doc.filing_actions
	)


def _status_before_filing(doc) -> str:
	if doc.fvu_file:
		return STEP_SPECS["generate_fvu"]["done"]
	label = STEP_SPECS["validate"]["label"]
	last = [row.status for row in doc.filing_actions if row.request_type == label][-1:]
	return SKIPPED_STATUS if last == ["skipped"] else STEP_SPECS["validate"]["done"]


def _call(doc, client: TDSClient, action: str, body: dict) -> dict:
	job = _find_open_request(doc)
	if not job:
		frappe.throw(_("No filing on TRACES is in progress for this return."))
	return as_job(
		traces_request(
			client,
			doc.tan,
			f"{SPEC['path']}/{job['job_id']}{action}",
			body,
			reference_doctype=doc.doctype,
			reference_name=doc.name,
		)
	)


def _credentials_required(error: TracesCredentialsRequired) -> dict:
	return {"credentials_required": True, "message": str(error)}


def _view(request: dict) -> dict:
	return {key: request[key] for key in VIEW_FIELDS if request.get(key) is not None}
