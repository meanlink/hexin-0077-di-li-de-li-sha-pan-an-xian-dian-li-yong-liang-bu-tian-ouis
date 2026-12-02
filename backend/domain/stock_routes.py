from fastapi import APIRouter, Body, Depends, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse

from core.access import allow
from core.db import transaction
from domain.finishes import FinishForm, finish, ledger, witness
from domain.movements import IssueForm, issue

router = APIRouter(prefix="/rounds", tags=["Issue, handback and level witness"])


@router.get("/{ref}")
def round_detail(ref: str, _user=Depends(allow())):
    with transaction() as conn:
        return ledger(conn, ref)


@router.post("/{ref}/issue")
def authorize_stock(
    ref: str,
    request: Request,
    form: IssueForm | None = Body(default=None),
    user=Depends(allow("admin")),
):
    idempotency_key = request.headers.get("idempotency-key")
    with transaction() as conn:
        result, replayed = issue(
            conn, ref, form, user["username"], idempotency_key=idempotency_key,
        )
    # Replaying an already-booked issue is an idempotent success; a newly
    # booked allocation is 201.  The route default status is overridden.
    return JSONResponse(
        status_code=200 if replayed else 201,
        content=jsonable_encoder(result),
    )


@router.post("/{ref}/finish", status_code=201)
def report_infill(ref: str, form: FinishForm, user=Depends(allow("operator"))):
    with transaction() as conn:
        return finish(conn, ref, form, user["username"])


@router.post("/{ref}/witness")
def confirm_result(ref: str, user=Depends(allow("admin"))):
    with transaction() as conn:
        return witness(conn, ref, user["username"])
