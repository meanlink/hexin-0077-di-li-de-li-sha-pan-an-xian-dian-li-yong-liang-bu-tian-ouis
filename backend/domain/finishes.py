from decimal import Decimal

from pydantic import BaseModel, Field

from core.errors import DomainError
from domain.inventory import bank
from domain.movements import _post_line, issue_lines, movement_rows
from domain.surveys import lookup, raw_depths


class ReturnLineForm(BaseModel):
    store_code: str = Field(min_length=1, max_length=40)
    returned_g: int = Field(gt=0, le=5000)
    bag_no: str | None = Field(default=None, max_length=80)


class FinishForm(BaseModel):
    after_left_mm: Decimal = Field(ge=0, le=20, decimal_places=2)
    after_center_mm: Decimal = Field(ge=0, le=20, decimal_places=2)
    after_right_mm: Decimal = Field(ge=0, le=20, decimal_places=2)
    # Legacy single-total handback.  With one issuing store it returns there;
    # with several issuing stores the total is split by issued share.
    returned_g: int | None = Field(default=None, ge=0, le=5000)
    # Bag-level handback: each line goes back to the store that issued it.
    returns: list[ReturnLineForm] | None = None
    return_lines: list[ReturnLineForm] | None = None


def _distribute_total(total, issue_rows):
    """Split a round-level return total across issuing stores by share.

    Largest-remainder integer allocation keeps the sum exactly ``total`` and
    never returns more than a store issued.
    """
    shares = [
        {"store_code": row["store_code"], "issued_g": int(row["quantity_g"])}
        for row in issue_rows
    ]
    issued_total = sum(item["issued_g"] for item in shares)
    if total <= 0:
        return []
    if len(shares) == 1:
        return [{"store_code": shares[0]["store_code"], "quantity_g": min(total, shares[0]["issued_g"])}]

    raw = [total * item["issued_g"] / issued_total for item in shares]
    amounts = [int(value) for value in raw]  # floor
    remainder = total - sum(amounts)
    order = sorted(range(len(shares)), key=lambda i: (-(raw[i] - amounts[i]), shares[i]["store_code"]))
    for idx in order:
        if remainder <= 0:
            break
        if amounts[idx] < shares[idx]["issued_g"]:
            amounts[idx] += 1
            remainder -= 1
    return [
        {"store_code": item["store_code"], "quantity_g": amount}
        for item, amount in zip(shares, amounts) if amount > 0
    ]


def _resolve_return_specs(form, issue_rows):
    explicit = []
    for field_name in ("returns", "return_lines"):
        value = getattr(form, field_name)
        if value:
            explicit.extend(value)

    issued_by_store = {}
    for row in issue_rows:
        issued_by_store[row["store_code"]] = (
            issued_by_store.get(row["store_code"], 0) + int(row["quantity_g"])
        )

    specs = []
    if explicit:
        aggregated = {}
        bag_by_store = {}
        for line in explicit:
            if line.store_code not in issued_by_store:
                raise DomainError(
                    409,
                    f"Return store {line.store_code} did not issue material for this round",
                )
            aggregated[line.store_code] = aggregated.get(line.store_code, 0) + line.returned_g
            if line.bag_no:
                bag_by_store.setdefault(line.store_code, line.bag_no)
        for store_code, amount in aggregated.items():
            if amount > issued_by_store[store_code]:
                raise DomainError(
                    409,
                    f"Cannot return {amount} g to {store_code}: only "
                    f"{issued_by_store[store_code]} g was issued from that store",
                )
            specs.append({
                "store_code": store_code,
                "quantity_g": amount,
                "bag_no": bag_by_store.get(store_code),
            })
        explicit_total = sum(item["quantity_g"] for item in specs)
        if form.returned_g is not None and form.returned_g != explicit_total:
            raise DomainError(
                400,
                f"returned_g ({form.returned_g}) must equal the sum of return "
                f"lines ({explicit_total})",
            )
        return specs

    total = form.returned_g or 0
    return _distribute_total(total, issue_rows)


def finish(conn, ref, form, actor):
    row = lookup(conn, ref, lock=True)
    already = conn.execute(
        "SELECT 1 FROM fill_finishes WHERE round_ref = %s", (ref,),
    ).fetchone()
    if already is not None:
        raise DomainError(409, "This shoreline already has a completion report")

    issue_rows = issue_lines(conn, ref)
    if not issue_rows:
        raise DomainError(409, "Issue infill material before reporting completion")

    total_issued = sum(int(line["quantity_g"]) for line in issue_rows)
    specs = _resolve_return_specs(form, issue_rows)
    total_returned = sum(item["quantity_g"] for item in specs)
    used = total_issued - total_returned
    if used <= 0:
        raise DomainError(409, "Returned material must be smaller than the issued dose")

    measured = [form.after_left_mm, form.after_center_mm, form.after_right_mm]
    before = raw_depths(row)
    bank_row = bank(conn, row["bank_code"])
    meets = max(measured) <= bank_row["finish_limit_mm"] and all(
        after <= before_value for after, before_value in zip(measured, before)
    )
    record = conn.execute(
        """
        INSERT INTO fill_finishes
            (round_ref,after_left_mm,after_center_mm,after_right_mm,used_g,condition,checked_by)
        VALUES (%s,%s,%s,%s,%s,%s,%s) RETURNING *
        """,
        (ref, *measured, used, "level" if meets else "residual_trough", actor),
    ).fetchone()

    returns = []
    for spec in sorted(specs, key=lambda item: item["store_code"]):
        returns.append(_post_line(
            conn, ref, spec["store_code"], "return",
            spec["quantity_g"], actor, spec.get("bag_no"),
        ))

    return {
        "finish": record,
        "returns": [dict(row) for row in returns],
        # Backward-compatible single-return shape for the one-store case.
        "return": dict(returns[0]) if len(returns) == 1 else [dict(row) for row in returns],
        "returned_g": total_returned,
        "total_issued_g": total_issued,
        "used_g": used,
    }


def store_ledger(conn, ref):
    """Per-store issue/return reconciliation for one refill order."""
    rows = movement_rows(conn, ref)
    groups = {}
    for movement in rows:
        code = movement["store_code"]
        if code is None:  # legacy rows predating the per-store ledger
            continue
        group = groups.setdefault(code, {
            "store_code": code,
            "grain_grade": movement["grade"],
            "issued_g": 0,
            "returned_g": 0,
            "net_used_g": 0,
            "issue_lines": [],
            "return_lines": [],
        })
        entry = {
            "quantity_g": int(movement["quantity_g"]),
            "balance_g": int(movement["balance_g"]),
            "bag_no": movement["bag_no"],
            "actor": movement["actor"],
        }
        if movement["kind"] == "issue":
            group["issued_g"] += entry["quantity_g"]
            group["issue_lines"].append(entry)
        else:
            group["returned_g"] += entry["quantity_g"]
            group["return_lines"].append(entry)

    for group in groups.values():
        group["net_used_g"] = group["issued_g"] - group["returned_g"]
        store_row = conn.execute(
            "SELECT code, grain_grade, available_g, control_reserve_g "
            "FROM grain_stores WHERE code = %s",
            (group["store_code"],),
        ).fetchone()
        if store_row is not None:
            group["current_available_g"] = int(store_row["available_g"])
            group["control_reserve_g"] = int(store_row["control_reserve_g"])
            group["allocatable_g"] = int(
                store_row["available_g"] - store_row["control_reserve_g"]
            )
    return [groups[code] for code in sorted(groups)]


def ledger(conn, ref):
    round_row = lookup(conn, ref)
    projection = conn.execute(
        "SELECT * FROM fill_projections WHERE round_ref = %s", (ref,),
    ).fetchone()
    order = conn.execute(
        "SELECT * FROM round_issue_orders WHERE round_ref = %s", (ref,),
    ).fetchone()
    finish_row = conn.execute(
        "SELECT * FROM fill_finishes WHERE round_ref = %s", (ref,),
    ).fetchone()
    stores = store_ledger(conn, ref)
    movements = movement_rows(conn, ref)

    selected_grade = order["selected_grade"] if order else (
        stores[0]["grain_grade"] if stores else None
    )
    estimate_g = None
    if projection is not None:
        alternatives = projection["alternative_grades"]
        if isinstance(alternatives, str):
            import json
            alternatives = json.loads(alternatives)
        if selected_grade is not None:
            estimate_g = int(alternatives[selected_grade])
        else:
            estimate_g = int(projection["target_g"])

    total_issued = sum(item["issued_g"] for item in stores)
    total_returned = sum(item["returned_g"] for item in stores)

    issue_document = None
    if order is not None or stores:
        issue_document = {
            "selected_grade": selected_grade,
            "grade": selected_grade,
            "estimate_g": estimate_g,
            "estimated_g": estimate_g,
            "required_g": int(order["required_g"]) if order else total_issued,
            "total_issued_g": total_issued,
            "issued_g": total_issued,
            "allocations": [
                {
                    "store_code": group["store_code"],
                    "grain_grade": group["grain_grade"],
                    "quantity_g": group["issued_g"],
                    "issued_g": group["issued_g"],
                    "returned_g": group["returned_g"],
                    "balance_g": group["issue_lines"][-1]["balance_g"]
                    if group["issue_lines"] else None,
                }
                for group in stores
            ],
            "lines": [
                {
                    "store_code": group["store_code"],
                    "grain_grade": group["grain_grade"],
                    "quantity_g": group["issued_g"],
                    "balance_g": group["issue_lines"][-1]["balance_g"]
                    if group["issue_lines"] else None,
                }
                for group in stores
            ],
        }

    return {
        **round_row,
        "projection": projection,
        "target_g": int(projection["target_g"]) if projection is not None else None,
        "alternative_grades": projection["alternative_grades"] if projection is not None else None,
        "selected_grade": selected_grade,
        "chosen_grade": selected_grade,
        "grade": selected_grade,
        "estimate_g": estimate_g,
        "estimated_g": estimate_g,
        "selected_estimate_g": estimate_g,
        "total_issued_g": total_issued,
        "issued_g": total_issued,
        "total_returned_g": total_returned,
        "returned_g": total_returned,
        "net_used_g": int(finish_row["used_g"]) if finish_row else (
            total_issued - total_returned if total_issued else None
        ),
        "used_g": int(finish_row["used_g"]) if finish_row else (
            total_issued - total_returned if total_issued else None
        ),
        "issue": issue_document,
        "allocations": issue_document["allocations"] if issue_document else [],
        "store_ledger": stores,
        "store_movements": stores,
        "stores": stores,
        "movements": [dict(row) for row in movements],
        "finish": finish_row,
    }


def witness(conn, ref, actor):
    lookup(conn, ref, lock=True)
    result = conn.execute("SELECT * FROM fill_finishes WHERE round_ref=%s", (ref,)).fetchone()
    if not result or result["condition"] != "level":
        raise DomainError(409, "A measured level shoreline is required before witnessing")
    if result["witnessed_by"]:
        return result
    return conn.execute(
        "UPDATE fill_finishes SET witnessed_by=%s WHERE round_ref=%s RETURNING *", (actor, ref),
    ).fetchone()
