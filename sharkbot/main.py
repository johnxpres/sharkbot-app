"""Command line entry point.

    python -m sharkbot check       # verify config, contract rules and sizing
    python -m sharkbot run         # PAPER trading (default, no real orders)
    python -m sharkbot run --live  # real orders — only after a paper run looks sane
    python -m sharkbot ui          # web dashboard at http://127.0.0.1:8777/
    python -m sharkbot status      # saved state + open position
    python -m sharkbot close-all   # square off everything (asks for confirmation)

Ctrl+C is handled: state is saved and the process exits with code 130.
"""

from __future__ import annotations

import argparse
import logging
import logging.handlers
import math
import sys
import time

from .broker import Broker, BrokerError, ContractRules
from .client import SharkClient, redact
from .config import BotConfig, ConfigError, load_config
from .feed import PriceFeed, SocketPriceFeed
from .orchestrator import Orchestrator
from .paper import PaperBroker
from .state import StateStore

LOGGER = logging.getLogger("sharkbot")


def setup_logging(config: BotConfig, verbose: bool = False) -> None:
    """Console + rotating file.  Never logs keys or signatures."""
    root = logging.getLogger()
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    for handler in list(root.handlers):
        root.removeHandler(handler)

    console = logging.StreamHandler(sys.stdout)
    console.setLevel(logging.DEBUG if verbose else logging.INFO)
    console.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%H:%M:%S"))
    root.addHandler(console)

    try:
        config.log_file.parent.mkdir(parents=True, exist_ok=True)
        rotating = logging.handlers.RotatingFileHandler(
            config.log_file, maxBytes=2_000_000, backupCount=3, encoding="utf-8"
        )
        rotating.setLevel(logging.DEBUG)
        rotating.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)-7s %(name)s %(message)s")
        )
        root.addHandler(rotating)
    except OSError as exc:
        LOGGER.warning("could not open the log file %s: %s", config.log_file, exc)


def build_clients(config: BotConfig, *, live: bool):
    """Return ``(client, broker)`` for the requested mode."""
    client = SharkClient(
        api_key=config.api_key,
        api_secret=config.api_secret,
        base_url=config.api_base,
        timeout=config.request_timeout_s,
    )
    common = dict(
        symbol=config.symbol,
        margin_asset=config.margin_asset,
        leverage=config.leverage,
        margin_mode=config.margin_mode,
        margin_per_trade=config.margin_per_trade_inr,
        fixed_quantity=config.fixed_quantity,
    )
    if live:
        broker = Broker(
            client,
            device_type=config.device_type,
            user_category=config.user_category,
            **common,
        )
    else:
        broker = PaperBroker(client, **common)
    return client, broker


# --------------------------------------------------------------------- check
def cmd_check(config: BotConfig) -> int:
    """Read-only pre-flight.  Places no orders and changes no settings."""
    client, broker = build_clients(config, live=False)
    print(f"API base     : {config.api_base}")
    print(f"API key      : {redact(config.api_key)}  (secret {redact(config.api_secret)})")
    print(f"Symbol       : {config.symbol}   margin asset {config.margin_asset}")
    print(f"Mode         : {'LIVE' if config.live else 'PAPER'}")
    print(f"Leverage     : {config.leverage}x {config.margin_mode}")
    print()

    try:
        info = client.exchange_info(market=config.margin_asset)
        rules = ContractRules.from_exchange_info(info, config.symbol)
    except (BrokerError, Exception) as exc:  # noqa: BLE001 - report and stop
        print(f"FAILED: {exc}")
        return 1

    print("Contract rules")
    print(f"  price precision    : {rules.price_precision}")
    print(f"  quantity precision : {rules.quantity_precision}")
    print(f"  min / max quantity : {rules.min_qty} / {rules.max_qty}")
    print(f"  min notional       : {rules.min_notional} {config.margin_asset}")
    print(f"  max leverage       : {rules.max_leverage}x   taker fee {rules.taker_fee_pct}%")
    print()

    ticker = client.ticker(config.symbol)
    price = _price_from(ticker)
    if price is None:
        print(f"FAILED: no last price in the ticker response: {ticker!r}"[:400])
        return 1
    print(f"Last price   : {price} {config.margin_asset}")
    print()

    # The wallet is read FIRST: sizing depends on what the balance can cover.
    available: float | None = None
    try:
        wallet = client.futures_wallet(config.margin_asset)
    except Exception as exc:  # noqa: BLE001 - read-only diagnostic
        print(f"Wallet       : unreadable ({exc})")
    else:
        raw_available = wallet.get("maxWithdrawableBalance") or wallet.get(
            "withdrawableBalance"
        )
        balance = wallet.get("walletBalance")
        print(f"Wallet       : balance {balance} {config.margin_asset}, "
              f"available {raw_available} {config.margin_asset}")
        try:
            available = float(raw_available)
        except (TypeError, ValueError):
            available = None

    try:
        quantity = broker.quantity_for_price(price, available=available)
    except BrokerError as exc:
        print(f"SIZING FAILED: {exc}")
        try:
            need = broker.minimum_margin_required(price)
            if need:
                print(
                    f"  this contract needs at least {need:,.2f} "
                    f"{config.margin_asset} of margin per trade at "
                    f"{config.leverage}x to clear the exchange minimum"
                )
        except Exception:  # noqa: BLE001 - the hint is optional
            pass
        return 1

    notional = quantity * price
    margin = notional / max(1, config.leverage)
    print(f"Order size   : {quantity} {config.symbol}")
    print(f"Notional     : {notional:,.2f} {config.margin_asset}")
    print(f"Margin used  : {margin:,.2f} {config.margin_asset} at {config.leverage}x")
    if available is not None and margin > available:
        print(
            "  WARNING: this order needs more margin than the wallet holds — it "
            "will be rejected by the exchange"
        )
    print()

    try:
        position = client.positions("OPEN", config.symbol)
    except Exception as exc:  # noqa: BLE001
        print(f"Positions    : unreadable ({exc})")
    else:
        print(f"Open positions: {len(position)} on {config.symbol}")
        for record in position:
            print(f"  {record.get('positionType')} qty={record.get('quantity')} "
                  f"entry={record.get('entryPrice')}")
    print()
    print("check finished — no orders were placed")
    return 0


def _price_from(payload: dict) -> float | None:
    for key in ("c", "lastPrice", "last", "close", "price"):
        value = payload.get(key) if isinstance(payload, dict) else None
        if value is None:
            continue
        try:
            number = float(value)
        except (TypeError, ValueError):
            continue
        if math.isfinite(number) and number > 0:
            return number
    return None


# ------------------------------------------------------------------- status
def cmd_status(config: BotConfig) -> int:
    store = StateStore(config.state_file)
    state = store.load()
    print(f"State file  : {config.state_file}")
    print(f"Mode        : {'LIVE' if config.live else 'PAPER'}")
    print(f"Realised PnL: {state.realised_pnl:+.2f}")
    print(f"Ladder rung : {state.ladders_rung}")
    print(f"Believed    : {state.believed_open_side or 'flat'} "
          f"qty={state.believed_quantity}")
    engine = state.engine.as_dict()
    print("Engine      : " + ", ".join(f"{k}={v}" for k, v in engine.items()))
    print()
    client = SharkClient(
        config.api_key, config.api_secret, config.api_base, timeout=config.request_timeout_s
    )
    try:
        positions = client.positions("OPEN", config.symbol)
    except Exception as exc:  # noqa: BLE001
        print(f"Broker      : unreadable ({exc})")
        return 0
    if not positions:
        print("Broker      : flat")
    else:
        for record in positions:
            print(
                f"Broker      : {record.get('positionType')} qty={record.get('quantity')} "
                f"entry={record.get('entryPrice')} leverage={record.get('leverage')} "
                f"margin={record.get('marginInMarginAsset') or record.get('margin')}"
            )
    return 0


# ---------------------------------------------------------------- close-all
def cmd_close_all(config: BotConfig) -> int:
    client = SharkClient(
        config.api_key, config.api_secret, config.api_base, timeout=config.request_timeout_s
    )
    positions = client.positions("OPEN", config.symbol)
    if not positions:
        print(f"Nothing to close: no open position on {config.symbol}.")
        return 0
    print(f"{len(positions)} open position(s) on {config.symbol}:")
    for record in positions:
        print(
            f"  {record.get('positionType')} qty={record.get('quantity')} "
            f"entry={record.get('entryPrice')}"
        )
    answer = input("Close them with MARKET orders? [y/N] ").strip().lower()
    if answer not in {"y", "yes"}:
        print("Cancelled — nothing was sent.")
        return 1
    response = client.close_all_positions()
    print(f"Exchange response: {response}")
    return 0


# ---------------------------------------------------------------------- run
def cmd_run(config: BotConfig, cycles: int | None = None) -> int:
    """Run the bot loop.  Paper unless ``config.live`` is set."""
    client, broker = build_clients(config, live=config.live)
    if config.feed_transport == "websocket":
        feed = SocketPriceFeed(config.symbol, clock=time.time)
        feed.start()
    else:
        feed = PriceFeed(client, config.symbol, clock=time.time)
    orchestrator = Orchestrator(
        config, client=client, broker=broker, feed=feed, guards=_build_guards(config)
    )
    if config.live:
        LOGGER.warning(
            "LIVE MODE: real orders will be sent to %s with %dx %s margin",
            config.api_base,
            config.leverage,
            config.margin_mode,
        )
    else:
        LOGGER.info("PAPER MODE: no orders are sent (use --live for real trading)")
    return orchestrator.run(max_cycles=cycles)


def _build_guards(config: BotConfig):
    from .guards import (
        AdverseStop,
        AutoRounds,
        FeedWatchdog,
        GuardSet,
        OutageTracker,
        TargetLadder,
        TradingWindow,
    )

    window = TradingWindow()
    if config.trading_window:
        window = TradingWindow(start=config.trading_window[0], end=config.trading_window[1])
    return GuardSet(
        feed=FeedWatchdog(freeze_after_s=config.price_freeze_s),
        outage=OutageTracker(gap_s=config.feed_gap_s, giveup_s=config.feed_giveup_s),
        adverse=AdverseStop(enabled=config.adverse_stop_enabled, pct=config.adverse_stop_pct),
        ladder=TargetLadder(
            enabled=config.ladder_enabled,
            step=config.ladder_step,
            max_gap_enabled=config.ladder_max_gap_enabled,
            max_gap=config.ladder_max_gap,
            seed_ticks=config.ladder_seed_ticks,
        ),
        window=window,
        rounds=AutoRounds(
            enabled=config.rounds_enabled,
            mode=config.round_limit_mode,
            seconds=config.round_seconds,
            profit=config.round_profit_inr,
            pause_seconds=config.round_pause_seconds,
            start_at=config.round_start_at,
        ),
    )


# ----------------------------------------------------------------------- ui
def cmd_ui(
    config: BotConfig,
    *,
    host: str,
    port: int,
    live: bool,
) -> int:
    """Serve the dashboard and let it drive the bot."""
    from .service import BotService, MemoryLogHandler
    from .ui import UiServer

    from . import __version__

    handler = MemoryLogHandler()
    handler.setLevel(logging.DEBUG)
    logging.getLogger().addHandler(handler)
    LOGGER.info("sharkbot version %s", __version__)

    # A separate read-only client for the order history, so polling the
    # dashboard never touches the trading client's clock sync or rate budget.
    # It is rebuilt on every fetch from the CURRENT config, so credentials
    # added later via the Config button are picked up without a restart.
    def make_history_client() -> SharkClient:
        return SharkClient(
            config.api_key,
            config.api_secret,
            config.api_base,
            timeout=config.request_timeout_s,
        )

    def fetch_recent_orders() -> list[dict]:
        payload = make_history_client().get(
            "/v1/order/order-history",
            {"symbol": config.symbol, "sortOrder": "desc", "pageSize": "12"},
        )
        rows = payload.get("data") if isinstance(payload, dict) else payload
        return rows if isinstance(rows, list) else []

    def fetch_wallet() -> dict:
        return make_history_client().futures_wallet(config.margin_asset)

    def fetch_symbols() -> list[str]:
        info = make_history_client().exchange_info(config.margin_asset)
        contracts = info.get("contracts") if isinstance(info, dict) else None
        if not isinstance(contracts, list):
            return []
        return [
            str(contract.get("name")).upper()
            for contract in contracts
            if isinstance(contract, dict) and contract.get("name")
        ]

    def fetch_contracts() -> list[dict]:
        """The listed contracts with the numbers the picker shows.

        The pair list alone is a wall of ticker symbols, so each row also
        carries what the exchange's own contract list puts on screen: the
        display name, the maximum leverage and the live last price with its
        24h change.  A ticker read that fails leaves that row's numbers empty
        rather than dropping the contract — an unreadable price must never make
        a tradeable pair disappear from the picker.
        """
        info = make_history_client().exchange_info(config.margin_asset)
        contracts = info.get("contracts") if isinstance(info, dict) else None
        if not isinstance(contracts, list):
            return []
        rows: list[dict] = []
        for contract in contracts:
            if not isinstance(contract, dict):
                continue
            name = contract.get("name") or contract.get("contractName")
            if not name:
                continue
            symbol = str(name).upper()
            row = {
                "symbol": symbol,
                "name": contract.get("contractName") or symbol,
                "leverage": contract.get("maxLeverage"),
                "last_price": None,
                "change_pct": None,
            }
            try:
                ticker = make_history_client().ticker(symbol)
            except Exception:  # noqa: BLE001 - the row stays, its numbers do not
                ticker = {}
            if isinstance(ticker, dict):
                row["last_price"] = ticker.get("c") or ticker.get("lastPrice")
                row["change_pct"] = ticker.get("P") or ticker.get("priceChangePercent")
            rows.append(row)
        return rows

    service = BotService(
        config,
        builder=lambda want_live: build_clients(config, live=want_live),
        guards_factory=lambda: _build_guards(config),
        log_handler=handler,
        orders_fetcher=fetch_recent_orders,
        wallet_fetcher=fetch_wallet,
        symbols_fetcher=fetch_symbols,
        contracts_fetcher=fetch_contracts,
    )
    service.start_orders_refresh()
    service.start_wallet_refresh()
    service.start_contracts_refresh()
    try:
        ui = UiServer(service, host=host, port=port, log_handler=handler)
    except OSError as exc:
        print(f"Could not listen on {host}:{port} — {exc}")
        print("Another copy may already be running; try --port with a free port.")
        return 1

    print(f"Dashboard : {ui.url}")
    print(f"Mode      : {'LIVE' if config.live else 'PAPER'} (the page can start either)")
    print("Stop with Ctrl+C.")
    print("The bot does not start automatically — press Start in the dashboard.")

    try:
        ui.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting the dashboard down…")
    finally:
        service.stop_orders_refresh()
        service.stop()
        ui.shutdown()
        logging.getLogger().removeHandler(handler)
    return 0


# --------------------------------------------------------------------- main
def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="sharkbot",
        description="Index Cross bot for Shark Exchange futures (SOL/INR by default)",
    )
    sub = parser.add_subparsers(dest="command")

    run_parser = sub.add_parser("run", help="run the bot (paper by default)")
    run_parser.add_argument("--live", action="store_true", help="send real orders")
    run_parser.add_argument("--once", action="store_true", help="run a single cycle")
    run_parser.add_argument("--cycles", type=int, default=None, help="stop after N cycles")
    run_parser.add_argument("-v", "--verbose", action="store_true", help="debug logging")

    check_parser = sub.add_parser("check", help="read-only pre-flight check")
    check_parser.add_argument("-v", "--verbose", action="store_true")
    status_parser = sub.add_parser("status", help="show saved state and open position")
    status_parser.add_argument("-v", "--verbose", action="store_true")
    close_parser = sub.add_parser("close-all", help="square off open positions")
    close_parser.add_argument("-v", "--verbose", action="store_true")

    ui_parser = sub.add_parser("ui", help="serve the web dashboard")
    ui_parser.add_argument("--host", default="127.0.0.1", help="bind address (localhost only)")
    ui_parser.add_argument("--port", type=int, default=8777, help="port to listen on")
    ui_parser.add_argument("--live", action="store_true", help="start the bot in LIVE mode")
    ui_parser.add_argument("-v", "--verbose", action="store_true")

    args = parser.parse_args(argv)
    command = args.command or "run"
    verbose = bool(getattr(args, "verbose", False))

    try:
        config = load_config(
            live_override=True if getattr(args, "live", False) else None,
            # the dashboard must start even before API credentials exist, so the
            # operator can add them via the Config button; every other command
            # still requires them at startup.
            require_credentials=(command != "ui"),
        )
    except ConfigError as exc:
        print(f"Configuration error: {exc}")
        print("Fill in .env (see .env.example) and try again.")
        return 2

    setup_logging(config, verbose=verbose)

    try:
        if command == "check":
            return cmd_check(config)
        if command == "status":
            return cmd_status(config)
        if command == "close-all":
            return cmd_close_all(config)
        if command == "ui":
            return cmd_ui(
                config,
                host=args.host,
                port=args.port,
                live=bool(getattr(args, "live", False)),
            )
        if command == "run":
            cycles = 1 if getattr(args, "once", False) else getattr(args, "cycles", None)
            return cmd_run(config, cycles)
    except KeyboardInterrupt:
        print("\nInterrupted — state saved.")
        return 130
    except EOFError:
        print("\nNo input — nothing was done.")
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
