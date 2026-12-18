from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.api.orders_api import order_catalog
from app.models.schema import Batch, Counterparty, Item, ItemType, OrderItem, User, Warehouse, WarehouseType
from app.services.orders import create_order


@pytest.mark.asyncio
async def test_order_form_price_matches_saved_order_price(session):
    session.add_all([
        Warehouse(id=WarehouseType.RAW_MATERIAL, name="Склад сырья"),
        Warehouse(id=WarehouseType.FINISHED, name="Готовая продукция"),
    ])
    item = Item(code="E034", name="Хоз мыло эко 220гр", type=ItemType.FINAL, unit="шт")
    courier = User(username="courier", password_hash="x", role="COURIER")
    shop = Counterparty(name="Магазин", current_debt=Decimal(0))
    session.add_all([item, courier, shop])
    await session.flush()
    now = datetime.now(timezone.utc)
    # Older batch with the old price, but not in finished goods.
    session.add(Batch(
        item_id=item.id, warehouse_id=WarehouseType.RAW_MATERIAL, purchase_cost=Decimal(3),
        sale_price=Decimal("4.30"), initial_qty=Decimal(5), remaining_qty=Decimal(5),
        created_at=now - timedelta(days=2),
    ))
    session.add(Batch(
        item_id=item.id, warehouse_id=WarehouseType.FINISHED, purchase_cost=Decimal(3),
        sale_price=Decimal("4.20"), initial_qty=Decimal(100), remaining_qty=Decimal(100),
        created_at=now - timedelta(days=1),
    ))
    await session.flush()

    catalog = await order_catalog(_=courier, session=session)
    order = await create_order(session, courier.id, shop.id, [{"item_id": item.id, "quantity": Decimal(1)}])

    saved_price = await session.scalar(select(OrderItem.price).where(OrderItem.order_id == order.id))

    assert Decimal(catalog[0]["price"]) == Decimal("4.20")
    assert Decimal(catalog[0]["available_qty"]) == Decimal(100)
    assert saved_price == Decimal("4.20")
