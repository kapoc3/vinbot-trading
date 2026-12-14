import asyncio
import logging
from typing import Dict, Any, List, Optional
from app.core.config import get_settings
from app.services.binance_client import binance_client
from app.services.persistence import persistence
from app.services.risk_manager import risk_manager
from app.services.notifications import notification_service
from app.services.paper_trading import paper_trading_engine, get_paper_engine
from app.core.metrics import trading_orders_total

logger = logging.getLogger(__name__)
settings = get_settings()


class TradingEngine:
    def __init__(self):
        self.order_history = []
        self.is_running = True
        self.paper_engine = get_paper_engine()

    async def place_market_order(self, symbol: str, side: str, quantity: float, rsi: Optional[float] = None, current_price: float = 0.0, notify: bool = True) -> Dict[str, Any]:
        """Place a MARKET order on Binance and persist the result."""
        params = {
            "symbol": symbol,
            "side": side,
            "type": "MARKET",
            "quantity": str(quantity)
        }

        # Check if paper trading for this symbol
        if self.paper_engine.is_paper_symbol(symbol):
            logger.info(f"PAPER | Placing {side} MARKET order for {quantity} {symbol}")
            trade = self.paper_engine.open_position(symbol, side, quantity, current_price)

            if trade:
                order = {
                    "symbol": symbol,
                    "side": side,
                    "type": "MARKET",
                    "quantity": str(quantity),
                    "price": str(current_price),
                    "executedQty": str(quantity),
                    "orderId": self.paper_engine.order_counter,
                    "status": "FILLED",
                    "paper": True
                }
                self.order_history.append(order)
                await persistence.save_order(order, rsi=rsi)
                trading_orders_total.labels(symbol=symbol, side=side).inc()
                return order
            else:
                raise Exception("Failed to execute paper order")

        # Route to designated broker adapter (Alpaca, Binance, or Dual by symbol)
        from app.services.brokers import get_broker_adapter_for_symbol
        adapter = get_broker_adapter_for_symbol(symbol)
        if adapter.broker_name == "alpaca":
            order = await adapter.place_order(symbol, side, quantity)
            self.order_history.append(order)
            await persistence.save_order(order, rsi=rsi)
            if notify:
                exec_price = float(order.get("price", current_price or 0.0) or 0.0)
                exec_qty = float(order.get("executedQty", quantity) or quantity)
                await notification_service.notify_order(
                    symbol, side, exec_price, exec_qty, rsi=rsi, balance=0.0, quote_asset="USD"
                )
            trading_orders_total.labels(symbol=symbol, side=side).inc()
            return order

        try:
            logger.info(f"Placing {side} MARKET order for {quantity} {symbol}")
            order = await binance_client.request("POST", "/v3/order", params=params, signed=True)
            self.order_history.append(order)
            
            # Task 3.3: Save to persistent database
            await persistence.save_order(order, rsi=rsi)
            
            # Task 2.1: Notify via Telegram (when notify=True)
            if notify:
                exec_price = float(order.get("price", 0) or order.get("fills", [{}])[0].get("price", 0))
                exec_qty = float(order.get("executedQty", quantity))
                quote_asset = "USDC" if "USDC" in symbol else "USDT"
                bal_info = await binance_client.get_asset_balance(quote_asset)
                current_bal = float(bal_info.get("free", 0.0))
                await notification_service.notify_order(symbol, side, exec_price, exec_qty, rsi=rsi, balance=current_bal, quote_asset=quote_asset)
            
            # Prometheus Counter
            trading_orders_total.labels(symbol=symbol, side=side).inc()
            
            return order
        except Exception as e:
            logger.error(f"Failed to place market order: {e}")
            raise e

    async def place_limit_order_with_fallback(
        self,
        symbol: str,
        side: str,
        quantity: float,
        rsi: Optional[float] = None,
        current_price: float = 0.0,
        notify: bool = True,
        timeout_seconds: Optional[int] = None,
        fallback_to_market: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """
        Hybrid LIMIT Maker execution for BUY entries and Take Profit exits:
        Places a GTC LIMIT order at best bid (BUY) or best ask (SELL) to capture the spread
        instead of paying it. Polls up to timeout_seconds; if unfilled, cancels cleanly and
        falls back to MARKET so no Take Profit or valid entry is missed.
        """
        if (
            self.paper_engine.is_paper_symbol(symbol)
            or getattr(settings, "BINANCE_ENV", "prod") == "mock"
            or getattr(settings, "BROKER_BACKEND", "binance").lower() == "alpaca"
        ):
            return await self.place_market_order(symbol, side, quantity, rsi=rsi, current_price=current_price, notify=notify)

        timeout_sec = int(timeout_seconds if timeout_seconds is not None else getattr(settings, "LIMIT_ORDER_TIMEOUT_SECONDS", 12))
        do_fallback = bool(fallback_to_market if fallback_to_market is not None else getattr(settings, "LIMIT_FALLBACK_TO_MARKET", True))

        try:
            # 1. Fetch live best bid/ask and tickSize
            book = await binance_client.request("GET", "/api/v3/ticker/bookTicker", params={"symbol": symbol}, signed=False)
            lot_info = await binance_client.get_exchange_info(symbol)
            tick_size = float(lot_info.get("tickSize", 0.0) or 0.0)

            raw_limit_price = float(book.get("bidPrice", 0.0)) if side == "BUY" else float(book.get("askPrice", 0.0))
            if raw_limit_price <= 0 or tick_size <= 0:
                return await self.place_market_order(symbol, side, quantity, rsi=rsi, current_price=current_price, notify=notify)

            limit_price_str = binance_client.round_step(raw_limit_price, tick_size)
            limit_price = float(limit_price_str)
            if limit_price <= 0:
                return await self.place_market_order(symbol, side, quantity, rsi=rsi, current_price=current_price, notify=notify)

            params = {
                "symbol": symbol,
                "side": side,
                "type": "LIMIT",
                "timeInForce": "GTC",
                "quantity": str(quantity),
                "price": limit_price_str,
            }
            logger.info(f"HYBRID LIMIT | Placing {side} LIMIT maker order for {quantity} {symbol} @ {limit_price_str}")
            order = await binance_client.request("POST", "/v3/order", params=params, signed=True)
            order_id = order.get("orderId")

            # 2. Poll until FILLED or timeout
            elapsed = 0.0
            poll_step = 2.0
            while order.get("status") not in ("FILLED", "CANCELED", "REJECTED", "EXPIRED") and elapsed < timeout_sec:
                await asyncio.sleep(poll_step)
                elapsed += poll_step
                order = await self.check_order_status(symbol, order_id)

            if order.get("status") == "FILLED":
                logger.info(f"HYBRID LIMIT | {side} LIMIT order {order_id} FILLED @ {limit_price_str} (spread saved!)")
                self.order_history.append(order)
                await persistence.save_order(order, rsi=rsi)
                if notify:
                    exec_price = float(order.get("price", limit_price) or limit_price)
                    exec_qty = float(order.get("executedQty", quantity) or quantity)
                    quote_asset = "USDC" if "USDC" in symbol else "USDT"
                    bal_info = await binance_client.get_asset_balance(quote_asset)
                    current_bal = float(bal_info.get("free", 0.0))
                    await notification_service.notify_order(
                        symbol, side, exec_price, exec_qty, rsi=rsi, balance=current_bal, quote_asset=quote_asset
                    )
                trading_orders_total.labels(symbol=symbol, side=side).inc()
                return order

            # 3. Timeout reached -> cancel remaining open order
            try:
                await self.cancel_order(symbol, order_id)
                order = await self.check_order_status(symbol, order_id)
            except Exception as ce:
                logger.warning(f"HYBRID LIMIT | Cancel check for {order_id}: {ce}")

            exec_qty = float(order.get("executedQty", 0.0) or 0.0)
            if exec_qty > 0 and (exec_qty * limit_price) >= 5.50:
                logger.info(f"HYBRID LIMIT | Partial fill retained ({exec_qty} {symbol} @ {limit_price_str})")
                self.order_history.append(order)
                await persistence.save_order(order, rsi=rsi)
                trading_orders_total.labels(symbol=symbol, side=side).inc()
                return order

            # 4. Fallback to MARKET for remaining quantity
            if do_fallback:
                rem_qty = max(0.0, float(quantity) - exec_qty)
                step_size = float(lot_info.get("stepSize", 0.000001))
                rem_qty_rounded = float(binance_client.round_step(rem_qty, step_size))
                if rem_qty_rounded > 0:
                    logger.info(
                        f"HYBRID LIMIT | Timeout ({timeout_sec}s) on {symbol} {side} LIMIT -> falling back to MARKET ({rem_qty_rounded})"
                    )
                    return await self.place_market_order(
                        symbol, side, rem_qty_rounded, rsi=rsi, current_price=current_price, notify=notify
                    )

            logger.info(
                f"HYBRID LIMIT | Timeout ({timeout_sec}s) on {symbol} {side} LIMIT (unfilled, canceled; fallback disabled) -> skipping."
            )
            return None
        except Exception as e:
            logger.warning(f"HYBRID LIMIT | Error placing LIMIT for {symbol} {side} ({e}) -> falling back to MARKET")
            return await self.place_market_order(symbol, side, quantity, rsi=rsi, current_price=current_price, notify=notify)

    async def cancel_order(self, symbol: str, order_id: int) -> Dict[str, Any]:
        """Cancel an active order (Task 4.2)."""
        if getattr(settings, "BROKER_BACKEND", "binance").lower() == "alpaca":
            from app.services.brokers import get_broker_adapter
            adapter = get_broker_adapter("alpaca")
            return await adapter.cancel_order(order_id, symbol=symbol)

        params = {
            "symbol": symbol,
            "orderId": order_id
        }
        try:
            logger.info(f"Cancelling order {order_id} for {symbol}")
            return await binance_client.request("DELETE", "/v3/order", params=params, signed=True)
        except Exception as e:
            logger.error(f"Failed to cancel order: {e}")
            raise e

    async def check_order_status(self, symbol: str, order_id: int) -> Dict[str, Any]:
        """Check status of an order (Requirement: Order Status Monitoring)."""
        params = {
            "symbol": symbol,
            "orderId": order_id
        }
        try:
            return await binance_client.request("GET", "/v3/order", params=params, signed=True)
        except Exception as e:
            logger.error(f"Failed to check order status: {e}")
            raise e

    def get_order_history(self) -> List[Dict[str, Any]]:
        """Return logical order history (Task 4.3)."""
        return self.order_history

trading_engine = TradingEngine()
