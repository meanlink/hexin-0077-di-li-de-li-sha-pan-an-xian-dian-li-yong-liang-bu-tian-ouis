"""Issue ledger and grade-pooling allocation.

Rules (see task specification):

* A refill round never mixes particle grades.  All per-grade estimates come
  from the same fitting run (``fill_projections.alternative_grades``).
* A grade is eligible only when the stores of that grade can assemble the
  grade's estimated grams while every store keeps its ``control_reserve_g``
  comparison portion untouched.
* Among eligible grades the one with the smallest estimate is chosen; stores
  of that grade are consumed in ascending store-code order until the required
  grams are assembled.  Every deduction and ledger line is written in one
  transaction ("一起出账").
* Selection and allocation happen on stock locked at issue time.  If the
  dose cannot be fully assembled the whole transaction rolls back and not a
  gram is issued.
* Repeating the issue call for the same round replays the stored order and
  never deducts stock twice.
"""

from pydantic import BaseModel, Field

from core.errors import DomainError
from domain.training import GRADES


class IssueForm(BaseModel):
    # New rule-based calls omit quantity_g and the dose is the selected
    # grade's fitted estimate.  The field stays accepted for explicit-dose
    # callers: it becomes the grams to assemble through the same pooling
    # rules (grade choice still follows the smallest-estimate rule).
    quantity_g: int | None = Field(default=None, gt=0, le=5000)
    idempotency_key: str | None = Field(default=None, max_length=120)


def movement_rows(conn, ref):
    """All per-store issue/return rows for a round, ordered for display."""
    return conn.execute(
        """
        SELECT m.round_ref, m.kind, m.store_code, m.bag_no,
               m.quantity_g, m.balance_g, m.actor,
               s.grain_grade AS grade, s.code AS store_code_alias
        FROM granule_movements m
        LEFT JOIN grain_stores s ON s.code = m.store_code
        WHERE m.round_ref = %s
        ORDER BY m.kind, m.store_code
        """,
        (ref,),
    ).fetchall()


def issue_lines(conn, ref):
    return conn.execute(
        """
        SELECT m.*, s.grain_grade AS grade
        FROM granule_movements m
        JOIN grain_stores s ON s.code = m.store_code
        WHERE m.round_ref = %s AND m.kind = 'issue'
        ORDER BY m.store_code
        """,
        (ref,),
    ).fetchall()


def lock_all_stores(conn):
    """Lock every store row in code order so concurrent issues serialize."""
    return conn.execute(
        "SELECT * FROM grain_stores ORDER BY code FOR UPDATE"
    ).fetchall()


def _allocatable(store_row):
    return int(store_row["available_g"]) - int(store_row["control_reserve_g"])


def plan_allocation(stores, alternatives, requested_g=None):
    """Choose a grade and build the ordered per-store allocation plan.

    Returns ``None`` when no grade can be assembled in full.
    """
    by_grade = {grade: [] for grade in GRADES}
    for store in stores:
        by_grade.setdefault(store["grain_grade"], []).append(store)

    required_by_grade = {}
    feasible = []
    for grade in GRADES:
        estimate = int(alternatives[grade])
        required = int(requested_g) if requested_g is not None else estimate
        if required <= 0:
            continue
        pool_cap = sum(max(0, _allocatable(s)) for s in by_grade.get(grade, []))
        required_by_grade[grade] = required
        if pool_cap >= required:
            feasible.append(grade)

    if not feasible:
        return None

    # Smallest estimate wins; canonical grade order is the deterministic
    # tie-break for engineered fixtures with equal estimates.
    chosen = min(
        feasible,
        key=lambda grade: (int(alternatives[grade]), GRADES.index(grade)),
    )
    required = required_by_grade[chosen]

    lines = []
    remaining = required
    for store in sorted(by_grade.get(chosen, []), key=lambda row: row["code"]):
        cap = max(0, _allocatable(store))
        if cap <= 0 or remaining <= 0:
            continue
        take = min(remaining, cap)
        lines.append({
            "store_code": store["code"],
            "grade": chosen,
            "quantity_g": int(take),
            "control_reserve_g": int(store["control_reserve_g"]),
            "available_before_g": int(store["available_g"]),
        })
        remaining -= take

    if remaining != 0 or not lines:
        return None

    return {
        "selected_grade": chosen,
        "estimate_g": int(alternatives[chosen]),
        "required_g": required,
        "total_issued_g": required,
        "lines": lines,
    }


def _post_line(conn, ref, store_code, kind, amount, actor, bag_no=None):
    next_available = conn.execute(
        "UPDATE grain_stores SET available_g = available_g + %s "
        "WHERE code = %s RETURNING available_g",
        (-int(amount) if kind == "issue" else int(amount), store_code),
    ).fetchone()["available_g"]
    return conn.execute(
        """
        INSERT INTO granule_movements
            (round_ref, kind, store_code, bag_no, quantity_g, balance_g, actor)
        VALUES (%s, %s, %s, %s, %s, %s, %s)
        RETURNING *
        """,
        (ref, kind, store_code, bag_no, int(amount), int(next_available), actor),
    ).fetchone()


def issue_aggregate(conn, ref):
    """Reconstruct the issuing document for a round that already issued."""
    order = conn.execute(
        "SELECT * FROM round_issue_orders WHERE round_ref = %s", (ref,),
    ).fetchone()
    lines = issue_lines(conn, ref)
    if not lines:
        return None
    allocations = [
        {
            "store_code": line["store_code"],
            "grain_grade": line["grade"],
            "quantity_g": int(line["quantity_g"]),
            "balance_g": int(line["balance_g"]),
            "bag_no": line["bag_no"],
        }
        for line in lines
    ]
    total = sum(item["quantity_g"] for item in allocations)
    grade = order["selected_grade"] if order else lines[0]["grade"]
    estimate = int(order["estimate_g"]) if order else None
    document = {
        "round_ref": ref,
        "status": "issued",
        "selected_grade": grade,
        "grade": grade,
        "chosen_grade": grade,
        "estimate_g": estimate,
        "estimated_g": estimate,
        "selected_estimate_g": estimate,
        "required_g": int(order["required_g"]) if order else total,
        "quantity_g": int(order["required_g"]) if order else total,
        "total_issued_g": total,
        "issued_g": total,
        "allocations": allocations,
        "lines": allocations,
        "store_allocations": allocations,
        "idempotency_key": order["idempotency_key"] if order else None,
        "actor": order["actor"] if order else lines[0]["actor"],
        "created_at": order["created_at"] if order else None,
        "replayed": True,
    }
    return document


def issue(conn, ref, form, actor, idempotency_key=None):
    # Lock the round row first: concurrent retries of the same 补填单 queue
    # here and then observe the committed order.
    round_row = conn.execute(
        "SELECT * FROM fill_rounds WHERE ref = %s FOR UPDATE", (ref,),
    ).fetchone()
    if round_row is None:
        raise DomainError(404, "Bank infill round not found")

    key = idempotency_key or (form.idempotency_key if form is not None else None)

    existing = issue_aggregate(conn, ref)
    if existing is not None:
        if key is not None:
            # A retry carrying the same key replays; a key reused on another
            # round is a client error surfaced by the unique index too.
            stored = conn.execute(
                "SELECT round_ref FROM round_issue_orders WHERE idempotency_key = %s",
                (key,),
            ).fetchone()
            if stored is not None and stored["round_ref"] != ref:
                raise DomainError(409, "Idempotency key was already used for another round")
        existing["replayed"] = True
        return existing, True

    if key is not None:
        clash = conn.execute(
            "SELECT round_ref FROM round_issue_orders WHERE idempotency_key = %s",
            (key,),
        ).fetchone()
        if clash is not None:
            # Same key but no order on this round yet cannot happen for the
            # same key unless it belonged to another round.
            raise DomainError(409, "Idempotency key was already used for another round")

    projection = conn.execute(
        "SELECT * FROM fill_projections WHERE round_ref = %s", (ref,),
    ).fetchone()
    if projection is None:
        raise DomainError(404, "No infill material prediction for this survey")

    alternatives = projection["alternative_grades"]
    if isinstance(alternatives, str):  # defensive: jsonb normally decodes
        import json
        alternatives = json.loads(alternatives)

    stores = lock_all_stores(conn)
    plan = plan_allocation(
        stores, alternatives,
        requested_g=form.quantity_g if form is not None else None,
    )
    if plan is None:
        raise DomainError(
            409,
            "No particle grade can be assembled from stores after reserving "
            "the comparison portion; no material was issued",
        )

    for line in plan["lines"]:
        _post_line(
            conn, ref, line["store_code"], "issue", line["quantity_g"], actor,
        )

    # A unique violation here (same idempotency key used concurrently by
    # another round) aborts the whole transaction and rolls back the deductions.
    conn.execute(
        """
        INSERT INTO round_issue_orders
            (round_ref, idempotency_key, selected_grade, estimate_g,
             required_g, total_issued_g, requested_quantity_g, actor)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
        """,
        (ref, key, plan["selected_grade"], plan["estimate_g"],
         plan["required_g"], plan["total_issued_g"],
         form.quantity_g if form is not None else None, actor),
    )

    aggregate = issue_aggregate(conn, ref)
    aggregate["replayed"] = False
    return aggregate, False
