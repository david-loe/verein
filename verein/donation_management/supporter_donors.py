from __future__ import annotations

from datetime import date, timedelta
from typing import Any

import frappe
from frappe import _
from frappe.utils import cint, flt, now_datetime

from verein.donation_management.booking_types import (
	BookingTypeRule,
	booking_type_columns,
	booking_type_filter,
	get_booking_types,
	set_booking_labels,
)
from verein.donation_management.cost_center_dashboard import normalize_period
from verein.donation_management.doctype.supporter_contact_change_request.supporter_contact_change_request import (
	ALLOWED_CHANGE_FIELDS,
	make_change_request,
)
from verein.donation_management.permissions import get_descendant_cost_centers, has_cost_center_access

DEFAULT_PAGE_LENGTH = 100
MAX_PAGE_LENGTH = 500
DEFAULT_BOOKING_PAGE_LENGTH = 100


@frappe.whitelist()
def get_donors(
	cost_center: str,
	from_date: str | date | None = None,
	to_date: str | date | None = None,
	search: str | None = None,
	limit_start: int | str = 0,
	limit: int | str = DEFAULT_PAGE_LENGTH,
	order_by: str | None = "amount",
	order_direction: str | None = "desc",
	booking_type: str | None = None,
	without_booking_type: bool = False,
) -> dict[str, Any]:
	if not has_cost_center_access(cost_center):
		frappe.throw(_("You are not allowed to access this cost center."))

	from_date, to_date = normalize_period(from_date, to_date)
	cost_centers = get_descendant_cost_centers(cost_center)
	if not cost_centers:
		frappe.throw(_("Cost Center {0} was not found.").format(cost_center))

	limit_start = max(cint(limit_start), 0)
	limit = min(max(cint(limit or DEFAULT_PAGE_LENGTH), 1), MAX_PAGE_LENGTH)
	order_clause = get_order_clause(order_by, order_direction)
	rules = get_booking_types()
	rows, summary = get_donor_rows_and_summary(
		cost_centers, from_date, to_date, search, limit_start, limit + 1, order_clause, booking_type,
		without_booking_type=without_booking_type, rules=rules,
	)
	has_more = len(rows) > limit
	rows = rows[:limit]
	change_requests = get_latest_contact_change_requests([row.name for row in rows])
	for row in rows:
		row["latest_contact_change_request"] = change_requests.get(row.name)

	return {
		"cost_center": cost_center,
		"from_date": from_date.isoformat(),
		"to_date": to_date.isoformat(),
		"limit_start": limit_start,
		"limit": limit,
		"has_more": has_more,
		"next_limit_start": limit_start + len(rows),
		"summary": summary,
		"booking_type_options": list(rules),
		"donors": rows,
	}


def get_latest_contact_change_requests(supporters: list[str]) -> dict[str, dict[str, Any]]:
	if not supporters:
		return {}

	# Rank before applying the expiry rule so older requests never reappear.
	requests = frappe.db.sql(
		"""
		with ranked_requests as (
			select
				supporter, name, status, requested_on, reviewed_on,
				row_number() over (
					partition by supporter
					order by requested_on desc, creation desc, name desc
				) as request_rank
			from `tabSupporter Contact Change Request`
			where requested_by = %(user)s and supporter in %(supporters)s
		)
		select supporter, name, status, requested_on, reviewed_on
		from ranked_requests
		where request_rank = 1 and (
			status = 'Pending'
			or (status in ('Approved', 'Rejected') and reviewed_on >= %(cutoff)s)
		)
		""",
		{
			"user": frappe.session.user,
			"supporters": tuple(supporters),
			"cutoff": now_datetime() - timedelta(days=30),
		},
		as_dict=True,
	)
	return {row.pop("supporter"): row for row in requests}


def get_donor_rows_and_summary(
	cost_centers: list[str],
	from_date: date,
	to_date: date,
	search: str | None,
	limit_start: int,
	limit: int,
	order_clause: str,
	booking_type: str | None = None,
	without_booking_type: bool = False,
	*,
	rules: dict[str, BookingTypeRule],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
	conditions, supporter_conditions, values = get_donor_conditions(cost_centers, from_date, to_date, search)
	conditions += " and " + booking_type_filter(rules, booking_type, values, without_booking_type=without_booking_type)
	# A donor shows a type when at least one of the included bookings matches.
	type_flags = "".join(f"max({rule.predicate(values)}) as {rule.key}, " for rule in rules.values())
	type_columns = "".join(f"donor_totals.{rule.key}, " for rule in rules.values())
	rows = frappe.db.sql(
		f"""
		with donor_totals as (
			select
				{type_flags}
				`tabGL Entry`.`supporter`,
				sum(`tabGL Entry`.`credit` - `tabGL Entry`.`debit`) as amount,
				count(`tabGL Entry`.`name`) as booking_count,
				min(`tabGL Entry`.`posting_date`) as first_donation_date,
				max(`tabGL Entry`.`posting_date`) as last_donation_date
			from `tabGL Entry`
			inner join `tabAccount` on `tabAccount`.`name` = `tabGL Entry`.`account`
			where {conditions}
			group by `tabGL Entry`.`supporter`
			having amount > 0
		), donor_rows as (
			select
				{type_columns}
				`tabSupporter`.`name`,
				`tabSupporter`.`full_name`,
				`tabSupporter`.`status`,
				`tabSupporter`.`contact_status_details`,
				`tabSupporter`.`first_name`,
				`tabSupporter`.`last_name`,
				`tabSupporter`.`email_address`,
				`tabSupporter`.`phone`,
				`tabSupporter`.`address_line_1`,
				`tabSupporter`.`address_line_2`,
				`tabSupporter`.`postal_code`,
				`tabSupporter`.`city`,
				`tabSupporter`.`country`,
				`tabSupporter`.`contact_or_address_modified`,
				`donor_totals`.`amount`,
				`donor_totals`.`booking_count`,
				`donor_totals`.`first_donation_date`,
				`donor_totals`.`last_donation_date`,
				count(*) over () as donor_count,
				sum(`donor_totals`.`amount`) over () as summary_amount
			from donor_totals
			inner join `tabSupporter` on `tabSupporter`.`name` = `donor_totals`.`supporter`
			where {supporter_conditions}
		)
		select * from donor_rows
		order by {order_clause}
		limit %(limit)s offset %(limit_start)s
		""",
		{**values, "limit": limit, "limit_start": limit_start},
		as_dict=True,
	)
	summary = get_summary_from_donor_rows(rows)
	if not rows and limit_start:
		summary = get_donor_summary(conditions, supporter_conditions, values)
	set_booking_labels(rows, rules)
	status_colors = {state.title: state.color for state in frappe.get_meta("Supporter").states}
	for row in rows:
		row["status_color"] = status_colors.get(row.status) if row.status else None
		row["amount"] = flt(row.amount)
		row["booking_count"] = cint(row.booking_count)
		row.pop("donor_count", None)
		row.pop("summary_amount", None)
	return rows, summary


def get_summary_from_donor_rows(rows: list[dict[str, Any]]) -> dict[str, Any]:
	if not rows:
		return {"donor_count": 0, "amount": 0.0}
	return {"donor_count": cint(rows[0].donor_count), "amount": flt(rows[0].summary_amount)}


def get_donor_summary(conditions: str, supporter_conditions: str, values: dict[str, Any]) -> dict[str, Any]:
	row = frappe.db.sql(
		f"""
		with donor_totals as (
			select
				`tabGL Entry`.`supporter`,
				sum(`tabGL Entry`.`credit` - `tabGL Entry`.`debit`) as amount
			from `tabGL Entry`
			inner join `tabAccount` on `tabAccount`.`name` = `tabGL Entry`.`account`
			where {conditions}
			group by `tabGL Entry`.`supporter`
			having amount > 0
		)
		select count(*) as donor_count, sum(`donor_totals`.`amount`) as amount
		from donor_totals
		inner join `tabSupporter` on `tabSupporter`.`name` = `donor_totals`.`supporter`
		where {supporter_conditions}
		""",
		values,
		as_dict=True,
	)[0]
	return {"donor_count": cint(row.donor_count), "amount": flt(row.amount)}


def get_donor_conditions(
	cost_centers: list[str],
	from_date: date,
	to_date: date,
	search: str | None,
) -> tuple[str, str, dict[str, Any]]:
	conditions = [
		"`tabGL Entry`.`is_cancelled` = 0",
		"`tabGL Entry`.`cost_center` in %(cost_centers)s",
		"`tabGL Entry`.`posting_date` between %(from_date)s and %(to_date)s",
		"`tabGL Entry`.`supporter` is not null",
		"`tabGL Entry`.`supporter` != ''",
		"`tabAccount`.`root_type` = 'Income'",
	]
	values: dict[str, Any] = {
		"cost_centers": tuple(cost_centers),
		"from_date": from_date,
		"to_date": to_date,
	}
	supporter_conditions = "1 = 1"
	if search and search.strip():
		supporter_conditions = """(
				`tabSupporter`.`name` like %(search)s
				or `tabSupporter`.`full_name` like %(search)s
				or `tabSupporter`.`email_address` like %(search)s
				or `tabSupporter`.`city` like %(search)s
			)"""
		values["search"] = f"%{search.strip()}%"
	return " and ".join(conditions), supporter_conditions, values


def get_order_clause(order_by: str | None, order_direction: str | None) -> str:
	order_columns = {
		"full_name": "coalesce(`full_name`, `name`)",
		"amount": "amount",
		"first_donation_date": "first_donation_date",
		"last_donation_date": "last_donation_date",
		"booking_count": "booking_count",
		"contact_or_address_modified": "`contact_or_address_modified`",
	}
	if order_by not in order_columns:
		order_by = "amount"
		order_direction = "desc"
	direction = "asc" if (order_direction or "").lower() == "asc" else "desc"
	return f"{order_columns[order_by]} {direction}, coalesce(`full_name`, `name`) asc, `name` asc"


@frappe.whitelist()
def get_donor_bookings(
	supporter: str,
	cost_center: str,
	from_date: str | date | None = None,
	to_date: str | date | None = None,
	limit_start: int | str = 0,
	limit: int | str = DEFAULT_BOOKING_PAGE_LENGTH,
	booking_type: str | None = None,
	without_booking_type: bool = False,
) -> dict[str, Any]:
	if not has_cost_center_access(cost_center):
		frappe.throw(_("You are not allowed to access this cost center."))

	from_date, to_date = normalize_period(from_date, to_date)
	cost_centers = get_descendant_cost_centers(cost_center)
	if not cost_centers:
		frappe.throw(_("Cost Center {0} was not found.").format(cost_center))

	limit_start = max(cint(limit_start), 0)
	limit = min(max(cint(limit or DEFAULT_BOOKING_PAGE_LENGTH), 1), MAX_PAGE_LENGTH)
	rows = get_donor_booking_rows(
		supporter, cost_centers, from_date, to_date, limit_start, limit + 1, booking_type,
		without_booking_type=without_booking_type,
	)
	has_more = len(rows) > limit
	rows = rows[:limit]

	return {
		"supporter": supporter,
		"cost_center": cost_center,
		"from_date": from_date.isoformat(),
		"to_date": to_date.isoformat(),
		"limit_start": limit_start,
		"limit": limit,
		"has_more": has_more,
		"next_limit_start": limit_start + len(rows),
		"bookings": rows,
	}


def get_donor_booking_rows(
	supporter: str,
	cost_centers: list[str],
	from_date: date,
	to_date: date,
	limit_start: int,
	limit: int,
	booking_type: str | None = None,
	without_booking_type: bool = False,
) -> list[dict[str, Any]]:
	rules = get_booking_types()
	values = {}
	condition = booking_type_filter(rules, booking_type, values, without_booking_type=without_booking_type)
	columns = booking_type_columns(rules, values)
	rows = frappe.db.sql(
		f"""
		select
			{columns}
			`tabGL Entry`.`name`,
			`tabGL Entry`.`posting_date`,
			`tabGL Entry`.`cost_center`,
			`tabCost Center`.`cost_center_name`,
			`tabGL Entry`.`account`,
			`tabAccount`.`account_name`,
			`tabGL Entry`.`voucher_type`,
			`tabGL Entry`.`voucher_no`,
			`tabGL Entry`.`remarks`,
			`tabGL Entry`.`credit` - `tabGL Entry`.`debit` as amount
		from `tabGL Entry`
		inner join `tabAccount` on `tabAccount`.`name` = `tabGL Entry`.`account`
		left join `tabCost Center` on `tabCost Center`.`name` = `tabGL Entry`.`cost_center`
		where
			`tabGL Entry`.`is_cancelled` = 0
			and `tabGL Entry`.`supporter` = %(supporter)s
			and `tabGL Entry`.`cost_center` in %(cost_centers)s
			and `tabGL Entry`.`posting_date` between %(from_date)s and %(to_date)s
			and `tabAccount`.`root_type` = 'Income'
			and {condition}
		order by
			`tabGL Entry`.`posting_date` desc,
			`tabGL Entry`.`creation` desc,
			`tabGL Entry`.`name` desc
		limit %(limit)s offset %(limit_start)s
		""",
		{
			**values,
			"supporter": supporter,
			"cost_centers": tuple(cost_centers),
			"from_date": from_date,
			"to_date": to_date,
			"limit": limit,
			"limit_start": limit_start,
		},
		as_dict=True,
	)
	set_booking_labels(rows, rules)
	for row in rows:
		row["amount"] = flt(row.amount)
	return rows


@frappe.whitelist()
def create_contact_change_request(
	supporter: str,
	cost_center: str,
	from_date: str | None = None,
	to_date: str | None = None,
	changes: dict[str, Any] | str | None = None,
) -> dict[str, Any]:
	doc = make_change_request(
		supporter=supporter,
		cost_center=cost_center,
		from_date=from_date,
		to_date=to_date,
		changes=changes or {},
	)
	return {"name": doc.name, "status": doc.status}


@frappe.whitelist()
def get_change_fields() -> list[dict[str, str]]:
	return [{"fieldname": fieldname, "label": label} for fieldname, label in ALLOWED_CHANGE_FIELDS.items()]
