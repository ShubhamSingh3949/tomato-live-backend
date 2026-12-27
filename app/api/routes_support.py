from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.api.deps import AuthContext, get_current_user
from app.core.database import get_db
from app.core.exceptions import ForbiddenError
from app.models.entities import Order, UserRole
from app.schemas.api import SupportAskRequest, SupportAskResponse
from app.services.support import answer_support_question

router = APIRouter(prefix="/api/support", tags=["AI Support"])


@router.post("/ask", response_model=SupportAskResponse)
def ask_support(
    payload: SupportAskRequest,
    ctx: AuthContext = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    order = db.get(Order, payload.order_id)
    if order is not None and ctx.role != UserRole.ADMIN.value:
        allowed = (
            (ctx.role == UserRole.CUSTOMER.value and order.customer_id == ctx.user_id)
            or (ctx.role == UserRole.RESTAURANT.value and order.restaurant_id == ctx.restaurant_id)
            or (ctx.role == UserRole.RIDER.value and order.assigned_rider_id == ctx.rider_id)
        )
        if not allowed:
            raise ForbiddenError("Not authorized to query support for this order")

    return answer_support_question(db=db, order_id=payload.order_id, question=payload.question)
