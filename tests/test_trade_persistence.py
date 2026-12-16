"""
Tests for ChronosMatch SQL Trade Persistence and Asynchronous TradeWriter.
"""

from __future__ import annotations

import asyncio
import sqlite3
import time
from pathlib import Path

import pytest

from chronosmatch.trade import Trade
from chronosmatch.trade_store import TradeStore, Tradestore
from chronosmatch.trade_writer import TradeWriter
from chronosmatch.matching_engine import MatchingEngine
from chronosmatch.order import Order, OrderSide


def make_trade(buy_id: int = 1, sell_id: int = 2, price: int = 100, qty: int = 10, ts_ns: int | None = None) -> Trade:
    return Trade(
        buy_order_id=buy_id,
        sell_order_id=sell_id,
        price=price,
        quantity=qty,
        timestamp_ns=ts_ns if ts_ns is not None else time.time_ns(),
    )


class TestTradeStore:
    def test_database_and_table_creation(self, tmp_path: Path):
        db_path = tmp_path / "sub" / "test_trades.db"
        store = TradeStore(db_path=db_path)

        assert db_path.exists()

        # Verify table columns and indexes
        with sqlite3.connect(str(db_path)) as conn:
            cursor = conn.cursor()
            cursor.execute("PRAGMA table_info(trades)")
            columns = {row[1]: row[2].upper() for row in cursor.fetchall()}
            assert "trade_id" in columns
            assert "buy_order_id" in columns
            assert "sell_order_id" in columns
            assert "price" in columns
            assert "quantity" in columns
            assert "timestamp_ns" in columns

            cursor.execute("SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='trades'")
            indexes = {row[0] for row in cursor.fetchall()}
            assert "idx_trades_timestamp" in indexes

        store.close()

    def test_casing_alias_compatibility(self, tmp_path: Path):
        db_path = tmp_path / "alias.db"
        store = Tradestore(db_path=db_path)
        assert isinstance(store, TradeStore)
        store.close()

    def test_save_single_trade(self, tmp_path: Path):
        db_path = tmp_path / "test_single.db"
        store = TradeStore(db_path=db_path)

        trade = make_trade(buy_id=101, sell_id=102, price=550, qty=25, ts_ns=1700000000000)
        inserted = store.save_trade(trade)
        assert inserted == 1
        assert store.count_trades() == 1

        trades = store.get_trade_models()
        assert len(trades) == 1
        assert trades[0].buy_order_id == 101
        assert trades[0].sell_order_id == 102
        assert trades[0].price == 550
        assert trades[0].quantity == 25
        assert trades[0].timestamp_ns == 1700000000000
        store.close()

    def test_save_multiple_trades_batch(self, tmp_path: Path):
        db_path = tmp_path / "test_batch.db"
        store = TradeStore(db_path=db_path)

        trades = [
            make_trade(buy_id=i, sell_id=i + 1000, price=100 + i, qty=10)
            for i in range(1, 101)
        ]
        inserted = store.save_trades(trades)
        assert inserted == 100
        assert store.count_trades() == 100
        store.close()

    def test_retrieve_stored_trades_ordering_and_limit(self, tmp_path: Path):
        db_path = tmp_path / "test_ordering.db"
        store = TradeStore(db_path=db_path)

        trades = [
            make_trade(buy_id=i, sell_id=i + 100, price=500 + i, qty=i)
            for i in range(1, 21)
        ]
        store.save_trades(trades)

        # Descending (newest first)
        desc_rows = store.get_trades(limit=5, desc=True)
        assert len(desc_rows) == 5
        assert desc_rows[0]["trade_id"] == 20
        assert desc_rows[4]["trade_id"] == 16

        # Ascending (oldest first)
        asc_rows = store.get_trades(limit=5, desc=False)
        assert len(asc_rows) == 5
        assert asc_rows[0]["trade_id"] == 1
        assert asc_rows[4]["trade_id"] == 5

        # Domain model reconstruction
        models = store.get_trade_models(limit=3, desc=True)
        assert len(models) == 3
        assert isinstance(models[0], Trade)
        assert models[0].price == 520
        store.close()

    def test_timestamp_ns_precision_preservation(self, tmp_path: Path):
        db_path = tmp_path / "test_timestamp.db"
        store = TradeStore(db_path=db_path)

        exact_ns = 1731412800123456789
        trade = make_trade(ts_ns=exact_ns)
        store.save_trades([trade])

        retrieved = store.get_trade_models()[0]
        assert retrieved.timestamp_ns == exact_ns
        assert isinstance(retrieved.timestamp_ns, int)
        store.close()

    def test_empty_batch_handling(self, tmp_path: Path):
        db_path = tmp_path / "test_empty.db"
        store = TradeStore(db_path=db_path)

        count = store.save_trades([])
        assert count == 0
        assert store.count_trades() == 0
        store.close()


class TestTradeWriter:
    def test_background_writer_operation(self, tmp_path: Path):
        async def _test():
            db_path = tmp_path / "writer_bg.db"
            store = TradeStore(db_path=db_path)
            writer = TradeWriter(trade_store=store, batch_size=5, flush_interval=0.02)

            writer.start()
            assert writer.is_running

            for i in range(1, 6):
                writer.enqueue(make_trade(buy_id=i, sell_id=i + 50))

            # Wait for queue to process
            await writer.flush()

            assert store.count_trades() == 5
            assert writer.trades_written == 5

            await writer.stop()
            assert not writer.is_running

        asyncio.run(_test())

    def test_final_batch_flushing_during_shutdown(self, tmp_path: Path):
        async def _test():
            db_path = tmp_path / "writer_shutdown.db"
            store = TradeStore(db_path=db_path)
            writer = TradeWriter(trade_store=store, batch_size=50, flush_interval=1.0)

            writer.start()
            # Enqueue only 3 items (well below batch_size 50)
            for i in range(1, 4):
                writer.enqueue(make_trade(buy_id=i, sell_id=i + 10))

            # Immediate shutdown should flush the partial batch without loss
            await writer.stop()

            assert store.count_trades() == 3
            assert writer.trades_written == 3

        asyncio.run(_test())

    def test_no_loss_of_queued_trades(self, tmp_path: Path):
        async def _test():
            db_path = tmp_path / "writer_noloss.db"
            store = TradeStore(db_path=db_path)
            writer = TradeWriter(trade_store=store, batch_size=40, flush_interval=0.1)

            writer.start()
            total_trades = 250
            for i in range(1, total_trades + 1):
                writer.enqueue(make_trade(buy_id=i, sell_id=i + 500))

            await writer.stop()

            assert store.count_trades() == total_trades
            assert writer.trades_written == total_trades

        asyncio.run(_test())

    def test_async_context_manager(self, tmp_path: Path):
        async def _test():
            db_path = tmp_path / "writer_ctx.db"
            store = TradeStore(db_path=db_path)

            async with TradeWriter(trade_store=store, batch_size=10, flush_interval=0.05) as writer:
                for i in range(1, 13):
                    writer.enqueue(make_trade(buy_id=i, sell_id=i + 10))

            assert store.count_trades() == 12

        asyncio.run(_test())

    def test_rejection_after_stop(self, tmp_path: Path):
        async def _test():
            db_path = tmp_path / "writer_reject.db"
            store = TradeStore(db_path=db_path)
            writer = TradeWriter(trade_store=store)

            writer.start()
            await writer.stop()

            with pytest.raises(RuntimeError, match="stopped accepting new trades"):
                writer.enqueue(make_trade())

        asyncio.run(_test())


class TestPipelinePersistenceIntegration:
    def test_matching_engine_trades_persistence(self, tmp_path: Path):
        """Verify real trades generated by MatchingEngine are persisted correctly."""
        async def _test():
            db_path = tmp_path / "engine_persist.db"
            store = TradeStore(db_path=db_path)
            writer = TradeWriter(trade_store=store, batch_size=10, flush_interval=0.02)
            writer.start()

            engine = MatchingEngine()

            # Add sell orders
            engine.process_order(Order(order_id=1, side=OrderSide.SELL, price=100, quantity=50, timestamp_ns=1000))
            engine.process_order(Order(order_id=2, side=OrderSide.SELL, price=102, quantity=50, timestamp_ns=2000))

            # Add matching buy order that sweeps both levels
            trades = engine.process_order(Order(order_id=3, side=OrderSide.BUY, price=105, quantity=80, timestamp_ns=3000))

            assert len(trades) == 2
            for trade in trades:
                writer.enqueue(trade)

            await writer.stop()

            persisted = store.get_trade_models(desc=False)
            assert len(persisted) == 2
            assert persisted[0].buy_order_id == 3
            assert persisted[0].sell_order_id == 1
            assert persisted[0].quantity == 50
            assert persisted[1].buy_order_id == 3
            assert persisted[1].sell_order_id == 2
            assert persisted[1].quantity == 30

        asyncio.run(_test())
