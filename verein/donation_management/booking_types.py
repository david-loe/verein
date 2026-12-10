from __future__ import annotations

import re
from dataclasses import dataclass

import frappe
from frappe import _

INTEGER_FIELDS = {"Int", "Long Int", "Check"}
MATCH_FIELDS = INTEGER_FIELDS | {"Data", "Select", "Link", "Dynamic Link", "Small Text", "Text"}


def get_booking_type_fields():
	meta = frappe.get_meta("GL Entry")
	columns = set(meta.get_valid_columns())
	return {
		field.fieldname: field
		for field in meta.fields
		if field.fieldname in columns
		and re.fullmatch(r"[a-zA-Z0-9_]+", field.fieldname)
		and field.fieldtype in MATCH_FIELDS
		and not (field.permlevel or field.get("mask") or field.is_virtual)
	}


@dataclass(frozen=True)
class BookingTypeRule:
	label: str
	fieldname: str
	values: tuple[str | int, ...]
	key: str

	def predicate(self, params: dict) -> str:
		params[self.key] = self.values
		return f"`tabGL Entry`.`{self.fieldname}` in %({self.key})s"


def compile_booking_types(rows, *, validate: bool = False) -> dict[str, BookingTypeRule]:
	rules = {}
	if not rows:
		return rules
	fields = get_booking_type_fields()
	for row in rows:
		label = (row.type_label or "").strip()
		values = tuple(value.strip() for value in (row.match_values or "").splitlines() if value.strip())
		field = fields.get(row.gl_field)
		if not (label and values and field) or label in rules:
			if validate:
				frappe.throw(
					_(
						"Row {0}: select a GL Entry field, enter matching values and use a unique booking type."
					).format(row.idx)
				)
			continue

		if field.fieldtype in INTEGER_FIELDS:
			try:
				values = tuple(int(value) for value in values)
			except ValueError:
				if validate:
					frappe.throw(_("Row {0}: enter whole numbers for this GL Entry field.").format(row.idx))
				continue

		rules[label] = BookingTypeRule(label, field.fieldname, values, f"booking_type_{len(rules)}")
	return rules


def get_booking_types() -> dict[str, BookingTypeRule]:
	settings = frappe.get_cached_doc("Donation Management Settings")
	return compile_booking_types(settings.booking_types)


def booking_type_filter(
	rules: dict[str, BookingTypeRule], label: str | None, params: dict, *, without_booking_type: bool = False
) -> str:
	if without_booking_type:
		# A NULL source value doesn't match a rule either.
		matches = " or ".join(rule.predicate(params) for rule in rules.values())
		return f"({matches}) is not true" if matches else "1 = 1"
	if not label:
		return "1 = 1"
	# A removed rule must never turn a filtered request into an unfiltered one.
	return rules[label].predicate(params) if label in rules else "1 = 0"


def booking_type_columns(rules: dict[str, BookingTypeRule], params: dict) -> str:
	return "".join(f"{rule.predicate(params)} as {rule.key}, " for rule in rules.values())


def set_booking_labels(rows: list, rules: dict[str, BookingTypeRule]) -> None:
	for row in rows:
		row["booking_types"] = [rule.label for rule in rules.values() if row.pop(rule.key)]
