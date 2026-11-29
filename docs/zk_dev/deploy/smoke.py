import json
from decimal import Decimal
from pathlib import Path
from tempfile import NamedTemporaryFile

from nautilus_trader import __version__
from nautilus_trader.backtest import BacktestEngine
from nautilus_trader.backtest import BacktestEngineConfig
from nautilus_trader.execution import MakerTakerFeeModel
from nautilus_trader.model import AccountType
from nautilus_trader.model import Currency
from nautilus_trader.model import Money
from nautilus_trader.model import OmsType
from nautilus_trader.model import Price
from nautilus_trader.model import Quantity
from nautilus_trader.model import QuoteTick
from nautilus_trader.model import Venue
from nautilus_trader.testkit.providers import TestInstrumentProvider

instrument = TestInstrumentProvider.audusd_sim()
usd = Currency.from_str("USD")
quotes = [
    QuoteTick(
        instrument_id=instrument.id,
        bid_price=Price.from_str("0.70000"),
        ask_price=Price.from_str("0.70001"),
        bid_size=Quantity.from_int(10_000),
        ask_size=Quantity.from_int(10_000),
        ts_event=timestamp,
        ts_init=timestamp,
    )
    for timestamp in (1_600_000_000_000_000_000, 1_600_000_001_000_000_000)
]

engine = BacktestEngine(BacktestEngineConfig(bypass_logging=True, run_analysis=False))
try:
    engine.add_venue(
        venue=Venue("SIM"),
        oms_type=OmsType.NETTING,
        account_type=AccountType.MARGIN,
        base_currency=usd,
        starting_balances=[Money(100_000, usd)],
        fee_model=MakerTakerFeeModel(maker_rate=Decimal(0), taker_rate=Decimal(0)),
    )
    engine.add_instrument(instrument)
    engine.add_data(quotes)
    engine.run()
    iterations = engine.get_result().iterations
    if iterations != len(quotes):
        raise RuntimeError(f"Expected {len(quotes)} replayed quotes, got {iterations}")
finally:
    engine.dispose()

report = Path("/data/runs/smoke.json")
result = {
    "status": "passed",
    "nautilus_version": __version__,
    "instrument": str(instrument.id),
    "quotes_replayed": iterations,
}
with NamedTemporaryFile("w", dir=report.parent, encoding="utf-8", delete=False) as staged:
    json.dump(result, staged, indent=2)
    staged.write("\n")
Path(staged.name).replace(report)
print(json.dumps(result))
