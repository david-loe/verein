from __future__ import annotations

import frappe
from frappe.tests import UnitTestCase

from verein.donation_management.booking_types import compile_booking_types
from verein.donation_management.cost_center_bookings import get_booking_entries
from verein.donation_management.cost_center_dashboard import get_dashboard_data
from verein.donation_management.supporter_donors import get_donor_bookings, get_donors
from verein.donation_management.test_helpers import (
	get_account,
	get_company,
	make_cost_center,
	make_gl_entry,
	make_supporter,
)


class TestBookingTypes(UnitTestCase):
	def test_rules_apply_to_lists_totals_and_empty_pages(self):
		company = get_company()
		cost_center = make_cost_center(company=company)
		account = get_account(company, "Income")
		supporter = make_supporter()
		for value, amount in (("52", 10), ("152", 20), ("520", 40)):
			make_gl_entry(
				cost_center, account, "2026-03-15", credit=amount, remarks=value, supporter=supporter.name
			)

		empty = make_gl_entry(cost_center, account, "2026-03-15", credit=5, supporter=supporter.name)
		frappe.db.set_value("GL Entry", empty.name, "remarks", None)
		period = dict(cost_center=cost_center, from_date="2026-03-01", to_date="2026-03-31")
		untyped = {**period, "without_booking_type": True}

		frappe.db.savepoint("booking_types")
		self.addCleanup(frappe.clear_document_cache, "Donation Management Settings")
		self.addCleanup(frappe.db.rollback, save_point="booking_types")
		settings = frappe.get_doc("Donation Management Settings")
		settings.set("booking_types", [])
		settings.save()
		self.assertEqual(get_booking_entries(**untyped)["summary"]["income"], 75)
		for label, values in (("Dauerauftrag", "52\n152"), ("Import", "152")):
			settings.append(
				"booking_types", {"type_label": label, "gl_field": "remarks", "match_values": values}
			)
		settings.save()

		all_rows = get_booking_entries(**period)["entries"]
		self.assertEqual(
			{r.remarks: r.booking_types for r in all_rows},
			{"52": ["Dauerauftrag"], "152": ["Dauerauftrag", "Import"], "520": [], None: []},
		)
		query = {**period, "booking_type": "Dauerauftrag"}
		for offset in (0, 1, 2):
			page = get_booking_entries(**query, limit=1, limit_start=offset)
			self.assertEqual(page["booking_type_options"], ["Dauerauftrag", "Import"])
			self.assertEqual(len(page["entries"]), int(offset < 2))
			self.assertEqual(page["summary"]["income"], 30)
		self.assertEqual(get_booking_entries(**period, booking_type="removed")["summary"]["income"], 0)

		for offset in (0, 1):
			page = get_donors(**query, limit_start=offset)
			self.assertEqual(page["booking_type_options"], ["Dauerauftrag", "Import"])
			self.assertEqual(page["summary"], {"donor_count": 1, "amount": 30})
			if not offset:
				self.assertEqual(page["donors"][0].booking_count, 2)
				self.assertEqual(page["donors"][0].booking_types, ["Dauerauftrag", "Import"])
		details = get_donor_bookings(supporter.name, **query)["bookings"]
		self.assertEqual(
			{r.remarks: r.booking_types for r in details},
			{"52": ["Dauerauftrag"], "152": ["Dauerauftrag", "Import"]},
		)
		untyped_rows = get_booking_entries(**untyped)["entries"]
		self.assertEqual({row.remarks for row in untyped_rows}, {"520", None})
		self.assertTrue(all(not row.booking_types for row in untyped_rows))
		for offset in (0, 1, 2):
			self.assertEqual(
				get_booking_entries(**untyped, limit=1, limit_start=offset)["summary"]["income"], 45
			)
		self.assertEqual(get_donors(**untyped)["summary"], {"donor_count": 1, "amount": 45})
		self.assertEqual(
			{row.name for row in get_donor_bookings(supporter.name, **untyped)["bookings"]},
			{row.name for row in untyped_rows},
		)
		self.assertEqual(get_dashboard_data(**period)["summary"]["income"], 75)

	def test_invalid_and_removed_source_fields(self):
		row = frappe._dict(idx=1, type_label="Test", gl_field="removed_field", match_values="52\n152")
		self.assertEqual(compile_booking_types([row]), {})
		with self.assertRaises(frappe.ValidationError):
			compile_booking_types([row], validate=True)
		row.gl_field = "is_cancelled"
		self.assertEqual(compile_booking_types([row], validate=True)["Test"].values, (52, 152))
		row.match_values = "text"
		with self.assertRaises(frappe.ValidationError):
			compile_booking_types([row], validate=True)
