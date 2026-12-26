"""Deterministic monthly scenario calculations; amounts are EUR, rates are fractions."""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class ProjectionScenario(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False, extra="forbid")

    years: Literal[5, 10, 15, 20, 30] = 10
    invested: float = Field(default=0, ge=0, le=1e10)
    cash: float = Field(default=0, ge=0, le=1e10)
    monthly_contribution: float = Field(default=0, ge=0, le=1e8)
    contribution_growth: float = Field(default=0, ge=-1, le=1)
    appreciation: float = Field(default=0, ge=-1, le=1)
    dividend_income: float = Field(default=0, ge=0, le=1e9)
    new_purchase_yield: float = Field(default=0, ge=0, le=10)
    dividend_growth: float = Field(default=0, ge=-1, le=10)
    tax_drag: float = Field(default=0, ge=0, le=1)
    options_income: float = Field(default=0, ge=0, le=1e9)
    options_growth: float = Field(default=0, ge=-1, le=1)
    dividend_reinvest: float = Field(default=0, ge=0, le=1)
    options_reinvest: float = Field(default=0, ge=0, le=1)
    inflation: float = Field(default=0, ge=-0.95, le=1)


def forecast(s: ProjectionScenario) -> dict:
    """Accrue growth and income monthly; invest contributions and reinvestment at month-end."""
    capital = s.invested
    # Gross annual run-rates belonging to original holdings, contributions and reinvestment.
    rates = [s.dividend_income, 0.0, 0.0]
    capital_factor = (1 + s.appreciation) ** (1 / 12)
    income_factor = (1 + s.dividend_growth) ** (1 / 12)
    options_factor = (1 + s.options_growth) ** (1 / 12)
    options_rate = s.options_income
    contributions = reinvested = appreciation = 0.0
    rows = []
    for year in range(1, s.years + 1):
        dividends = options = available = 0.0
        origins = [0.0, 0.0, 0.0]
        for _ in range(12):
            capital_gain = capital * (capital_factor - 1)
            capital += capital_gain
            appreciation += capital_gain
            rates = [rate * income_factor for rate in rates]
            gross_parts = [rate / 12 for rate in rates]
            net_parts = [part * (1 - s.tax_drag) for part in gross_parts]
            for i, part in enumerate(net_parts):
                origins[i] += part
            net_div = sum(net_parts)
            options_rate *= options_factor
            opt = options_rate / 12
            reinvest = net_div * s.dividend_reinvest + opt * s.options_reinvest
            contribution = s.monthly_contribution * (1 + s.contribution_growth) ** (year - 1)
            capital += contribution + reinvest
            rates[1] += contribution * s.new_purchase_yield
            rates[2] += reinvest * s.new_purchase_yield
            contributions += contribution
            reinvested += reinvest
            dividends += net_div
            options += opt
            available += net_div + opt - reinvest
        rows.append({
            "year": year, "portfolio": capital + s.cash, "invested": capital,
            "dividends": dividends, "options": options, "available": available,
            "monthly_available": available / 12,
            "real_available": available / (1 + s.inflation) ** year,
            "original_income": origins[0],
            "original_base_income": s.dividend_income * (1 - s.tax_drag),
            "organic_growth_income": origins[0] - s.dividend_income * (1 - s.tax_drag),
            "contribution_income": origins[1],
            "reinvestment_income": origins[2], "contributions": contributions,
            "reinvested": reinvested, "appreciation": appreciation,
        })
    return {"rows": rows}
