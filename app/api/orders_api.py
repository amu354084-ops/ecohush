from __future__ import annotations

import json
import time
from datetime import date, datetime, time as datetime_time, timedelta
from decimal import Decimal
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field
from sqlalchemy import exists, func, select
from sqlalchemy.orm import selectinload
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.auth_dependencies import ALL_PERMISSIONS, SECTION_DEFAULT_ROLES, current_user, get_session, require_roles, require_section, user_permissions
from app.models.schema import Counterparty, Item, ItemType, Order, OrderItem, OrderPaymentType, OrderStatus, Sale, User, WarehouseType
from app.services.auth import create_token, hash_password, verify_password
from app.services.debtors import client_debt_total
from app.services.invoice import invoice_html
from app.services.timezone import get_app_timezone, to_db_datetime
from app.services.orders import _recover_legacy_sale_id, accept_order, create_order, delete_order, reject_order, reverse_delivered_order, transition_order, update_order

router = APIRouter()
_login_failures: dict[str, list[float]] = {}
LOGIN_WINDOW_SECONDS = 60
LOGIN_MAX_FAILURES = 10


class LoginRequest(BaseModel):
    username: str
    password: str


class OrderItemRequest(BaseModel):
    item_id: int = Field(gt=0)
    quantity: Decimal = Field(gt=0)
    price: Decimal | None = Field(default=None, ge=0)
    discount_percent: Decimal | None = Field(default=None, ge=0, le=100)
    discount: Decimal | None = Field(default=None, ge=0)


class OrderCreateRequest(BaseModel):
    client_id: int = Field(gt=0)
    items: list[OrderItemRequest] = Field(min_length=1)
    referred_by: str | None = Field(default=None, max_length=255)
    referred_by_user_id: int | None = Field(default=None, gt=0)


class AcceptRequest(BaseModel):
    discount_amount: Decimal = Field(default=Decimal(0), ge=0)


class RejectRequest(BaseModel):
    reason: str = Field(min_length=1)


class TransitionRequest(BaseModel):
    status: OrderStatus
    payment_type: OrderPaymentType | None = None
    paid_amount: Decimal = Field(default=Decimal(0), ge=0)


class UserCreateRequest(BaseModel):
    username: str = Field(min_length=1, max_length=128)
    password: str = Field(min_length=8)
    full_name: str | None = None
    role: str = Field(default="COURIER", pattern="^(ADMIN|COURIER|TECHNOLOGIST|AGENT|WORKER)$")
    can_change_status: bool = False
    permissions: list[str] | None = None


class PasswordResetRequest(BaseModel):
    password: str = Field(min_length=8)


class PasswordChangeRequest(BaseModel):
    current_password: str = Field(min_length=1)
    new_password: str = Field(min_length=8)


class UserStateRequest(BaseModel):
    is_active: bool


class UserPermissionsRequest(BaseModel):
    permissions: list[str] = Field(default_factory=list)


def _ensure_own_order(user: User, order: Order) -> None:
    """Non-admin employees may only work with orders they created (same rule as the order list)."""
    if user.role != "ADMIN" and order.courier_id != user.id:
        raise HTTPException(status_code=403, detail="Доступ только к своим заказам")


@router.post("/login")
async def login(request: LoginRequest, http_request: Request, session: AsyncSession = Depends(get_session)):
    now = time.monotonic()
    client_key = f"{http_request.client.host if http_request.client else 'unknown'}:{request.username.casefold()}"
    user_key = f"user:{request.username.casefold()}"
    failures = [stamp for stamp in _login_failures.get(client_key, []) if now - stamp < LOGIN_WINDOW_SECONDS]
    user_failures = [stamp for stamp in _login_failures.get(user_key, []) if now - stamp < LOGIN_WINDOW_SECONDS]
    if len(failures) >= LOGIN_MAX_FAILURES or len(user_failures) >= LOGIN_MAX_FAILURES * 3:
        raise HTTPException(status_code=429, detail="Слишком много попыток входа. Повторите через минуту")
    user = (
        await session.execute(
            select(User.id, User.username, User.password_hash, User.role, User.is_active, User.must_change_password)
            .where(User.username == request.username)
        )
    ).one_or_none()
    if user is None or not user.is_active or not verify_password(request.password, user.password_hash):
        failures.append(now)
        _login_failures[client_key] = failures
        user_failures.append(now)
        _login_failures[user_key] = user_failures
        raise HTTPException(status_code=401, detail="Неверный логин или пароль")
    _login_failures.pop(client_key, None)
    _login_failures.pop(user_key, None)
    return {
        "access_token": create_token(user),
        "token_type": "bearer",
        "role": user.role,
        "must_change_password": user.must_change_password,
        "permissions": sorted(user_permissions(user)),
    }


@router.post("/users/me/password")
async def change_own_password(
    data: PasswordChangeRequest,
    user: User = Depends(current_user),
    session: AsyncSession = Depends(get_session),
):
    if not verify_password(data.current_password, user.password_hash):
        raise HTTPException(status_code=400, detail="Текущий пароль указан неверно")
    user.password_hash = hash_password(data.new_password)
    user.must_change_password = False
    await session.commit()
    return {"message": "Пароль изменён"}


@router.get("/me")
async def me(user: User = Depends(current_user)):
    return {
        "id": user.id,
        "username": user.username,
        "full_name": user.full_name,
        "role": user.role,
        "is_active": user.is_active,
        "must_change_password": user.must_change_password,
        "permissions": sorted(user_permissions(user)),
    }


@router.get("/orders/catalog")
async def order_catalog(_: User = Depends(require_section("orders")), session: AsyncSession = Depends(get_session)):
    items = (await session.execute(
        select(Item).options(selectinload(Item.batches)).where(Item.type == ItemType.FINAL).order_by(Item.name)
    )).scalars().all()
    catalog = []
    for item in items:
        # Same batches as create/update order use: finished-goods warehouse, oldest first.
        active_batches = [
            batch for batch in item.batches
            if batch.warehouse_id == WarehouseType.FINISHED and batch.remaining_qty > 0 and batch.sale_price > 0
        ]
        if not active_batches:
            continue
        batch = min(active_batches, key=lambda value: (value.created_at, value.id))
        catalog.append({
            "id": item.id,
            "name": item.name,
            "code": item.code,
            "unit": item.unit,
            "type_code": item.type.value,
            "price": str(batch.sale_price),
            "available_qty": str(sum((value.remaining_qty for value in active_batches), Decimal(0))),
        })
    return catalog


@router.get("/orders/referrers")
async def list_order_referrers(
    _: User = Depends(require_section("orders")),
    session: AsyncSession = Depends(get_session),
):
    employees = (await session.execute(
        select(User).where(User.is_active.is_(True)).order_by(User.full_name, User.username)
    )).scalars().all()
    return [{"id": employee.id, "name": employee.full_name or employee.username} for employee in employees]


@router.get("/users")
async def list_users(_: User = Depends(require_roles("ADMIN")), session: AsyncSession = Depends(get_session)):
    users = (await session.execute(select(User).order_by(User.username))).scalars().all()
    return [{"id": user.id, "username": user.username, "full_name": user.full_name, "role": user.role, "can_change_status": user.can_change_status, "is_active": user.is_active, "permissions": sorted(user_permissions(user))} for user in users]


@router.post("/users")
async def create_user(data: UserCreateRequest, _: User = Depends(require_roles("ADMIN")), session: AsyncSession = Depends(get_session)):
    if await session.scalar(select(User).where(User.username == data.username)) is not None:
        raise HTTPException(status_code=409, detail="Логин уже занят")
    selected_permissions = data.permissions
    if selected_permissions is None:
        selected_permissions = [section for section, roles in SECTION_DEFAULT_ROLES.items() if data.role in roles]
    user = User(
        username=data.username, password_hash=hash_password(data.password),
        full_name=data.full_name, role=data.role,
        can_change_status=data.can_change_status if data.role == "COURIER" else False,
        permissions=json.dumps(sorted({permission for permission in selected_permissions if permission in ALL_PERMISSIONS}), ensure_ascii=True),
    )
    session.add(user)
    await session.commit()
    return {"id": user.id, "username": user.username, "role": user.role}


@router.get("/debts")
async def debt_history(q: str | None = None, _: User = Depends(require_roles("ADMIN")), session: AsyncSession = Depends(get_session)):
    outstanding_debt = exists(
        select(Sale.id).where(
            Sale.counterparty_id == Order.client_id,
            Sale.debt_amount > 0,
        ).correlate(Order)
    )
    query = select(Order, Sale).outerjoin(Sale, Sale.id == Order.sale_id).options(
        selectinload(Order.client), selectinload(Order.items).selectinload(OrderItem.item)
    ).where(
        Order.status == OrderStatus.DELIVERED,
        outstanding_debt,
    ).order_by(Order.delivered_at.desc(), Order.id.desc())
    if q and q.strip():
        search = f"%{q.strip()}%"
        query = query.where(Order.client.has((Counterparty.name.ilike(search)) | (Counterparty.phone.ilike(search))))
    rows = (await session.execute(query)).all()
    result = []
    for order, sale in rows:
        if sale is None or sale.debt_amount <= 0:
            try:
                sale_id = await _recover_legacy_sale_id(session, order)
            except ValueError:
                continue
            sale = await session.get(Sale, sale_id)
        if sale is None or sale.debt_amount <= 0:
            continue
        result.append({
            "order_id": order.id,
            "sale_id": sale.id,
            "invoice_number": order.invoice_number,
            "client_name": order.client.name if order.client else "",
            "delivered_at": order.delivered_at.isoformat() if order.delivered_at else None,
            "debt_amount": str(sale.debt_amount),
            "total": str(sum((item.quantity * item.price - (item.discount or 0) for item in order.items), Decimal(0)) - (order.discount_amount or 0)),
            "items": [{"name": item.item.name, "quantity": str(item.quantity), "price": str(item.price), "discount": str(item.discount or 0)} for item in order.items],
        })
    return result


@router.post("/users/{user_id}/password")
async def reset_password(user_id: int, data: PasswordResetRequest, _: User = Depends(require_roles("ADMIN")), session: AsyncSession = Depends(get_session)):
    user = await session.get(User, user_id)
    if user is None:
        raise HTTPException(status_code=404, detail="Пользователь не найден")
    user.password_hash = hash_password(data.password)
    user.must_change_password = True
    await session.commit()
    return {"id": user.id, "message": "Пароль сброшен"}


@router.patch("/users/{user_id}/state")
async def change_user_state(user_id: int, data: UserStateRequest, _: User = Depends(require_roles("ADMIN")), session: AsyncSession = Depends(get_session)):
    user = await session.get(User, user_id)
    if user is None:
        raise HTTPException(status_code=404, detail="Пользователь не найден")
    user.is_active = data.is_active
    await session.commit()
    return {"id": user.id, "is_active": user.is_active}


@router.patch("/users/{user_id}/permissions")
async def change_user_permissions(
    user_id: int,
    data: UserPermissionsRequest,
    admin: User = Depends(require_roles("ADMIN")),
    session: AsyncSession = Depends(get_session),
):
    user = await session.get(User, user_id)
    if user is None:
        raise HTTPException(status_code=404, detail="Пользователь не найден")
    valid = {permission for permission in data.permissions if permission in user_permissions(admin) and permission in ALL_PERMISSIONS}
    if user.role == "ADMIN" and user.id == admin.id:
        valid = user_permissions(user)
    user.permissions = json.dumps(sorted(valid), ensure_ascii=True)
    await session.commit()
    return {"id": user.id, "permissions": sorted(valid)}


@router.delete("/users/{user_id}")
async def delete_user(user_id: int, admin: User = Depends(require_roles("ADMIN")), session: AsyncSession = Depends(get_session)):
    user = await session.get(User, user_id)
    if user is None:
        raise HTTPException(status_code=404, detail="Пользователь не найден")
    if user.id == admin.id:
        raise HTTPException(status_code=400, detail="Нельзя удалить свою учётную запись")
    user.is_active = False
    user.permissions = json.dumps([], ensure_ascii=True)
    await session.commit()
    return {"id": user.id, "is_active": False, "message": "Сотрудник архивирован"}


@router.post("/orders")
async def create(data: OrderCreateRequest, user: User = Depends(require_section("orders")), session: AsyncSession = Depends(get_session)):
    order = await create_order(
        session, user.id, data.client_id, [item.model_dump() for item in data.items],
        data.referred_by, data.referred_by_user_id,
    )
    await session.commit()
    return {"id": order.id, "status": order.status}


def build_order_query(
    *,
    status: OrderStatus | None,
    seller_id: int | None,
    user: User,
    limit: int = 10,
    offset: int = 0,
    q: str | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
    sort: str = "newest",
    statuses: list[OrderStatus] | None = None,
):
    query = select(Order).options(
        selectinload(Order.client),
        selectinload(Order.courier),
        selectinload(Order.referrer),
        selectinload(Order.items).selectinload(OrderItem.item),
    )

    if user.role != "ADMIN":
        if seller_id is not None and seller_id != user.id:
            raise ValueError("У пользователя доступ только к своим заказам")
        query = query.where(Order.courier_id == user.id)
    elif seller_id is not None:
        query = query.where(Order.courier_id == seller_id)

    selected_statuses = list(statuses or [])
    if status is not None:
        selected_statuses.append(status)
    if len(selected_statuses) == 1:
        query = query.where(Order.status == selected_statuses[0])
    elif selected_statuses:
        query = query.where(Order.status.in_(selected_statuses))

    if q and q.strip():
        query = query.where(Order.client.has(Counterparty.name.ilike(f"%{q.strip()}%")))
    if date_from:
        query = query.where(Order.created_at >= to_db_datetime(datetime.combine(date_from, datetime_time.min, tzinfo=get_app_timezone())))
    if date_to:
        query = query.where(Order.created_at < to_db_datetime(datetime.combine(date_to + timedelta(days=1), datetime_time.min, tzinfo=get_app_timezone())))
    if sort not in {"newest", "oldest", "customer_total"}:
        raise ValueError("Недопустимый порядок сортировки")
    if sort == "oldest":
        query = query.order_by(Order.created_at.asc(), Order.id.asc())
    elif sort == "customer_total":
        customer_total = (
            select(func.coalesce(func.sum(Sale.total_amount), 0))
            .where(Sale.counterparty_id == Counterparty.id)
            .correlate(Counterparty)
            .scalar_subquery()
        )
        query = query.join(Counterparty, Counterparty.id == Order.client_id)
        query = query.order_by(customer_total.desc(), Order.created_at.desc(), Order.id.desc())
    else:
        query = query.order_by(Order.created_at.desc(), Order.id.desc())

    return query.limit(max(1, min(limit, 5000))).offset(max(0, offset))


def _order_amount(order: Order) -> Decimal:
    """Amount of an order as on its invoice: lines minus line discounts minus the general discount."""
    lines = sum((line.quantity * line.price - (line.discount or Decimal(0)) for line in order.items), Decimal(0))
    return max(Decimal(0), lines - (order.discount_amount or Decimal(0))).quantize(Decimal("0.01"))


@router.get("/orders/my-stats")
async def my_order_stats(
    date_from: date | None = None,
    date_to: date | None = None,
    seller_id: int | None = None,
    user: User = Depends(require_section("orders")),
    session: AsyncSession = Depends(get_session),
):
    """Personal results of an employee: orders they created and orders delivered in the period.

    Couriers and other employees always see only their own numbers; an admin may pass
    ``seller_id`` to look at another employee.
    """
    if seller_id is not None and seller_id != user.id and user.role != "ADMIN":
        raise HTTPException(status_code=403, detail="Можно смотреть только свой результат")
    employee_id = seller_id or user.id
    employee = await session.get(User, employee_id)
    if employee is None:
        raise HTTPException(status_code=404, detail="Сотрудник не найден")
    tz = get_app_timezone()
    start = to_db_datetime(datetime.combine(date_from, datetime_time.min, tzinfo=tz)) if date_from else None
    end = to_db_datetime(datetime.combine(date_to, datetime_time.max, tzinfo=tz)) if date_to else None

    created_query = select(Order).options(selectinload(Order.items)).where(Order.courier_id == employee_id)
    if start:
        created_query = created_query.where(Order.created_at >= start)
    if end:
        created_query = created_query.where(Order.created_at <= end)
    created_orders = (await session.execute(created_query)).scalars().all()
    by_status = {status.value: 0 for status in OrderStatus}
    created_amount = Decimal(0)
    for order in created_orders:
        status_value = order.status.value if hasattr(order.status, "value") else str(order.status)
        by_status[status_value] = by_status.get(status_value, 0) + 1
        if status_value != OrderStatus.REJECTED.value:
            created_amount += _order_amount(order)

    # Delivered orders are counted by the day of delivery (sale date), like the seller report.
    delivered_at = func.coalesce(Sale.created_at, Order.delivered_at, Order.created_at)
    delivered_query = (
        select(Order, Sale)
        .outerjoin(Sale, Sale.id == Order.sale_id)
        .options(selectinload(Order.items))
        .where(Order.courier_id == employee_id, Order.status == OrderStatus.DELIVERED)
    )
    if start:
        delivered_query = delivered_query.where(delivered_at >= start)
    if end:
        delivered_query = delivered_query.where(delivered_at <= end)
    delivered_count = 0
    delivered_amount = paid_amount = debt_amount = Decimal(0)
    clients: set[int] = set()
    for order, sale in (await session.execute(delivered_query)).all():
        delivered_count += 1
        if order.client_id is not None:
            clients.add(order.client_id)
        if sale is not None:
            delivered_amount += Decimal(sale.total_amount or 0)
            paid_amount += Decimal(sale.paid_amount or 0)
            debt_amount += Decimal(sale.debt_amount or 0)
        else:
            delivered_amount += _order_amount(order)

    def money(value: Decimal) -> str:
        return str(value.quantize(Decimal("0.01")))

    return {
        "seller_id": employee.id,
        "seller_name": employee.full_name or employee.username,
        "date_from": date_from.isoformat() if date_from else None,
        "date_to": date_to.isoformat() if date_to else None,
        "created_count": len(created_orders),
        "created_amount": money(created_amount),
        "pending_count": by_status.get(OrderStatus.PENDING.value, 0),
        "accepted_count": by_status.get(OrderStatus.ACCEPTED.value, 0) + by_status.get(OrderStatus.IN_PROGRESS.value, 0),
        "in_transit_count": by_status.get(OrderStatus.IN_TRANSIT.value, 0),
        "rejected_count": by_status.get(OrderStatus.REJECTED.value, 0),
        "delivered_count": delivered_count,
        "delivered_amount": money(delivered_amount),
        "paid_amount": money(paid_amount),
        "debt_amount": money(debt_amount),
        "clients_count": len(clients),
    }


@router.get("/orders")
async def list_orders(
    status: OrderStatus | None = None,
    limit: int = 10,
    offset: int = 0,
    seller_id: int | None = None,
    q: str | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
    sort: str = "newest",
    statuses: Annotated[list[OrderStatus] | None, Query()] = None,
    user: User = Depends(require_section("orders")),
    session: AsyncSession = Depends(get_session),
):
    try:
        query = build_order_query(status=status, seller_id=seller_id, user=user, limit=min(limit, 100), offset=offset,
                                  q=q, date_from=date_from, date_to=date_to, sort=sort, statuses=statuses)
    except ValueError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    result = await session.execute(query)
    return [
        {
            "id": order.id,
            "invoice_number": order.invoice_number,
            "client_name": order.client.name if order.client else "",
            "referred_by": (
                order.referrer.full_name or order.referrer.username
                if order.referrer else order.referred_by
            ),
            "referred_by_user_id": order.referred_by_user_id,
            "courier_name": (
                order.courier.full_name or order.courier.username
                if order.courier else ""
            ),
            "items": [
                {
                    "item_id": item.item_id,
                    "name": item.item.name,
                    "quantity": str(item.quantity),
                    "unit": item.item.unit,
                    "price": str(item.price),
                    "discount": str(item.discount or 0),
                }
                for item in order.items
            ],
            "status": order.status.value if hasattr(order.status, "value") else order.status,
            "rejection_reason": order.rejection_reason,
            "discount_amount": str(order.discount_amount or 0),
            "created_at": order.created_at.isoformat() if order.created_at else None,
        }
        for order in result.scalars().all()
    ]


@router.get("/orders/product-totals")
async def order_product_totals(
    status: OrderStatus | None = None,
    seller_id: int | None = None,
    q: str | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
    statuses: Annotated[list[OrderStatus] | None, Query()] = None,
    user: User = Depends(require_section("orders")),
    session: AsyncSession = Depends(get_session),
):
    try:
        query = build_order_query(status=status, seller_id=seller_id, user=user, limit=5000, offset=0,
                                  q=q, date_from=date_from, date_to=date_to, statuses=statuses)
    except ValueError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    orders = (await session.execute(query)).scalars().all()
    quantities: dict[tuple[int, str, str], Decimal] = {}
    for order in orders:
        for line in order.items:
            key = (line.item_id, line.item.name, line.item.unit)
            quantities[key] = quantities.get(key, Decimal(0)) + line.quantity
    return [
        {"item_id": item_id, "item_name": name, "unit": unit, "quantity": str(quantity)}
        for (item_id, name, unit), quantity in sorted(quantities.items(), key=lambda value: value[0][1].casefold())
    ]


@router.put("/orders/{order_id}")
async def update(
    order_id: int,
    data: OrderCreateRequest,
    user: User = Depends(require_section("orders")),
    session: AsyncSession = Depends(get_session),
):
    order = await session.get(Order, order_id)
    if order is None:
        raise HTTPException(status_code=404, detail="Заказ не найден")
    _ensure_own_order(user, order)
    permissions = user_permissions(user)
    if user.role != "ADMIN" and order.status != OrderStatus.DELIVERED and "orders_edit" not in permissions:
        raise HTTPException(status_code=403, detail="Нет отдельного права изменять заявки")
    if order.status == OrderStatus.DELIVERED:
        if "orders_edit_delivered" not in permissions:
            raise HTTPException(status_code=403, detail="Нет права изменять доставленную заявку")
        try:
            await reverse_delivered_order(session, order)
        except ValueError as exc:
            await session.rollback()
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    elif order.status not in {OrderStatus.PENDING, OrderStatus.REJECTED}:
        raise HTTPException(status_code=403, detail="Изменять можно только заявку до одобрения или до передачи в путь")
    try:
        order = await update_order(
            session, order_id, data.client_id, [item.model_dump() for item in data.items],
            data.referred_by, data.referred_by_user_id,
        )
        await session.commit()
    except ValueError as exc:
        await session.rollback()
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"id": order.id, "status": order.status}


@router.delete("/orders/{order_id}")
async def remove(order_id: int, user: User = Depends(require_section("orders")), session: AsyncSession = Depends(get_session)):
    order = await session.get(Order, order_id)
    if order is None:
        raise HTTPException(status_code=404, detail="Заказ не найден")
    _ensure_own_order(user, order)
    permissions = user_permissions(user)
    if order.status == OrderStatus.DELIVERED:
        if "orders_edit_delivered" not in permissions:
            raise HTTPException(status_code=403, detail="Нет права удалять доставленную заявку")
        try:
            await reverse_delivered_order(session, order)
        except ValueError as exc:
            await session.rollback()
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    else:
        if order.status not in {OrderStatus.PENDING, OrderStatus.REJECTED, OrderStatus.IN_TRANSIT}:
            raise HTTPException(status_code=403, detail="Удалять можно только заявку в статусах: ожидание, отклонена или в пути")
        if user.role != "ADMIN" and "orders_delete" not in permissions:
            raise HTTPException(status_code=403, detail="Нет отдельного права удалять заявки")
    try:
        await delete_order(session, order_id)
        await session.commit()
    except ValueError as exc:
        await session.rollback()
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"id": order_id, "deleted": True}


@router.get("/orders/{order_id}/invoice", response_class=HTMLResponse)
async def order_invoice(
    order_id: int,
    user: User = Depends(require_section("orders")),
    session: AsyncSession = Depends(get_session),
) -> HTMLResponse:
    query = select(Order).options(
        selectinload(Order.client), selectinload(Order.courier),
        selectinload(Order.items).selectinload(OrderItem.item),
    ).where(Order.id == order_id)
    order = await session.scalar(query)
    if order is None:
        raise HTTPException(status_code=404, detail="Заказ не найден")
    _ensure_own_order(user, order)
    if order.status not in (OrderStatus.ACCEPTED, OrderStatus.IN_TRANSIT, OrderStatus.DELIVERED):
        raise HTTPException(status_code=404, detail="Накладная доступна только для принятых и доставленных заказов")
    # Earlier unpaid debt of the shop; a delivered order's own sale is not counted twice.
    previous_debt = (
        await client_debt_total(session, order.client_id, exclude_sale_id=order.sale_id)
        if order.client_id is not None else None
    )
    return HTMLResponse(invoice_html(order, previous_debt=previous_debt))


@router.post("/orders/{order_id}/accept")
async def accept(order_id: int, data: AcceptRequest, _: User = Depends(require_roles("ADMIN")), session: AsyncSession = Depends(get_session)):
    order = await accept_order(session, order_id, data.discount_amount)
    await session.commit()
    return {"id": order.id, "status": order.status, "invoice_number": order.invoice_number}


@router.post("/orders/{order_id}/reject")
async def reject(order_id: int, data: RejectRequest, _: User = Depends(require_roles("ADMIN")), session: AsyncSession = Depends(get_session)):
    order = await reject_order(session, order_id, data.reason)
    await session.commit()
    return {"id": order.id, "status": order.status, "rejection_reason": order.rejection_reason}


@router.post("/orders/{order_id}/transition")
async def transition(order_id: int, data: TransitionRequest, user: User = Depends(require_section("orders")), session: AsyncSession = Depends(get_session)):
    order = await session.get(Order, order_id)
    if order is None:
        raise HTTPException(status_code=404, detail="Заказ не найден")
    _ensure_own_order(user, order)
    order = await transition_order(
        session, order_id, data.status, data.payment_type, actor=user, paid_amount=data.paid_amount
    )
    await session.commit()
    return {"id": order.id, "status": order.status, "payment_type": order.payment_type}


@router.post("/orders/{order_id}/deliver")
async def deliver(order_id: int, data: TransitionRequest, user: User = Depends(require_section("orders")), session: AsyncSession = Depends(get_session)):
    if data.payment_type is None:
        raise HTTPException(status_code=400, detail="Выберите тип оплаты")
    if user.role == "COURIER" and not user.can_change_status:
        raise HTTPException(status_code=403, detail="Курьеру запрещено подтверждать доставку")
    order = await session.get(Order, order_id)
    if order is None:
        raise HTTPException(status_code=404, detail="Заказ не найден")
    _ensure_own_order(user, order)
    order = await transition_order(
        session, order_id, OrderStatus.DELIVERED, data.payment_type, actor=user, paid_amount=data.paid_amount
    )
    await session.commit()
    return {"id": order.id, "status": order.status, "payment_type": order.payment_type}
