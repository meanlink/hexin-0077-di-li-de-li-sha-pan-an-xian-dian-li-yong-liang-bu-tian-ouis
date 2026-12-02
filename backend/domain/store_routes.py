from pydantic import BaseModel, Field

from fastapi import APIRouter, Depends

from core.access import allow
from core.db import transaction
from core.errors import DomainError

router = APIRouter(tags=["Granule stores"])

GRADE_VALUES = ("fine", "medium", "coarse")


class StoreForm(BaseModel):
    code: str = Field(pattern=r"^[A-Z][A-Z0-9-]{2,23}$")
    grain_grade: str
    available_g: int = Field(ge=0, le=1_000_000)
    control_reserve_g: int = Field(gt=0, le=1_000_000)


@router.get("/stores")
def list_stores(_user=Depends(allow())):
    with transaction() as conn:
        rows = conn.execute(
            """
            SELECT code, grain_grade, available_g, control_reserve_g,
                   (available_g - control_reserve_g) AS allocatable_g
            FROM grain_stores
            ORDER BY code
            """,
        ).fetchall()
        return {"count": len(rows), "stores": [dict(row) for row in rows]}


@router.post("/stores", status_code=201)
def create_store(form: StoreForm, user=Depends(allow("admin"))):
    if form.grain_grade not in GRADE_VALUES:
        raise DomainError(422, "grain_grade must be one of fine, medium, coarse")
    if form.control_reserve_g > form.available_g:
        raise DomainError(422, "control_reserve_g cannot exceed available_g")
    with transaction() as conn:
        existing = conn.execute(
            "SELECT 1 FROM grain_stores WHERE code = %s", (form.code,),
        ).fetchone()
        if existing is not None:
            raise DomainError(409, "Teaching granule store already exists")
        row = conn.execute(
            """
            INSERT INTO grain_stores (code, grain_grade, available_g, control_reserve_g)
            VALUES (%s, %s, %s, %s) RETURNING *
            """,
            (form.code, form.grain_grade, form.available_g, form.control_reserve_g),
        ).fetchone()
        return dict(row)
