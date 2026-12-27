from datetime import datetime
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator


# --- Auth ---
class RegisterRequest(BaseModel):
    email: EmailStr
    name: str = Field(min_length=1, max_length=160)
    password: str = Field(min_length=6, max_length=128)
    role: Literal["customer", "restaurant", "rider"] = "customer"
    lat: float | None = Field(default=None, ge=-90, le=90)
    lng: float | None = Field(default=None, ge=-180, le=180)
    capacity: int = Field(default=2, ge=1, le=10)
    restaurant_name: str | None = Field(default=None, max_length=200)


class LoginRequest(BaseModel):
    email: EmailStr
    password: str = Field(min_length=1)


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    user_id: str
    role: str
    restaurant_id: str | None = None
    rider_id: str | None = None


class UserOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    email: str
    name: str
    role: str
    restaurant_id: str | None = None
    rider_id: str | None = None


# --- Geo ---
class GeoPoint(BaseModel):
    lat: float = Field(ge=-90, le=90)
    lng: float = Field(ge=-180, le=180)


# --- Restaurants ---
class RestaurantCreate(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    address: str | None = Field(default=None, max_length=500)
    lat: float = Field(ge=-90, le=90)
    lng: float = Field(ge=-180, le=180)
    avg_prep_minutes: int = Field(default=12, ge=1, le=120)


class RestaurantOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    name: str
    address: str | None = None
    lat: float
    lng: float
    avg_prep_minutes: int
    is_open: bool


# --- Riders ---
class RiderLocationRequest(BaseModel):
    lat: float = Field(ge=-90, le=90)
    lng: float = Field(ge=-180, le=180)
    timestamp: datetime | None = None


class RiderAvailabilityRequest(BaseModel):
    is_available: bool


class RiderOut(BaseModel):
    id: str
    name: str
    capacity: int
    reserved_count: int
    active_count: int
    available_capacity: int
    is_available: bool
    is_online: bool
    last_lat: float | None = None
    last_lng: float | None = None
    last_seen_at: datetime | None = None


class OfferItemOut(BaseModel):
    offer_id: str
    order_id: str
    rider_id: str
    status: str
    attempt_no: int
    distance_km: float | None = None
    expires_at: datetime
    created_at: datetime


class RiderOffersResponse(BaseModel):
    offers: list[OfferItemOut]


class OfferActionResponse(BaseModel):
    offer_id: str
    order_id: str
    rider_id: str
    offer_status: str
    order_status: str
    assignment_status: str
    message: str


# --- Orders ---
class OrderItemIn(BaseModel):
    name: str = Field(min_length=1, max_length=160)
    qty: int = Field(ge=1, le=100)
    price: float = Field(ge=0)


class OrderCreateRequest(BaseModel):
    restaurant_id: str
    items: list[OrderItemIn] = Field(min_length=1)
    delivery_lat: float | None = Field(default=None, ge=-90, le=90)
    delivery_lng: float | None = Field(default=None, ge=-180, le=180)
    delivery_address: str | None = Field(default=None, max_length=500)
    total: float | None = Field(default=None, ge=0)
    currency: str = Field(default="INR", max_length=8)

    @field_validator("total")
    @classmethod
    def _round_total(cls, v: float | None) -> float | None:
        return round(v, 2) if v is not None else None


class OrderStatusUpdateRequest(BaseModel):
    status: Literal["ACCEPTED", "READY", "PICKED_UP", "DELIVERED", "CANCELLED"]
    reason: str | None = Field(default=None, max_length=255)


class OrderEventOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    event_type: str
    actor_id: str | None = None
    actor_role: str | None = None
    payload: dict[str, Any]
    created_at: datetime


class EtaInfo(BaseModel):
    minutes: float | None = None
    distance_km: float | None = None
    model: str = "haversine_x1.25_urban_speed_fallback"
    speed_kmh: float = 25.0
    note: str = "Estimated using straight-line Haversine distance * 1.25 road factor; not live traffic."


class OrderOut(BaseModel):
    id: str
    customer_id: str
    restaurant_id: str
    assigned_rider_id: str | None = None
    status: str
    payment_status: str
    assignment_status: str
    total: float
    currency: str
    items: list[dict[str, Any]]
    delivery_lat: float
    delivery_lng: float
    delivery_address: str | None = None
    dispatch_attempts: int
    eta: EtaInfo | None = None
    rider_location: dict[str, Any] | None = None
    created_at: datetime
    updated_at: datetime
    accepted_at: datetime | None = None
    ready_at: datetime | None = None
    assigned_at: datetime | None = None
    picked_up_at: datetime | None = None
    delivered_at: datetime | None = None
    cancelled_at: datetime | None = None
    events: list[OrderEventOut] = Field(default_factory=list)


# --- Payments ---
class PaymentWebhookData(BaseModel):
    order_id: str
    amount: float = Field(ge=0)


class PaymentWebhookPayload(BaseModel):
    id: str = Field(min_length=1, max_length=128)
    type: str = Field(min_length=1, max_length=64)
    data: PaymentWebhookData


# --- Support ---
class SupportAskRequest(BaseModel):
    order_id: str
    question: str = Field(min_length=1, max_length=1000)


class SupportAskResponse(BaseModel):
    order_id: str | None = None
    question: str
    answer: str
    delay_classification: str
    evidence: dict[str, Any]
    grounded: bool = True


# --- Evaluator ---
class EvalActorsRequest(BaseModel):
    riders: int = Field(default=5, ge=0, le=200)
    restaurants: int = Field(default=2, ge=0, le=50)
    customers: int = Field(default=5, ge=0, le=200)
    near: GeoPoint
    rider_capacity: int = Field(default=2, ge=1, le=10)


class EvalActorRecord(BaseModel):
    id: str
    user_id: str
    email: str
    name: str
    token: str
    capacity: int | None = None
    lat: float | None = None
    lng: float | None = None


class EvalActorsResponse(BaseModel):
    riders: list[EvalActorRecord]
    restaurants: list[EvalActorRecord]
    customers: list[EvalActorRecord]
    admin_token: str


def decimal_to_float(val: Decimal | float | int) -> float:
    return round(float(val), 2)
