import aiosqlite
import logging
from pathlib import Path
from app.core.config import get_settings

logger = logging.getLogger(__name__)
settings = get_settings()

DB_PATH = Path(settings.DATABASE_PATH)

class Database:
    def __init__(self):
        self.connection = None

    async def connect(self):
        """Task 1.2: Connect to SQLite with low-latency WAL pragmas and initialize tables."""
        if self.connection is None:
            # Ensure directory exists
            DB_PATH.parent.mkdir(parents=True, exist_ok=True)
            
            self.connection = await aiosqlite.connect(DB_PATH, timeout=5.0)
            self.connection.row_factory = aiosqlite.Row
            await self._configure_pragmas()
            await self._init_tables()
            logger.info(f"Database connected at {DB_PATH} (WAL low-latency mode)")

    async def _configure_pragmas(self):
        """Configure SQLite PRAGMAs for low-latency writes and lock-free concurrent reads."""
        await self.connection.execute("PRAGMA journal_mode=WAL;")
        await self.connection.execute("PRAGMA synchronous=NORMAL;")
        await self.connection.execute("PRAGMA busy_timeout=5000;")
        await self.connection.execute("PRAGMA temp_store=MEMORY;")
        await self.connection.execute("PRAGMA cache_size=-16000;")

    async def disconnect(self):
        """Optimize query planner stats and safely close the connection."""
        if self.connection:
            try:
                await self.connection.execute("PRAGMA optimize;")
            except Exception:
                pass
            await self.connection.close()
            self.connection = None
            logger.info("Database disconnected")

    async def execute(self, query: str, parameters: dict = None):
        """Execute a query on the database connection."""
        if self.connection is None:
            await self.connect()
        cursor = await self.connection.execute(query, parameters or {})
        
        # Auto-commit on write operations
        query_upper = query.strip().upper()
        if any(query_upper.startswith(kw) for kw in ["INSERT", "UPDATE", "DELETE", "REPLACE", "CREATE", "DROP"]):
            await self.connection.commit()
        return cursor

    async def _init_tables(self):
        """Task 1.3: Initialize tables bot_state and orders."""
        await self.connection.execute("""
            CREATE TABLE IF NOT EXISTS bot_state (
                key TEXT PRIMARY KEY,
                value TEXT
            )
        """)
        
        await self.connection.execute("""
            CREATE TABLE IF NOT EXISTS orders (
                order_id INTEGER PRIMARY KEY,
                symbol TEXT,
                side TEXT,
                price REAL,
                quantity REAL,
                rsi REAL,
                timestamp DATETIME DEFAULT CURRENT_TIMESTAMP
            )
        """)
        await self.connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_orders_timestamp ON orders(timestamp DESC)"
        )
        await self.connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_orders_symbol_timestamp ON orders(symbol, timestamp DESC)"
        )
        await self.connection.execute("""
            CREATE TABLE IF NOT EXISTS trade_experiences (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                symbol TEXT NOT NULL,
                entry_order_id INTEGER,
                entry_price REAL,
                exit_price REAL,
                entry_rsi REAL,
                regime TEXT,
                features_json TEXT,
                outcome TEXT DEFAULT 'OPEN',
                pnl_usd REAL DEFAULT 0.0,
                pnl_pct REAL DEFAULT 0.0,
                exit_reason TEXT,
                entry_time DATETIME DEFAULT CURRENT_TIMESTAMP,
                exit_time DATETIME
            )
        """)
        await self.connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_trade_exp_symbol_time ON trade_experiences(symbol, entry_time DESC)"
        )
        await self.connection.execute("""
            CREATE TABLE IF NOT EXISTS daily_briefings (
                report_date TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                market_mood TEXT DEFAULT 'NEUTRAL',
                summary_text TEXT NOT NULL,
                details_json TEXT NOT NULL,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP
            )
        """)
        await self.connection.execute("""
            CREATE TABLE IF NOT EXISTS news_risk_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp DATETIME DEFAULT CURRENT_TIMESTAMP,
                risk_level TEXT NOT NULL,
                crash_risk_score INTEGER NOT NULL DEFAULT 0,
                would_veto INTEGER NOT NULL DEFAULT 0,
                btc_price REAL DEFAULT 0.0,
                fear_greed_value INTEGER,
                fear_greed_label TEXT,
                funding_rate REAL,
                open_interest REAL,
                ai_engine TEXT DEFAULT 'heuristic',
                summary_es TEXT NOT NULL,
                headlines_json TEXT NOT NULL
            )
        """)
        await self.connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_news_risk_time ON news_risk_events(timestamp DESC)"
        )
        # Safe migrations for extended 30-day test telemetry on trade_experiences
        for col_ddl in (
            "ALTER TABLE trade_experiences ADD COLUMN strategy_name TEXT DEFAULT ''",
            "ALTER TABLE trade_experiences ADD COLUMN ml_prob_tp REAL",
            "ALTER TABLE trade_experiences ADD COLUMN ml_prob_sl REAL",
            "ALTER TABLE trade_experiences ADD COLUMN entry_adx REAL",
            "ALTER TABLE trade_experiences ADD COLUMN execution_type TEXT DEFAULT ''",
            "ALTER TABLE trade_experiences ADD COLUMN slippage_pct REAL DEFAULT 0.0",
            "ALTER TABLE trade_experiences ADD COLUMN mfe_pct REAL DEFAULT 0.0",
            "ALTER TABLE trade_experiences ADD COLUMN mae_pct REAL DEFAULT 0.0",
        ):
            try:
                await self.connection.execute(col_ddl)
            except Exception:
                pass

        await self.connection.execute("""
            CREATE TABLE IF NOT EXISTS veto_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp DATETIME DEFAULT CURRENT_TIMESTAMP,
                bot_name TEXT NOT NULL,
                symbol TEXT NOT NULL,
                veto_reason TEXT NOT NULL,
                price REAL DEFAULT 0.0,
                rsi REAL,
                regime TEXT DEFAULT 'Unknown',
                strategy_name TEXT DEFAULT '',
                details TEXT DEFAULT ''
            )
        """)
        await self.connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_veto_events_time ON veto_events(timestamp DESC)"
        )
        await self.connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_veto_events_sym_time ON veto_events(symbol, timestamp DESC)"
        )
        await self.connection.execute("""
            CREATE TABLE IF NOT EXISTS daily_equity_snapshots (
                snapshot_date TEXT PRIMARY KEY,
                bot_name TEXT NOT NULL,
                total_wallet_usd REAL DEFAULT 0.0,
                usdc_free_usd REAL DEFAULT 0.0,
                positions_value_usd REAL DEFAULT 0.0,
                open_positions_count INTEGER DEFAULT 0,
                realized_pnl_today REAL DEFAULT 0.0,
                btc_price REAL DEFAULT 0.0,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP
            )
        """)
        await self.connection.execute("""
            CREATE TABLE IF NOT EXISTS radar_ml_samples (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp DATETIME DEFAULT CURRENT_TIMESTAMP,
                btc_price REAL NOT NULL,
                btc_ret_15m_pct REAL,
                btc_ret_1h_pct REAL,
                taker_buy_sell_ratio REAL,
                spot_obi REAL,
                oi_change_15m_pct REAL,
                funding_rate REAL,
                crash_risk_score INTEGER DEFAULT 0,
                upside_surge_score INTEGER DEFAULT 0,
                macro_danger INTEGER DEFAULT 0,
                fwd_ret_30m_pct REAL
            )
        """)
        await self.connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_radar_ml_time ON radar_ml_samples(timestamp DESC)"
        )
        await self.connection.execute("""
            CREATE TABLE IF NOT EXISTS profit_runner_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp DATETIME DEFAULT CURRENT_TIMESTAMP,
                bot_name TEXT NOT NULL,
                symbol TEXT NOT NULL,
                ceiling_signal TEXT NOT NULL,
                surge_score INTEGER DEFAULT 0,
                engaged INTEGER DEFAULT 0,
                ceiling_price REAL DEFAULT 0.0,
                locked_floor REAL DEFAULT 0.0,
                reason TEXT DEFAULT ''
            )
        """)
        await self.connection.commit()

# Global database instance
db = Database()
