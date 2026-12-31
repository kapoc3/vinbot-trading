import asyncio
import logging
from logging.handlers import RotatingFileHandler
import os
import time
from typing import Dict, Any, List
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from contextlib import asynccontextmanager

from app.core.config import get_settings
from app.api.v1.router import api_router
from app.services.binance_client import binance_client
from app.services.market_data import market_service
from app.core.database import db
from app.services.risk_manager import risk_manager
from app.services.notifications import notification_service
from app.core.observability import setup_observability
from app.core.metrics import (
    trading_rsi,
    vinbot_scanner_last_run_timestamp,
    vinbot_scanner_hot_symbols_count,
)
from app.services.trading_engine import trading_engine
from app.services.indicators import get_symbol_data
from app.services.strategy_factory import current_strategy as rsi_strategy, strategy_manager
from app.services.market_scanner import market_scanner
from app.services.ml.experience_memory import experience_memory

settings = get_settings()

# Setup logging to both console and rotating file (max 10MB x 3 backups = ~30MB cap per bot)
os.makedirs("logs", exist_ok=True)
logging.basicConfig(
    level=settings.LOG_LEVEL,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[
        logging.StreamHandler(),
        RotatingFileHandler(
            "logs/bot.log",
            maxBytes=10 * 1024 * 1024,
            backupCount=3,
            encoding="utf-8",
        ),
    ]
)
# Silence noisy per-request HTTP INFO logs while preserving all warnings/errors
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)


def _extract_order_fill_price(order: Dict[str, Any], fallback_price: float) -> float:
    """Extract weighted-average fill price from Binance Market/Limit order response."""
    raw_p = order.get("price")
    if raw_p is not None:
        try:
            p_val = float(raw_p)
            if p_val > 0:
                return p_val
        except (ValueError, TypeError):
            pass
    fills = order.get("fills") or []
    if fills:
        try:
            tot_cost = sum(float(f.get("price", 0)) * float(f.get("qty", 0)) for f in fills)
            tot_qty = sum(float(f.get("qty", 0)) for f in fills)
            if tot_qty > 0:
                return tot_cost / tot_qty
        except (ValueError, TypeError):
            pass
    return float(fallback_price)

async def dummy_strategy_callback(data: Dict[str, Any]):
    """Main trading loop logic for processing incoming market data."""
    symbol = data.get("s", "")
    kline = data.get("k", {})
    close_price = float(kline.get("c", 0))
    is_closed = kline.get("x", False)
    
    if not trading_engine.is_running:
        return

    # 0. Get ATR for trailing TP
    symbol_data = get_symbol_data(symbol)
    atr = symbol_data.get_atr()

    # 0.5 Early Auto Break-Even Shield & Macro Breakdown SL Tightening
    await risk_manager.check_early_breakeven(symbol, close_price)
    await risk_manager.check_macro_sl_tightening(symbol, close_price)

    # 1. Check and update trailing TP state
    if risk_manager.should_check_trailing_tp(symbol):
        trailing_state = risk_manager.trailing_tp_state.get(symbol, {})
        if not trailing_state.get("is_active", False):
            # Check if we should activate
            risk_manager.activate_trailing_tp(symbol, close_price, atr)
        else:
            # Update trailing level
            risk_manager.update_trailing_tp(symbol, close_price, atr)

    # 2. Real-time SL/TP/Partial check on every pricing tick
    risk_res = risk_manager.check_sl_tp(symbol, close_price, atr)
    if risk_res:
        risk_signal = risk_res["signal"]
        pnl = risk_res["pnl"]
        qty_to_sell = risk_res["quantity"]
        is_final = risk_res.get("is_final", True) if risk_signal != "PARTIAL_TP" else False
        
        logger.warning(f"RISK | Action {risk_signal} triggered for {symbol}")
        # Profit Runner IA: when hitting a ceiling (TAKE_PROFIT / DIVERGENCE_EXIT), check if Upside Surge Radar
        # detects strong rally continuation (>=52/100); if so, lock a guaranteed profit floor and ride the rally!
        if risk_signal in ("TAKE_PROFIT", "DIVERGENCE_EXIT"):
            try:
                from app.services.ml.upside_radar import upside_radar
                from app.services.ml.feature_engineering import get_live_radar_snapshot, evaluate_radar_micro_context
                from app.services.multi_timeframe import multi_tf_manager, TrendDirection
                obi_now = await binance_client.get_order_book_imbalance(symbol)
                surge_score, surge_reason = upside_radar.get_upside_surge_score(symbol, obi=obi_now)
                r_ctx_pr = evaluate_radar_micro_context(get_live_radar_snapshot())
                uptrend_pr = (
                    multi_tf_manager.get_trend_direction(symbol, "15m") == TrendDirection.UP
                    and multi_tf_manager.get_trend_direction(symbol, "1h") == TrendDirection.UP
                    and float(r_ctx_pr.get("taker", 1.0)) >= 1.08
                )
                pr_threshold = 42 if (uptrend_pr or r_ctx_pr.get("is_bull_flag_impulse")) else 52
                locked_floor = None
                if r_ctx_pr.get("is_whale_exhaustion"):
                    surge_reason = f"monetize_whale_exhaustion({r_ctx_pr.get('exhaustion_label')})"
                elif surge_score >= pr_threshold:
                    s_data_pr = get_symbol_data(symbol)
                    atr_pr = s_data_pr.get_atr() if s_data_pr else None
                    locked_floor = risk_manager.engage_profit_runner(symbol, close_price, surge_score, atr=atr_pr)
                # Persist every ceiling decision for future model training & evaluation
                try:
                    bot_tag = "scalper" if settings.ENABLE_MARKET_SCANNER else "classic"
                    await db.execute(
                        """
                        INSERT INTO profit_runner_events
                            (bot_name, symbol, ceiling_signal, surge_score, engaged, ceiling_price, locked_floor, reason)
                        VALUES (:bot, :sym, :sig, :sc, :eng, :cp, :lf, :rsn)
                        """,
                        {
                            "bot": bot_tag, "sym": symbol, "sig": risk_signal,
                            "sc": int(surge_score), "eng": 1 if locked_floor else 0,
                            "cp": float(close_price), "lf": float(locked_floor or 0.0), "rsn": surge_reason[:180],
                        },
                    )
                except Exception:
                    pass
                if locked_floor:
                    logger.info(
                        f"PROFIT RUNNER | 🚀 {symbol} ceiling exit ({risk_signal}) upgraded to Rally Runner! "
                        f"Score={surge_score}/100 ({surge_reason}) | Locked Profit Floor=${locked_floor:.4f}"
                    )
                    return
            except Exception as pr_err:
                logger.debug(f"PROFIT RUNNER | Check skipped for {symbol}: {pr_err}")
        try:
            entry_p = risk_manager.entry_prices.get(symbol, 0)
            quote_asset = "USDC" if "USDC" in symbol else "USDT"
            base_asset = symbol[:-len(quote_asset)] if symbol.endswith(quote_asset) else symbol.replace("USDC", "").replace("USDT", "")

            # 1.1 Reconcile with actual free base balance on Binance and format LOT_SIZE
            base_bal = await binance_client.get_asset_balance(base_asset)
            free_base = float(base_bal.get("free", 0.0))
            effective_sell_qty = min(float(qty_to_sell), free_base) if free_base > 0 else 0.0

            lot_info = await binance_client.get_exchange_info(symbol)
            step_size = float(lot_info.get("stepSize", 0.000001))
            quantity = binance_client.round_step(effective_sell_qty, step_size)
            qty_num = float(quantity) if quantity else 0.0

            if qty_num <= 0 or (close_price > 0 and (qty_num * close_price) < 5.0):
                logger.warning(
                    f"RISK | {symbol} {risk_signal} skipped: available qty {quantity} (free={free_base}) "
                    f"is below Binance MIN_NOTIONAL ($5). Clearing ghost/dust position state."
                )
                await rsi_strategy.update_position(symbol, False)
                await risk_manager.clear_entry_price(symbol)
                return

            # 1.2 Place the SELL order (Hybrid LIMIT for TP/Partial TP to save spread; MARKET for STOP_LOSS/BE/Trailing)
            use_limit_exit = (
                getattr(settings, "ENABLE_LIMIT_MAKER_ORDERS", True)
                and risk_signal in ("TAKE_PROFIT", "PARTIAL_TP")
            )
            if use_limit_exit:
                order = await trading_engine.place_limit_order_with_fallback(
                    symbol, "SELL", quantity=quantity, rsi=None, current_price=close_price, notify=False, fallback_to_market=True
                )
            else:
                order = await trading_engine.place_market_order(
                    symbol, "SELL", quantity=quantity, rsi=None, current_price=close_price, notify=False
                )
            exec_price = _extract_order_fill_price(order, close_price)
            exec_qty = float(order.get("executedQty", quantity))
            gross_pnl, total_fees, net_pnl = risk_manager.calculate_net_trade_pnl(entry_p, exec_price, exec_qty)
            net_pnl_pct = (net_pnl / (entry_p * exec_qty)) * 100.0 if (entry_p * exec_qty) > 0 else pnl

            if risk_signal == "PARTIAL_TP":
                await risk_manager.update_partial_execution(symbol, exec_qty)
                logger.info(
                    f"RISK | Partial TP Order Successful: {order.get('orderId')} "
                    f"(Net: ${net_pnl:.4f}, Gross: ${gross_pnl:.4f}, Fee: ${total_fees:.4f})"
                )
            else:
                pos_meta_exit = risk_manager.position_data.get(symbol, {})
                exit_mfe_pct = float(pos_meta_exit.get("mfe_pct", 0.0))
                exit_mae_pct = float(pos_meta_exit.get("mae_pct", 0.0))
                await rsi_strategy.update_position(symbol, False)
                await risk_manager.clear_entry_price(symbol)
                if risk_signal == "STOP_LOSS" and net_pnl < 0:
                    s_data_sl = get_symbol_data(symbol)
                    ref_hi = max(list(s_data_sl.highs)[-60:]) if (s_data_sl and s_data_sl.highs) else max(entry_p, close_price)
                    risk_manager.record_stop_loss(symbol, reference_high=float(ref_hi))
                elif net_pnl > 0:
                    risk_manager.clear_post_sl_recovery(symbol)
                await experience_memory.record_exit(
                    symbol=symbol,
                    exit_price=exec_price,
                    pnl_usd=net_pnl,
                    pnl_pct=net_pnl_pct,
                    exit_reason=risk_signal,
                    mfe_pct=exit_mfe_pct,
                    mae_pct=exit_mae_pct,
                )
                logger.info(
                    f"RISK | Exit Order Successful: {order.get('orderId')} "
                    f"(Net: ${net_pnl:.4f}, Gross: ${gross_pnl:.4f}, Fee: ${total_fees:.4f})"
                )

            # 1.3 Record Realized Net PnL once and send unified trade closed notification
            await risk_manager.update_daily_pnl(net_pnl)
            bal_info = await binance_client.get_asset_balance(quote_asset)
            current_bal = float(bal_info.get("free", 0.0))
            await notification_service.notify_trade_closed(
                signal=risk_signal,
                symbol=symbol,
                entry_price=entry_p,
                exit_price=exec_price,
                qty=exec_qty,
                pnl_pct=net_pnl_pct,
                pnl_usd=net_pnl,
                daily_pnl=risk_manager.daily_pnl,
                balance=current_bal,
                quote_asset=quote_asset,
                fee_usd=total_fees,
            )

        except Exception as e:
            logger.error(f"RISK | Failed to execute risk exit for {symbol}: {e}")
            await notification_service.notify_critical_error(f"Fallo Salida {risk_signal}", symbol, str(e))

    # 2. Sequential Logic on Kline Close
    if is_closed:
        symbol_data = get_symbol_data(symbol)
        symbol_data.add_kline(kline)

        # Update Multi-Timeframe data
        if settings.MULTI_TF_ENABLED:
            try:
                from app.services.multi_timeframe import multi_tf_manager
                multi_tf_manager.add_kline(symbol, "1m", kline)
            except Exception as e:
                logger.debug(f"Multi-TF update error: {e}")

        # Strategy management
        strategy_manager.re_evaluate_regime(symbol)
        rsi = symbol_data.get_rsi()
        
        if rsi:
            trading_rsi.labels(symbol=symbol).set(rsi)
            logger.info(f"Kline Closed | {symbol} RSI: {rsi:.2f}")

            # Live Local AI & Order Book Imbalance telemetry + forward accuracy verification
            obi = await binance_client.get_order_book_imbalance(symbol, limit=20)
            try:
                from app.core.metrics import trading_orderbook_imbalance
                trading_orderbook_imbalance.labels(symbol=symbol).set(obi)
            except Exception:
                pass

            if settings.ML_ENABLED and len(symbol_data.closes) >= 50:
                try:
                    from app.services.ml.feature_engineering import extract_features
                    from app.services.ml.predictor import ml_predictor
                    from app.services.multi_timeframe import multi_tf_manager
                    ml_data = multi_tf_manager.get_ml_symbol_data(symbol)
                    live_feats = extract_features(ml_data)
                    if live_feats:
                        ml_predictor.record_and_verify_candle(
                            symbol=symbol,
                            close_price=close_price,
                            high_price=float(kline.get("h", close_price)),
                            low_price=float(kline.get("l", close_price)),
                            features=live_feats,
                            obi=obi,
                        )
                except Exception as e:
                    logger.debug(f"ML live telemetry error for {symbol}: {e}")

                # 4th Brain: Async background poll to Kronos-mini foundation model
                try:
                    from app.services.ml.kronos_client import kronos_client
                    formatted_klines = []
                    for raw_k in symbol_data.klines:
                        if isinstance(raw_k, dict):
                            c_p = float(raw_k.get("c", 0.0))
                            formatted_klines.append({
                                "timestamp": int(raw_k.get("t", 0) or raw_k.get("T", 0) or 0),
                                "open": float(raw_k.get("o", 0.0) or c_p),
                                "high": float(raw_k.get("h", 0.0) or c_p),
                                "low": float(raw_k.get("l", 0.0) or c_p),
                                "close": c_p,
                                "volume": float(raw_k.get("v", 0.0)),
                                "amount": float(raw_k.get("q", 0.0)) if "q" in raw_k else None,
                            })
                    if len(formatted_klines) >= 30:
                        import asyncio
                        asyncio.create_task(kronos_client.get_forecast(symbol, formatted_klines, pred_len=10))
                except Exception as e:
                    logger.debug(f"Kronos background query dispatch error for {symbol}: {e}")
            
            # Analyze strategy signal
            # Note: signal handles trailing stop and volume confirmation internally via proxy
            signal = rsi_strategy.analyze(symbol)
            
            if signal:
                side = "BUY" if signal == "BUY" else "SELL"
                
                # Determine Quantity
                if side == "BUY":
                    if settings.ENABLE_MARKET_SCANNER:
                        excluded = {s.strip().upper() for s in settings.SCANNER_EXCLUDE_SYMBOLS.split(",") if s.strip()}
                        if symbol.upper() in excluded:
                            logger.info(f"BENCHMARK GUARD | {symbol} BUY skipped: benchmark-only symbol excluded from satellite trading.")
                            return
                    if settings.ALLOCATED_CAPITAL <= 0 or (not settings.ENABLE_DYNAMIC_SIZING and settings.FIXED_ORDER_VALUE_USDT <= 0):
                        logger.info(f"SIZING | {symbol} BUY skipped: 0% capital allocated.")
                        return
                    if risk_manager.is_position_open(symbol):
                        logger.info(f"EXECUTION | {symbol} BUY skipped: position already open in RiskManager.")
                        return
                    losing_sym = risk_manager.has_unprotected_losing_position(exclude_symbol=symbol)
                    if losing_sym:
                        logger.info(
                            f"CORRELATION GUARD | {symbol} BUY skipped: {losing_sym} is currently open in floating loss "
                            f"without Break-Even lock. Waiting for recovery or BE lock before adding exposure."
                        )
                        await experience_memory.record_veto(
                            symbol=symbol,
                            veto_reason="CORRELATION_GUARD",
                            price=close_price,
                            rsi=rsi,
                            details=f"Blocked by losing position {losing_sym}",
                        )
                        return
                    pos_mult = rsi_strategy.get_position_multiplier(symbol) if hasattr(rsi_strategy, "get_position_multiplier") else 1.0

                    # Microstructure Order Book Imbalance (OBI) check before committing capital
                    if obi < -0.35:
                        logger.info(
                            f"OBI VETO | {symbol} BUY blocked by heavy Ask Wall in Order Book (OBI={obi:.2f} < -0.35)"
                        )
                        await experience_memory.record_veto(
                            symbol=symbol,
                            veto_reason="OBI_VETO",
                            price=close_price,
                            rsi=rsi,
                            details=f"OBI={obi:.2f} < -0.35",
                        )
                        try:
                            from app.core.metrics import trading_ml_vetoes_total
                            trading_ml_vetoes_total.labels(symbol=symbol, reason="orderbook_imbalance").inc()
                        except Exception:
                            pass
                        return
                    elif obi > 0.25:
                        pos_mult = min(1.25, pos_mult * 1.1)
                        logger.info(f"OBI BOOST | {symbol} strong Bid support (OBI={obi:.2f}), mult -> {pos_mult:.2f}x")

                    # Per-symbol volatility sizing multiplier (e.g. SUIUSDC:0.75)
                    raw_sym_mults = str(getattr(settings, "SYMBOL_SIZE_MULTIPLIERS", "") or "").strip()
                    if raw_sym_mults:
                        for pair in raw_sym_mults.split(","):
                            if ":" in pair:
                                k_sym, v_mult = pair.split(":", 1)
                                if k_sym.strip().upper() == symbol.upper():
                                    try:
                                        sym_factor = float(v_mult.strip())
                                        if 0.2 <= sym_factor <= 1.5:
                                            pos_mult *= sym_factor
                                            logger.info(f"VOLATILITY SIZING | {symbol} scaled by {sym_factor:.2f}x -> mult {pos_mult:.2f}x")
                                    except (ValueError, TypeError):
                                        pass
                                    break
                    if settings.ENABLE_DYNAMIC_SIZING:
                        # Calculate SL price using ATR volatility when available, otherwise percentage fallback
                        pct_sl = close_price * (1 - settings.STOP_LOSS_PCT / 100.0)
                        if atr and atr > 0:
                            atr_sl = close_price - (atr * settings.ATR_TRAILING_MULTIPLIER)
                            sl_price = min(pct_sl, atr_sl) if atr_sl > 0 else pct_sl
                        else:
                            sl_price = pct_sl
                        raw_qty = risk_manager.calculate_position_size(
                            symbol, close_price, sl_price, position_multiplier=pos_mult
                        )
                        
                        # Format for Binance LOT_SIZE
                        lot_info = await binance_client.get_exchange_info(symbol)
                        step_size = float(lot_info.get("stepSize", 0.000001))
                        quantity = binance_client.round_step(raw_qty, step_size)
                        
                        logger.info(
                            f"SIZING | Calculated Dynamic Qty for {symbol}: {quantity} "
                            f"(Risk: {settings.RISK_PER_TRADE_PCT}%, Mult: {pos_mult:.2f}x)"
                        )
                    else:
                        # Fixed order value approach scaled by conviction multiplier (floor at $11.0 for Binance MIN_NOTIONAL)
                        target_usdt = max(11.0, settings.FIXED_ORDER_VALUE_USDT * pos_mult)
                        raw_qty = target_usdt / close_price
                        
                        # Format for Binance LOT_SIZE
                        lot_info = await binance_client.get_exchange_info(symbol)
                        step_size = float(lot_info.get("stepSize", 0.000001))
                        quantity = binance_client.round_step(raw_qty, step_size)
                        
                        logger.info(
                            f"SIZING | Fixed Order Value for {symbol} at {close_price}: {quantity} "
                            f"(Target: ${target_usdt:.2f} [Mult: {pos_mult:.2f}x], Step: {step_size})"
                        )
                else:
                    # For SELL, reconcile tracked qty with actual free balance on Binance
                    pos_meta = risk_manager.position_data.get(symbol)
                    if pos_meta:
                        quote_asset = "USDC" if "USDC" in symbol else "USDT"
                        base_asset = symbol[:-len(quote_asset)] if symbol.endswith(quote_asset) else symbol.replace("USDC", "").replace("USDT", "")
                        base_bal = await binance_client.get_asset_balance(base_asset)
                        free_base = float(base_bal.get("free", 0.0))
                        raw_qty = min(float(pos_meta["current_qty"]), free_base) if free_base > 0 else 0.0
                        lot_info = await binance_client.get_exchange_info(symbol)
                        step_size = float(lot_info.get("stepSize", 0.000001))
                        quantity = binance_client.round_step(raw_qty, step_size)
                        qty_num = float(quantity) if quantity else 0.0
                        if qty_num <= 0 or (close_price > 0 and (qty_num * close_price) < 5.0):
                            logger.warning(
                                f"EXECUTION | {symbol} SELL skipped: available qty {quantity} (free={free_base}) "
                                f"below Binance MIN_NOTIONAL ($5). Clearing ghost/dust position state."
                            )
                            await rsi_strategy.update_position(symbol, False)
                            await risk_manager.clear_entry_price(symbol)
                            return

                        # Fee Protection Guard: never let a regular STRATEGY_SELL close at a net fee loss
                        entry_p_check = risk_manager.entry_prices.get(symbol, 0.0)
                        if settings.ACCOUNT_FOR_FEES_IN_TP and entry_p_check > 0 and close_price > 0:
                            est_gross, est_fees, est_net = risk_manager.calculate_net_trade_pnl(
                                entry_p_check, close_price, qty_num
                            )
                            pos_meta_ss = risk_manager.position_data.get(symbol, {})
                            tp1_done_ss = int(pos_meta_ss.get("partial_tp_index", 0) or 0) > 0
                            min_profit_floor = 0.0 if tp1_done_ss else max(0.0, float(getattr(settings, "MIN_PROFIT_USD", 0.0)))
                            if est_net <= min_profit_floor:
                                logger.info(
                                    f"FEE GUARD | {symbol} STRATEGY_SELL blocked: Est. Net PnL ${est_net:.4f} "
                                    f"(Gross ${est_gross:.4f} - Fees ${est_fees:.4f}) <= floor ${min_profit_floor:.4f}. "
                                    f"Holding for profitable TP or Hard SL."
                                )
                                return

                            # Profit Runner IA: if Strategy SELL fires at a profitable ceiling during a strong rally
                            # (and NOT due to whale exhaustion!), lock a guaranteed net profit floor and ride the upswing!
                            try:
                                from app.services.ml.upside_radar import upside_radar
                                from app.services.ml.feature_engineering import get_live_radar_snapshot, evaluate_radar_micro_context
                                from app.services.multi_timeframe import multi_tf_manager, TrendDirection
                                r_ctx_ss = evaluate_radar_micro_context(get_live_radar_snapshot())
                                if not r_ctx_ss.get("is_whale_exhaustion"):
                                    surge_score, surge_reason = upside_radar.get_upside_surge_score(symbol, obi=obi)
                                    uptrend_ss = (
                                        multi_tf_manager.get_trend_direction(symbol, "15m") == TrendDirection.UP
                                        and multi_tf_manager.get_trend_direction(symbol, "1h") == TrendDirection.UP
                                        and float(r_ctx_ss.get("taker", 1.0)) >= 1.08
                                    )
                                    ss_thresh = 42 if (uptrend_ss or r_ctx_ss.get("is_bull_flag_impulse")) else 52
                                    if surge_score >= ss_thresh:
                                        locked_floor = risk_manager.engage_profit_runner(symbol, close_price, surge_score, atr=atr)
                                        if locked_floor:
                                            logger.info(
                                                f"PROFIT RUNNER | 🚀 {symbol} STRATEGY_SELL upgraded to Rally Runner! "
                                                f"Score={surge_score}/100 ({surge_reason}) | Locked Profit Floor=${locked_floor:.4f}"
                                            )
                                            return
                            except Exception as pr_err:
                                logger.debug(f"PROFIT RUNNER | Strategy sell check skipped for {symbol}: {pr_err}")
                    else:
                        logger.warning(f"EXECUTION | SELL Signal but NO position tracked in RiskManager for {symbol}. Resetting state.")
                        # Auto-sync strategy state to avoid ghost signals
                        await rsi_strategy.update_position(symbol, False)
                        return

                try:
                    logger.info(f"EXECUTION | Placing {side} order for {symbol} at {close_price} (Qty: {quantity})")
                    entry_p_before = risk_manager.entry_prices.get(symbol, 0.0)
                    if getattr(settings, "ENABLE_LIMIT_MAKER_ORDERS", True):
                        order = await trading_engine.place_limit_order_with_fallback(
                            symbol,
                            side,
                            quantity,
                            rsi=rsi,
                            current_price=close_price,
                            notify=(side == "BUY"),
                            fallback_to_market=(True if side == "SELL" else None),
                        )
                    else:
                        order = await trading_engine.place_market_order(
                            symbol, side, quantity, rsi=rsi, current_price=close_price, notify=(side == "BUY")
                        )
                    
                    if not order or float(order.get("executedQty", 0.0) or 0.0) <= 0:
                        logger.info(f"EXECUTION | {symbol} {side} order unfilled/canceled (executedQty=0); skipping state update.")
                        return

                    # Update local states
                    if side == "BUY":
                        # Binance filled price
                        entry_p = _extract_order_fill_price(order, close_price)
                        exec_qty = float(order.get("executedQty", quantity))
                        is_rec, rec_high = risk_manager.consume_pending_recovery_entry(symbol)
                        s_data_buy = get_symbol_data(symbol)
                        recent_high = max(list(s_data_buy.highs)[-60:]) if (s_data_buy and s_data_buy.highs) else 0.0
                        ref_high_final = max(float(rec_high or 0.0), float(recent_high or 0.0))
                        await risk_manager.set_entry_price(
                            symbol,
                            entry_p,
                            exec_qty,
                            is_recovery=is_rec,
                            reference_high=ref_high_final,
                        )

                        # Record real-trade entry experience snapshot for ML feedback loop & 30-day telemetry
                        try:
                            from app.services.ml.feature_engineering import extract_features
                            from app.services.ml.predictor import ml_predictor
                            from app.services.multi_timeframe import multi_tf_manager
                            from app.services.regime_service import regime_service
                            ml_sym_data = multi_tf_manager.get_ml_symbol_data(symbol)
                            entry_feats = extract_features(ml_sym_data) if (ml_sym_data and ml_sym_data.closes and len(ml_sym_data.closes) >= 50) else {}
                            if isinstance(entry_feats, dict):
                                # Enrich entry feature snapshot with live BTC macro & Spot OBI microstructure context
                                entry_feats["spot_obi"] = round(float(obi or 0.0), 4)
                                btc_ctx = get_symbol_data("BTCUSDC")
                                if btc_ctx and btc_ctx.closes and len(btc_ctx.closes) >= 16:
                                    b_now = float(btc_ctx.closes[-1])
                                    b_15m = float(btc_ctx.closes[-16])
                                    if b_15m > 0:
                                        entry_feats["btc_ret_15m_pct"] = round(((b_now - b_15m) / b_15m) * 100.0, 4)
                                    b_ema = btc_ctx.get_ema(200)
                                    if b_ema and b_ema > 0:
                                        entry_feats["btc_dist_ema200_pct"] = round(((b_now - float(b_ema)) / float(b_ema)) * 100.0, 4)
                            cur_regime = str(regime_service.current_regimes.get(symbol, "Unknown"))
                            strat_name = strategy_manager.get_strategy(symbol).__class__.__name__
                            pred_info = getattr(ml_predictor, "latest_predictions", {}).get(symbol, {}) if hasattr(ml_predictor, "latest_predictions") else {}
                            probs = pred_info.get("probabilities", {}) if isinstance(pred_info, dict) else {}
                            entry_adx = s_data_buy.get_adx() if (s_data_buy and hasattr(s_data_buy, "get_adx")) else None
                            exec_type = str(order.get("_execution_type") or order.get("type") or "MARKET").upper()
                            slip_pct = ((entry_p - close_price) / close_price) * 100.0 if close_price > 0 else 0.0
                            await experience_memory.record_entry(
                                symbol=symbol,
                                order_id=order.get("orderId"),
                                entry_price=entry_p,
                                entry_rsi=rsi,
                                regime=cur_regime,
                                features=entry_feats,
                                strategy_name=strat_name,
                                ml_prob_tp=probs.get("BUY") or probs.get("TP"),
                                ml_prob_sl=probs.get("SELL") or probs.get("SL"),
                                entry_adx=entry_adx,
                                execution_type=exec_type,
                                slippage_pct=slip_pct,
                            )
                        except Exception as exp_err:
                            logger.debug(f"EXPERIENCE | Entry snapshot skipped for {symbol}: {exp_err}")

                        # Save signal strength for exit strategy
                        if rsi is not None:
                            await risk_manager.update_signal_strength(symbol, rsi, settings.RSI_OVERSOLD, "buy")

                        await rsi_strategy.update_position(symbol, True)
                    else:
                        pos_meta_sell = risk_manager.position_data.get(symbol, {})
                        sell_mfe_pct = float(pos_meta_sell.get("mfe_pct", 0.0))
                        sell_mae_pct = float(pos_meta_sell.get("mae_pct", 0.0))
                        exec_price = _extract_order_fill_price(order, close_price)
                        exec_qty = float(order.get("executedQty", quantity))
                        gross_pnl, total_fees, net_pnl = risk_manager.calculate_net_trade_pnl(entry_p_before, exec_price, exec_qty)
                        net_pnl_pct = (net_pnl / (entry_p_before * exec_qty)) * 100.0 if (entry_p_before * exec_qty) > 0 else 0.0
                        await risk_manager.update_daily_pnl(net_pnl)
                        await rsi_strategy.update_position(symbol, False)
                        await risk_manager.clear_entry_price(symbol)
                        if net_pnl > 0:
                            risk_manager.clear_post_sl_recovery(symbol)
                        await experience_memory.record_exit(
                            symbol=symbol,
                            exit_price=exec_price,
                            pnl_usd=net_pnl,
                            pnl_pct=net_pnl_pct,
                            exit_reason="STRATEGY_SELL",
                            mfe_pct=sell_mfe_pct,
                            mae_pct=sell_mae_pct,
                        )

                        quote_asset = "USDC" if "USDC" in symbol else "USDT"
                        bal_info = await binance_client.get_asset_balance(quote_asset)
                        current_bal = float(bal_info.get("free", 0.0))
                        await notification_service.notify_trade_closed(
                            signal="STRATEGY_SELL",
                            symbol=symbol,
                            entry_price=entry_p_before,
                            exit_price=exec_price,
                            qty=exec_qty,
                            pnl_pct=net_pnl_pct,
                            pnl_usd=net_pnl,
                            daily_pnl=risk_manager.daily_pnl,
                            balance=current_bal,
                            quote_asset=quote_asset,
                            fee_usd=total_fees,
                        )
                        
                    logger.info(f"EXECUTION | Order Success: {order.get('orderId')}")
                except Exception as e:
                    logger.error(f"EXECUTION | Order Failed for {symbol}: {e}")
                    await notification_service.notify_critical_error(f"Orden {side} Rechazada", symbol, str(e))
        else:
            logger.info(f"Kline Closed | {symbol} (Waiting for more data...)")

async def background_report_task():
    """Periodic status report every 5 minutes."""
    while True:
        try:
            await asyncio.sleep(300) # 5 minutes
            pnl = risk_manager.daily_pnl
            quote = "USDC" if any("USDC" in s for s in settings.TRADING_SYMBOLS.split(",")) else "USDT"
            benchmark = f"BTC{quote}"
            btc_rsi = get_symbol_data(benchmark).get_rsi()
            status = "UP" if trading_engine.is_running else "IDLE"
            
            msg = f"📊 *VinBot Status Report*\n"
            msg += f"PnL Daily: `{pnl:.2f} {quote}`\n"
            if btc_rsi is not None:
                msg += f"{benchmark} RSI: `{btc_rsi:.2f}`\n"
            else:
                msg += f"{benchmark} RSI: `N/A`\n"
            msg += f"Status: `{status}`"
            
            if settings.ENABLE_PERIODIC_REPORTS:
                await notification_service.send_message(msg)
                logger.info("Periodic report sent to Telegram.")
        except Exception as e:
            logger.error(f"Error in background_report_task: {e}")

async def background_metrics_task():
    """Periodic task to update live balance metrics for Grafana (every 5m) and check 00:00 UTC daily reset."""
    from datetime import datetime, timezone
    from app.core.metrics import binance_wallet_balance
    ticks = 0
    while True:
        try:
            await asyncio.sleep(60)  # Check UTC midnight reset every 60s
            today_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            if risk_manager.last_reset_date != today_utc:
                await risk_manager.reset_daily_stats()
            ticks += 1
            # Poll Binance signed account only every 5 minutes (300s) and skip if 0% capital allocated
            if ticks % 5 != 0 or settings.ALLOCATED_CAPITAL <= 0:
                continue
            quote_asset = "USDC" if any("USDC" in s for s in settings.TRADING_SYMBOLS.split(",")) else "USDT"
            bal_info = await binance_client.get_asset_balance(quote_asset)
            current_bal = float(bal_info.get("free", 0.0))
            binance_wallet_balance.labels(asset=quote_asset).set(current_bal)
        except Exception as e:
            logger.error(f"Error updating wallet balance metric: {e}")
            if "401" in str(e) or "-2015" in str(e):
                await notification_service.notify_critical_error("API Key / IP Bloqueada en Binance", "ACCOUNT", str(e))

async def auto_train_symbol_model(symbol: str):
    """Fetch 1000 historical ML_TIMEFRAME (default 5m = ~3.5 days) klines and train/refresh the local Triple-Barrier ML ensemble."""
    if not (settings.ML_ENABLED and settings.ML_AUTO_TRAIN_ENABLED):
        return
    try:
        from app.services.ml.feature_engineering import (
            extract_features,
            generate_triple_barrier_label,
            load_historical_radar_timeline,
            lookup_radar_at_epoch,
        )
        from app.services.ml.trainer import train_model
        from app.services.ml.predictor import ml_predictor

        ml_tf = getattr(settings, "ML_TIMEFRAME", "5m")
        raw_klines = await market_service.get_historical_klines(symbol, ml_tf, limit=1000)
        if not raw_klines or len(raw_klines) < 150:
            return

        kline_dicts = [
            {
                "c": float(k[4]),
                "h": float(k[2]),
                "l": float(k[3]),
                "v": float(k[5]),
                "ts": (int(k[6]) // 1000) if len(k) > 6 else (int(k[0]) // 1000 + 300),
            }
            for k in raw_klines
        ]

        if ml_tf == "5m":
            # 18 x 5m = 90 minutes forward horizon; realistic Spot barriers covering round-trip fees
            horizon = 18
            tp_barrier_pct = min(settings.TAKE_PROFIT_PCT, 0.85)
            sl_barrier_pct = min(settings.STOP_LOSS_PCT, 0.70)
        elif ml_tf == "15m":
            horizon = 12
            tp_barrier_pct = min(settings.TAKE_PROFIT_PCT, 1.10)
            sl_barrier_pct = min(settings.STOP_LOSS_PCT, 0.90)
        else:
            horizon = max(15, settings.ML_TRAIN_HORIZON * 3)
            tp_barrier_pct = min(settings.TAKE_PROFIT_PCT, 0.75)
            sl_barrier_pct = min(settings.STOP_LOSS_PCT, 0.55)

        fb_X, fb_y = await experience_memory.get_training_feedback_samples(symbol)

        def _prepare_and_train():
            min_ts = kline_dicts[0].get("ts", 0) if kline_dicts else 0
            radar_epochs, radar_records = load_historical_radar_timeline(min_ts)
            radar_matched = 0
            X_samples = []
            y_labels = []
            for idx in range(50, len(kline_dicts) - horizon):
                window = kline_dicts[idx - 50 : idx]
                bar_close_ts = int(kline_dicts[idx - 1].get("ts", 0))
                r_ctx = lookup_radar_at_epoch(radar_epochs, radar_records, bar_close_ts)
                if r_ctx is not None:
                    radar_matched += 1
                feats = extract_features(window, radar_ctx=r_ctx)
                if not feats:
                    continue
                current_close = kline_dicts[idx - 1]["c"]
                future_window = kline_dicts[idx : idx + horizon]
                lbl = generate_triple_barrier_label(
                    future_klines=future_window,
                    entry_price=current_close,
                    tp_pct=tp_barrier_pct,
                    sl_pct=sl_barrier_pct,
                    fee_pct=0.15,
                )
                X_samples.append(feats)
                y_labels.append(lbl)

            if len(X_samples) >= 80:
                return len(X_samples), radar_matched, train_model(
                    X_samples,
                    y_labels,
                    symbol,
                    settings.ML_MODEL_PATH,
                    embargo_bars=max(10, horizon),
                    feedback_X=fb_X,
                    feedback_y=fb_y,
                )
            return len(X_samples), radar_matched, None

        n_samples, radar_matched, trained = await asyncio.to_thread(_prepare_and_train)
        if trained:
            ml_predictor.models.pop(symbol, None)
            fb_note = f" + {len(fb_X)} real-trade feedback samples" if fb_X else ""
            logger.info(
                f"ML AUTO-TRAIN | Triple-Barrier Ensemble refreshed for {symbol} "
                f"({n_samples} {ml_tf} samples [{radar_matched} w/ Radar v2]{fb_note}, horizon={horizon} bars, TP={tp_barrier_pct}%/SL={sl_barrier_pct}%)"
            )
    except Exception as e:
        logger.warning(f"ML AUTO-TRAIN | Could not train local model for {symbol}: {e}")


async def background_ml_retrain_task():
    """Periodically retrain local ML models and Upside Surge Radar using walk-forward validation."""
    interval_sec = max(3600, settings.ML_RETRAIN_INTERVAL_HOURS * 3600)
    # Train shared Upside Surge Radar model once on startup (Classic host writes atomic pickle for both bots)
    if not settings.ENABLE_MARKET_SCANNER:
        try:
            await asyncio.sleep(30)
            from app.services.ml.upside_radar import upside_radar
            await upside_radar.train_upside_model()
        except Exception as e:
            logger.warning(f"PROFIT RUNNER ML | Startup training skipped: {e}")

    while True:
        try:
            await asyncio.sleep(interval_sec)
            if settings.ML_ENABLED and settings.ML_AUTO_TRAIN_ENABLED:
                symbols = list(active_trading_symbols) if active_trading_symbols else [s.strip() for s in settings.TRADING_SYMBOLS.split(",") if s.strip()]
                for symbol in symbols:
                    await auto_train_symbol_model(symbol)
                if not settings.ENABLE_MARKET_SCANNER:
                    from app.services.ml.upside_radar import upside_radar
                    await upside_radar.train_upside_model()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error(f"Error in background_ml_retrain_task: {e}")


active_stream_tasks: Dict[str, asyncio.Task] = {}
active_trading_symbols: List[str] = []
_subscribing_symbols: set[str] = set()


async def warm_up_symbol(symbol: str):
    """Warm up indicators, multi-tf, ML ensemble, and load state for a symbol."""
    logger.info(f"Warming up {symbol}...")
    if settings.MULTI_TF_ENABLED:
        try:
            from app.services.multi_timeframe import multi_tf_manager
            multi_tf_manager.register_symbol(symbol)
        except Exception as e:
            logger.debug(f"Multi-TF register error for {symbol}: {e}")

    await rsi_strategy.load_initial_state([symbol])
    await risk_manager.load_initial_state([symbol])

    historical_klines = await market_service.get_historical_klines(symbol, "1m", limit=100)
    symbol_data = get_symbol_data(symbol)
    for k in historical_klines:
        k_dict = {
            "t": int(k[0]),
            "o": float(k[1]),
            "h": float(k[2]),
            "l": float(k[3]),
            "c": float(k[4]),
            "v": float(k[5]),
            "q": float(k[7]) if len(k) > 7 else 0.0,
        }
        symbol_data.add_kline(k_dict)
        if settings.MULTI_TF_ENABLED:
            try:
                from app.services.multi_timeframe import multi_tf_manager
                multi_tf_manager.add_kline(symbol, "1m", k_dict)
            except Exception:
                pass

    if settings.MULTI_TF_ENABLED:
        try:
            from app.services.multi_timeframe import multi_tf_manager
            # Warm up 5m buffer (100 candles) for zero-skew ML inference, plus 15m and 1h
            for higher_tf, lim in (("5m", 100), ("15m", 60), ("1h", 60)):
                if higher_tf in multi_tf_manager.symbol_data.get(symbol, {}):
                    htf_klines = await market_service.get_historical_klines(symbol, higher_tf, limit=lim)
                    for hk in htf_klines:
                        multi_tf_manager.add_kline(
                            symbol, higher_tf, {"c": hk[4], "h": hk[2], "l": hk[3], "v": hk[5]}
                        )
            logger.info(
                f"Multi-TF warm-up complete for {symbol}: "
                f"15m={multi_tf_manager.get_trend_direction(symbol, '15m').value}, "
                f"1h={multi_tf_manager.get_trend_direction(symbol, '1h').value}"
            )
        except Exception as e:
            logger.warning(f"Multi-TF warm-up warning for {symbol}: {e}")

    logger.info(f"Warm-up complete for {symbol}. RSI: {symbol_data.get_rsi()}")
    await auto_train_symbol_model(symbol)
    if settings.ML_ENABLED:
        try:
            from app.services.ml.feature_engineering import extract_features
            from app.services.ml.predictor import ml_predictor
            from app.services.multi_timeframe import multi_tf_manager
            from app.core.metrics import trading_orderbook_imbalance
            ml_seed_data = multi_tf_manager.get_ml_symbol_data(symbol)
            if ml_seed_data and len(ml_seed_data.closes) >= 50:
                obi_init = await binance_client.get_order_book_imbalance(symbol, limit=20)
                trading_orderbook_imbalance.labels(symbol=symbol).set(obi_init)
                closes_list = list(ml_seed_data.closes)
                highs_list = list(ml_seed_data.highs)
                lows_list = list(ml_seed_data.lows)
                vols_list = list(ml_seed_data.volumes)
                start_idx = max(50, len(closes_list) - 22)
                for idx in range(start_idx, len(closes_list) + 1):
                    window_klines = [
                        {"c": closes_list[j], "h": highs_list[j], "l": lows_list[j], "v": vols_list[j]}
                        for j in range(idx - 50, idx)
                    ]
                    w_feats = extract_features(window_klines)
                    if w_feats:
                        ml_predictor.record_and_verify_candle(
                            symbol=symbol,
                            close_price=closes_list[idx - 1],
                            high_price=highs_list[idx - 1],
                            low_price=lows_list[idx - 1],
                            features=w_feats,
                            obi=obi_init,
                        )
        except Exception as e:
            logger.debug(f"Initial ML telemetry error for {symbol}: {e}")


async def subscribe_symbol(symbol: str):
    """Warm up and start live websocket streaming for a symbol (deduplicated against concurrent scanner/startup races)."""
    clean_sym = symbol.strip().upper()
    if (clean_sym in active_stream_tasks and not active_stream_tasks[clean_sym].done()) or clean_sym in _subscribing_symbols:
        logger.debug(f"Symbol {clean_sym} already actively streamed or warming up.")
        return
    _subscribing_symbols.add(clean_sym)
    try:
        await warm_up_symbol(clean_sym)
        if clean_sym in active_stream_tasks and not active_stream_tasks[clean_sym].done():
            return
        task = asyncio.create_task(market_service.stream_klines(clean_sym, "1m", dummy_strategy_callback))
        active_stream_tasks[clean_sym] = task
        if clean_sym not in active_trading_symbols:
            active_trading_symbols.append(clean_sym)
        logger.info(f"Subscribed and started streaming for {clean_sym}")
    finally:
        _subscribing_symbols.discard(clean_sym)


async def unsubscribe_symbol(symbol: str) -> bool:
    """Safely unsubscribe and stop streaming for a symbol, strictly respecting position locking."""
    clean_sym = symbol.strip().upper()
    if risk_manager.is_position_open(clean_sym):
        logger.warning(f"SCANNER | Cannot unsubscribe {clean_sym}: Active position is open!")
        return False
    if clean_sym in active_stream_tasks:
        task = active_stream_tasks.pop(clean_sym)
        task.cancel()
    if clean_sym in active_trading_symbols:
        active_trading_symbols.remove(clean_sym)
    logger.info(f"Unsubscribed and stopped streaming for {clean_sym}")
    return True


async def background_market_scanner_task():
    """Periodic task to scan hot momentum symbols and dynamically rotate satellite bot portfolio."""
    if not settings.ENABLE_MARKET_SCANNER:
        return
    # Wait for initial bot startup and warm-up so active_trading_symbols is populated
    await asyncio.sleep(15)
    for _ in range(45):
        if active_trading_symbols:
            break
        await asyncio.sleep(1)
    interval_sec = max(300, settings.SCANNER_INTERVAL_HOURS * 3600)
    while True:
        try:
            vinbot_scanner_last_run_timestamp.set(time.time())
            locked_symbols = risk_manager.get_open_position_symbols()
            configured_symbols = [s.strip().upper() for s in settings.TRADING_SYMBOLS.split(",") if s.strip()]
            ref_symbols = configured_symbols or active_trading_symbols
            quote_asset = "USDC" if any(s.endswith("USDC") for s in ref_symbols) else "USDT"

            top_candidates = await market_scanner.scan_hot_markets(
                quote_asset=quote_asset,
                top_n=settings.SCANNER_TOP_N,
                min_volume=settings.SCANNER_MIN_VOLUME_USD,
                window_size=settings.SCANNER_WINDOW_SIZE,
            )

            # Preserve base configured TRADING_SYMBOLS + benchmark symbol so scanner adds hot altcoins without evicting base symbols
            benchmark_symbol = "BTCUSDC" if quote_asset == "USDC" else "BTCUSDT"
            effective_locked = list(locked_symbols)
            for base_sym in configured_symbols:
                if base_sym not in effective_locked:
                    effective_locked.append(base_sym)
            if (settings.ENABLE_BTC_DIRECTIONAL_FILTER or settings.ENABLE_RELATIVE_STRENGTH_FILTER) and benchmark_symbol in active_trading_symbols:
                if benchmark_symbol not in effective_locked:
                    effective_locked.append(benchmark_symbol)

            max_total_symbols = len(configured_symbols) + settings.SCANNER_TOP_N + (1 if benchmark_symbol in effective_locked else 0)
            plan = market_scanner.filter_rotation_symbols(
                current_symbols=list(active_trading_symbols),
                scanned_candidates=top_candidates,
                locked_symbols=effective_locked,
                max_symbols=max_total_symbols,
            )

            to_add = plan["to_add"]
            to_remove = plan["to_remove"]

            if to_add or to_remove:
                logger.info(
                    f"SCANNER | Executing rotation: Add={to_add}, Remove={to_remove}, "
                    f"Locked={locked_symbols}"
                )
                for sym in to_remove:
                    await unsubscribe_symbol(sym)
                for sym in to_add:
                    await subscribe_symbol(sym)

                vinbot_scanner_hot_symbols_count.set(len(active_trading_symbols))
                msg = (
                    f"🛰️ *VinBot Hot Scanner | Rotación Ejecutada*\n"
                    f"• *Activos:* `{', '.join(active_trading_symbols)}`\n"
                    f"• *Nuevos:* `{', '.join(to_add) if to_add else 'Ninguno'}`\n"
                    f"• *Removidos:* `{', '.join(to_remove) if to_remove else 'Ninguno'}`\n"
                    f"• *Lock (Trade Abierto):* `{', '.join(locked_symbols) if locked_symbols else 'Ninguno'}`"
                )
                await notification_service.notify_status(msg, silent=False)
            else:
                logger.info(f"SCANNER | No rotation required. Active universe: {active_trading_symbols}")
                vinbot_scanner_hot_symbols_count.set(len(active_trading_symbols))

        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error(f"SCANNER | Error in background_market_scanner_task: {e}")

        await asyncio.sleep(interval_sec)


async def run_trading_bot():
    """Background task for the trading engine initialization and symbol loop."""
    logger.info("Starting Trading Bot background loop...")
    await binance_client.sync_time()
    
    symbols = [s.strip().upper() for s in settings.TRADING_SYMBOLS.split(",") if s.strip()]
    benchmark_symbol = "BTCUSDT"
    if any("USDC" in s for s in symbols):
        benchmark_symbol = "BTCUSDC"
        
    if settings.ENABLE_BTC_DIRECTIONAL_FILTER or settings.ENABLE_RELATIVE_STRENGTH_FILTER:
        if benchmark_symbol not in symbols:
            logger.info(f"Initializing {benchmark_symbol} for directional/relative strength filters...")
            symbols.append(benchmark_symbol)

    for symbol in symbols:
        await subscribe_symbol(symbol)

    while True:
        await asyncio.sleep(1)


async def background_daily_briefing_task():
    """Automatically generate and publish the daily News Wall briefing at 23:55 Colombia (UTC-5)."""
    if settings.ENABLE_MARKET_SCANNER:
        return  # Only vinbot-classic (Dashboard host) publishes the unified News Wall
    from datetime import datetime, timezone, timedelta
    from app.services.daily_briefing import generate_daily_briefing, list_briefings

    col_tz = timezone(timedelta(hours=-5))
    last_eod_published: str = ""
    await asyncio.sleep(10)

    async def _capture_equity_snapshot(date_str: str) -> None:
        try:
            from app.api.v1.endpoints.dashboard import _fetch_wallet_portfolio
            wallet = await _fetch_wallet_portfolio()
            total_usd = float(wallet.get("total_usd", 0.0) or 0.0)
            usdc_free = 0.0
            for a in wallet.get("assets", []):
                if str(a.get("asset", "")).upper() in ("USDC", "USDT"):
                    usdc_free += float(a.get("usd_value", 0.0) or 0.0)
            pos_val = max(0.0, total_usd - usdc_free)
            open_cnt = len(risk_manager.entry_prices)
            btc_data_s = get_symbol_data("BTCUSDC")
            btc_p = float(btc_data_s.closes[-1]) if (btc_data_s and btc_data_s.closes) else 0.0
            await experience_memory.record_daily_equity_snapshot(
                snapshot_date=date_str,
                bot_name="classic",
                total_wallet_usd=total_usd,
                usdc_free_usd=usdc_free,
                positions_value_usd=pos_val,
                open_positions_count=open_cnt,
                realized_pnl_today=float(risk_manager.daily_pnl or 0.0),
                btc_price=btc_p,
            )
        except Exception as eq_err:
            logger.warning(f"EQUITY SNAPSHOT | Capture skipped for {date_str}: {eq_err}")

    # Seed initial wall on startup if empty (yesterday + today) so the News Wall is immediately useful
    try:
        existing = await list_briefings(limit=5)
        existing_dates = {b["report_date"] for b in existing}
        now_col = datetime.now(col_tz)
        yest_str = (now_col - timedelta(days=1)).strftime("%Y-%m-%d")
        today_str = now_col.strftime("%Y-%m-%d")
        if yest_str not in existing_dates:
            await generate_daily_briefing(yest_str)
        if today_str not in existing_dates:
            await generate_daily_briefing(today_str)
        await _capture_equity_snapshot(today_str)
    except Exception as e:
        logger.warning(f"BRIEFING | Startup seed error: {e}")

    while True:
        try:
            await asyncio.sleep(60)
            now_col = datetime.now(col_tz)
            today_str = now_col.strftime("%Y-%m-%d")
            if now_col.hour == 23 and now_col.minute >= 55 and last_eod_published != today_str:
                await generate_daily_briefing(today_str)
                await _capture_equity_snapshot(today_str)
                last_eod_published = today_str
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error(f"Error in background_daily_briefing_task: {e}")


async def background_news_radar_task():
    """
    Runs every 15 minutes on Classic host in SHADOW / INFORMATIVE mode:
    scans crypto RSS news + Fear & Greed + Binance Futures Funding/OI,
    evaluates crash risk with local Ollama (or heuristic fallback), and logs
    events to SQLite + bot.log for future shield accuracy evaluation.
    """
    if settings.ENABLE_MARKET_SCANNER:
        return

    from app.services.news_radar import run_news_radar_scan

    await asyncio.sleep(20)
    while True:
        try:
            await run_news_radar_scan()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error(f"Error in background_news_radar_task: {e}")
        await asyncio.sleep(300)  # Every 5 minutes (fast microstructure + macro calendar radar)


async def background_manual_position_exit_task():
    """
    Monitors manual positions (any open position on non-Classic symbols like XRPUSDC
    or explicitly flagged is_manual=True) every 15 seconds on Classic host.
    Automatically sells at MARKET as soon as net proceeds after round-trip Binance
    fees strictly exceed the initial investment (net_pnl > 0.0).
    """
    if settings.ENABLE_MARKET_SCANNER:
        return

    from datetime import datetime, timezone
    await asyncio.sleep(15)
    classic_syms = {s.strip().upper() for s in settings.TRADING_SYMBOLS.split(",") if s.strip()}
    last_heartbeat: Dict[str, float] = {}

    while True:
        try:
            open_entries = list(risk_manager.entry_prices.items())
            for sym, entry_p in open_entries:
                if not entry_p or entry_p <= 0:
                    continue
                meta = risk_manager.position_data.get(sym, {})
                is_manual = bool(meta.get("is_manual", False)) or (sym.upper() not in classic_syms)
                if not is_manual:
                    continue

                qty = float(meta.get("current_qty", 0.0) or 0.0)
                if qty <= 0:
                    continue

                try:
                    ticker = await binance_client.request("GET", "/api/v3/ticker/price", params={"symbol": sym})
                    live_price = float((ticker or {}).get("price", 0.0) or 0.0)
                except Exception as tk_err:
                    logger.warning(f"MANUAL MONITOR | Could not fetch ticker for {sym}: {tk_err}")
                    continue

                if live_price <= 0:
                    continue

                # Update MFE/MAE on the manual position
                gross_pct = ((live_price - entry_p) / entry_p) * 100.0
                meta["current_price"] = live_price
                meta["mfe_pct"] = max(float(meta.get("mfe_pct", 0.0)), gross_pct)
                meta["mae_pct"] = min(float(meta.get("mae_pct", 0.0)), gross_pct)

                gross_pnl, total_fees, net_pnl = risk_manager.calculate_net_trade_pnl(entry_p, live_price, qty)
                fee_factor = float(getattr(settings, "ROUND_TRIP_FEE_FACTOR", 1.002004))
                target_be_price = entry_p * fee_factor

                now_ts = datetime.now(timezone.utc).timestamp()
                if (now_ts - last_heartbeat.get(sym, 0.0)) >= 300:
                    last_heartbeat[sym] = now_ts
                    logger.info(
                        f"MANUAL MONITOR | Watching {sym} ({qty} @ ${entry_p:.4f}): "
                        f"Live=${live_price:.4f} vs Target Net>0 (${target_be_price:.4f}) | "
                        f"Est. Net PnL=${net_pnl:+.4f} USD"
                    )

                # Trigger auto-sell as soon as net proceeds strictly beat initial investment (net_pnl > 0.0)
                if net_pnl > 0.0:
                    quote_asset = "USDC" if sym.endswith("USDC") else "USDT"
                    base_asset = sym[:-len(quote_asset)] if sym.endswith(quote_asset) else sym.replace("USDC", "").replace("USDT", "")
                    bal = await binance_client.get_asset_balance(base_asset)
                    free_base = float(bal.get("free", 0.0) or 0.0)
                    raw_sell_qty = min(qty, free_base) if free_base > 0 else 0.0
                    lot_info = await binance_client.get_exchange_info(sym)
                    step_size = float(lot_info.get("stepSize", 0.000001))
                    sell_qty = binance_client.round_step(raw_sell_qty, step_size)

                    if sell_qty <= 0 or (sell_qty * live_price) < 5.0:
                        logger.warning(
                            f"MANUAL MONITOR | {sym} passed initial investment (Net=${net_pnl:+.4f}) "
                            f"but free balance ({free_base} {base_asset}) is below Binance min notional. Skipping."
                        )
                        continue

                    logger.info(
                        f"MANUAL AUTO-SELL | 🎯 {sym} surpassed initial investment! "
                        f"Live=${live_price:.4f} > Target=${target_be_price:.4f} (Est. Net=${net_pnl:+.4f}). "
                        f"Selling {sell_qty} {sym} at MARKET..."
                    )
                    order = await trading_engine.execute_order(
                        symbol=sym,
                        side="SELL",
                        quantity=sell_qty,
                        rsi=None,
                        current_price=live_price,
                        notify=False,
                    )
                    if order:
                        exec_price = _extract_order_fill_price(order, live_price)
                        exec_qty = float(order.get("executedQty", sell_qty))
                        g_pnl, t_fees, n_pnl = risk_manager.calculate_net_trade_pnl(entry_p, exec_price, exec_qty)
                        n_pnl_pct = (n_pnl / (entry_p * exec_qty)) * 100.0 if (entry_p * exec_qty) > 0 else 0.0
                        exit_mfe = float(meta.get("mfe_pct", 0.0))
                        exit_mae = float(meta.get("mae_pct", 0.0))

                        await risk_manager.update_daily_pnl(n_pnl)
                        await rsi_strategy.update_position(sym, False)
                        await risk_manager.clear_entry_price(sym)
                        await experience_memory.record_exit(
                            symbol=sym,
                            exit_price=exec_price,
                            pnl_usd=n_pnl,
                            pnl_pct=n_pnl_pct,
                            exit_reason="MANUAL_PROFIT_EXIT",
                            mfe_pct=exit_mfe,
                            mae_pct=exit_mae,
                        )
                        bal_q = await binance_client.get_asset_balance(quote_asset)
                        cur_bal = float(bal_q.get("free", 0.0) or 0.0)
                        await notification_service.notify_trade_closed(
                            signal="MANUAL_PROFIT_EXIT",
                            symbol=sym,
                            entry_price=entry_p,
                            exit_price=exec_price,
                            qty=exec_qty,
                            pnl_pct=n_pnl_pct,
                            pnl_usd=n_pnl,
                            daily_pnl=risk_manager.daily_pnl,
                            balance=cur_bal,
                            quote_asset=quote_asset,
                            fee_usd=t_fees,
                        )
                        logger.info(
                            f"MANUAL AUTO-SELL | ✅ Closed {sym} @ ${exec_price:.4f} "
                            f"(Net: ${n_pnl:+.4f} USD / {n_pnl_pct:+.2f}%, Fees: ${t_fees:.4f})"
                        )
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error(f"Error in background_manual_position_exit_task: {e}")
        await asyncio.sleep(15)


async def background_phantom_position_reconciler_task():
    """
    Runs every 10 minutes on BOTH Classic and Scalper bots.
    Verifies that every open position tracked in RiskManager still has a real Spot balance
    on Binance (free + locked). If the user sold an asset externally on Binance app and
    real balance dropped below 5% of tracked qty, auto-clears the phantom state so
    CORRELATION_GUARD never stalls the bot.
    """
    from datetime import datetime, timezone
    await asyncio.sleep(90)
    while True:
        try:
            open_entries = list(risk_manager.entry_prices.items())
            for sym, entry_p in open_entries:
                if not entry_p or entry_p <= 0:
                    continue
                meta = risk_manager.position_data.get(sym, {})
                tracked_qty = float(meta.get("current_qty", 0.0) or 0.0)
                if tracked_qty <= 0:
                    continue

                # Grace period: never reconcile positions younger than 3 minutes
                entry_time = meta.get("entry_time")
                if entry_time:
                    try:
                        et_dt = datetime.fromisoformat(entry_time) if isinstance(entry_time, str) else entry_time
                        if et_dt.tzinfo is None:
                            et_dt = et_dt.replace(tzinfo=timezone.utc)
                        if (datetime.now(timezone.utc) - et_dt).total_seconds() < 180:
                            continue
                    except Exception:
                        pass

                quote_asset = "USDC" if sym.endswith("USDC") else "USDT"
                base_asset = sym[:-len(quote_asset)] if sym.endswith(quote_asset) else sym.replace("USDC", "").replace("USDT", "")
                try:
                    bal = await binance_client.get_asset_balance(base_asset)
                    actual_total = float(bal.get("free", 0.0) or 0.0) + float(bal.get("locked", 0.0) or 0.0)
                except Exception as bal_err:
                    logger.debug(f"PHANTOM RECONCILER | Balance check skipped for {sym}: {bal_err}")
                    continue

                if actual_total < (tracked_qty * 0.05):
                    logger.warning(
                        f"PHANTOM RECONCILER | {sym} tracked_qty={tracked_qty} but Binance Spot holds {actual_total:.6f} {base_asset}. "
                        f"Auto-clearing phantom position state to keep bot unlocked."
                    )
                    await rsi_strategy.update_position(sym, False)
                    await risk_manager.clear_entry_price(sym)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error(f"Error in background_phantom_position_reconciler_task: {e}")
        await asyncio.sleep(600)


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("Application starting up...")
    await db.connect()
    await experience_memory.refresh_symbol_stats()
    if settings.NOTIFY_STARTUP_SHUTDOWN:
        await notification_service.notify_status(f"ONLINE monitoring {settings.TRADING_SYMBOLS}", silent=True)
    
    bot_task = asyncio.create_task(run_trading_bot())
    report_task = asyncio.create_task(background_report_task())
    metrics_task = asyncio.create_task(background_metrics_task())
    ml_retrain_task = asyncio.create_task(background_ml_retrain_task())
    scanner_task = asyncio.create_task(background_market_scanner_task())
    briefing_task = asyncio.create_task(background_daily_briefing_task())
    news_radar_task = asyncio.create_task(background_news_radar_task())
    manual_exit_task = asyncio.create_task(background_manual_position_exit_task())
    phantom_reconciler_task = asyncio.create_task(background_phantom_position_reconciler_task())
    yield
    # Shutdown
    logger.info("Application shutting down...")
    if settings.NOTIFY_STARTUP_SHUTDOWN:
        await notification_service.notify_status("OFFLINE / shutting down", silent=True)
    bot_task.cancel()
    report_task.cancel()
    metrics_task.cancel()
    ml_retrain_task.cancel()
    scanner_task.cancel()
    briefing_task.cancel()
    news_radar_task.cancel()
    manual_exit_task.cancel()
    phantom_reconciler_task.cancel()
    for sym_task in list(active_stream_tasks.values()):
        sym_task.cancel()
    active_stream_tasks.clear()
    await binance_client.close()
    await db.disconnect()

app = FastAPI(
    title=settings.PROJECT_NAME,
    lifespan=lifespan
)

# Setup Observability (Prometheus + OTLP)
setup_observability(app)

app.include_router(api_router, prefix=settings.API_V1_STR)

# Mount static files for dashboard UI
app.mount("/dashboard", StaticFiles(directory="app/static/dashboard", html=True), name="dashboard")
