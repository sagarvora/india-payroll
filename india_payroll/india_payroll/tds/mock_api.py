"""Canned TDS API answers for offline mode (site config `tds_api_mock`).

Every job succeeds and every code is accepted, so the whole flow from the defaults
check to e-filing can be shown without an API key, a mobile or a portal login.
"""

import io
import json
import zipfile

import frappe
from frappe.utils import flt, getdate

MOCK_SCHEME = "mock://"
MOCK_TOKEN_NUMBER = "000000000000001"
MOCK_ACKNOWLEDGEMENT_NUMBER = "000000000000002"

UPLOADS = {"defaults-check": ("json",), "fvu": ("json", "txt", "csi")}
METHODS = ["aadhaar_otp", "bank_evc"]


def mock_response(method: str, path: str, body: dict) -> dict:
	kind, *rest = path.split("/")
	if kind == "csi":
		if rest[-1] == "verify":
			return {"status": "succeeded", "output_url": f"{MOCK_SCHEME}{rest[1]}.csi"}
		# The CSI names its TAN, and the download has only the request's id to go by.
		return {"request_id": f"MOCK-csi-{body['tan']}", "status": "otp_sent", "attempts_left": 5}
	if kind == "traces":
		return {
			"session_id": f"MOCK-traces-{body['tan']}",
			"status": "ready",
		}  # challan calls name only the session
	if kind == "challans":
		return _challans(rest[0], body)
	if kind == "efile":
		return _efile(method, rest, body)
	if kind == "filings":
		return _filing(rest, body)

	if method == "POST":
		return {
			"job_id": f"MOCK-{kind}",
			"status": "created",
			"upload_urls": {name: f"{MOCK_SCHEME}upload/{name}" for name in UPLOADS[kind]},
		}
	return {"job_id": rest[1], "status": "succeeded", "output_url": f"{MOCK_SCHEME}{kind}"}


def _efile(method: str, rest: list, body: dict) -> dict:
	# One job for each statement: there is nothing here to remember it by.
	job_id = rest[1] if len(rest) > 1 else f"MOCK-efile-{body['tan']}-{body['quarter']}"
	action = rest[2] if len(rest) > 2 else None
	job = {"job_id": job_id, "status": "ready", "available_methods": METHODS}
	filed = {
		"job_id": job_id,
		"status": "succeeded",
		"acknowledgement_number": MOCK_ACKNOWLEDGEMENT_NUMBER,
		"filed_at": "2026-10-31T10:00:00Z",
	}
	if method == "DELETE":
		return {**job, "status": "failed", "error": {"code": "cancelled", "message": "Cancelled."}}
	if action == "verification":
		return {
			**job,
			"status": "awaiting_code",
			"method": body["method"],
			"code_sent": True,
			"attempts_left": 5,
		}
	if action == "verify":
		return {**filed, "filing_status": "acknowledged", "receipt_status": "pending"}
	if frappe.db.exists("TDS Return Action", {"job_id": job_id, "status": "succeeded"}):
		return {
			**filed,
			"filing_status": "accepted",
			"token_number": MOCK_TOKEN_NUMBER,
			"receipt_status": "ready",
			"receipt_url": f"{MOCK_SCHEME}receipt",
		}
	return job


def _filing(rest: list, body: dict) -> dict:
	"""A filing on TRACES. TRACES's check passes at once."""
	request_id = rest[1] if len(rest) > 1 else f"{body['session_id']}-{body['quarter']}"
	action = rest[2] if len(rest) > 2 else None
	request = {"request_id": request_id, "status": "ready"}
	filed = {
		"request_id": request_id,
		"status": "succeeded",
		"token_number": MOCK_TOKEN_NUMBER,
		"acknowledgement_number": MOCK_ACKNOWLEDGEMENT_NUMBER,
		"filed_at": "2026-10-31T10:00:00Z",
	}
	if not action and body:
		entries = [entry for challan in body["statement"]["challans"] for entry in challan["entries"]]
		totals = {key: sum(entry[key] for entry in entries) for key in ("tax_deducted", "tax_deposited")}
		counts = {"entries": len(entries), "challans": len(body["statement"]["challans"])}
		return {**request, "totals": counts | totals}
	if action == "otp":
		return {**request, "status": "awaiting_code"}
	if action == "verify":
		return {**filed, "receipt_status": "pending"}
	if frappe.db.exists("TDS Return Action", {"job_id": request_id, "status": "succeeded"}):
		return {**filed, "receipt_status": "ready", "receipt_url": f"{MOCK_SCHEME}receipt"}
	return request


def _challans(action: str, body: dict) -> dict:
	"""TRACES has every challan recorded for the TAN, plus one deposited on the last day searched."""
	filters = {"tan": body["session_id"].rsplit("-", 1)[-1], "docstatus": ("<", 2)}
	if action == "lookup":
		filters |= {
			"bsr_code": body["bsr_code"],
			"challan_serial_no": body["challan_serial"],
			"challan_date": body["deposit_date"],
		}
	else:
		filters["challan_date"] = ("between", [body["from"], body["to"]])

	challans = [
		_challan(c.bsr_code, c.challan_serial_no, c.challan_date, c.deposit_amount)
		for c in frappe.get_all(
			"TDS Challan",
			filters=filters,
			fields=["bsr_code", "challan_serial_no", "challan_date", "deposit_amount"],
		)
	]
	if action == "lookup":
		return {"challan": challans[0] if challans else None}
	challans.append(_challan("0000000", "99999", body["to"], 1000))
	return {"challans": challans, "total": len(challans)}


def _challan(bsr_code, challan_serial, deposit_date, amount) -> dict:
	amount = flt(amount)
	return {
		"cin": f"MOCK{bsr_code}{challan_serial}",
		"bsr_code": bsr_code,
		"challan_serial": challan_serial,
		"deposit_date": str(getdate(deposit_date)),
		"amount": amount,
		"status": "unclaimed",
		"minor_head": "200",
		"section": "392",
		"breakup": [{"section": "392", "tax": amount, "surcharge": 0, "cess": 0, "total": amount}],
		"consumption": None,
	}


def mock_file(url: str) -> bytes:
	name = url.removeprefix(MOCK_SCHEME)
	if name.endswith(".csi"):
		tan = name.removesuffix(".csi").rsplit("-", 1)[-1]
		return f"1^{tan}^MOCK DEDUCTOR^1.2^1\n".encode()
	if name == "defaults-check":
		return json.dumps({"summary": {"total": 0}, "lines": [], "not_assessed": []}).encode()
	if name == "fvu":
		buffer = io.BytesIO()
		# Without a Form 27A: a placeholder Form 27A would be an invalid PDF, and
		# Frappe parses PDF attachments to build a preview.
		with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as zf:
			zf.writestr("MOCK.txt", "MOCK-TXT-FILE\n")
			zf.writestr("MOCK.fvu", "MOCK-FVU-FILE\n")
		return buffer.getvalue()
	if name == "receipt":
		from pypdf import PdfWriter

		writer, buffer = PdfWriter(), io.BytesIO()
		writer.add_blank_page(width=595, height=842)
		writer.write(buffer)
		return buffer.getvalue()
	raise ValueError(f"No canned file for {url}")
