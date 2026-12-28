"""Seller report: sales with unpaid and overdue debt, and new shops per seller.

Read-only. A sale belongs to the employee who created its order; sales made without an
order and manually entered debts have no seller and go to a separate row.
"""
from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
from io import BytesIO
from typing import Any

from openpyxl import Workbook
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.schema import Counterparty, ManualDebt, Order, Sale, User
from app.services.debtors import _local, _write_sheet
from app.services.reports import returned_sale_condition
from app.services.sale_lines import money
from app.services.timezone import get_app_timezone, local_day_end, local_day_start

OVERDUE_DAYS = 14
NO_SELLER_ID = 0
NO_SELLER_NAME = "Без продавца"
ZERO = Decimal(0)


def _in_period(stmt, column, date_from: date | None, date_to: date | None):
    if date_from:
        stmt = stmt.where(column >= local_day_start(date_from))
    if date_to:
        stmt = stmt.where(column <= local_day_end(date_to))
    return stmt


def _sales_with_seller():
    """Sales that were not returned, together with the seller, shop and invoice."""
    # One row per sale even if two orders ever pointed at the same sale.
    order_of_sale = (
        select(Order.sale_id.label("sale_id"), func.min(Order.id).label("order_id"))
        .where(Order.sale_id.is_not(None))
        .group_by(Order.sale_id)
        .subquery()
    )
    return (
        select(
            Sale.id, Sale.created_at, Sale.counterparty_id,
            Sale.total_amount, Sale.paid_amount, Sale.debt_amount,
            Order.invoice_number, User.id.label("seller_id"), User.full_name, User.username,
            Counterparty.name.label("client_name"), Counterparty.phone.label("client_phone"),
        )
        .outerjoin(order_of_sale, order_of_sale.c.sale_id == Sale.id)
        .outerjoin(Order, Order.id == order_of_sale.c.order_id)
        .outerjoin(User, User.id == Order.courier_id)
        .outerjoin(Counterparty, Counterparty.id == Sale.counterparty_id)
        .where(~returned_sale_condition())
        .order_by(Sale.created_at, Sale.id)
    )


async def build_seller_report(
    session: AsyncSession,
    date_from: date | None = None,
    date_to: date | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Sales of the period and what is still unpaid on them today."""
    today = (now or datetime.now(timezone.utc)).astimezone(get_app_timezone()).date()
    sellers: dict[int, dict[str, Any]] = {}
    debts: list[dict[str, Any]] = []

    def seller_row(seller_id: int | None, name: str | None) -> dict[str, Any]:
        key = seller_id or NO_SELLER_ID
        return sellers.setdefault(key, {
            "seller_id": key, "seller_name": name if key else NO_SELLER_NAME,
            "sales_count": 0, "sales_amount": ZERO, "paid_amount": ZERO,
            "debt_count": 0, "debt_amount": ZERO,
            "overdue_count": 0, "overdue_amount": ZERO,
            "new_shops": 0, "new_shops_amount": ZERO,
        })

    def add_debt(row: dict[str, Any], amount: Decimal, created_at: datetime, **details: Any) -> None:
        created = _local(created_at)
        days = max(0, (today - created.date()).days)
        overdue = days > OVERDUE_DAYS
        row["debt_count"] += 1
        row["debt_amount"] += amount
        if overdue:
            row["overdue_count"] += 1
            row["overdue_amount"] += amount
        debts.append({
            "seller_id": row["seller_id"], "seller_name": row["seller_name"],
            "created_at": created, "debt_amount": amount, "days": days, "overdue": overdue, **details,
        })

    period_sales = (await session.execute(
        _in_period(_sales_with_seller(), Sale.created_at, date_from, date_to)
    )).all()
    bought_in_period: dict[int, Decimal] = {}
    for sale in period_sales:
        row = seller_row(sale.seller_id, sale.full_name or sale.username)
        total, paid, debt = money(sale.total_amount), money(sale.paid_amount), money(sale.debt_amount)
        row["sales_count"] += 1
        row["sales_amount"] += total
        row["paid_amount"] += paid
        if sale.counterparty_id is not None:
            bought_in_period[sale.counterparty_id] = bought_in_period.get(sale.counterparty_id, ZERO) + total
        if debt > 0:
            add_debt(
                row, debt, sale.created_at,
                client_name=sale.client_name or "Без клиента", client_phone=sale.client_phone or "",
                document=sale.invoice_number or f"Продажа №{sale.id}", total_amount=total, paid_amount=paid,
            )

    manual_debts = (await session.execute(_in_period(
        select(ManualDebt.amount, ManualDebt.created_at, Counterparty.name, Counterparty.phone)
        .join(Counterparty, Counterparty.id == ManualDebt.counterparty_id)
        .where(ManualDebt.amount > 0),
        ManualDebt.created_at, date_from, date_to,
    ))).all()
    for entry in manual_debts:
        amount = money(entry.amount)
        add_debt(
            seller_row(None, None), amount, entry.created_at,
            client_name=entry.name, client_phone=entry.phone or "",
            document="Долг, добавленный вручную", total_amount=amount, paid_amount=ZERO,
        )

    # A shop is new in the period that contains its very first sale (returns do not count).
    new_shops: list[dict[str, Any]] = []
    if bought_in_period:
        bought_before: set[int] = set()
        if date_from:
            bought_before = set((await session.scalars(
                select(Sale.counterparty_id).distinct().where(
                    Sale.counterparty_id.is_not(None),
                    Sale.created_at < local_day_start(date_from),
                    ~returned_sale_condition(),
                )
            )).all())
        seen: set[int] = set()
        for sale in period_sales:  # oldest first, so the first hit is the first purchase
            client_id = sale.counterparty_id
            if client_id is None or client_id in seen or client_id in bought_before:
                continue
            seen.add(client_id)
            row = seller_row(sale.seller_id, sale.full_name or sale.username)
            row["new_shops"] += 1
            row["new_shops_amount"] += bought_in_period[client_id]
            new_shops.append({
                "seller_id": row["seller_id"], "seller_name": row["seller_name"],
                "client_name": sale.client_name or "", "client_phone": sale.client_phone or "",
                "first_sale_at": _local(sale.created_at), "amount": bought_in_period[client_id],
            })

    rows = sorted(
        sellers.values(),
        key=lambda row: (row["seller_id"] == NO_SELLER_ID, str(row["seller_name"]).casefold(), row["seller_id"]),
    )
    debts.sort(key=lambda debt: (-debt["days"], debt["client_name"]))
    return {"overdue_days": OVERDUE_DAYS, "sellers": rows, "debts": debts, "new_shops": new_shops}


def build_seller_workbook(
    report: dict[str, Any],
    date_from: date | None = None,
    date_to: date | None = None,
    seller_id: int | None = None,
) -> bytes:
    def chosen(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [row for row in rows if seller_id is None or row["seller_id"] == seller_id]

    days = report["overdue_days"]
    workbook = Workbook()
    _write_sheet(
        workbook.active, "Продавцы",
        ["Продавец", "Продаж", "Сумма продаж", "Оплачено", "Долгов", "Сумма долга",
         f"Долгов старше {days} дней", f"Сумма старше {days} дней", "Новых магазинов", "Сумма покупок новых"],
        [[row["seller_name"], row["sales_count"], row["sales_amount"], row["paid_amount"], row["debt_count"],
          row["debt_amount"], row["overdue_count"], row["overdue_amount"], row["new_shops"], row["new_shops_amount"]]
         for row in chosen(report["sellers"])],
        money_columns={3, 4, 6, 8, 10}, total_columns=set(range(2, 11)),
    )
    _write_sheet(
        workbook.create_sheet(), "Долги",
        ["Продавец", "Магазин", "Телефон", "Накладная", "Дата", "Дней прошло", "Просрочен",
         "Сумма", "Оплачено", "Остаток долга"],
        [[row["seller_name"], row["client_name"], row["client_phone"], row["document"], row["created_at"],
          row["days"], "Да" if row["overdue"] else "", row["total_amount"], row["paid_amount"], row["debt_amount"]]
         for row in chosen(report["debts"])],
        money_columns={8, 9, 10}, date_columns={5}, total_columns={8, 9, 10},
    )
    _write_sheet(
        workbook.create_sheet(), "Новые магазины",
        ["Продавец", "Магазин", "Телефон", "Первая покупка", "Сумма покупок за период"],
        [[row["seller_name"], row["client_name"], row["client_phone"], row["first_sale_at"], row["amount"]]
         for row in chosen(report["new_shops"])],
        money_columns={5}, date_columns={4}, total_columns={5},
    )
    note = workbook.create_sheet("Пояснения")
    period = f"{date_from:%d.%m.%Y}" if date_from else "начало учёта"
    period += f" — {date_to:%d.%m.%Y}" if date_to else " — сегодня"
    for text in (
        f"Период продаж: {period}. Оплаты и долги показаны на момент формирования файла.",
        "Продавец — сотрудник, который создал заявку.",
        "«Без продавца» — продажи без заявки и долги, добавленные вручную.",
        f"Просроченный долг — прошло больше {days} дней со дня продажи.",
        "Новый магазин — первая покупка магазина в программе попала в выбранный период.",
        "Возвращённые продажи не учитываются. Списанный долг не входит ни в оплату, ни в остаток.",
        f"Сформировано: {datetime.now(get_app_timezone()):%d.%m.%Y %H:%M}",
    ):
        note.append([text])
    note.column_dimensions["A"].width = 110
    buffer = BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()
