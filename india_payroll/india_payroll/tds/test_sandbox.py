# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
# License: GNU General Public License v3. See license.txt

"""Tests of Sandbox's client and workbooks, which are kept but not used for filing now."""

import json
import os
import re
from typing import ClassVar
from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase

from india_payroll.boot import set_bootinfo
from india_payroll.india_payroll.tds import settings as tds_settings
from india_payroll.india_payroll.tds import sheet_json
from india_payroll.india_payroll.tds.csi import _epoch_ms
from india_payroll.india_payroll.tds.sandbox_client import (
	SENSITIVE_KEYS,
	SandboxTDSClient,
	_mock_file_bytes,
	_mock_response,
	mask_sensitive,
)
from india_payroll.patches.v1_0 import set_tds_sandbox_mode_from_conf


class TestErrorBodyDetection(IntegrationTestCase):
	def test_envelope_code_over_200_is_an_error(self):
		# Sandbox can return HTTP 200 with a 4xx code in the body.
		self.assertTrue(SandboxTDSClient._is_error_body({"code": 422, "message": "bad"}))
		self.assertTrue(SandboxTDSClient._is_error_body({"error": "nope"}))

	def test_success_envelope_is_not_an_error(self):
		self.assertFalse(SandboxTDSClient._is_error_body({"code": 200, "data": {}}))
		self.assertFalse(SandboxTDSClient._is_error_body({"data": {}}))


class TestAwsRejectionDetection(IntegrationTestCase):
	def test_sigv4_complaint_is_recognised(self):
		# AWS API Gateway answers an unmatched path by trying to parse the JWT as a
		# SigV4 signature. It reads as an auth failure but means the path is wrong.
		body = {
			"code": 400,
			"message": (
				"Authorization header requires 'Credential' parameter. Authorization header "
				"requires 'Signature' parameter. Authorization header requires 'SignedHeaders' "
				"parameter. Authorization header requires existence of either a 'X-Amz-Date' or "
				"a 'Date' header."
			),
		}
		self.assertTrue(SandboxTDSClient._looks_like_aws_rejection(body))

	def test_ordinary_sandbox_error_is_not_mistaken_for_one(self):
		self.assertFalse(SandboxTDSClient._looks_like_aws_rejection({"code": 400, "message": "TAN mismatch"}))
		self.assertFalse(SandboxTDSClient._looks_like_aws_rejection({"message": "Unauthorized"}))
		self.assertFalse(SandboxTDSClient._looks_like_aws_rejection(None))


class TestSecretMasking(IntegrationTestCase):
	def test_sensitive_values_masked(self):
		masked = mask_sensitive(
			{"x-api-key": "k", "x-api-secret": "s", "authorization": "tok", "x-api-version": "1.0.0"}
		)
		self.assertEqual(masked["x-api-key"], "***masked***")
		self.assertEqual(masked["x-api-secret"], "***masked***")
		self.assertEqual(masked["authorization"], "***masked***")
		self.assertEqual(masked["x-api-version"], "1.0.0")  # not sensitive

	def test_nested_masking(self):
		# Secrets nested in sub-dicts and lists must also be masked.
		masked = mask_sensitive({"data": {"access_token": "JWT", "items": [{"api_secret": "s"}]}, "ok": True})
		self.assertEqual(masked["data"]["access_token"], "***masked***")
		self.assertEqual(masked["data"]["items"][0]["api_secret"], "***masked***")
		self.assertEqual(masked["ok"], True)

	def test_auth_response_token_masked(self):
		# The authenticate() response carries access_token; it must not be logged raw.
		masked = mask_sensitive({"access_token": "supersecretjwt"})
		self.assertEqual(masked["access_token"], "***masked***")

	def test_csi_otp_masked(self):
		masked = mask_sensitive({"reference_id": "FOS1", "otp": "241051"})
		self.assertEqual(masked["otp"], "***masked***")
		self.assertEqual(masked["reference_id"], "FOS1")

	def test_set_is_immutable(self):
		self.assertIsInstance(SENSITIVE_KEYS, frozenset)
		with self.assertRaises(AttributeError):
			SENSITIVE_KEYS.add("foo")

	def test_deductor_tokens_masked(self):
		masked = mask_sensitive({"access_token": "a", "refresh_token": "r", "access_token_expiry": 1})
		self.assertEqual(masked["access_token"], "***masked***")
		self.assertEqual(masked["refresh_token"], "***masked***")
		self.assertEqual(masked["access_token_expiry"], 1)

	def test_traces_password_masked(self):
		masked = mask_sensitive({"tan": "MUMW03366G", "password": "secret"})
		self.assertEqual(masked["password"], "***masked***")
		self.assertEqual(masked["tan"], "MUMW03366G")


class TestJobResponseParsing(IntegrationTestCase):
	def test_create_job_returns_presigned_upload_urls(self):
		# Regression: the upload URL is `json_url`; missing it means the payload is
		# never uploaded, so the job never leaves "created".
		for endpoint, field in (
			("tds/analytics/potential-notices", "json_url"),
			("tds/reports/txt", "json_url"),
			("tds/compliance/e-file", "fvu_upload_file_url"),
		):
			data = _mock_response("POST", endpoint, {"tan": "ABCD12345E"})["data"]
			self.assertTrue(data.get("job_id"), endpoint)
			self.assertEqual(data.get("status"), "created", endpoint)
			self.assertTrue(data.get(field), f"{endpoint} -> {field}")

	def test_fvu_job_returns_both_upload_urls(self):
		data = _mock_response("POST", "tds/compliance/fvu/generate", {"tan": "ABCD12345E"})["data"]
		self.assertTrue(data.get("txt_file_upload_url"))
		self.assertTrue(data.get("csi_file_upload_url"))

	def test_correction_fvu_job_also_returns_conso_upload_url(self):
		regular = _mock_response(
			"POST", "tds/compliance/fvu/generate", {"tan": "ABCD12345E", "filing_type": "regular"}
		)["data"]
		correction = _mock_response(
			"POST", "tds/compliance/fvu/generate", {"tan": "ABCD12345E", "filing_type": "correction"}
		)["data"]
		self.assertNotIn("conso_file_upload_url", regular)
		self.assertTrue(correction.get("conso_file_upload_url"))

	def test_poll_returns_documented_result_urls(self):
		cases = {
			"tds/analytics/potential-notices": "potential_notice_report_url",
			"tds/reports/txt": "txt_url",
			"tds/compliance/fvu/generate": "fvu_zip_file_url",
		}
		for endpoint, field in cases.items():
			data = _mock_response("GET", endpoint)["data"]
			self.assertEqual(data.get("status"), "succeeded", endpoint)
			self.assertTrue(data.get(field), f"{endpoint} -> {field}")

	def test_poll_echoes_the_polled_job(self):
		data = _mock_response("GET", "tds/reports/txt", params={"job_id": "MOCK-txt-ABCD12345E"})["data"]
		self.assertEqual(data["job_id"], "MOCK-txt-ABCD12345E")

	def test_result_files(self):
		self.assertEqual(_mock_file_bytes("mock://result/report.txt"), b"MOCK-TXT-FILE\n")
		self.assertTrue(_mock_file_bytes("mock://result/receipt.pdf").startswith(b"%PDF-"))

	def test_traces_challan_search(self):
		session = _mock_response(
			"POST", "tds/compliance/traces/deductors/authenticate", {"tan": "ABCD12345E"}
		)["data"]
		period = {"from_date_epoch": _epoch_ms("2026-07-01"), "to_date_epoch": _epoch_ms("2026-09-30")}
		found = _mock_response(
			"POST",
			"tds/compliance/traces/deductors/challans/search",
			period,
			None,
			session["access_token"],
		)["data"]
		self.assertEqual([c["challan_serial"] for c in found["data"]], ["99999"])
		self.assertEqual(found["data"][0]["paid_date_epoch"], _epoch_ms("2026-09-30"))


class TestPresignedUpload(IntegrationTestCase):
	def test_s3_error_body_is_surfaced(self):
		# A 403 SignatureDoesNotMatch must raise with the S3 body, not log as "uploaded".
		client = SandboxTDSClient.__new__(SandboxTDSClient)
		client.mock = 0
		client.api_secret = None
		client._session = _FakeSession(403, "<Error><Code>SignatureDoesNotMatch</Code></Error>")
		logged = {}
		with patch.object(SandboxTDSClient, "_log_request", lambda self, **kw: logged.update(kw)):
			with self.assertRaises(frappe.ValidationError) as ctx:
				client.upload_to_presigned_url("https://s3.example/upload?sig=x", b"{}", "application/json")
		self.assertIn("SignatureDoesNotMatch", str(ctx.exception))
		self.assertIsNotNone(logged["error"])
		self.assertEqual(logged["output"]["status_code"], 403)

	def test_success_logs_real_status_and_etag(self):
		client = SandboxTDSClient.__new__(SandboxTDSClient)
		client.mock = 0
		client.api_secret = None
		client._session = _FakeSession(200, "", {"ETag": '"abc123"'})
		logged = {}
		with patch.object(SandboxTDSClient, "_log_request", lambda self, **kw: logged.update(kw)):
			status = client.upload_to_presigned_url(
				"https://s3.example/upload?sig=x", b"{}", "application/json"
			)
		self.assertEqual(status, 200)
		self.assertIsNone(logged["error"])
		self.assertEqual(logged["output"]["etag"], '"abc123"')


class _FakeSession:
	def __init__(self, status_code, text, headers=None):
		self._status_code = status_code
		self._text = text
		self._headers = headers or {}

	def put(self, url, data=None, headers=None, timeout=None):
		return frappe._dict(status_code=self._status_code, text=self._text, headers=self._headers)


# --------------------------------------------------------------- workbook checks
# A purpose-built checker for Sandbox's workbook schemas. They have a fixed shape
# (workbook -> sheets oneOf -> blocks oneOf -> list|table), so a generic JSON Schema
# engine is not needed — and two upstream defects mean one would reject Sandbox's own
# example workbook anyway:
#
#   * `"type": "long"` is not a JSON Schema type.
#   * Some columns declare a `type` permitting values their `enum` forbids, e.g.
#     {"type": ["boolean", "null"], "enum": ["true", "false"]} — unsatisfiable.
#
# Both are handled below; genuine string enums (minor_head, nature_of_payment, …)
# stay enforced.

TYPE_CHECKS = {
	"string": str,
	"integer": int,
	"long": int,
	"number": (int, float),
	"boolean": bool,
	"object": dict,
	"array": list,
}


def _types_of(spec):
	declared = spec.get("type")
	return set(declared if isinstance(declared, list) else [declared])


def _type_ok(value, types):
	if value is None:
		return "null" in types
	for name in types:
		expected = TYPE_CHECKS.get(name)
		if not expected:
			continue
		# bool is an int subclass; keep them distinct.
		if isinstance(value, bool) != (name == "boolean"):
			continue
		if isinstance(value, expected):
			return True
	return False


def _enum_ok(value, spec, types):
	enum = spec.get("enum")
	if not enum:
		return True
	if value is None and "null" in types:
		return True
	# Contradictory enum (see note above) — the declared type is authoritative.
	if all(isinstance(v, str) for v in enum) and "string" not in types:
		return True
	return value in enum


def _check_value(value, spec, where, errors):
	types = _types_of(spec)
	if not _type_ok(value, types):
		errors.append(f"{where}: {value!r} is not of type {sorted(t for t in types if t)}")
		return
	if not _enum_ok(value, spec, types):
		errors.append(f"{where}: {value!r} not in {spec['enum']}")
	pattern = spec.get("pattern")
	if pattern and isinstance(value, str) and not re.search(pattern, value):
		errors.append(f"{where}: {value!r} does not match {pattern}")
	maximum = spec.get("maximum")
	if maximum is not None and isinstance(value, (int, float)) and not isinstance(value, bool):
		if value > maximum:
			errors.append(f"{where}: {value} exceeds maximum {maximum}")


def _pick(specs, name, where, errors):
	for spec in specs:
		if spec["properties"]["name"]["enum"][0] == name:
			return spec
	errors.append(f"{where}: unexpected '{name}'")
	return None


def _check_list_block(block, spec, where, errors):
	properties = spec["properties"]["items"]["items"]["properties"]
	for item in block["items"]:
		for key, value in item.items():
			if key not in properties:
				errors.append(f"{where}: unknown key '{key}'")
				continue
			_check_value(value, properties[key], f"{where}.{key}", errors)


def _check_table_block(block, spec, where, errors):
	expected = [col["enum"][0] for col in spec["properties"]["header"]["items"]]
	if block["header"] != expected:
		extra = set(block["header"]) - set(expected)
		missing = set(expected) - set(block["header"])
		errors.append(f"{where}.header mismatch (unexpected={sorted(extra)}, missing={sorted(missing)})")
		return

	rows_spec = spec["properties"]["rows"]["items"]
	columns = rows_spec["items"]
	low = rows_spec.get("minItems", len(columns))
	high = rows_spec.get("maxItems", len(columns))
	for index, row in enumerate(block["rows"]):
		if not low <= len(row) <= high:
			errors.append(f"{where}.rows[{index}]: {len(row)} columns, expected {low}..{high}")
			continue
		for value, column, name in zip(row, columns, expected, strict=False):
			_check_value(value, column, f"{where}.rows[{index}].{name}", errors)


def validate_workbook(book, schema):
	"""Return a list of human-readable schema violations (empty when valid)."""
	errors = []
	for key in ("name", "@entity"):
		_check_value(book.get(key), schema["properties"][key], key, errors)

	sheet_specs = schema["properties"]["sheets"]["items"]["oneOf"]
	for sheet in book["sheets"]:
		sheet_spec = _pick(sheet_specs, sheet["name"], "sheets", errors)
		if not sheet_spec:
			continue
		block_specs = sheet_spec["properties"]["blocks"]["items"]["oneOf"]
		for block in sheet["blocks"]:
			where = f"{sheet['name']}.{block['name']}"
			block_spec = _pick(block_specs, block["name"], sheet["name"], errors)
			if not block_spec:
				continue
			if block["@entity"] == "list":
				_check_list_block(block, block_spec, where, errors)
			else:
				_check_table_block(block, block_spec, where, errors)
	return errors


class TestSheetJsonWorkbook(IntegrationTestCase):
	"""The uploaded payload must satisfy Sandbox's published workbook schemas.

	A malformed workbook is what produced "TAN mismatch" from the TXT job, so the
	output is validated against the vendored schemas rather than eyeballed.
	"""

	@staticmethod
	def _schema(name):
		path = os.path.join(os.path.dirname(sheet_json.__file__), "schemas", f"{name}.schema.json")
		with open(path) as f:
			return json.load(f)

	def _validate(self, book, name):
		errors = validate_workbook(book, self._schema(name))
		if errors:
			self.fail(f"{name}: " + "; ".join(errors[:5]))

	def _doc(self, quarter="Q1", financial_year="2026-2027"):
		deductee = frappe._dict(
			employee="EMP-0001",
			employee_name="Priya Patel",
			pan="XXXPX5678A",
			month="April",
			date_of_payment="2026-04-30",
			date_of_deduction="2026-04-30",
			amount_paid=100000,
			tax_deducted=5000,
			challan="TDS-CH-0001",
			opting_new_regime=1,
			employee_category="general",
			is_pan_operative=1,
			surcharge=0,
			health_and_education_cess=0,
			tax_deposited=5000,
			reason_for_lower_deduction=None,
			certificate_number=None,
		)
		return frappe._dict(
			company="ACME",
			financial_year=financial_year,
			quarter=quarter,
			tan="MUMW03366G",
			pan="AAACA1234Z",
			deductor_name="ACME PRIVATE LIMITED",
			deductor_branch="HO",
			deductor_gstin="24AAACA1234Z1ZP",
			deductor_type_code="K - Company",
			deductor_email="tds@acme.test",
			deductor_contact_country_code="91",
			deductor_contact_number="9876543210",
			deductor_flat_door_block_number="A-901",
			deductor_post_office="NAVRANGPURA",
			deductor_road_street="RELIEF ROAD",
			deductor_area_locality="CBD",
			deductor_district="AHMEDABAD",
			deductor_state="GUJARAT",
			deductor_postal_code="380001",
			deductor_country="INDIA",
			government_state_code=None,
			ministry_code=None,
			ministry_name_other=None,
			account_office_identification_number=None,
			responsible_person_name="Tony Stark",
			responsible_person_pan="DKLPT3483J",
			responsible_person_designation="MANAGER",
			rp_email=None,
			rp_contact_country_code=None,
			rp_contact_number=None,
			rp_flat_door_block_number=None,
			rp_post_office=None,
			rp_road_street=None,
			rp_area_locality=None,
			rp_district=None,
			rp_state=None,
			rp_postal_code=None,
			rp_country=None,
			deductees=[deductee],
		)

	def _build(self, workbook, **kw):
		challan = frappe._dict(
			name="TDS-CH-0001",
			challan_serial_no="12345",
			bsr_code="1234567",
			challan_date="2026-06-07",
			tds_amount=5000,
			surcharge_amount=0,
			education_cess=0,
			interest=0,
			fee=0,
			others=0,
			deposit_amount=5000,
		)
		with (
			patch.object(sheet_json, "get_challan_rows", return_value=[challan]),
			patch.object(sheet_json.frappe.db, "get_value", return_value=("12345", "1234567")),
			patch.object(sheet_json, "_salary_annexure", return_value=[]),
			patch.object(sheet_json, "previously_utilised", return_value=0.0),
		):
			return sheet_json.build_sheet_json(self._doc(**kw), workbook)

	def test_form138_matches_published_schema(self):
		self._validate(self._build("form138_workbook"), "form138_workbook")

	def test_form24q_matches_published_schema(self):
		self._validate(self._build("form24q_workbook"), "form24q_workbook")

	def test_form24q_q4_with_annexure_matches_schema(self):
		annexure = [{"employee": "EMP-0001", "gross_salary": 1200000, "total_tax": 60000}]
		challan = frappe._dict(
			name="TDS-CH-0001",
			challan_serial_no="12345",
			bsr_code="1234567",
			challan_date="2027-03-07",
			tds_amount=5000,
			surcharge_amount=0,
			education_cess=0,
			interest=0,
			fee=0,
			others=0,
			deposit_amount=5000,
		)
		with (
			patch.object(sheet_json, "get_challan_rows", return_value=[challan]),
			patch.object(sheet_json.frappe.db, "get_value", return_value=("12345", "1234567")),
			patch.object(sheet_json, "_salary_annexure", return_value=annexure),
			patch.object(sheet_json, "previously_utilised", return_value=0.0),
		):
			book = sheet_json.build_sheet_json(self._doc(quarter="Q4"), "form24q_workbook")
		self._validate(book, "form24q_workbook")
		salary = book["sheets"][4]["blocks"][0]
		self.assertEqual(salary["name"], "salary_detail_table")
		self.assertEqual(len(salary["rows"]), 1)

	def test_tan_is_present_in_the_payer_sheet(self):
		# The exact defect behind Sandbox's "TAN mismatch": no payer_sheet TAN.
		for workbook in ("form138_workbook", "form24q_workbook"):
			book = self._build(workbook)
			payer = book["sheets"][0]["blocks"][0]
			tan = next(v for item in payer["items"] for k, v in item.items() if k == "tan")
			self.assertEqual(tan, "MUMW03366G", workbook)

	def test_deductor_type_sends_only_the_itd_code(self):
		book = self._build("form138_workbook")
		payer = book["sheets"][0]["blocks"][0]
		value = next(v for item in payer["items"] for k, v in item.items() if k == "deductor_type")
		self.assertEqual(value, "K")

	def test_dates_are_epoch_milliseconds(self):
		book = self._build("form138_workbook")
		challan_row = book["sheets"][2]["blocks"][0]["rows"][0]
		epoch = challan_row[2]
		self.assertIsInstance(epoch, int)
		# Milliseconds, not seconds — a seconds value would be ~1e9.
		self.assertGreater(epoch, 1_000_000_000_000)

	def test_payment_rows_reference_the_payee_serial(self):
		book = self._build("form138_workbook")
		payee_sr = book["sheets"][1]["blocks"][0]["rows"][0][0]
		payment_sr = book["sheets"][3]["blocks"][0]["rows"][0][0]
		self.assertEqual(payee_sr, payment_sr)

	def test_workbook_chosen_by_act_year(self):
		self.assertEqual(
			sheet_json.workbook_name_for(frappe._dict(financial_year="2026-2027")), "form138_workbook"
		)
		self.assertEqual(
			sheet_json.workbook_name_for(frappe._dict(financial_year="2025-2026")), "form24q_workbook"
		)

	def test_complete_profile_reports_nothing_missing(self):
		with (
			patch.object(sheet_json, "get_challan_rows", return_value=[]),
			patch.object(sheet_json.frappe.db, "get_value", return_value=(None, None)),
			patch.object(sheet_json, "_salary_annexure", return_value=[]),
		):
			for workbook in ("form138_workbook", "form24q_workbook"):
				self.assertEqual(sheet_json.missing_payer_fields(self._doc(), workbook), [], workbook)

	def test_missing_deductor_pan_is_reported(self):
		# The exact hole behind the live "TAN mismatch": a non-nullable payer column
		# left blank. It must be named locally, not bounced back by Sandbox.
		doc = self._doc()
		doc.pan = None
		with (
			patch.object(sheet_json, "get_challan_rows", return_value=[]),
			patch.object(sheet_json.frappe.db, "get_value", return_value=(None, None)),
			patch.object(sheet_json, "_salary_annexure", return_value=[]),
		):
			missing = sheet_json.missing_payer_fields(doc, "form138_workbook")
		self.assertTrue(any(item.endswith("pan") for item in missing), missing)

	def test_missing_deductor_type_reported_for_new_act_only(self):
		doc = self._doc()
		doc.deductor_type_code = None
		with (
			patch.object(sheet_json, "get_challan_rows", return_value=[]),
			patch.object(sheet_json.frappe.db, "get_value", return_value=(None, None)),
			patch.object(sheet_json, "_salary_annexure", return_value=[]),
		):
			self.assertTrue(
				any("deductor_type" in m for m in sheet_json.missing_payer_fields(doc, "form138_workbook"))
			)
			# form24q has no deductor_type column at all.
			self.assertEqual(sheet_json.missing_payer_fields(doc, "form24q_workbook"), [])

	def _corrupt(self, mutate, workbook="form138_workbook"):
		book = self._build(workbook)
		mutate(book)
		return validate_workbook(book, self._schema(workbook))

	def test_validator_catches_wrong_type(self):
		def mutate(book):
			book["sheets"][0]["blocks"][0]["items"][1]["tan"] = 12345

		self.assertTrue(any("not of type" in e for e in self._corrupt(mutate)))

	def test_validator_catches_bad_pattern(self):
		# Only form24q constrains the TAN format; form138 declares a plain string.
		def mutate(book):
			book["sheets"][0]["blocks"][0]["items"][1]["tan"] = "NOTATAN"

		self.assertTrue(any("does not match" in e for e in self._corrupt(mutate, "form24q_workbook")))

	def test_validator_catches_unknown_key(self):
		def mutate(book):
			book["sheets"][0]["blocks"][0]["items"].append({"nonsense": "x"})

		self.assertTrue(any("unknown key" in e for e in self._corrupt(mutate)))

	def test_validator_catches_header_drift(self):
		# The original defect class: a column named differently from the contract.
		def mutate(book):
			book["sheets"][3]["blocks"][0]["header"][8] = "heath_and_education_cess"

		self.assertTrue(any("header mismatch" in e for e in self._corrupt(mutate, "form24q_workbook")))

	def test_validator_catches_short_row(self):
		def mutate(book):
			book["sheets"][1]["blocks"][0]["rows"][0].pop()

		self.assertTrue(any("columns, expected" in e for e in self._corrupt(mutate)))

	def test_validator_catches_bad_enum(self):
		def mutate(book):
			book["sheets"][2]["blocks"][0]["rows"][0][3] = "not_a_minor_head"

		self.assertTrue(any("not in" in e for e in self._corrupt(mutate, "form24q_workbook")))

	def test_validator_catches_unexpected_sheet(self):
		def mutate(book):
			book["sheets"][0]["name"] = "mystery_sheet"

		self.assertTrue(any("unexpected" in e for e in self._corrupt(mutate)))

	def _mismatches(self, doc, workbook="form138_workbook", challans=None, earlier=0.0):
		challan = frappe._dict(
			name="TDS-CH-0001",
			challan_serial_no="12345",
			bsr_code="1234567",
			challan_date="2026-06-07",
			tds_amount=5000,
			surcharge_amount=0,
			education_cess=0,
			interest=0,
			fee=0,
			others=0,
			deposit_amount=5000,
		)
		with (
			patch.object(sheet_json, "get_challan_rows", return_value=challans or [challan]),
			patch.object(sheet_json.frappe.db, "get_value", return_value=("12345", "1234567")),
			patch.object(sheet_json, "previously_utilised", return_value=earlier),
		):
			return sheet_json.challan_payment_mismatches(doc, workbook)

	def test_fully_drawn_challan_reports_no_mismatch(self):
		doc = self._doc()
		doc.deductees[0].tax_deducted = 5000
		doc.deductees[0].tax_deposited = 5000
		self.assertEqual(self._mismatches(doc), [])

	def test_partly_used_challan_is_allowed(self):
		# A challan may hold more than the return draws — the balance carries over.
		doc = self._doc()
		doc.deductees[0].tax_deducted = 4000  # challan carries 5000
		doc.deductees[0].tax_deposited = 4000
		self.assertEqual(self._mismatches(doc), [])

	def test_unused_challan_is_allowed(self):
		doc = self._doc()
		doc.deductees[0].challan = None
		problems = self._mismatches(doc)
		# The unlinked row is still reported, but the untouched challan is not.
		self.assertTrue(all("only" not in p for p in problems), problems)

	def test_over_drawing_a_challan_is_reported(self):
		doc = self._doc()
		doc.deductees[0].tax_deducted = 6000  # challan only carries 5000
		doc.deductees[0].tax_deposited = 6000
		problems = self._mismatches(doc)
		self.assertEqual(len(problems), 1)
		self.assertIn("12345", problems[0])
		self.assertIn("5000", problems[0])
		self.assertIn("6000", problems[0])

	def test_earlier_returns_count_towards_the_challan(self):
		# 3000 already utilised leaves 2000; drawing 4000 more over-draws by 2000.
		doc = self._doc()
		doc.deductees[0].tax_deducted = 4000
		doc.deductees[0].tax_deposited = 4000
		problems = self._mismatches(doc, earlier=3000.0)
		self.assertEqual(len(problems), 1)
		self.assertIn("3000", problems[0])
		self.assertIn("2000", problems[0])

	def test_within_remaining_balance_is_allowed(self):
		doc = self._doc()
		doc.deductees[0].tax_deducted = 2000
		doc.deductees[0].tax_deposited = 2000
		self.assertEqual(self._mismatches(doc, earlier=3000.0), [])

	def test_interest_and_fee_do_not_count_as_tax(self):
		# deposit_amount carries interest/fee; deduction rows never do, so folding the
		# gross deposit into the tax column would make the challan look over-drawn.
		challan = frappe._dict(
			name="TDS-CH-0001",
			challan_serial_no="12345",
			bsr_code="1234567",
			challan_date="2026-06-07",
			tds_amount=5000,
			surcharge_amount=0,
			education_cess=0,
			interest=300,
			fee=200,
			others=0,
			deposit_amount=5500,
		)
		doc = self._doc()
		doc.deductees[0].tax_deducted = 5000
		doc.deductees[0].tax_deposited = 5000
		self.assertEqual(self._mismatches(doc, challans=[challan]), [])

	def test_challan_sheet_excludes_interest_from_tax_columns(self):
		challan = frappe._dict(
			name="TDS-CH-0001",
			challan_serial_no="12345",
			bsr_code="1234567",
			challan_date="2026-06-07",
			tds_amount=5000,
			surcharge_amount=0,
			education_cess=0,
			interest=300,
			fee=200,
			others=0,
			deposit_amount=5500,
		)
		with (
			patch.object(sheet_json, "get_challan_rows", return_value=[challan]),
			patch.object(sheet_json.frappe.db, "get_value", return_value=("12345", "1234567")),
			patch.object(sheet_json, "_salary_annexure", return_value=[]),
			patch.object(sheet_json, "previously_utilised", return_value=0.0),
		):
			book = sheet_json.build_sheet_json(self._doc(), "form138_workbook")
		row = book["sheets"][2]["blocks"][0]["rows"][0]
		self.assertEqual(row[6], 5000, "total_tax_deducted must exclude interest/fee")
		self.assertEqual(row[10], 5000, "total_tax_deposited must exclude interest/fee")
		self.assertEqual(row[7], 300)
		self.assertEqual(row[8], 200)

	def test_unlinked_deduction_row_is_reported(self):
		doc = self._doc()
		doc.deductees[0].challan = None
		with (
			patch.object(sheet_json, "get_challan_rows", return_value=[]),
			patch.object(sheet_json.frappe.db, "get_value", return_value=(None, None)),
		):
			problems = sheet_json.challan_payment_mismatches(doc, "form138_workbook")
		self.assertTrue(any("not linked to any challan" in p for p in problems), problems)

	def test_unknown_workbook_is_rejected(self):
		self.assertRaises(
			frappe.ValidationError, sheet_json.build_sheet_json, self._doc(), "form999_workbook"
		)


class TestCredentialResolution(IntegrationTestCase):
	"""Sandbox credentials resolve from Payroll Settings or from site config.

	A site provisioned by Frappe Cloud gets the pair through site config; any
	other site enters its own. Each case runs against a stub settings object so
	the real Payroll Settings singleton is left alone.
	"""

	CONF_KEYS: ClassVar = (
		tds_settings.CONF_API_KEY,
		tds_settings.CONF_API_SECRET,
		tds_settings.CONF_SANDBOX_MODE,
		tds_settings.CONF_API_VERSION,
	)

	def setUp(self):
		self.saved_conf = {key: frappe.conf.get(key) for key in self.CONF_KEYS}
		self.clear_conf()

	def tearDown(self):
		self.clear_conf()
		for key, value in self.saved_conf.items():
			if value is not None:
				frappe.conf[key] = value

	def clear_conf(self):
		for key in self.CONF_KEYS:
			frappe.conf.pop(key, None)

	def set_conf(self, **values):
		for key, value in values.items():
			frappe.conf[key] = value

	def stub_settings(self, **values):
		"""A stand-in for Payroll Settings that answers get()/get_password()."""
		settings = frappe._dict(values)
		settings.get_password = lambda fieldname, raise_exception=True: values.get(fieldname)
		return settings

	def test_site_credentials_are_used_when_present(self):
		self.set_conf(ip_tds_api_key="key_test_CLOUD", ip_tds_api_secret="cloud")
		settings = self.stub_settings(tds_api_key="key_live_SITE", tds_api_secret="site", tds_sandbox_mode=0)

		credentials = tds_settings.get_sandbox_credentials(settings)
		self.assertEqual(credentials["api_key"], "key_live_SITE")
		self.assertEqual(credentials["api_secret"], "site")
		self.assertFalse(credentials["from_conf"])

	def test_conf_credentials_are_the_fallback(self):
		self.set_conf(ip_tds_api_key="key_test_CLOUD", ip_tds_api_secret="cloud")

		credentials = tds_settings.get_sandbox_credentials(self.stub_settings())
		self.assertEqual(credentials["api_key"], "key_test_CLOUD")
		self.assertEqual(credentials["api_secret"], "cloud")
		self.assertTrue(credentials["from_conf"])

	def test_half_filled_site_pair_does_not_mix_with_conf(self):
		# Pairing a site key with a cloud secret would fail auth confusingly.
		self.set_conf(ip_tds_api_key="key_test_CLOUD", ip_tds_api_secret="cloud")
		settings = self.stub_settings(tds_api_key="key_live_SITE")

		credentials = tds_settings.get_sandbox_credentials(settings)
		self.assertEqual(credentials["api_key"], "key_test_CLOUD")
		self.assertEqual(credentials["api_secret"], "cloud")
		self.assertTrue(credentials["from_conf"])

	def test_sandbox_mode_inferred_from_conf_key_prefix(self):
		self.set_conf(ip_tds_api_key="key_test_CLOUD", ip_tds_api_secret="cloud")
		self.assertEqual(tds_settings.get_sandbox_credentials(self.stub_settings())["sandbox_mode"], 1)

		self.set_conf(ip_tds_api_key="key_live_CLOUD")
		self.assertEqual(tds_settings.get_sandbox_credentials(self.stub_settings())["sandbox_mode"], 0)

	def test_explicit_conf_sandbox_mode_overrides_the_prefix(self):
		self.set_conf(ip_tds_api_key="key_live_CLOUD", ip_tds_api_secret="cloud", ip_tds_sandbox_mode=1)
		self.assertEqual(tds_settings.get_sandbox_credentials(self.stub_settings())["sandbox_mode"], 1)

		self.set_conf(ip_tds_api_key="key_test_CLOUD", ip_tds_sandbox_mode=0)
		self.assertEqual(tds_settings.get_sandbox_credentials(self.stub_settings())["sandbox_mode"], 0)

	def test_can_enable_requires_a_complete_pair(self):
		self.assertFalse(tds_settings.can_enable_tds_filing(self.stub_settings()))
		self.assertFalse(tds_settings.can_enable_tds_filing(self.stub_settings(tds_api_key="key_test_SITE")))
		self.assertTrue(
			tds_settings.can_enable_tds_filing(
				self.stub_settings(tds_api_key="key_test_SITE", tds_api_secret="site")
			)
		)

	def test_conf_pair_alone_allows_enabling(self):
		self.assertFalse(tds_settings.can_enable_tds_filing(self.stub_settings()))

		self.set_conf(ip_tds_api_key="key_test_CLOUD", ip_tds_api_secret="cloud")
		self.assertTrue(tds_settings.has_conf_credentials())
		self.assertTrue(tds_settings.can_enable_tds_filing(self.stub_settings()))

	def test_incomplete_conf_pair_is_ignored(self):
		self.set_conf(ip_tds_api_key="key_test_CLOUD")
		self.assertFalse(tds_settings.has_conf_credentials())
		self.assertFalse(tds_settings.can_enable_tds_filing(self.stub_settings()))

	def test_is_enabled_needs_both_the_switch_and_a_credential(self):
		with_pair = {"tds_api_key": "key_test_SITE", "tds_api_secret": "site"}
		self.assertFalse(tds_settings.is_tds_filing_enabled(self.stub_settings(**with_pair)))
		self.assertFalse(tds_settings.is_tds_filing_enabled(self.stub_settings(enable_tds_filing=1)))
		self.assertTrue(
			tds_settings.is_tds_filing_enabled(self.stub_settings(enable_tds_filing=1, **with_pair))
		)

	def test_bootinfo_reports_the_credential_source(self):
		bootinfo = {}
		set_bootinfo(bootinfo)
		self.assertFalse(bootinfo["ip_tds_credentials_from_conf"])
		self.assertEqual(bootinfo["ip_tds_sandbox_mode_from_conf"], 0)

		self.set_conf(ip_tds_api_key="key_test_CLOUD", ip_tds_api_secret="cloud")
		bootinfo = {}
		set_bootinfo(bootinfo)
		self.assertTrue(bootinfo["ip_tds_credentials_from_conf"])
		self.assertEqual(bootinfo["ip_tds_sandbox_mode_from_conf"], 1)

	def test_the_client_uses_the_hidden_fields(self):
		values = {"enable_tds_filing": 1, "tds_api_key": "key_live_SITE", "tds_api_secret": "site"}
		# The switch itself needs the key that filing uses.
		self.enterContext(patch.dict(frappe.conf, {"ic_api_secret": "test-api-key"}))
		with self.change_settings("Payroll Settings", {**values, "tds_sandbox_mode": 0}, commit=False):
			client = SandboxTDSClient()
		self.assertEqual((client.api_key, client.api_secret), ("key_live_SITE", "site"))
		self.assertEqual(client.base_url, "https://api.sandbox.co.in")

	def test_patch_shows_the_environment_of_the_conf_key(self):
		frappe.db.set_single_value("Payroll Settings", "tds_sandbox_mode", 1)
		set_tds_sandbox_mode_from_conf.execute()
		self.assertEqual(frappe.db.get_single_value("Payroll Settings", "tds_sandbox_mode"), 1)

		self.set_conf(ip_tds_api_key="key_live_CLOUD", ip_tds_api_secret="cloud")
		set_tds_sandbox_mode_from_conf.execute()
		self.assertEqual(frappe.db.get_single_value("Payroll Settings", "tds_sandbox_mode"), 0)
