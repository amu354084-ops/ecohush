from datetime import date, datetime, timezone
from decimal import Decimal
from io import BytesIO

import pytest
from openpyxl import load_workbook
from sqlalchemy import select

from app.api.reports_api import export_seller_report, seller_report
from app.models.schema import (
    Counterparty,
    Item,
    ItemType,
    ManualDebt,
    OrderPaymentType,
    OrderStatus,
    PaymentMethod,
    Sale,
    User,
    Warehouse,
    WarehouseType,
)
from app.services.orders import accept_order, create_order, transition_order
from app.services.production import process_return
from app.services.sales import checkout_sale, repay_client_debt
from app.services.seller_reports import build_seller_report
from app.services.warehouse_ops import add_stock

NOW = datetime(2026, 12, 28, 7, 0, tzinfo=timezone.utc)
DECEMBER = (date(2026, 12, 1), date(2026, 12, 31))


async def _setup(session):
    session.add(Warehouse(id=WarehouseType.FINISHED, name="Готовая продукция"))
    item = Item(code="GEL", name="Гель", type=ItemType.FINAL, unit="шт")
    mahmud = User(username="mahmud", full_name="Махмуд", password_hash="x", role="COURIER")
    ali = User(username="ali", full_name="Али", password_hash="x", role="COURIER")
    shops = [Counterparty(name=f"Магазин {number}", current_debt=Decimal(0)) for number in range(1, 6)]
    session.add_all([item, mahmud, ali, *shops])
    await session.flush()
    await add_stock(session, item.id, WarehouseType.FINISHED, Decimal(1000), Decimal(5), sale_price=Decimal("50"))
    return item, mahmud, ali, shops


async def _sell(session, seller, shop, item, qty, paid, when):
    order = await create_order(session, seller.id, shop.id, [{"item_id": item.id, "quantity": Decimal(qty)}])
    await accept_order(session, order.id, Decimal(0))
    await transition_order(session, order.id, OrderStatus.IN_TRANSIT)
    await transition_order(session, order.id, OrderStatus.DELIVERED, OrderPaymentType.CASH, paid_amount=Decimal(paid))
    sale = await session.get(Sale, order.sale_id)
    sale.created_at = when
    await session.flush()
    return sale


def _day(day, month=12, hour=7):
    return datetime(2026, month, day, hour, 0, tzinfo=timezone.utc)


@pytest.mark.asyncio
async def test_seller_sales_debts_and_overdue(session):
    item, mahmud, ali, shops = await _setup(session)
    await _sell(session, mahmud, shops[0], item, 2, "100", _day(1))  # paid
    await _sell(session, mahmud, shops[0], item, 4, "50", _day(13))  # 15 days, 150 left -> overdue
    await _sell(session, mahmud, shops[1], item, 1, "0", _day(14))  # exactly 14 days -> not overdue
    await _sell(session, ali, shops[2], item, 3, "0", _day(27))
    await _sell(session, mahmud, shops[0], item, 9, "0", _day(20, month=11))  # other month
    returned = await _sell(session, mahmud, shops[3], item, 5, "0", _day(2))
    await process_return(session, returned.id, False, "возврат")

    report = await build_seller_report(session, *DECEMBER, now=NOW)
    rows = {row["seller_name"]: row for row in report["sellers"]}

    assert list(rows) == ["Али", "Махмуд"]
    row = rows["Махмуд"]
    assert (row["sales_count"], row["sales_amount"], row["paid_amount"]) == (3, Decimal(350), Decimal(150))
    assert (row["debt_count"], row["debt_amount"]) == (2, Decimal(200))
    assert (row["overdue_count"], row["overdue_amount"]) == (1, Decimal(150))
    assert (rows["Али"]["debt_amount"], rows["Али"]["overdue_count"]) == (Decimal(150), 0)
    assert [(debt["days"], debt["overdue"]) for debt in report["debts"]] == [(15, True), (14, False), (1, False)]


@pytest.mark.asyncio
async def test_repayment_reduces_seller_debt(session):
    item, mahmud, _, shops = await _setup(session)
    await _sell(session, mahmud, shops[0], item, 4, "0", _day(5))
    await repay_client_debt(session, shops[0].id, Decimal(120), PaymentMethod.CASH)

    row = (await build_seller_report(session, *DECEMBER, now=NOW))["sellers"][0]

    assert (row["paid_amount"], row["debt_amount"], row["overdue_amount"]) == (Decimal(120), Decimal(80), Decimal(80))


@pytest.mark.asyncio
async def test_sales_without_order_and_manual_debts_have_no_seller(session):
    item, mahmud, _, shops = await _setup(session)
    await _sell(session, mahmud, shops[0], item, 1, "50", _day(3))
    direct = await checkout_sale(session, shops[1].id, [{"item_id": item.id, "qty": Decimal(2)}], Decimal(0), PaymentMethod.CASH)
    (await session.get(Sale, direct["sale_id"])).created_at = _day(26)
    session.add(ManualDebt(counterparty_id=shops[2].id, amount=Decimal(70), description="", created_at=_day(4)))
    await session.flush()

    last = (await build_seller_report(session, *DECEMBER, now=NOW))["sellers"][-1]

    assert last["seller_name"] == "Без продавца"
    assert (last["sales_count"], last["debt_count"], last["debt_amount"]) == (1, 2, Decimal(170))
    assert last["overdue_amount"] == Decimal(70)


@pytest.mark.asyncio
async def test_new_shop_is_the_one_whose_first_purchase_is_in_the_month(session):
    item, mahmud, ali, shops = await _setup(session)
    await _sell(session, mahmud, shops[0], item, 1, "50", _day(10, month=11))
    await _sell(session, mahmud, shops[0], item, 1, "50", _day(10))  # old shop
    await _sell(session, mahmud, shops[1], item, 2, "100", _day(5))  # new, brought by Mahmud
    await _sell(session, ali, shops[1], item, 1, "50", _day(6))  # second purchase of the same shop
    returned = await _sell(session, ali, shops[2], item, 1, "0", _day(10, month=11))
    await process_return(session, returned.id, False, "возврат")
    await _sell(session, ali, shops[2], item, 1, "50", _day(7))  # only a returned sale before -> new
    # 30 Nov 20:00 UTC is already 1 December in Dushanbe.
    await _sell(session, ali, shops[3], item, 1, "50", datetime(2026, 11, 30, 20, 0, tzinfo=timezone.utc))

    report = await build_seller_report(session, *DECEMBER, now=NOW)

    found = {(shop["seller_name"], shop["client_name"], shop["amount"]) for shop in report["new_shops"]}
    assert found == {
        ("Махмуд", "Магазин 2", Decimal(150)), ("Али", "Магазин 3", Decimal(50)), ("Али", "Магазин 4", Decimal(50)),
    }
    assert {row["seller_name"]: row["new_shops"] for row in report["sellers"]} == {"Махмуд": 1, "Али": 2}


@pytest.mark.asyncio
async def test_report_api_and_excel_do_not_change_data(session):
    item, mahmud, ali, shops = await _setup(session)
    await _sell(session, mahmud, shops[0], item, 2, "30", _day(5))
    await _sell(session, ali, shops[1], item, 2, "0", _day(6))
    await session.commit()
    query = select(Sale.id, Sale.total_amount, Sale.paid_amount, Sale.debt_amount).order_by(Sale.id)
    before = (await session.execute(query)).all()

    data = await seller_report(*DECEMBER, session=session)
    response = await export_seller_report(*DECEMBER, seller_id=mahmud.id, session=session)

    assert Decimal(data["sellers"][1]["debt_amount"]) == Decimal(70)
    workbook = load_workbook(BytesIO(response.body))
    assert workbook.sheetnames == ["Продавцы", "Долги", "Новые магазины", "Пояснения"]
    assert [row[0].value for row in workbook["Продавцы"].iter_rows(min_row=2)] == ["Махмуд", "ИТОГО"]
    assert workbook["Долги"]["J2"].value == 70
    assert not session.dirty and not session.new
    assert (await session.execute(query)).all() == before


@pytest.mark.asyncio
async def test_empty_period(session):
    report = await build_seller_report(session, *DECEMBER, now=NOW)
    assert report["sellers"] == report["debts"] == report["new_shops"] == []
