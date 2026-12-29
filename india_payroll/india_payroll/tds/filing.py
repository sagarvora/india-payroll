"""Orchestration for the Form 138 filing pipeline (Form 24Q before TY 2026-27).

The first two steps are separate, user-triggered background jobs. Each submits an
async job to the TDS API and records it in the return's filing log. A scheduled poller
(`poll_open_jobs`) advances open jobs: on completion it stores the resulting file and
moves the return to the next status. After e-filing it also collects the token number and
the receipt, which the portal has only some minutes later.

    validate -> file on TRACES
    validate -> generate_fvu -> e_file

TRACES takes small returns as they are, without a CSI file or an FVU: see `traces_filing.py`.
Any other return is e-filed with an FVU.

Every step has the same contract: POST creates a job and returns signed upload URLs, the
payload is PUT to those URLs (which is what triggers processing), and GET reads the job
until it is `succeeded` or `failed`. E-filing also needs a password and a code from a
person while the job runs, so it is driven from the return: see `efile.py`. So is filing on
TRACES.
"""

import hashlib
import hmac
import io
import json
import re
import zipfile
from datetime import datetime
from urllib.parse import quote

import frappe
from frappe import _, _lt
from frappe.utils import (
	add_to_date,
	cint,
	convert_utc_to_system_timezone,
	flt,
	get_datetime,
	get_user_display_id,
	getdate,
	now_datetime,
	time_diff_in_seconds,
	today,
)
from frappe.utils.file_manager import save_file
from frappe.utils.password import get_encryption_key
from frappe.utils.scheduler import is_scheduler_inactive

from india_payroll import telemetry
from india_payroll.india_payroll.tds.api_client import TDSAPIError, TDSClient
from india_payroll.india_payroll.tds.statement import (
	build_statement,
	challan_payment_mismatches,
	missing_details,
)
from india_payroll.india_payroll.tds.validators import form_code, normalize_tax_year, uses_new_act

RECONCILIATION_TOLERANCE = 10.0  # rupees

# A job that never reaches a terminal status is failed rather than polled forever.
MAX_JOB_AGE_MINUTES = 180

# "waiting" means the FVU needs a newer version to read the CSI file. The API runs the
# job again by itself once it has that version, and gives up after 24 hours.
MAX_WAITING_MINUTES = 25 * 60

# "created" means the API is still waiting for the payload upload, which this
# integration performs immediately after creating the job. Staying there means the
# upload did not register.
MAX_CREATED_MINUTES = 20

STEP_SPECS = {
	"validate": {
		"label": "Validate",
		"in_progress": "Validating",
		"done": "Validated",
		"path": "defaults-check/jobs",
	},
	"generate_fvu": {
		"label": "Generate FVU",
		"in_progress": "Generating FVU",
		"done": "FVU Generated",
		"path": "fvu/jobs",
	},
	"e_file": {
		"label": "E-File",
		"in_progress": "Filing",
		"done": "Filed",
		"path": "efile/jobs",
	},
	"traces_file": {
		"label": "File on TRACES",
		"in_progress": "Filing on TRACES",
		"done": "Filed",
		"path": "filings/requests",
	},
}

# The steps that file the return. Only one of them may ever go through.
FILING_STEPS = ("e_file", "traces_file")

LABEL_TO_STEP = {spec["label"]: step for step, spec in STEP_SPECS.items()}
IN_PROGRESS_STATUSES = [spec["in_progress"] for spec in STEP_SPECS.values()]

SUCCEEDED = "succeeded"
FAILED = "failed"

# The portal did not answer the submit, so the statement may or may not be filed.
UNCONFIRMED = "unconfirmed"

# The e-filing portal took the statement, then refused its file. Nothing is filed.
REJECTED = "rejected"

# A request to TRACES in one of these has not been submitted.
NOT_SUBMITTED = ("preparing", "ready", "awaiting_code")

# `receipt_status` on the return. The API reads the token number and the receipt from the
# portal's list of filed forms, so they come after the filing itself.
RECEIPT_PENDING = "Pending"
RECEIPT_RECEIVED = "Received"
RECEIPT_UNAVAILABLE = "Unavailable"

# How long to go on asking when the API gives no answer. While it answers that the receipt
# is pending there is no limit here: it ends that by itself.
MAX_RECEIPT_AGE_HOURS = 24

# The receipt can come before the portal has checked the file. The API looks for the result
# for 15 minutes after the filing, or longer when several returns are filed in a row.
MAX_OUTCOME_MINUTES = 60

# The API's error code for a job it does not have.
JOB_UNKNOWN = "not_found"

# Local outcomes that close a filing-log row without the API reaching a verdict.
LOCAL_CLOSED_STATUSES = frozenset({"skipped", "abandoned", "timed_out", "cancelled", UNCONFIRMED, REJECTED})

TERMINAL_ACTION_STATUSES = LOCAL_CLOSED_STATUSES | {SUCCEEDED, FAILED}

# Set when the deductor deliberately bypasses the potential-notice check.
SKIPPED_STATUS = "Validation Skipped"

# Filing statuses from which the FVU can be generated. "TXT Generated" is from before the
# API made the TXT and the FVU in one job.
FVU_READY_STATUSES = ("Validated", SKIPPED_STATUS, "TXT Generated", "FVU Generated")


def unsupported_reason(doc) -> str | None:
	"""Why this return cannot be filed from here yet, or None."""
	if not uses_new_act(doc.financial_year):
		return _("Returns for periods before 1 April 2026 (Form 24Q) are not supported.")
	if doc.quarter == "Q4":
		return _("Q4 returns are not supported yet.")
	if doc.return_type == "Revised":
		return _("Revised returns are not supported yet.")
	return None


def check_supported(doc) -> None:
	if reason := unsupported_reason(doc):
		frappe.throw(
			_("{0} File this return outside India Payroll for now.").format(reason),
			title=_("Not Supported Yet"),
		)


# ------------------------------------------------------------------ enqueue
def enqueue_step(docname: str, step: str) -> str | None:
	"""Validate preconditions and enqueue a filing step. Returns the RQ job id, if available."""
	doc = frappe.get_doc("TDS Return", docname)
	doc.check_permission("write")
	check_supported(doc)
	_check_precondition(doc, step)

	# The filing pipeline is driven asynchronously: each step runs as a background job and the
	# scheduled poller (poll_open_jobs) advances it to the next status. If the scheduler is
	# inactive, the poller never runs and the return would stall mid-step — so bail out early
	# with a clear message instead of queueing a job that can't progress.
	if is_scheduler_inactive(verbose=False):
		frappe.msgprint(
			_("The background scheduler is disabled, so {0} cannot run. Enable it and try again.").format(
				STEP_SPECS[step]["label"]
			),
			title=_("Scheduler Disabled"),
			indicator="red",
		)
		return

	job = frappe.enqueue(
		run_step,
		queue="long",
		timeout=900,
		enqueue_after_commit=True,
		docname=docname,
		step=step,
	)
	telemetry.on_filing_step_started(doc, step)
	frappe.msgprint(
		_("{0} started in the background. The return status will update automatically.").format(
			STEP_SPECS[step]["label"]
		),
		alert=True,
	)
	# `enqueue_after_commit` defers the job until the transaction commits, so `enqueue` returns
	# None here — guard against dereferencing it (the id is not consumed by the caller anyway).
	return job.id if job else None


def _check_precondition(doc, step: str) -> None:
	# A previous step's job is still in flight (submitted, but the poller hasn't advanced it
	# yet). Block starting the next step with a message that points at the async wait, rather
	# than the misleading "generate <artifact> first" (the artifact only appears post-poll).
	if doc.filing_status in IN_PROGRESS_STATUSES:
		frappe.throw(
			_(
				"'{0}' is still in progress. It runs in the background and its status updates when "
				"the poller runs (every few minutes) — wait for it to finish before this step."
			).format(doc.filing_status)
		)

	if step == "validate":
		if not doc.deductees:
			frappe.throw(_("Add deductee rows (use 'Fetch from Payroll') before validating."))
		_check_deductee_pans(doc)
		_check_statement(doc)
		_check_reconciliation(doc)
	elif step == "generate_fvu":
		if not _is_validated(doc):
			frappe.throw(_("Validate the return (or explicitly skip validation) before generating the FVU."))
		_check_statement(doc)
		if not doc.csi_file and doc.total_tax_deposited:
			# The CSI download is OTP-verified, so it cannot be fetched from inside
			# the background job — it is obtained from the return beforehand.
			frappe.throw(
				_(
					"Attach the CSI file before generating the FVU. Use 'Fetch CSI' to download it "
					"with an OTP."
				)
			)
	elif step == "traces_file":
		if not _is_validated(doc):
			frappe.throw(_("Validate the return (or explicitly skip validation) before filing it."))
		_check_statement(doc)
	elif step == "e_file":
		if not doc.fvu_file:
			frappe.throw(_("Generate the FVU file before e-filing."))


def _is_validated(doc) -> bool:
	"""True when validation passed or was skipped, also if a later step failed or the portal rejected the return."""
	if doc.filing_status in FVU_READY_STATUSES:
		return True
	label = STEP_SPECS["validate"]["label"]
	rows = [row.status for row in doc.filing_actions if row.request_type == label]
	return doc.filing_status in ("Failed", "Rejected") and bool(rows) and rows[-1] in (SUCCEEDED, "skipped")


def skip_validation(docname: str, reason: str) -> None:
	"""Bypass the potential-notice check and move straight to generating the FVU.

	The deliberate, recorded escape hatch: it skips the advisory check only, never the
	local pre-flight gates, and every use is stamped into the filing log.
	"""
	doc = frappe.get_doc("TDS Return", docname)
	doc.check_permission("write")

	if doc.docstatus != 0:
		frappe.throw(_("This return has already been submitted."))
	check_supported(doc)

	reason = (reason or "").strip()
	if not reason:
		frappe.throw(_("Give a reason for skipping validation — it is recorded on the return."))

	validating = STEP_SPECS["validate"]["in_progress"]
	if doc.filing_status in IN_PROGRESS_STATUSES and doc.filing_status != validating:
		frappe.throw(
			_("'{0}' is still in progress. Wait for it to finish before skipping validation.").format(
				doc.filing_status
			)
		)

	# Skipping the API's check must not skip ours.
	_check_deductee_pans(doc)
	_check_reconciliation(doc)

	# Close any in-flight validate job so the poller stops chasing it.
	job = doc.get_open_job()
	if job and LABEL_TO_STEP.get(job["request_type"]) == "validate":
		_update_action(doc, job["row"], "abandoned")

	note = _("Validation skipped by {0}. Reason: {1}").format(get_user_display_id(), reason)
	doc.validation_issues = json.dumps([{"message": note}], indent=2)
	doc.add_action(STEP_SPECS["validate"]["label"], "skipped", message=note[:500], save=False)
	doc.set_status(SKIPPED_STATUS, save=False)
	doc.save(ignore_permissions=True)
	telemetry.on_validation_skipped(doc)


def _check_deductee_pans(doc) -> None:
	"""Reject malformed deductee PANs locally rather than in an FVU report."""
	from india_payroll.india_payroll.tds.validators import is_valid_deductee_pan

	bad = [
		_("Row {0}: {1} ({2})").format(row.idx, row.employee_name or row.employee, row.pan or _("blank"))
		for row in doc.deductees
		if not is_valid_deductee_pan(row.pan)
	]
	if bad:
		frappe.throw(
			_(
				"These deductees have an invalid PAN. Fix them, or set PANNOTAVBL if it is genuinely unavailable:"
			)
			+ "<br>"
			+ "<br>".join(bad)
		)


def _check_statement(doc) -> None:
	"""Everything the API or the FVU would refuse the statement for, before a job is spent on it."""
	if missing := missing_details(doc):
		frappe.throw(_("Form 138 needs these details:") + "<br>" + "<br>".join(missing))

	if problems := challan_payment_mismatches(doc):
		frappe.throw(
			_("The challans and the deduction rows do not reconcile:") + "<br>" + "<br>".join(problems)
		)
	build_statement(doc)


def _check_reconciliation(doc) -> None:
	from india_payroll.india_payroll.tds.csi import total_deposited

	deposited = total_deposited(doc.company, doc.financial_year, doc.quarter)
	deducted = sum(flt(d.tax_deducted) for d in doc.deductees)
	if deducted - deposited > RECONCILIATION_TOLERANCE:
		frappe.throw(
			_(
				"TDS deducted ({0}) exceeds TDS deposited via challans ({1}). "
				"Record the missing challan(s) before filing."
			).format(deducted, deposited)
		)


def run_step(docname: str, step: str) -> None:
	doc = frappe.get_doc("TDS Return", docname)
	client = TDSClient()
	label = STEP_SPECS[step]["label"]
	try:
		_submit_step(doc, client, step)
	except Exception as e:
		doc.reload()
		doc.add_action(label, "Failed", message=str(e)[:500], save=False)
		doc.set_status("Failed", save=False)
		doc.save(ignore_permissions=True)
		telemetry.on_filing_step_finished(doc, step, "failed")
		frappe.db.commit()  # nosemgrep: persist the Failed status before the re-raise, which the background job runner would otherwise roll back
		frappe.log_error(
			title=f"TDS {label} failed for {docname}",
			message=frappe.get_traceback(with_context=False),
		)
		raise


def statement_fields(doc) -> dict:
	"""The fields that name a statement in every job request."""
	return {
		"tan": doc.tan,
		"form": form_code(doc.form_type, doc.financial_year),
		"quarter": doc.quarter,
		"tax_year": normalize_tax_year(doc.financial_year),
	}


def idempotency_key(doc, step: str) -> str:
	"""A repeat of a create call whose answer was lost gets the same job, not a second one.

	Sites share an API key, and a key someone can work out would give them the job, so it
	is made with a secret of this site. `creation` tells apart returns that reused a name.
	"""
	label = STEP_SPECS[step]["label"]
	attempt = sum(action.request_type == label for action in doc.filing_actions) + 1
	message = f"{doc.name}:{doc.creation}:{step}:{attempt}"
	return hmac.new(get_encryption_key().encode(), message.encode(), hashlib.sha256).hexdigest()[:32]


def _request_body(doc, step: str) -> dict:
	from india_payroll.india_payroll.tds.data_assembly import get_quarter_date_range

	body = {**statement_fields(doc), "idempotency_key": idempotency_key(doc, step)}
	if step == "generate_fvu":
		body["filing_type"] = "regular"
	if step == "validate":
		# Interest is worked out up to today, which must not be before the quarter's end.
		quarter_end = get_quarter_date_range(doc.financial_year, doc.quarter)[1]
		if quarter_end > getdate(today()):
			body["as_of"] = str(quarter_end)
	return body


def _upload_payloads(doc, step: str) -> dict:
	"""{upload name: bytes} to PUT to the job's signed URLs.

	Built before the job is created so a payload error does not orphan a job.
	"""
	payloads = {"json": json.dumps(build_statement(doc, for_check=step == "validate")).encode()}
	if step == "generate_fvu" and doc.csi_file:
		payloads["csi"] = _read_attachment(doc.csi_file)
	return payloads


def _submit_step(doc, client: TDSClient, step: str) -> None:
	spec = STEP_SPECS[step]
	log = {"reference_doctype": doc.doctype, "reference_name": doc.name}
	payloads = _upload_payloads(doc, step)
	_attach(doc, "sheet_json_file", "statement.json", payloads["json"])

	job = client.request("POST", spec["path"], _request_body(doc, step), **log)
	urls = job.get("upload_urls") or {}
	if not payloads.keys() <= urls.keys():
		# Only a job that is past its upload has none: this is not the job just asked for.
		frappe.throw(
			_("The API answered with a job that takes no files. Run {0} again.").format(spec["label"])
		)
	for name, content in payloads.items():
		client.upload(urls[name], content, **log)

	doc.reload()
	if step == "generate_fvu":
		# Made from an older statement. If this job fails, they must not be there to file.
		doc.db_set({"txt_file": None, "fvu_file": None, "form_27a": None})
	start_job(doc, step, job)


def start_job(doc, step: str, job: dict) -> None:
	# Open whatever its status: a repeated create can answer with a job that has ended,
	# and only an open job is read and applied to the return.
	doc.add_action(STEP_SPECS[step]["label"], "created", job_id=job["job_id"], save=False)
	doc.set_status(STEP_SPECS[step]["in_progress"], save=False)
	doc.save(ignore_permissions=True)


def poll_open_jobs() -> None:
	"""Scheduled: advance every TDS Return that has an open job or waits for its receipt."""
	open_jobs = frappe.get_all(
		"TDS Return",
		filters={"docstatus": 0, "filing_status": ["in", IN_PROGRESS_STATUSES]},
		pluck="name",
	)
	awaiting_receipt = frappe.get_all(
		"TDS Return",
		filters={"docstatus": ["<", 2], "receipt_status": RECEIPT_PENDING},
		pluck="name",
	)
	awaiting_receipt += frappe.get_all(
		"TDS Return",
		filters={
			"docstatus": ["<", 2],
			"filing_status": "Filed",
			"receipt_status": RECEIPT_RECEIVED,
			"filing_date": [">", add_to_date(now_datetime(), minutes=-MAX_OUTCOME_MINUTES)],
		},
		pluck="name",
	)
	for poll, name in [(poll_return, n) for n in open_jobs] + [(poll_receipt, n) for n in awaiting_receipt]:
		try:
			poll(name)
			frappe.db.commit()  # nosemgrep: commit each return so one item's failure and rollback doesn't discard earlier iterations' progress
		except Exception:
			frappe.db.rollback()
			frappe.log_error(title=f"TDS poll failed for {name}")


def poll_return(docname: str) -> dict | None:
	"""Read the return's open job and apply its state. Returns the job, or None without one."""
	doc = frappe.get_doc("TDS Return", docname)
	job = _pollable_job(doc)
	if not job:
		return None

	step, client = job["step"], TDSClient()
	try:
		data = client.request(
			"GET",
			f"{STEP_SPECS[step]['path']}/{quote(job['job_id'], safe='')}",
			reference_doctype=doc.doctype,
			reference_name=doc.name,
		)
	except TDSAPIError as e:
		frappe.clear_last_message()
		if e.code != JOB_UNKNOWN:
			_give_up_if_old(doc, job, _("no answer"))
			return None
		# For example a job that was started before this site moved to this API.
		error = {"code": JOB_UNKNOWN, "message": _("The API has no record of job {0}.").format(job["job_id"])}
		data = {"job_id": job["job_id"], "status": FAILED, "error": error}
	return apply_job(docname, client, as_job(data))


def as_job(data: dict) -> dict:
	"""A filing request on TRACES reads like a job, but calls its ID `request_id`."""
	return data if "job_id" in data else {**data, "job_id": data["request_id"]}


def _pollable_job(doc) -> dict | None:
	# Filing log rows are not allow-on-submit, so advancing a job on a submitted return
	# would fail the save outright. A submitted return is done; leave it alone.
	if doc.docstatus != 0:
		return None
	job = doc.get_open_job()
	step = LABEL_TO_STEP.get(job["request_type"]) if job else None
	return {**job, "step": step} if step else None


def apply_job(docname: str, client: TDSClient, data: dict) -> dict:
	"""Bring the return in line with what the API says about its open job.

	The poller and the e-filing dialog can both get here with the same job, so the return
	is locked, and a job the other one has already closed is left alone.
	"""
	doc = frappe.get_doc("TDS Return", docname, for_update=True)
	job = _pollable_job(doc)
	if not job or job["job_id"] != data["job_id"]:
		return data

	status = data["status"]
	if status == FAILED:
		_fail(doc, client, job, data)
	elif status == SUCCEEDED:
		_succeed(doc, client, job, data)
	elif not _give_up_if_old(doc, job, status):
		_update_action(doc, job["row"], status, (data.get("error") or {}).get("message"))
		doc.save(ignore_permissions=True)
	return data


def _succeed(doc, client: TDSClient, job: dict, data: dict) -> None:
	step, spec = job["step"], STEP_SPECS[job["step"]]
	frappe.db.savepoint("tds_job_result")
	try:
		message = _HANDLE_RESULT[step](doc, client, data)
	except Exception as e:
		frappe.db.rollback(save_point="tds_job_result")
		doc.reload()
		if isinstance(e, TDSAPIError) and e.temporary:
			# The next read of the job gives a fresh download URL.
			_give_up_if_old(doc, job, _("result not downloaded"))
			return
		# Left open, the poller would retry and fail the same way every five minutes.
		frappe.log_error(title=f"TDS {spec['label']} result failed for {doc.name}")
		message = _("Job {0} finished, but its result could not be saved: {1}").format(
			job["job_id"], str(e)[:300]
		)
		_stop_unfinished_job(doc, job, FAILED, message, "failed")
		return

	_update_action(doc, job["row"], SUCCEEDED, message)
	doc.set_status(spec["done"], save=False)
	doc.save(ignore_permissions=True)
	telemetry.on_filing_step_finished(doc, step, "succeeded")
	if step in FILING_STEPS:
		apply_receipt(doc, client, data)


def _give_up_if_old(doc, job: dict, status: str) -> bool:
	"""Close a job that is clearly never going to finish."""
	age = _job_age_seconds(doc, job["row"]) or 0
	label = STEP_SPECS[job["step"]]["label"]

	if status == "created" and age > MAX_CREATED_MINUTES * 60:
		message = _(
			"Job {0} is still waiting for its files after {1} minutes, so the upload did not register. "
			"Check the PUT row in Integration Request for the storage response, then run {2} again."
		).format(job["job_id"], MAX_CREATED_MINUTES, label)
		_stop_job(doc, job, FAILED, message, "stalled")
		return True

	limit = MAX_WAITING_MINUTES if status == "waiting" else MAX_JOB_AGE_MINUTES
	if age > limit * 60:
		message = _("Job {0} did not complete within {1} minutes (last status: {2}).").format(
			job["job_id"], limit, status
		)
		if job["step"] == "traces_file" and status in NOT_SUBMITTED:
			_stop_job(doc, job, "timed_out", f"{message} {_('Nothing was filed.')}", "timed_out")
		else:
			_stop_unfinished_job(doc, job, "timed_out", message, "timed_out")
		return True
	return False


def _stop_unfinished_job(doc, job: dict, row_status: str, message: str, outcome: str) -> None:
	"""Close a job whose end is not known here. A filing may have gone through."""
	if job["step"] in FILING_STEPS:
		row_status = UNCONFIRMED
		advice = _("The return may be filed: check the filed forms on {0}.").format(portal_name(job["step"]))
	else:
		advice = _("Run {0} again.").format(STEP_SPECS[job["step"]]["label"])
	_stop_job(doc, job, row_status, f"{message} {advice}", outcome)


def portal_name(step: str) -> str:
	return _("TRACES") if step == "traces_file" else _("the e-filing portal")


def _stop_job(doc, job: dict, row_status: str, message: str, outcome: str) -> None:
	_update_action(doc, job["row"], row_status)
	doc.set_status("Failed", save=False)
	doc.add_action(STEP_SPECS[job["step"]]["label"], "Failed", message=message[:500], save=False)
	doc.save(ignore_permissions=True)
	telemetry.on_filing_step_finished(doc, job["step"], outcome)


def _job_age_seconds(doc, row_name: str) -> float | None:
	for action in doc.filing_actions:
		if action.name == row_name and action.creation_time:
			return time_diff_in_seconds(now_datetime(), get_datetime(action.creation_time))
	return None


def _update_action(doc, row_name: str, status: str, message: str | None = None) -> None:
	for action in doc.filing_actions:
		if action.name == row_name:
			action.status = status
			if message:
				action.message = message[:500]
			break


def _fail(doc, client: TDSClient, job: dict, data: dict) -> None:
	"""Record a failed job, attaching whatever report the API produced."""
	from india_payroll.india_payroll.tds.efile import close_cancelled_efile

	step, error = job["step"], data.get("error") or {}
	message = str(error.get("message") or _("Filing step failed."))
	if error.get("code") in (JOB_UNKNOWN, "submit_unconfirmed"):
		_stop_unfinished_job(doc, job, FAILED, message, "failed")
		return
	if error.get("code") == "cancelled":
		close_cancelled_efile(doc, job)
		return

	if url := data.get("output_url"):
		filename, content = _save_report(doc, client, url, f"{doc.name}-{step}-report")
		if problems := _report_problems(content):
			message = f"{message} {' '.join(problems)}"
			if step == "validate":
				doc.validation_issues = _issues(problems)
		if filename:
			# In front, so that a long list of problems cannot cut it off.
			message = _("See the attached report {0}. {1}").format(filename, message)

	if step == "traces_file" and (errors := data.get("errors")):
		problems = traces_problems(errors, json.loads(_read_attachment(doc.sheet_json_file)))
		doc.validation_issues = _issues(problems)
		message = f"{message} {' '.join(problems)}"

	_stop_job(doc, job, FAILED, message, "failed")


# ------------------------------------------------------------------ results
def _result_validate(doc, client: TDSClient, data: dict) -> None:
	"""Store the potential-notice report, and show what it found on the return."""
	content = client.fetch_file(data["output_url"])
	save_file(f"{doc.name}-potential-notices.json", content, doc.doctype, doc.name, is_private=1)
	statement = json.loads(_read_attachment(doc.sheet_json_file))
	doc.validation_issues = _issues(
		notice_messages(json.loads(content), statement) or [_("No potential notices found.")]
	)


NOTICE_KINDS = {
	"late_payment": _lt("Interest: tax was deposited late"),
	"late_deduction": _lt("Interest: tax was deducted late"),
	"rate": _lt("Tax was deducted at a lower rate"),
	"pan_higher_rate": _lt("The PAN is not operative, so a higher rate applies"),
	"deducted_not_deposited": _lt("Tax was deducted but not deposited"),
	"insufficient_balance": _lt("The challan has too little balance"),
	"short_payment_interest": _lt("Interest on tax that was not deposited"),
	"short_deduction_interest": _lt("Interest on tax that was not deducted"),
	"late_filing_fee": _lt("Late filing fee"),
}
ENTRY_PATH = re.compile(r"challans\[(\d+)\](?:\.entries\[(\d+)\])?")


def notice_messages(report: dict, statement: dict) -> list[str]:
	"""One line for each notice, naming the employee or challan its path points at."""
	messages = []
	for line in report.get("lines") or []:
		text = f"{NOTICE_KINDS.get(line['kind'], line['kind'])}: {flt(line['amount'], 2)}"
		messages.append(_with_place(text, line.get("path"), statement))
	if messages:
		total = (report.get("summary") or {}).get("total")
		messages.insert(0, _("Potential notices add up to {0} after rounding.").format(total))
	return messages


def traces_problems(errors: list[dict], statement: dict) -> list[str]:
	"""One line for each error that TRACES's check found, naming the employee or challan."""
	return [_with_place(str(error["message"]), error.get("path"), statement) for error in errors]


def _with_place(text: str, path: str | None, statement: dict) -> str:
	if not (match := ENTRY_PATH.search(path or "")):
		return text
	challan = statement["challans"][int(match[1])]
	text += " " + _("(challan {0})").format(challan.get("challan_serial_number") or _("nil"))
	if match[2]:
		entry = challan["entries"][int(match[2])]
		text = f"{entry.get('name')}, {entry.get('date_of_payment')}: {text}"
	return text


def _result_fvu(doc, client: TDSClient, data: dict) -> None:
	"""The result is a zip of the TXT, the FVU, Form 27A and the FVU's own reports.

	The zip is stored verbatim; the TXT and Form 27A are also extracted so they can be
	previewed and printed on their own.
	"""
	content = client.fetch_file(data["output_url"])
	_attach(doc, "fvu_file", f"{doc.name}-fvu.zip", content)

	if txt := _extract_from_zip(content, ".txt"):
		_attach(doc, "txt_file", f"{doc.name}.txt", txt)

	form_27a = _extract_from_zip(content, ".pdf")
	if form_27a:
		_attach(doc, "form_27a", f"{doc.name}-27A.pdf", form_27a)


def _result_efile(doc, client: TDSClient, data: dict) -> str | None:
	"""The return is filed. Its token number and receipt are read separately: see `apply_receipt`."""
	doc.filing_date = system_datetime(data["filed_at"])
	doc.receipt_status = RECEIPT_PENDING
	if number := data.get("acknowledgement_number"):
		# The portal's own number, which also has 15 digits. It is not the token number.
		return _("Filed. The portal's acknowledgement number is {0}.").format(number)


def _result_traces(doc, client: TDSClient, data: dict) -> str | None:
	"""Filed, and TRACES gives the token number at once. Only the receipt comes later."""
	doc.filing_date = system_datetime(data["filed_at"])
	doc.receipt_status = RECEIPT_PENDING
	if number := data.get("acknowledgement_number"):
		return _("Filed. TRACES's acknowledgement number is {0}.").format(number)


# ------------------------------------------------------------------ receipt
def poll_receipt(docname: str) -> None:
	"""Ask what the portal made of a filed return, which may be submitted by now."""
	doc = frappe.get_doc("TDS Return", docname)
	if not awaits_portal(doc):
		return

	step, job_id = filed_job(doc)
	if not job_id:
		doc.db_set("receipt_status", RECEIPT_UNAVAILABLE)
		return

	try:
		client = TDSClient()
		data = client.request(
			"GET",
			f"{STEP_SPECS[step]['path']}/{quote(job_id, safe='')}",
			reference_doctype=doc.doctype,
			reference_name=doc.name,
		)
	except frappe.ValidationError as e:
		frappe.clear_last_message()
		if doc.receipt_status != RECEIPT_PENDING:
			return
		waited = time_diff_in_seconds(now_datetime(), get_datetime(doc.filing_date))
		if getattr(e, "code", None) == JOB_UNKNOWN or waited > MAX_RECEIPT_AGE_HOURS * 3600:
			doc.db_set("receipt_status", RECEIPT_UNAVAILABLE)
		return

	apply_receipt(frappe.get_doc("TDS Return", docname, for_update=True), client, data)


def apply_receipt(doc, client: TDSClient, data: dict) -> None:
	"""Save what the portal has given so far. Uses db_set: these fields are read-only after submit."""
	if not awaits_portal(doc):
		return

	if data.get("filing_status") == REJECTED:
		_reject_filing(doc, data.get("rejection_reason"))
		return
	if data.get("filing_status") == "accepted":
		doc.set_status("Accepted", save=False)
	if doc.receipt_status != RECEIPT_PENDING:
		return

	# First, so that a receipt that fails to download cannot lose it.
	if (token_number := data.get("token_number")) and not doc.token_number:
		doc.db_set("token_number", token_number)

	if data.get("receipt_status") == "pending":
		return
	if not doc.receipt_file and (url := data.get("receipt_url")):
		try:
			_attach_receipt(doc, client.fetch_file(url))
		except Exception as e:
			frappe.clear_last_message()
			if isinstance(e, TDSAPIError) and e.temporary:
				# The next read of the job gives a fresh download URL.
				return
			frappe.log_error(title=f"TDS receipt could not be saved for {doc.name}")
	doc.db_set("receipt_status", RECEIPT_RECEIVED if doc.receipt_file else RECEIPT_UNAVAILABLE)


def awaits_portal(doc) -> bool:
	"""True while the receipt, or the portal's check of an e-filed return, is still to come."""
	if doc.receipt_status == RECEIPT_PENDING:
		return True
	return (
		doc.filing_status == "Filed"
		and doc.receipt_status == RECEIPT_RECEIVED
		and filed_job(doc)[0] == "e_file"
		and time_diff_in_seconds(now_datetime(), get_datetime(doc.filing_date)) < MAX_OUTCOME_MINUTES * 60
	)


def _reject_filing(doc, reason: str | None) -> None:
	"""Nothing is filed after all, so the return can be corrected and filed again."""
	message = _("The e-filing portal rejected this return. Its reason: {0}").format(
		reason or _("none was given")
	)
	job_id = filed_job(doc)[1]
	for row in doc.filing_actions:
		if row.job_id == job_id:
			row.db_set({"status": REJECTED, "message": message[:500]})

	# The next filing gets its own. The rejected one's receipt stays in the attachments.
	doc.db_set(
		{
			"filing_status": "Rejected",
			"filing_date": None,
			"token_number": None,
			"receipt_status": "",
			"receipt_file": None,
			"validation_issues": _issues([message]),
		}
	)
	telemetry.on_filing_step_finished(doc, "e_file", REJECTED)


def _attach_receipt(doc, content: bytes) -> None:
	frappe.db.savepoint("tds_receipt")
	try:
		_attach(doc, "receipt_file", f"{doc.name}-receipt.pdf", content)
	except Exception:
		frappe.db.rollback(save_point="tds_receipt")
		doc.receipt_file = None
		raise


def filed_job(doc) -> tuple[str | None, str | None]:
	"""The step and the ID of the job that filed the return."""
	return next(
		(
			(LABEL_TO_STEP[row.request_type], row.job_id)
			for row in reversed(doc.filing_actions)
			if LABEL_TO_STEP.get(row.request_type) in FILING_STEPS and row.status == SUCCEEDED and row.job_id
		),
		(None, None),
	)


def unconfirmed_step(doc) -> str | None:
	"""The step whose last attempt may have filed the return without anyone knowing, or None.

	Other steps, such as a new FVU, do not settle it: only a person or a new attempt does.
	"""
	if doc.filing_status in ("Filed", "Accepted"):
		return None
	row = next(
		(
			row
			for row in reversed(doc.filing_actions)
			if LABEL_TO_STEP.get(row.request_type) in FILING_STEPS and row.job_id
		),
		None,
	)
	return LABEL_TO_STEP[row.request_type] if row and row.status == UNCONFIRMED else None


def refuse_second_filing(doc, confirmed_not_filed: bool | int | str) -> None:
	"""Whichever way the last attempt went, a return is filed again only when a person has looked."""
	if (step := unconfirmed_step(doc)) and not cint(confirmed_not_filed):
		frappe.throw(
			_(
				"The last attempt may have filed this return. Check the filed forms on {0}, and file "
				"again only if it is not there."
			).format(portal_name(step))
		)


def system_datetime(value: str):
	"""The API's UTC time on this site's clock, without a zone, as Datetime fields store it."""
	return convert_utc_to_system_timezone(datetime.fromisoformat(value)).replace(tzinfo=None)


_HANDLE_RESULT = {
	"validate": _result_validate,
	"generate_fvu": _result_fvu,
	"e_file": _result_efile,
	"traces_file": _result_traces,
}


def _save_report(doc, client: TDSClient, url: str, stem: str) -> tuple[str | None, bytes | None]:
	"""Download a failed job's report and attach it to the return.

	Never raises: a report is diagnostic, and losing it must not mask the result.
	"""
	try:
		content = client.fetch_file(url)
	except Exception:
		frappe.log_error(title=f"TDS report download failed for {doc.name}")
		return None, None

	filename = f"{stem}{_extension_for(url)}"
	try:
		save_file(filename, content, doc.doctype, doc.name, is_private=1)
	except Exception:
		frappe.log_error(title=f"TDS report attach failed for {doc.name}")
		return None, content
	return filename, content


def _report_problems(content: bytes | None) -> list[str]:
	"""The messages in errors.json, which is the report itself or is inside the FVU's zip."""
	content = _extract_from_zip(content or b"", "errors.json") or content
	try:
		rows = json.loads(content or b"")
	except ValueError:
		return []
	# `path` says where in the statement JSON; `field` is the FVU's name for the column.
	return [
		" ".join(str(row[key]) for key in ("code", "path", "field", "message") if row.get(key))
		for row in rows
	]


def _extension_for(url: str) -> str:
	path = url.split("?")[0].rsplit("/", 1)[-1]
	if "." in path:
		return "." + path.rsplit(".", 1)[-1]
	return ".dat"


def _issues(messages: list[str]) -> str:
	"""The list of {message} the form renders."""
	return json.dumps([{"message": message} for message in messages], indent=2)


def _extract_from_zip(content: bytes, suffix: str) -> bytes | None:
	try:
		with zipfile.ZipFile(io.BytesIO(content)) as zf:
			name = next((n for n in zf.namelist() if n.lower().endswith(suffix)), None)
			return zf.read(name) if name else None
	except zipfile.BadZipFile:
		return None


def _attach(doc, fieldname: str, filename: str, content: bytes) -> None:
	saved = save_file(filename, content, doc.doctype, doc.name, is_private=1)
	doc.db_set(fieldname, saved.file_url)


def _read_attachment(file_url: str) -> bytes:
	file_doc = frappe.get_doc("File", {"file_url": file_url})
	content = file_doc.get_content()
	# get_content() returns str for text files (e.g. the pipe-delimited TDS .txt); callers
	# (the upload, zip inspection) need bytes.
	return content.encode() if isinstance(content, str) else content
