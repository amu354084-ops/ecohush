from datetime import date
from decimal import Decimal

import pytest
from fastapi import HTTPException

from app.api.orders_api import my_order_stats
from app.models.schema import (
    Counterparty,
    Item,
    ItemType,
    OrderPaymentType,
    OrderStatus,
    User,
    Warehouse,
    WarehouseType,
)
from app.services.orders import accept_order, create_order, reject_order, transition_order
from app.services.warehouse_ops import add_stock


async def _setup(session):
    session.add(Warehouse(id=WarehouseType.FINISHED, name="Готовая продукция"))
    item = Item(code="GEL", name="Гель", type=ItemType.FINAL, unit="шт")
    courier = User(username="courier", password_hash="x", role="COURIER", can_change_status=True)
    other = User(username="other", password_hash="x", role="COURIER")
    shop1 = Counterparty(name="Магазин 1", current_debt=Decimal(0))
    shop2 = Counterparty(name="Магазин 2", current_debt=Decimal(0))
    session.add_all([item, courier, other, shop1, shop2])
    await session.flush()
    await add_stock(session, item.id, WarehouseType.FINISHED, Decimal(100), Decimal(5), sale_price=Decimal("50"))
    return item, courier, other, shop1, shop2


async def _order(session, courier, client, item, qty):
    return await create_order(session, courier.id, client.id, [{"item_id": item.id, "quantity": Decimal(qty)}])


async def _deliver(session, order, paid, discount="0"):
    await accept_order(session, order.id, Decimal(discount))
    await transition_order(session, order.id, OrderStatus.IN_TRANSIT)
    await transition_order(session, order.id, OrderStatus.DELIVERED, OrderPaymentType.CASH, paid_amount=Decimal(paid))


@pytest.mark.asyncio
async def test_courier_sees_own_created_delivered_paid_and_debt(session):
    item, courier, other, shop1, shop2 = await _setup(session)
    delivered1 = await _order(session, courier, shop1, item, 2)  # 100
    await _deliver(session, delivered1, paid="100")
    delivered2 = await _order(session, courier, shop2, item, 4)  # 200 - 20 general discount = 180
    await _deliver(session, delivered2, paid="80", discount="20")
    await _order(session, courier, shop1, item, 1)  # still pending, 50
    rejected = await _order(session, courier, shop2, item, 1)
    await reject_order(session, rejected.id, "нет денег")
    await _order(session, other, shop1, item, 10)  # someone else's order

    stats = await my_order_stats(user=courier, session=session)

    assert stats["created_count"] == 4
    assert stats["created_amount"] == "330.00"  # 100 + 180 + 50, rejected not counted
    assert stats["delivered_count"] == 2
    assert stats["delivered_amount"] == "280.00"
    assert stats["paid_amount"] == "180.00"
    assert stats["debt_amount"] == "100.00"
    assert stats["pending_count"] == 1
    assert stats["rejected_count"] == 1
    assert stats["clients_count"] == 2


@pytest.mark.asyncio
async def test_courier_cannot_see_another_employee(session):
    item, courier, other, shop1, _ = await _setup(session)
    with pytest.raises(HTTPException) as error:
        await my_order_stats(seller_id=other.id, user=courier, session=session)
    assert error.value.status_code == 403


@pytest.mark.asyncio
async def test_admin_can_see_a_courier_and_period_filter_applies(session):
    item, courier, _, shop1, _ = await _setup(session)
    admin = User(username="boss", password_hash="x", role="ADMIN")
    session.add(admin)
    await session.flush()
    order = await _order(session, courier, shop1, item, 2)
    await _deliver(session, order, paid="0")

    stats = await my_order_stats(seller_id=courier.id, user=admin, session=session)
    assert stats["seller_name"] == "courier"
    assert stats["delivered_count"] == 1

    old = await my_order_stats(date_from=date(2020, 1, 1), date_to=date(2020, 1, 31),
                               seller_id=courier.id, user=admin, session=session)
    assert old["created_count"] == 0 and old["delivered_count"] == 0
