from pydantic_settings import BaseSettings, SettingsConfigDict
from functools import lru_cache
from pathlib import Path

class Settings(BaseSettings):
    PROJECT_NAME: str = "VinBot Trading Core"
    API_V1_STR: str = "/api/v1"
    SECRET_KEY: str = "secret"
    
    # Dashboard Authentication
    DASHBOARD_USERNAME: str = "admin"
    DASHBOARD_PASSWORD: str = "admin"
    
    # Risk Management
    STOP_LOSS_PCT: float = 2.0
    TAKE_PROFIT_PCT: float = 5.0
    MAX_DAILY_LOSS_PCT: float = 5.0
    ENABLE_TRAILING_STOP: bool = True
    ATR_TRAILING_MULTIPLIER: float = 3.0
    TRAILING_STOP_PCT: float = 0.5  # 0.5% from peak (reasonable for crypto)
    
    # Notifications
    TELEGRAM_BOT_TOKEN: str = ""
    TELEGRAM_CHAT_ID: str = ""
    
    # Binance Credentials
    BINANCE_API_KEY: str = ""
    BINANCE_SECRET_KEY: str = ""
    
    # Bot Config
    BINANCE_ENV: str = "prod" # prod | testnet | mock
    TRADING_SYMBOLS: str = "BTCUSDT,ETHUSDT"
    LOG_LEVEL: str = "INFO"
    TRADING_STRATEGY: str = "RsiOnly" # RsiOnly | RsiWithDivergence | Auto | BollingerBands | MacdMaCross | Breakout
    MAX_ENTRY_RSI: float = 40.0  # Reject BUY signals above this RSI to avoid buying overextended mid-range moves
    ENABLE_BOUNCE_CONFIRMATION: bool = True  # In oversold dips (RSI<35), require green close or lower-wick buyer absorption
    BREAKOUT_VOLUME_MULTIPLIER: float = 1.5
    ENABLE_VOLUME_CONFIRMATION: bool = False
    VWAP_PERIOD: int = 50
    
    # Partial Take Profit Config
    # Format: "pnl_pct1:sell_pct1,pnl_pct2:sell_pct2"
    # Example: "1.0:30,2.0:30,3.0:40" -> At 1% gain sell 30%, at 2% sell 30%, at 3% sell remaining 40%
    PARTIAL_TP_LEVELS: str = "1.0:30,2.0:30,3.0:40"
    MOVE_SL_TO_BE_ON_TP1: bool = True
    ENABLE_EARLY_AUTO_BE: bool = True  # Move SL to Break-Even + Fees early once trade moves into profit
    EARLY_BE_ACTIVATION_PCT: float = 0.55  # Gross % gain above entry required to lock risk-free BE+Fees SL
    EARLY_BE_BUFFER_PCT: float = 0.05  # Extra % cushion above round-trip fees for the locked BE stop
    STRATEGY_SELL_MIN_NET_PCT: float = 1.10  # Let winners run: suppress 1m strategy SELL below +1.10% net (BE+Trailing TP manage exit)
    MIN_PROFIT_USD: float = 0.0  # Optional minimum profit floor in dollars to execute any sell
    
    # Binance Fee Deduction & Net Commission Protection
    BINANCE_FEE_PCT: float = 0.1  # Standard Binance Spot fee (0.10%)
    USE_BNB_FEE_DISCOUNT: bool = True  # Auto-apply 25% discount when paying fees in BNB (0.075% effective)
    ACCOUNT_FOR_FEES_IN_TP: bool = True  # Shift TP targets to guarantee net profit after round-trip fees
    
    # BTC Directional Filter
    ENABLE_BTC_DIRECTIONAL_FILTER: bool = True
    BTC_DIRECTION_EMA: int = 200
    ENABLE_OVERSOLD_REBOUND_EXCEPTION: bool = False  # Disabled: counter-trend knife-catching caused overnight SL losses
    OVERSOLD_REBOUND_RSI: float = 26.0
    OVERSOLD_REBOUND_MAX_EMA_DIST_PCT: float = 2.5
    ENABLE_POST_SL_RECOVERY: bool = True  # After a SL, wait for 3 consecutive rising candles then enter with ultra-tight SL -> Entry BE -> BE+Fees
    POST_SL_RECOVERY_SL_PCT: float = 0.30  # Ultra-tight initial SL (-0.30%) on post-SL recovery entry
    POST_SL_RECOVERY_ENTRY_BE_PCT: float = 0.25  # Move SL to exact entry price (0.00%) once recovery trade gains +0.25%
    POST_SL_RECOVERY_MAX_ATTEMPTS: int = 2  # Max recovery attempts per symbol before waiting for BTC > EMA200
    POST_SL_RECOVERY_COOLDOWN_MINUTES: int = 15  # Cooldown between post-SL recovery attempts
    ENABLE_MACRO_SL_TIGHTENING: bool = True  # Tighten SL on losing positions if BTC breaks below EMA200
    MACRO_BREAKDOWN_PCT: float = 0.35  # % below BTC EMA200 for 2 consecutive candles to confirm breakdown
    MACRO_TIGHTENED_SL_PCT: float = 0.90  # Tightened SL % (replaces -1.5% only during confirmed BTC breakdown)
    
    # Dynamic Position Sizing
    ENABLE_DYNAMIC_SIZING: bool = True
    FIXED_ORDER_VALUE_USDT: float = 10.0
    SYMBOL_SIZE_MULTIPLIERS: str = ""  # Optional per-symbol volatility scaling, e.g. "SUIUSDC:0.75,DOGEUSDC:0.85"
    ENABLE_LIMIT_MAKER_ORDERS: bool = True  # Use LIMIT maker orders at best bid/ask for BUY & TP (STOP_LOSS stays MARKET)
    LIMIT_ORDER_TIMEOUT_SECONDS: int = 12  # Seconds to wait for LIMIT fill before cancelling/falling back to MARKET
    LIMIT_FALLBACK_TO_MARKET: bool = True  # Fallback to MARKET if LIMIT does not fill within timeout
    ALLOCATED_CAPITAL: float = 1000.0
    WALLET_GOAL_USD: float = 100.0
    RISK_PER_TRADE_PCT: float = 1.0
    
    # Technical Indicators
    RSI_PERIOD: int = 14
    RSI_OVERBOUGHT: float = 70.0
    RSI_OVERSOLD: float = 30.0
    
    # Relative Strength Filter
    ENABLE_RELATIVE_STRENGTH_FILTER: bool = True
    RS_LOOKBACK_PERIOD: int = 14
    
    # Advanced Exit Strategies
    # Trailing Take Profit
    ENABLE_TRAILING_TP: bool = True
    TRAILING_TP_ATR_MULTIPLIER: float = 2.0
    TRAILING_TP_ACTIVATION_PCT: float = 1.5

    # Minimum Hold Time (Prevents immediate micro-exits / churn in volatile noise)
    MIN_HOLD_SECONDS: int = 60

    # Minimum Bollinger Bandwidth for Mean-Reversion Entry (Filter tight compression)
    MIN_BB_BANDWIDTH_PCT: float = 1.0

    # Time-Based Exit
    ENABLE_TIME_EXIT: bool = True
    MAX_HOLD_HOURS: int = 4
    TIME_EXIT_COOLDOWN_MINUTES: int = 15

    # Signal Strength Exit
    ENABLE_SIGNAL_STRENGTH_EXIT: bool = True

    # Dynamic Partial TP
    ENABLE_DYNAMIC_PARTIAL_TP: bool = True

    # Dynamic Hot Market Scanner (Core-Satellite 70/30)
    ENABLE_MARKET_SCANNER: bool = False
    SCANNER_INTERVAL_HOURS: int = 2
    SCANNER_MIN_VOLUME_USD: float = 10000000.0
    SCANNER_TOP_N: int = 3
    SCANNER_WINDOW_SIZE: str = "1h"
    SCANNER_EXCLUDE_SYMBOLS: str = "BTCUSDC,ETHUSDC,SOLUSDC,BNBUSDC,BTCUSDT,ETHUSDT,SOLUSDT,BNBUSDT"

    # Grid Trading Bot
    ENABLE_GRID_BOT: bool = False

    # Backtesting
    BACKTEST_CACHE_DIR: str = "data/backtest_cache"
    BACKTEST_INITIAL_CAPITAL: float = 1000.0
    BACKTEST_SLIPPAGE_MAJORS: float = 0.001  # 0.1%
    BACKTEST_SLIPPAGE_ALTS: float = 0.002   # 0.2%
    BACKTEST_COMMISSION: float = 0.001      # 0.1%
    BACKTEST_DEFAULT_DAYS: int = 365

    # Multi-Timeframe Analysis
    MULTI_TF_ENABLED: bool = True
    ACTIVE_TIMEFRAMES: str = "1m,15m,1h"  # Timeframes a monitorear
    MAX_CANDLES_PER_TF: int = 500
    MIN_CONFLUENCE_LEVEL: str = "MEDIA"   # ALTA, MEDIA, BAJA
    ALLOW_LOW_CONFLUENCE_TRADES: bool = False

    # ML Signals
    ML_ENABLED: bool = False
    ML_AUTO_TRAIN_ENABLED: bool = True
    ML_RETRAIN_INTERVAL_HOURS: int = 12
    ML_MODEL_PATH: str = "data/ml_models"
    ML_CONFIDENCE_THRESHOLD: float = 0.5
    ML_TRAIN_THRESHOLD_PCT: float = 2.0  # % movement to label as BUY/SELL
    ML_TRAIN_HORIZON: int = 10  # candles forward to check
    ML_TIMEFRAME: str = "5m"  # Timeframe for ML training & inference (5m x 1000 = ~3.5 days multi-regime history)

    # Smart Split-Routing & Static IP Proxy Failover (Webshare / Static Proxies)
    # Comma-separated list of static proxy URLs (e.g. Frankfurt, Madrid, Warsaw)
    BINANCE_PROXY_URLS: str = ""
    # When True, only signed/authenticated API requests route via static proxy (saving 99% bandwidth)
    BINANCE_PROXY_SIGNED_ONLY: bool = True
    WS_PING_INTERVAL: int = 20
    WS_PING_TIMEOUT: int = 10
    WS_READ_TIMEOUT: int = 45

    # Paper Trading
    PAPER_TRADING_ENABLED: bool = False
    PAPER_INITIAL_BALANCE: float = 10000.0
    PAPER_SLIPPAGE: float = 0.001  # 0.1% slippage simulation
    PAPER_COMMISSION: float = 0.001  # 0.1% commission simulation

    # Portfolio Rebalancing
    PORTFOLIO_REBALANCING_ENABLED: bool = False
    ALLOCATION_METHOD: str = "equal"  # equal, inverse_volatility, risk_weighted
    REBALANCE_THRESHOLD_PCT: float = 20.0  # Rebalance when position deviates 20%
    MAX_POSITION_PCT: float = 30.0  # Max 30% of portfolio per symbol
    MIN_POSITION_PCT: float = 5.0  # Min 5% of portfolio per symbol
    CORRELATION_THRESHOLD: float = 0.8  # Exclude if correlation > 0.8

    # Risk Analytics
    VAR_WINDOW: int = 30  # Days for VaR calculation
    VAR_CONFIDENCE: float = 0.95  # VaR confidence level
    MAX_DRAWDOWN_THRESHOLD: float = 0.20  # Alert if drawdown exceeds 20%
    ANALYTICS_ENABLED: bool = True

    GRID_SYMBOL: str = "SOLUSDT"
    GRID_LOWER_PRICE: float = 100.0
    GRID_UPPER_PRICE: float = 150.0
    GRID_GRID_COUNT: int = 10
    GRID_SPACING_PCT: float = 1.0
    
    # Persistence
    DATABASE_PATH: str = "data/vinbot.db"
    DB_HOST: str = "localhost"
    DB_USER: str = "vinbot"
    DB_PASSWORD: str = "vinbotpass"
    DB_PORT: int = 5432
    DB_NAME: str = "vinbot_db"

    @property
    def ASYNC_DATABASE_URL(self) -> str:
        # For Docker, DB_HOST should be 'db'
        host = "db" if Path("/.dockerenv").exists() or Path("/run/.containerenv").exists() else self.DB_HOST
        return f"postgresql+asyncpg://{self.DB_USER}:{self.DB_PASSWORD}@{host}:{self.DB_PORT}/{self.DB_NAME}"
 
    # Observability
    OTLP_ENDPOINT: str = "http://tempo:4317"
    PROMETHEUS_METRICS_PATH: str = "/metrics"
    
    # Notification Toggles & Actionable Alerting
    ENABLE_PERIODIC_REPORTS: bool = True
    REPORT_INTERVAL_SECONDS: int = 21600 # 6 hours
    NOTIFY_STRATEGY_CHANGES: bool = False
    NOTIFY_STARTUP_SHUTDOWN: bool = False
    ALERT_COOLDOWN_SECONDS: int = 900 # 15 min anti-spam cooldown for repeated critical errors
    CAPITAL_TARGET_USDC: float = 100.0
    CAPITAL_MILESTONES: str = "82.0,91.0,100.0"
 
    # Binance URLs
    PROD_BASE_URL: str = "https://api.binance.com"
    PROD_WS_URL: str = "wss://stream.binance.com:9443/ws"
    TESTNET_BASE_URL: str = "https://testnet.binance.vision"
    TESTNET_WS_URL: str = "wss://stream.testnet.binance.vision/ws"

    # Local LLM Analyst Chatbot (Ollama / Qwen 2.5 on GTX 1060)
    ENABLE_AI_CHAT: bool = True
    OLLAMA_BASE_URL: str = "http://localhost:11434"
    OLLAMA_MODEL: str = "qwen2.5:7b"
    OLLAMA_TIMEOUT_SECONDS: float = 120.0

    # Broker Selection: binance | alpaca
    BROKER_BACKEND: str = "binance"

    # Alpaca Markets Configuration (US Stocks, ETFs & Crypto Paper/Live)
    ENABLE_ALPACA: bool = False
    ALPACA_ENV: str = "paper"  # paper | live
    ALPACA_API_KEY: str = ""
    ALPACA_SECRET_KEY: str = ""
    ALPACA_PAPER_BASE_URL: str = "https://paper-api.alpaca.markets"
    ALPACA_LIVE_BASE_URL: str = "https://api.alpaca.markets"
    ALPACA_DATA_URL: str = "https://data.alpaca.markets"
    ALPACA_TRADING_SYMBOLS: str = "SPY,QQQ,NVDA,AAPL,BTC/USD"
    ALPACA_TIMEOUT_SECONDS: float = 15.0

    @property
    def ALPACA_BASE_URL(self) -> str:
        return self.ALPACA_LIVE_BASE_URL if self.ALPACA_ENV == "live" else self.ALPACA_PAPER_BASE_URL

 
    @property
    def BINANCE_BASE_URL(self) -> str:
        return self.TESTNET_BASE_URL if self.BINANCE_ENV == "testnet" else self.PROD_BASE_URL
 
    @property
    def BINANCE_WS_URL(self) -> str:
        return self.TESTNET_WS_URL if self.BINANCE_ENV == "testnet" else self.PROD_WS_URL

    @property
    def USE_TESTNET(self) -> bool:
        """Alias for backward compatibility."""
        return self.BINANCE_ENV == "testnet"

    @property
    def EFFECTIVE_FEE_PCT(self) -> float:
        """Effective single-leg fee percentage in % (0.075% with BNB discount, 0.10% without)."""
        return round(self.BINANCE_FEE_PCT * 0.75, 6) if self.USE_BNB_FEE_DISCOUNT else self.BINANCE_FEE_PCT

    @property
    def ROUND_TRIP_FEE_FACTOR(self) -> float:
        """
        Exact Break-Even price multiplier ensuring zero net loss after round-trip fees:
        Factor = (1 + fee) / (1 - fee).
        """
        fee_rate = self.EFFECTIVE_FEE_PCT / 100.0
        return (1.0 + fee_rate) / (1.0 - fee_rate)

    @property
    def USE_MOCK_BINANCE(self) -> bool:
        """Alias for backward compatibility."""
        return self.BINANCE_ENV == "mock"

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

@lru_cache()
def get_settings() -> Settings:
    return Settings()
