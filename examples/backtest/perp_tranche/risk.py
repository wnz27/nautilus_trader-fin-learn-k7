"""Exact contract constraints and tranche accounting."""

from dataclasses import dataclass
from decimal import ROUND_CEILING
from decimal import ROUND_DOWN
from decimal import ROUND_FLOOR
from decimal import Decimal
from enum import StrEnum


LATENCY_NS = 200_000_000
LEVERAGE = 15
BUFFER = Decimal(".985")
MAKER = Decimal(".00014")
MAINTENANCE = Decimal(".005")
STOP = Decimal(".025")
CAP = 35


class Allocation(StrEnum):
    """Independent development contrasts against the original tranche rule."""

    ORIGINAL = "original"
    TOPUP = "graded_topup"
    WITHDRAW = "graded_withdraw"
    FIXED = "fixed_risk"
    MATCHED = "matched_risk"
    GRADED_2 = "graded_cap_2"
    GRADED_3 = "graded_cap_3"
    GRADED_4 = "graded_cap_4"
    GRADED_5 = "graded_cap_5"

    def ceiling(self, capital: Decimal, unit: Decimal) -> Decimal | None:
        """Cap pre-rounding notional at the planned stop risk, before costs and gaps."""
        if self == Allocation.FIXED:
            return capital * Decimal(".01") / STOP
        if self == Allocation.MATCHED:
            return budget(unit)
        if self in GRADED_CAPS:
            return capital * GRADED_CAPS[self] / STOP
        return None


GRADED_CAPS = {
    Allocation.GRADED_2: Decimal(".02"),
    Allocation.GRADED_3: Decimal(".03"),
    Allocation.GRADED_4: Decimal(".04"),
    Allocation.GRADED_5: Decimal(".05"),
}


@dataclass(frozen=True)
class AdaptiveRisk:
    """Scale the 3% stop budget by relative ATR and cap it by portfolio drawdown."""

    days: int = 30
    floor_at: Decimal | None = Decimal(".10")

    def rate(self, current: Decimal, reference: Decimal | None, drawdown: Decimal) -> Decimal:
        """Use zero days or no drawdown threshold for single-factor controls."""
        low, high = Decimal(".02"), Decimal(".04")
        rate = high
        if self.days:
            if reference is None or reference <= 0 or current <= 0:
                raise ValueError("missing volatility history")
            rate = min(rate, Decimal(".03") * reference / current)
        if self.floor_at is not None:
            rate = min(rate, high - (high - low) * drawdown / self.floor_at)
        return max(low, rate)


def budget(free: Decimal, ceiling: Decimal | None = None) -> Decimal:
    """Reserve a fee buffer before applying leverage."""
    available = free * BUFFER * LEVERAGE
    return available if ceiling is None else min(available, ceiling)


def align(value: Decimal, step: Decimal, up: bool) -> Decimal:
    """Round toward the specified side of the exchange grid."""
    return (value / step).to_integral_value(rounding=ROUND_CEILING if up else ROUND_FLOOR) * step


@dataclass(frozen=True)
class Rules:
    """Frozen price, quantity and notional constraints."""

    tick: Decimal
    step: Decimal
    minimum: Decimal
    notional: Decimal
    maximum: Decimal | None = None
    min_price: Decimal | None = None
    max_price: Decimal | None = None

    @classmethod
    def from_manifest(cls, values: dict[str, str]) -> "Rules":
        """Restore exact decimal exchange filters."""
        return cls(**{key: Decimal(value) for key, value in values.items()})

    def split(
        self,
        free: Decimal,
        equity: Decimal,
        side: int,
        first: Decimal,
        close: Decimal,
        atr: Decimal,
        ceiling: Decimal | None = None,
    ) -> list[tuple[Decimal, Decimal]]:
        """Return the largest viable set of equal-budget passive orders."""
        prices = [
            align(p, self.tick, side < 0)
            for p in (
                first,
                close - side * atr * Decimal(".15"),
                close - side * atr * Decimal(".30"),
            )
        ]
        for n, steps in ((3, 10), (2, 5), (1, 1)):
            each = budget(free, ceiling) / n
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
                return orders if sum(p * q for p, q in orders) <= CAP * equity else []
        return []


def protection(side: int, avg: Decimal, tick: Decimal, take: Decimal) -> tuple[Decimal, Decimal]:
    """Round stops toward the entry and profit targets away from it."""
    stop = align(avg * (1 - side * STOP), tick, side > 0)
    target = align(avg * (1 + side * take), tick, side > 0)
    if not 0 < side * (avg - stop) < avg * Decimal(".03"):
        raise ValueError(f"unsafe stop {stop} for {avg}")
    return stop, target


@dataclass(frozen=True)
class Thresholds:
    """Settled cash cutoffs in units of the initial tranche. None disables a leg."""

    topup: Decimal | None = Decimal(".15")
    withdraw: Decimal | None = Decimal(3)

    def __post_init__(self) -> None:
        """Keep transfers on the correct side of the target balance."""
        if self.topup is not None and not 0 < self.topup < 1:
            raise ValueError("top-up threshold must be between zero and one unit")
        if self.withdraw is not None and self.withdraw <= 1:
            raise ValueError("withdrawal threshold must exceed one unit")


DEFAULT_THRESHOLDS = Thresholds()


def transfer(
    balance: Decimal,
    unit: Decimal,
    reserve: Decimal,
    thresholds: Thresholds = DEFAULT_THRESHOLDS,
    allocation: Allocation = Allocation.ORIGINAL,
) -> Decimal | None:
    """Return the signed account adjustment or None for exhausted reserves."""
    if thresholds.topup is not None and balance < unit * thresholds.topup:
        amount = unit - balance
        if allocation == Allocation.TOPUP or allocation in GRADED_CAPS:
            line = unit * thresholds.topup
            if balance >= line * Decimal(".75"):
                amount /= 4
            elif balance >= line * Decimal(".5"):
                amount /= 2
            amount = amount.quantize(Decimal(".00000001"), rounding=ROUND_DOWN)
        return amount if amount <= reserve else None
    if thresholds.withdraw is not None and balance >= unit * thresholds.withdraw:
        amount = balance - unit
        if allocation == Allocation.WITHDRAW:
            excess = unit * (thresholds.withdraw - 1)
            if amount < excess * Decimal("1.25"):
                amount /= 4
            elif amount < excess * Decimal("1.5"):
                amount /= 2
            amount = amount.quantize(Decimal(".00000001"), rounding=ROUND_DOWN)
        return -amount
    return Decimal(0)
