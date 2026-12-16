"""
Asynchronous trade writer for ChronosMatch.

Provides non-blocking background batch persistence of executed trades to TradeStore.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Sequence

from chronosmatch.trade import Trade
from chronosmatch.trade_store import TradeStore

logger = logging.getLogger(__name__)


class TradeWriter:
    """
    Asynchronous trade persistence writer.

    Buffers executed trades into an in-memory queue and writes them in batches
    to the underlying TradeStore using a background worker running in an
    asyncio task. All SQLite operations are dispatched via asyncio.to_thread()
    to ensure the matching loop is never blocked by disk I/O.
    """

    def __init__(
        self,
        trade_store: TradeStore,
        batch_size: int = 100,
        flush_interval: float = 0.05,
        max_queue_size: int = 0,
    ) -> None:
        """
        Initialize the TradeWriter.

        Args:
            trade_store: Target TradeStore instance for SQLite persistence.
            batch_size: Maximum number of trades to buffer before triggering a batch write.
            flush_interval: Maximum seconds to wait before writing a partial batch.
            max_queue_size: Maximum in-memory queue capacity (0 for unbounded).
        """
        self.trade_store = trade_store
        self.batch_size = max(1, batch_size)
        self.flush_interval = max(0.001, flush_interval)
        self._queue: asyncio.Queue[Trade] = asyncio.Queue(maxsize=max_queue_size)
        self._task: asyncio.Task | None = None
        self._running: bool = False
        self._accepting: bool = True
        self._stopped: bool = False
        self._trades_written: int = 0

    @property
    def is_running(self) -> bool:
        """Check if background writer task is currently active."""
        return self._running and self._task is not None and not self._task.done()

    @property
    def queue_size(self) -> int:
        """Current number of pending trades in the memory queue."""
        return self._queue.qsize()

    @property
    def trades_written(self) -> int:
        """Total number of trades successfully persisted to TradeStore."""
        return self._trades_written

    def enqueue(self, trade: Trade) -> None:
        """
        Enqueue an executed trade for background persistence.

        Non-blocking: Immediately pushes to the in-memory queue and returns.

        Args:
            trade: Executed Trade model.

        Raises:
            RuntimeError: If the writer has stopped accepting trades.
        """
        if not self._accepting:
            raise RuntimeError("TradeWriter has stopped accepting new trades.")
        self._queue.put_nowait(trade)

    def add_trade(self, trade: Trade) -> None:
        """Compatibility alias for enqueue()."""
        self.enqueue(trade)

    def start(self) -> None:
        """Start the background persistence worker task."""
        if self._running and self._task is not None and not self._task.done():
            return
        self._running = True
        self._accepting = True
        self._task = asyncio.create_task(self._worker(), name="chronosmatch_trade_writer")

    async def _flush_batch(self, batch: list[Trade]) -> None:
        """Persist a collected batch to SQLite using asyncio.to_thread."""
        if not batch:
            return

        batch_to_write = list(batch)
        batch.clear()
        try:
            inserted = await asyncio.to_thread(self.trade_store.save_trades, batch_to_write)
            self._trades_written += inserted
        except Exception:
            logger.exception("Failed to persist trade batch of size %d", len(batch_to_write))
            raise
        finally:
            for _ in batch_to_write:
                self._queue.task_done()

    async def _worker(self) -> None:
        """Background loop collecting trades and flushing in batches."""
        batch: list[Trade] = []

        try:
            while self._running or not self._queue.empty():
                try:
                    trade = await asyncio.wait_for(self._queue.get(), timeout=self.flush_interval)
                    batch.append(trade)

                    if len(batch) >= self.batch_size:
                        await self._flush_batch(batch)
                except asyncio.TimeoutError:
                    # Flush partial batch on timeout
                    if batch:
                        await self._flush_batch(batch)
                except asyncio.CancelledError:
                    break

            # Flush any remaining items before exiting
            if batch:
                await self._flush_batch(batch)

        except Exception:
            logger.exception("Unexpected error in TradeWriter worker loop")
            raise
        finally:
            if batch:
                try:
                    await self._flush_batch(batch)
                except Exception:
                    logger.exception("Error flushing final batch in worker shutdown")

    async def flush(self) -> None:
        """Wait until all currently queued trades are processed and committed."""
        await self._queue.join()

    async def stop(self) -> None:
        """
        Stop accepting trades, drain the queue, and terminate the worker task.

        Ensures zero trade loss during graceful shutdown.
        """
        if self._stopped:
            return
        self._accepting = False
        # Drain all currently queued items
        await self._queue.join()
        self._running = False

        if self._task is not None:
            # Wake worker if it's waiting on timeout
            if not self._task.done():
                try:
                    await asyncio.wait_for(self._task, timeout=2.0)
                except (asyncio.TimeoutError, asyncio.CancelledError):
                    self._task.cancel()
                    try:
                        await self._task
                    except asyncio.CancelledError:
                        pass
            self._task = None

        self.trade_store.close()
        self._stopped = True

    async def __aenter__(self) -> TradeWriter:
        self.start()
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb) -> None:
        await self.stop()
