"""Strategy-Short order groups and settled cash transfers."""

from __future__ import annotations

from collections.abc import Callable
from decimal import ROUND_HALF_EVEN
from decimal import Decimal
from functools import wraps
from typing import Any
from typing import NamedTuple

from nautilus_trader.backtest import SimulationModule
from nautilus_trader.backtest import SimulationModuleContext
from nautilus_trader.common import TimeEvent
from nautilus_trader.model import FIXED_PRECISION
from nautilus_trader.model import Bar
from nautilus_trader.model import ClientOrderId
from nautilus_trader.model import FundingRateUpdate
from nautilus_trader.model import MarkPriceUpdate
from nautilus_trader.model import Money
from nautilus_trader.model import OrderFilled
from nautilus_trader.model import OrderSide
from nautilus_trader.model import Price
from nautilus_trader.model import Quantity
from nautilus_trader.model import TriggerType
from nautilus_trader.trading import Strategy

from .catalog import PERIODS
from .catalog import USDT
from .catalog import bar_type
from .catalog import candle
from .market import DAY
from .market import HOUR
from .market import MINUTE
from .risk import protection
from .risk import transfer
from .signals import Signals


def money(value: Decimal) -> Decimal:
    return value.quantize(Decimal(1).scaleb(-FIXED_PRECISION), rounding=ROUND_HALF_EVEN)


class Point(NamedTuple):
    ts: int
    account: Decimal
    reserve: Decimal
    withdrawn: Decimal
    floating: Decimal
    wealth: Decimal


class Vault(SimulationModule):
    """Apply transfers only after the venue has finalized the group."""

    def __init__(self, capital: Decimal, parts: int) -> None:
        self.unit = capital / parts
        self.reserve = capital - self.unit
        self.withdrawn = Decimal(0)
        self.pending: dict | None = None
        self.last = -1
        self.halted = False
        self.events: list[dict] = []
        self.strategy: Short

    def propose(self, ts: int, cash: Decimal, busy: bool) -> list[Money]:
        if busy or self.pending or ts <= self.last or self.halted:
            return []
        self.last = ts
        amount = transfer(cash, self.unit, self.reserve)
        if amount is None:
            self.events.append(
                {"ts": ts, "kind": "exhausted", "cash": cash, "reserve": self.reserve}
            )
            self.halted = True
        elif amount:
            self.pending = {
                "ts": ts,
                "kind": "topup" if amount > 0 else "withdraw",
                "amount": amount,
                "before": cash,
                "reserve_before": self.reserve,
                "withdrawn_before": self.withdrawn,
                "transfer_id": f"transfer-{ts}",
            }
            return [Money.from_decimal_exact(amount, USDT)]
        return []

    def process(self, _ts_now: int, _context: SimulationModuleContext) -> list[Money] | None:
        ts_now, context = _ts_now, _context
        s = self.strategy
        if s.error:
            raise RuntimeError(s.error)
        if ts_now in s.settlements:
            rate = s.settlements.pop(ts_now)
            amount = Money.from_decimal(-s.net * s.mark * rate, USDT).as_decimal()
            s.record(ts_now, "funding", rate=rate, mark=s.mark, net=s.net, amount=amount)
        if s.active and not context.positions and not s.net and not s.live and not s.waiting:
            s.record(ts_now, "group_end", filled=s.first is not None)
            s.active = False
            adjustments = self.propose(ts_now, s.cash(), False)
            if adjustments and self.pending:
                self.pending["group"] = s.group
                return adjustments
        if ts_now == s.mark_time:
            s.value(ts_now)
        return None

    def acknowledge(self, _outcomes: Any) -> None:
        outcomes = _outcomes
        event = self.pending
        if not event:
            return
        self.pending = None
        (outcome,) = outcomes
        if outcome.applied:
            self.reserve -= max(event["amount"], Decimal(0))
            self.withdrawn -= min(event["amount"], Decimal(0))
            event.update(after=self.unit, reserve=self.reserve, withdrawn=self.withdrawn)
        else:
            event.update(kind="transfer_failed", error=outcome.error)
            self.halted = True
        self.events.append(event)
        if hasattr(self, "strategy"):
            s = self.strategy
            if outcome.applied and s.cash() != self.unit:
                raise ValueError(f"unreconciled adjustment at {event['ts']}")
            if event["ts"] == s.mark_time:
                s.value(s.mark_time)


def checked(callback: Callable) -> Callable:
    # A Python callback error can otherwise be logged without failing a backtest
    @wraps(callback)
    def invoke(self: Short, *args: Any) -> None:
        try:
            callback(self, *args)
        except Exception as e:
            self.error = (
                f"{getattr(callback, '__name__', 'callback')} at {self.clock.timestamp_ns()}: {e}"
            )
            raise

    return invoke


class Short(Strategy):
    """Use closed bars for decisions and a clock alert for the actual BBO arrival."""

    def __init__(self, config: Any) -> None:
        super().__init__()
        self.trial = config
        self.item = config.tape.item
        self.rules = config.tape.rules
        self.params = config.settings
        self.vault = config.vault
        self.vault.strategy = self
        self.events = self.vault.events
        self.points: list[Point] = []
        self.signals = Signals(self.rules.tick, self.params)
        self.live: dict[ClientOrderId, str] = {}
        self.submissions: dict[ClientOrderId, int] = {}
        self.roles: dict[ClientOrderId, str] = {}
        self.settlements: dict[int, Decimal] = {}
        self.group = 0
        self.mark_time = -1
        self.mark = Decimal(0)
        self.active = False
        self.waiting = False
        self.first: int | None = None
        self.net = Decimal(0)
        self.average = Decimal(0)
        self.error = ""
        self.exiting = False
        self.refresh = False
        self.flush_at = -1
        self.limits: tuple[Decimal, Decimal] | None = None
        self.effective = 0
        self.frames = {bar_type(self.item.id, p): p for p in PERIODS}

    def record(self, ts: int, kind: str, **values: Any) -> None:
        self.events.append(dict(ts=ts, kind=kind, group=self.group, **values))

    def _account(self) -> Any:
        account = self.cache.account_for_venue(self.item.venue)
        if account is None:
            raise RuntimeError("missing margin account")
        return account

    def cash(self) -> Decimal:
        return self._account().balance_total(USDT).as_decimal()

    def value(self, ts: int) -> None:
        if ts <= self.trial.warmup:
            return
        cash = self.cash()
        floating = money(self.net * (self.mark - self.average))
        v, w = self.vault.reserve, self.vault.withdrawn
        point = Point(ts, cash + floating, v, w, floating, cash + floating + v + w)
        if self.points and self.points[-1].ts == ts:
            self.points[-1] = point
        else:
            self.points.append(point)

    @checked
    def on_start(self) -> None:
        for frame in self.frames:
            self.subscribe_bars(frame)
        self.subscribe_mark_prices(self.item.id)
        self.subscribe_funding_rates(self.item.id)

    @checked
    def on_funding_rate(self, funding_rate: FundingRateUpdate) -> None:
        self.signals.rate = funding_rate.rate
        self.settlements[funding_rate.ts_init] = funding_rate.rate
        self.record(funding_rate.ts_init, "rate", rate=funding_rate.rate)

    @checked
    def on_bar(self, bar: Bar) -> None:
        period = self.frames[bar.bar_type]
        ts = bar.ts_init
        if period == MINUTE:
            return
        b = candle(bar)
        if period == DAY:
            self.signals.daily(b)
        elif period == 4 * HOUR:
            self.signals.four_hour(b)
        else:
            for event in self.signals.hour(b, active=ts > self.trial.warmup):
                self.events.append(event)
                if event["kind"] == "signal":
                    self._decide(event)

    def _decide(self, event: dict) -> None:
        ts = event["ts"]
        if self.active or self.vault.halted or self.vault.pending or ts >= self.trial.stop:
            self.record(
                ts,
                "skip",
                reason="end"
                if ts >= self.trial.stop
                else "halted"
                if self.vault.halted
                else "busy",
            )
            return
        self.group = ts
        event["group"] = ts
        self.active = self.waiting = True
        self.first = None
        self.exiting = False
        self.limits = None
        self.signal = event
        self.side = event["side"]
        quote = self.trial.tape.quotes.get(ts)
        if quote is None:
            if not self.trial.diagnostic:
                self.error = f"missing BBO at {ts}"
                return
            self.quote = (
                ts,
                event["price"] - self.rules.tick,
                event["price"] + self.rules.tick,
                "模拟盘口",
            )
            self._enter(ts)
        else:
            self.quote = quote
            self._alert("quote", quote[0])

    def _alert(self, action: str, ts: int) -> None:
        self.clock.set_time_alert_ns(f"{action}-{self.group}", ts, callback=self.on_time_event)

    @checked
    def on_time_event(self, event: TimeEvent) -> None:
        action, group = str(event.name).split("-")
        if int(group) != self.group or not self.active:
            return
        ts = event.ts_event
        if action == "quote":
            self._enter(ts)
        elif action == "expire":
            self.record(ts, "expire")
            self._cancel(entries_only=True)
        elif action == "timeout" and self.net:
            self._exit(ts, "timeout")

    def _enter(self, ts: int) -> None:
        self.waiting = False
        seen, bid, ask, source = self.quote
        self.record(
            ts, "quote", decision=self.group, bid=bid, ask=ask, quote_time=seen, source=source
        )
        if ts >= self.trial.stop:
            self.record(ts, "skip", reason="end")
            return
        first = Decimal(bid if self.side == 1 else ask)
        free = self._account().balance_free(USDT).as_decimal()
        plan = self.rules.split(
            free, self.cash(), self.side, first, self.signal["price"], self.signal["atr"]
        )
        if not plan:
            self.record(ts, "skip", reason="contract or exposure")
            return
        self.record(
            ts,
            "plan",
            legs=len(plan),
            budget=free * Decimal(".985") * 15,
            loss=free * Decimal(".985") * 15 - sum(p * q for p, q in plan),
        )
        self._alert("expire", ts + 2 * HOUR)
        for i, (price, qty) in enumerate(plan, 1):
            order = self.order_factory.limit(
                self.item.id,
                OrderSide.BUY if self.side > 0 else OrderSide.SELL,
                Quantity.from_decimal_dp(qty, self.item.size_precision),
                Price.from_decimal_dp(price, self.item.price_precision),
                post_only=True,
            )
            self._send(ts, f"entry{i}", order, price)

    def _send(self, ts: int, role: str, order: Any, price: Decimal | None = None) -> None:
        key = order.client_order_id
        self.roles[key] = self.live[key] = role
        self.submissions[key] = ts
        self.record(
            ts, "submit", role=role, order=str(key), price=price, qty=order.quantity.as_decimal()
        )
        self.submit_order(order)
        self._latency()

    def _latency(self) -> None:
        # Wake the venue at command arrival, before the next minute changes the book
        ts = self.clock.timestamp_ns() + 200_000_000
        if ts != self.flush_at:
            self.flush_at = ts
            self._alert(f"settle{ts}", ts)

    def _cancel(self, entries_only: bool = False) -> None:
        for key, role in list(self.live.items()):
            if role == "cleanup" or (entries_only and not role.startswith("entry")):
                continue
            order = self.cache.order(key)
            if order and not order.is_closed and not order.is_pending_cancel:
                self.cancel_order(key)
                self._latency()

    @checked
    def on_order_event(self, event: Any) -> None:
        key = event.client_order_id
        ts = event.ts_event
        status = type(event).__name__
        role = self.roles.get(key, "liquidation")
        order = self.cache.order(key)
        if order and order.is_closed:
            self.live.pop(key, None)
        self.record(
            ts,
            status,
            role=role,
            order=str(key),
            elapsed_ns=ts - self.submissions.get(key, ts),
            reason=str(getattr(event, "reason", "")),
        )
        if isinstance(event, OrderFilled):
            self._fill(event, role)
        elif status == "OrderTriggered" and role == "stop":
            self.exiting = True
            self._cancel(entries_only=True)
        elif (
            status in {"OrderRejected", "OrderDenied", "OrderModifyDenied", "OrderModifyRejected"}
            and self.net
        ):
            if role in ("stop", "take"):
                self._exit(ts, "protection_failed")
            elif role == "cleanup":
                self.error = f"failed reduce-only exit at {ts}"

    def _fill(self, event: OrderFilled, role: str) -> None:
        ts = event.ts_event
        price = event.last_px.as_decimal()
        qty = event.last_qty.as_decimal()
        old = self.net
        self.net += qty if event.is_buy else -qty
        entry = role.startswith("entry")
        gross = Decimal(0)
        if entry:
            if ts <= self.group:
                self.error = f"non-causal fill at {ts}"
                return
            if not old:
                self.first = ts
                if not self.exiting:
                    self._alert("timeout", ts + DAY)
            self.average = (self.average * abs(old) + price * qty) / abs(self.net)
        else:
            if not old or old * self.net < 0:
                self.error = f"reversal at {ts}"
                return
            gross = money(self.side * (price - self.average) * qty)
            self.exiting = True
        liquidity = event.liquidity_side.name
        self.record(
            ts,
            "fill",
            role=role,
            order=str(event.client_order_id),
            trade=str(event.trade_id),
            qty=qty,
            price=price,
            net=self.net,
            average=self.average,
            gross=gross,
            fee=event.commission.as_decimal() if event.commission else Decimal(0),
            liquidity=liquidity,
            unexpected_taker=entry and liquidity == "TAKER",
            mark=self.mark,
            first=self.first,
            decision=self.group,
            submitted=self.submissions.get(event.client_order_id),
            delay_ns=ts - self.submissions.get(event.client_order_id, ts),
            overtime_ns=max(0, ts - (self.first or ts) - DAY),
        )
        if role == "liquidation":
            self.value(ts)
        if not self.net:
            self._cancel()
            self.limits = None
            self.refresh = False
        elif self.exiting:
            self._cancel(entries_only=True)
            if entry or role in ("stop", "cleanup"):
                self._exit(ts, "remainder")
            else:
                self.refresh = True
        else:
            self.refresh = True

    def _exit(self, ts: int, reason: str) -> None:
        if not self.net or "cleanup" in self.live.values():
            return
        self.exiting = True
        self.refresh = False
        self._cancel()
        self.record(ts, reason, net=self.net)
        order = self.order_factory.market(
            self.item.id,
            OrderSide.SELL if self.net > 0 else OrderSide.BUY,
            Quantity.from_decimal_dp(abs(self.net), self.item.size_precision),
            reduce_only=True,
        )
        self._send(ts, "cleanup", order)

    @checked
    def on_mark_price(self, mark_price: MarkPriceUpdate) -> None:
        self.mark = mark_price.value.as_decimal()
        self.mark_time = mark_price.ts_init
        if self.refresh and self.net:
            self.refresh = False
            try:
                self._protect(self.mark_time)
            except (ValueError, RuntimeError) as e:
                self.record(self.mark_time, "unsafe", reason=str(e))
                self._exit(self.mark_time, "protection_failed")

    def _protect(self, ts: int) -> None:
        stop, take = protection(self.side, self.average, self.rules.tick, self.params.take)
        self.limits = (stop, take)
        self.effective = ts + 200_000_000
        qty = Quantity.from_decimal_dp(abs(self.net), self.item.size_precision)
        side = OrderSide.SELL if self.net > 0 else OrderSide.BUY
        self.record(ts, "protect", qty=abs(self.net), stop=stop, take=take, average=self.average)
        for role, price in (("stop", stop), ("take", take)):
            px = Price.from_decimal_dp(price, self.item.price_precision)
            key = next((k for k, r in self.live.items() if r == role), None)
            if key is not None:
                current = self.cache.order(key)
                if current is None:
                    raise ValueError(f"missing protection order {key}")
                old_price = current.trigger_price if role == "stop" else current.price
                if current.leaves_qty != qty or old_price != px:
                    total = Quantity.from_decimal_dp(
                        abs(self.net) + current.filled_qty.as_decimal(), self.item.size_precision
                    )
                    self.modify_order(
                        key,
                        quantity=total,
                        price=px if role == "take" else None,
                        trigger_price=px if role == "stop" else None,
                    )
                    self._latency()
            elif role == "stop":
                self._send(
                    ts,
                    role,
                    self.order_factory.stop_market(
                        self.item.id,
                        side,
                        qty,
                        px,
                        trigger_type=TriggerType.LAST_PRICE,
                        reduce_only=True,
                    ),
                    price,
                )
            else:
                self._send(
                    ts,
                    role,
                    self.order_factory.limit(self.item.id, side, qty, px, reduce_only=True),
                    price,
                )
