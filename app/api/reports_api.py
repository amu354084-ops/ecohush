from __future__ import annotations

from datetime import date, datetime, time
from decimal import Decimal
from io import BytesIO
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Response
from sqlalchemy import select
from sqlalchemy.orm import selectinload
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.auth_dependencies import require_section
from app.db import async_session
from app.models.schema import PayrollEntry, PayrollPenalty, Sale, SaleItem, OverheadExpense, User
from app.services.localization import display_label
from app.services.reports import build_pnl_summary, returned_sale_condition
from app.services.sale_lines import sale_line_amounts
from app.services.seller_reports import build_seller_report, build_seller_workbook
from app.services.google_sheets import sync_report_sections
from app.services.timezone import get_app_timezone, to_db_datetime


async def get_session() -> AsyncSession:
    async with async_session() as session:
        yield session


session_dependency = Depends(get_session)
router = APIRouter(dependencies=[Depends(require_section("reports"))])


def _period_datetime(value: date, boundary: time) -> datetime:
    return to_db_datetime(datetime.combine(value, boundary, tzinfo=get_app_timezone()))


def _excel_safe_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            key: value.replace(tzinfo=None) if isinstance(value, datetime) and value.tzinfo else value
            for key, value in row.items()
        }
        for row in rows
    ]


async def _products_sold_rows(
    session: AsyncSession,
    date_from: date | None = None,
    date_to: date | None = None,
) -> list[dict[str, Any]]:
    stmt = (
        select(Sale)
        .options(selectinload(Sale.sale_items).selectinload(SaleItem.item))
        .where(~returned_sale_condition())
    )
    if date_from:
        stmt = stmt.where(Sale.created_at >= _period_datetime(date_from, time.min))
    if date_to:
        stmt = stmt.where(Sale.created_at <= _period_datetime(date_to, time.max))

    totals: dict[int, dict[str, Any]] = {}
    for sale in (await session.execute(stmt)).scalars().all():
        # The general order discount is split over the products, so "total_sales"
        # adds up to the real revenue of the period.
        for part in sale_line_amounts(sale):
            line = part.line
            row = totals.setdefault(line.item_id, {
                "item_id": line.item_id,
                "item_name": line.item.name if line.item else "",
                "item_code": line.item.code if line.item else "",
                "unit": line.item.unit if line.item else "",
                "quantity_sold": Decimal(0),
                "sale_ids": set(),
                "gross_sales": Decimal(0),
                "discount_amount": Decimal(0),
                "general_discount": Decimal(0),
                "total_sales": Decimal(0),
            })
            row["quantity_sold"] += Decimal(line.qty)
            row["sale_ids"].add(sale.id)
            row["gross_sales"] += part.gross
            row["discount_amount"] += part.total_discount
            row["general_discount"] += part.general_discount
            row["total_sales"] += part.net

    rows = []
    for row in totals.values():
        row["sales_count"] = len(row.pop("sale_ids"))
        rows.append(row)
    return sorted(rows, key=lambda item: (-item["total_sales"], item["item_name"], item["item_id"]))


def _products_sold_total(rows: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "item_name": "ИТОГО за период",
        "quantity_sold": sum((row["quantity_sold"] for row in rows), Decimal("0")),
        "gross_sales": sum((row["gross_sales"] for row in rows), Decimal("0")).quantize(Decimal("0.01")),
        "discount_amount": sum((row["discount_amount"] for row in rows), Decimal("0")).quantize(Decimal("0.01")),
        "general_discount": sum((row["general_discount"] for row in rows), Decimal("0")).quantize(Decimal("0.01")),
        "total_sales": sum((row["total_sales"] for row in rows), Decimal("0")).quantize(Decimal("0.01")),
    }


async def build_report_sections(
    session: AsyncSession,
    date_from: date | None = None,
    date_to: date | None = None,
) -> dict[str, list[dict[str, Any]]]:
    sales_rows = []
    sales_stmt = select(Sale).options(
        selectinload(Sale.counterparty),
        selectinload(Sale.sale_items).selectinload(SaleItem.item),
    ).order_by(Sale.created_at, Sale.id)
    if date_from:
        sales_stmt = sales_stmt.where(Sale.created_at >= _period_datetime(date_from, time.min))
    if date_to:
        sales_stmt = sales_stmt.where(Sale.created_at <= _period_datetime(date_to, time.max))
    result = await session.execute(sales_stmt)
    loaded_sales = result.scalars().all()
    for sale in loaded_sales:
        sales_rows.append({
            "Продажа №": sale.id,
            "Клиент": sale.counterparty.name if sale.counterparty else "Розничный клиент",
            "Телефон клиента": sale.counterparty.phone if sale.counterparty else "",
            "Товары": "; ".join(
                f"{item.item.name} x {item.qty} по {item.unit_price}"
                for item in sale.sale_items
            ),
            "Сумма": float(sale.total_amount),
            "Оплачено": float(sale.paid_amount),
            "Задолженность": float(sale.debt_amount),
            "Способ оплаты": getattr(sale.payment_method, "value", sale.payment_method) or "Не указано",
            "Дата и время": sale.created_at,
        })

    sale_items_rows = []
    for sale in loaded_sales:
        for part in sale_line_amounts(sale):
            item = part.line
            sale_items_rows.append({
                "Продажа №": sale.id,
                "Товар №": item.item_id,
                "Товар": item.item.name if item.item else "",
                "Количество": float(item.qty),
                "Цена": float(item.unit_price),
                "Себестоимость": float(item.cost_price),
                "Сумма без скидки": float(part.gross),
                "Скидка сумма": float(part.line_discount),
                "Скидка %": float(item.discount_percent or 0),
                "Доля общей скидки": float(part.general_discount),
                "Итого по товару": float(part.net),
            })

    overheads_stmt = select(OverheadExpense)
    if date_from:
        overheads_stmt = overheads_stmt.where(OverheadExpense.created_at >= _period_datetime(date_from, time.min))
    if date_to:
        overheads_stmt = overheads_stmt.where(OverheadExpense.created_at <= _period_datetime(date_to, time.max))
    result = await session.execute(overheads_stmt)
    overheads_rows = [
        {"ID": item.id, "Категория": display_label(item.category), "Сумма": float(item.amount), "Дата": item.created_at}
        for item in result.scalars().all()
    ]

    payroll_stmt = select(PayrollEntry, User).join(User, User.id == PayrollEntry.employee_id)
    if date_from is not None:
        period_from = date_from.isoformat()[:7] if isinstance(date_from, date) else str(date_from)[:7]
        payroll_stmt = payroll_stmt.where(PayrollEntry.period >= period_from)
    if date_to is not None:
        period_to = date_to.isoformat()[:7] if isinstance(date_to, date) else str(date_to)[:7]
        payroll_stmt = payroll_stmt.where(PayrollEntry.period <= period_to)
    payroll_result = await session.execute(payroll_stmt)
    payroll_rows = [
        {
            "Сотрудник": user.full_name or user.username,
            "Период": entry.period,
            "Вид работы": entry.work_type,
            "Выработка": float(entry.quantity),
            "Ставка": float(entry.rate),
            "Бонус": float(entry.bonus_amount),
            "Итого": float(entry.total_amount),
        }
        for entry, user in payroll_result
    ]
    penalties_stmt = select(PayrollPenalty, User).join(User, User.id == PayrollPenalty.employee_id)
    if date_from is not None:
        period_from = date_from.isoformat()[:7] if isinstance(date_from, date) else str(date_from)[:7]
        penalties_stmt = penalties_stmt.where(PayrollPenalty.period >= period_from)
    if date_to is not None:
        period_to = date_to.isoformat()[:7] if isinstance(date_to, date) else str(date_to)[:7]
        penalties_stmt = penalties_stmt.where(PayrollPenalty.period <= period_to)
    penalties_result = await session.execute(penalties_stmt)
    penalties_rows = [
        {
            "Сотрудник": user.full_name or user.username,
            "Период": penalty.period,
            "Сумма штрафа": float(penalty.amount),
            "Комментарий": penalty.comment,
            "Дата": penalty.created_at,
        }
        for penalty, user in penalties_result
    ]
    summary = await build_pnl_summary(
        session,
        _period_datetime(date_from, time.min) if date_from else None,
        _period_datetime(date_to, time.max) if date_to else None,
    )
    company_summary = [{
        "Выручка": float(summary["revenue"]),
        "Себестоимость": float(summary["cogs"]),
        "Валовая прибыль": float(summary["gross_profit"]),
        "Валовая маржа, %": float(summary["gross_margin"]),
        "Накладные расходы": float(summary["overheads"]),
        "Все расходы": float(summary["operating_expenses"]),
        "Зарплата": float(summary["payroll"]),
        "Штрафы": float(summary["penalties"]),
        "Зарплата к выплате": float(summary["net_payroll"]),
        "Приходы денег": float(summary["cash_income"]),
        "Расходы денег": float(summary["cash_expenses"]),
        "Общий счет компании": float(summary["company_balance"]),
        "Прибыль": float(summary["profit"]),
    }]
    product_rows = await _products_sold_rows(session, date_from, date_to)
    return {
        "Продажи": _excel_safe_rows(sales_rows),
        "Состав продаж": sale_items_rows,
        "Продажи по товарам": _excel_safe_rows(product_rows + [_products_sold_total(product_rows)]),
        "Накладные расходы": _excel_safe_rows(overheads_rows),
        "Зарплата": payroll_rows,
        "Штрафы": _excel_safe_rows(penalties_rows),
        "Общий счет": company_summary,
    }


@router.get("/pnl")
async def pnl_summary(
    date_from: date | None = None,
    date_to: date | None = None,
    session: AsyncSession = session_dependency,
) -> dict[str, Any]:
    if isinstance(date_from, AsyncSession):
        session = date_from
        date_from = None
    summary = await build_pnl_summary(
        session,
        _period_datetime(date_from, time.min) if date_from else None,
        _period_datetime(date_to, time.max) if date_to else None,
    )
    return {k: str(v) for k, v in summary.items()}


@router.get("/products-sold")
async def products_sold_report(
    date_from: date | None = None,
    date_to: date | None = None,
    session: AsyncSession = session_dependency,
) -> list[dict[str, Any]]:
    rows = await _products_sold_rows(session, date_from, date_to)
    return [
        {
            **row,
            "quantity_sold": str(row["quantity_sold"]),
            "gross_sales": str(row["gross_sales"]),
            "discount_amount": str(row["discount_amount"]),
            "general_discount": str(row["general_discount"]),
            "total_sales": str(row["total_sales"]),
        }
        for row in rows
    ]


def _seller_report_json(row: dict[str, Any]) -> dict[str, Any]:
    return {
        key: str(value) if isinstance(value, Decimal) else value.isoformat() if isinstance(value, datetime) else value
        for key, value in row.items()
    }


@router.get("/sellers")
async def seller_report(
    date_from: date | None = None,
    date_to: date | None = None,
    session: AsyncSession = session_dependency,
) -> dict[str, Any]:
    """Sales, unpaid/overdue debt and new shops per seller."""
    report = await build_seller_report(session, date_from, date_to)
    return {
        key: [_seller_report_json(row) for row in value] if isinstance(value, list) else value
        for key, value in report.items()
    }


@router.get("/sellers/export")
async def export_seller_report(
    date_from: date | None = None,
    date_to: date | None = None,
    seller_id: int | None = None,
    session: AsyncSession = session_dependency,
) -> Response:
    report = await build_seller_report(session, date_from, date_to)
    return Response(
        content=build_seller_workbook(report, date_from, date_to, seller_id),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": "attachment; filename=sellers_report.xlsx"},
    )


@router.get("/export_excel")
async def export_excel(
    date_from: date | None = None,
    date_to: date | None = None,
    session: AsyncSession = session_dependency,
) -> Response:
    sections = await build_report_sections(session, date_from, date_to)

    # Build Excel with pandas (import lazily to avoid hard dependency at import time)
    try:
        import pandas as pd
    except Exception as e:
        raise HTTPException(status_code=503, detail=f"pandas not available: {e}") from e

    with BytesIO() as buf:
        with pd.ExcelWriter(buf, engine="openpyxl") as writer:
            for sheet_name, rows in sections.items():
                pd.DataFrame(rows).to_excel(writer, sheet_name=sheet_name, index=False)
        buf.seek(0)
        headers = {"Content-Disposition": "attachment; filename=erp_report.xlsx"}
        return Response(
            content=buf.read(),
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers=headers,
        )


@router.post("/google-sheets/sync")
async def sync_google_sheets(
    date_from: date | None = None,
    date_to: date | None = None,
    session: AsyncSession = session_dependency,
) -> dict[str, Any]:
    sections = await build_report_sections(session, date_from, date_to)
    return await sync_report_sections(sections)
