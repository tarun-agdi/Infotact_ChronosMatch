"""
Trade storage abstraction for ChronosMatch.

Provides persistent SQLite storage for executed trade events.
"""

from __future__ import annotations

from pathlib import Path
from typing import Sequence
import sqlite3
import threading

from chronosmatch.trade import Trade


class TradeStore:
    """
    SQLite-backed persistent store for executed trades.

    Features:
    - Automatically creates database directory and table if they do not exist.
    - Parameterized SQL queries preventing injection and syntax issues.
    - Fast batch insertion using executemany().
    - Thread-safe connection management avoiding cross-thread SQLite sharing.
    - WAL journal mode for low-latency operations.
    """

    def __init__(self, db_path: str | Path = "data/trades.db") -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        self.create_table()

    def _get_connection(self) -> sqlite3.Connection:
        """Create a new SQLite connection with WAL journal mode."""
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        return conn

    @property
    def connection(self) -> sqlite3.Connection:
        """Provide a thread-local connection for callers needing a connection handle."""
        if not hasattr(self._local, "conn") or self._local.conn is None:
            self._local.conn = self._get_connection()
        return self._local.conn

    def create_table(self) -> None:
        """Create the trades table and indexes if they do not exist."""
        query = """
        CREATE TABLE IF NOT EXISTS trades (
            trade_id INTEGER PRIMARY KEY AUTOINCREMENT,
            buy_order_id INTEGER NOT NULL,
            sell_order_id INTEGER NOT NULL,
            price INTEGER NOT NULL,
            quantity INTEGER NOT NULL,
            timestamp_ns INTEGER NOT NULL
        );
        """
        with self._get_connection() as conn:
            conn.execute(query)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_trades_timestamp ON trades(timestamp_ns);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_trades_buy ON trades(buy_order_id);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_trades_sell ON trades(sell_order_id);")
            conn.commit()

    def save_trades(self, trades: Sequence[Trade]) -> int:
        """
        Batch-insert executed trades into the database.

        Args:
            trades: Sequence of Trade models to persist.

        Returns:
            Number of rows inserted.
        """
        if not trades:
            return 0

        records = [
            (
                trade.buy_order_id,
                trade.sell_order_id,
                trade.price,
                trade.quantity,
                trade.timestamp_ns,
            )
            for trade in trades
        ]

        query = """
        INSERT INTO trades (buy_order_id, sell_order_id, price, quantity, timestamp_ns)
        VALUES (?, ?, ?, ?, ?)
        """

        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.executemany(query, records)
            conn.commit()
            return cursor.rowcount

    def save_trade(self, trade_or_trades: Trade | Sequence[Trade]) -> int:
        """
        Convenience method to save a single trade or sequence of trades.

        Args:
            trade_or_trades: Single Trade instance or sequence of Trades.

        Returns:
            Number of rows inserted.
        """
        if isinstance(trade_or_trades, Trade):
            return self.save_trades([trade_or_trades])
        return self.save_trades(trade_or_trades)

    def get_trades(self, limit: int = 100, desc: bool = True) -> list[sqlite3.Row]:
        """
        Retrieve stored trade records ordered by trade_id.

        Args:
            limit: Maximum number of records to retrieve.
            desc: If True, retrieve newest trades first (ORDER BY trade_id DESC).

        Returns:
            List of sqlite3.Row records accessible by field name or column index.
        """
        order_dir = "DESC" if desc else "ASC"
        query = f"""
        SELECT trade_id, buy_order_id, sell_order_id, price, quantity, timestamp_ns
        FROM trades
        ORDER BY trade_id {order_dir}
        LIMIT ?
        """
        with self._get_connection() as conn:
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            cursor.execute(query, (max(1, limit),))
            return cursor.fetchall()

    def get_trade_models(self, limit: int = 100, desc: bool = True) -> list[Trade]:
        """Retrieve stored trades reconstructed as Trade domain models."""
        rows = self.get_trades(limit=limit, desc=desc)
        return [
            Trade(
                buy_order_id=row["buy_order_id"],
                sell_order_id=row["sell_order_id"],
                price=row["price"],
                quantity=row["quantity"],
                timestamp_ns=row["timestamp_ns"],
            )
            for row in rows
        ]

    def count_trades(self) -> int:
        """Return the total number of trades persisted in the database."""
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT COUNT(*) FROM trades")
            row = cursor.fetchone()
            return row[0] if row else 0

    def close(self) -> None:
        """Close any thread-local connections held by the current thread."""
        if hasattr(self._local, "conn") and self._local.conn is not None:
            try:
                self._local.conn.close()
            except Exception:
                pass
            self._local.conn = None


# Alias matching Ayman's original casing convention
Tradestore = TradeStore

