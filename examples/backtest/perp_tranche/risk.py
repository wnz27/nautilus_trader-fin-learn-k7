"""Exact contract constraints and tranche accounting."""

from dataclasses import dataclass
from decimal import ROUND_CEILING
from decimal import ROUND_FLOOR
from decimal import Decimal


def align(value: Decimal, step: Decimal, up: bool) -> Decimal:
    return (value / step).to_integral_value(rounding=ROUND_CEILING if up else ROUND_FLOOR) * step


@dataclass(frozen=True)
class Rules:
    tick: Decimal
    step: Decimal
    minimum: Decimal
    notional: Decimal
    maximum: Decimal | None = None
    min_price: Decimal | None = None
    max_price: Decimal | None = None

    def split(
        self,
        free: Decimal,
        equity: Decimal,
        side: int,
        first: Decimal,
        close: Decimal,
        atr: Decimal,
    ) -> list[tuple[Decimal, Decimal]]:
        prices = [
            align(p, self.tick, side < 0)
            for p in (
                first,
                close - side * atr * Decimal(".15"),
                close - side * atr * Decimal(".30"),
            )
        ]
        for n, steps in ((3, 10), (2, 5), (1, 1)):
            each = free * Decimal(".985") * 15 / n
            if each < max(self.notional, steps * self.step * prices[0]) or min(prices[:n]) <= 0:
                continue
            orders = [(p, align(each / p, self.step, False)) for p in prices[:n]]
            if all(
                q >= self.minimum
                and p * q >= self.notional
                and (self.maximum is None or q <= self.maximum)
                and (self.min_price is None or p >= self.min_price)
                and (self.max_price is None or p <= self.max_price)
                for p, q in orders
            ):
                return orders if sum(p * q for p, q in orders) <= 35 * equity else []
        return []


def protection(side: int, avg: Decimal, tick: Decimal, take: Decimal) -> tuple[Decimal, Decimal]:
    stop = align(avg * (1 - side * Decimal(".025")), tick, side > 0)
    target = align(avg * (1 + side * take), tick, side > 0)
    if not 0 < side * (avg - stop) < avg * Decimal(".03"):
        raise ValueError(f"unsafe stop {stop} for {avg}")
    return stop, target


def transfer(balance: Decimal, unit: Decimal, reserve: Decimal) -> Decimal | None:
    if balance < unit * Decimal(".15"):
        return unit - balance if unit - balance <= reserve else None
    return unit - balance if balance >= unit * 3 else Decimal(0)
