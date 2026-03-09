import sqlite3
import time
import inspect
import datetime
import threading
import json
from core.wrappers import try_exc_regular, try_exc_async
from core.telegram import Telegram, TG_Groups
import asyncio

class Database:

    def __init__(self, coin: str):
        self.file_name = str(__file__).split('/')[-1].split('.')[0]
        self.coin = coin
        self.db_path = f'orders_{coin}.db'
        # Use thread-local storage for SQLite connections (SQLite is not thread-safe)
        self._local = threading.local()
        self.telegram = Telegram()
        # Initialize connection in the main thread
        self._get_connection()
        self.create_main_tables()
   
    def _get_connection(self):
        """Get thread-local SQLite connection."""
        if not hasattr(self._local, 'conn'):
            # Each thread gets its own connection (SQLite connections are not thread-safe)
            self._local.conn = sqlite3.connect(self.db_path)
            self._local.cursor = self._local.conn.cursor()
        return self._local.conn
   
    @property
    def conn(self):
        """Thread-safe connection property."""
        return self._get_connection()
  
    @property
    def cursor(self):
        """Thread-safe cursor property."""
        if not hasattr(self._local, 'cursor'):
            self._get_connection()
        return self._local.cursor

    def print(self, *args, **kwargs):
        caller_frame = inspect.currentframe().f_back
        line_number = inspect.getframeinfo(caller_frame).lineno
        print(str(datetime.datetime.now()).split('2025-')[1][:-2], self.file_name, line_number, *args, **kwargs)

    @try_exc_regular
    def create_table(self, table_name, columns):
        self.cursor.execute(f"CREATE TABLE IF NOT EXISTS {table_name} ({columns})")
        self.conn.commit()

    @try_exc_regular
    def get_real_entry_price(self, position, timestamp):
        pos_timestamp = position['timestamp']
        pos_entry_price = position['entry_price']
        pos_last_entry_price = position['last_entry_price']
        if pos_timestamp - 30 > timestamp:
            return pos_last_entry_price
        else:
            return pos_entry_price

    @try_exc_regular
    def get_profit(self, price, entry_price, position, side):
        if entry_price == 0:
            return 0
        if side == 'buy':
            if position and position['side'] == 'SHORT':
                profit = (entry_price - price) / price
            else:
                profit = 0
        elif side == 'sell':
            if position and position['side'] == 'LONG':
                profit = (price - entry_price) / entry_price
            else:
                profit = 0
        return profit

    @try_exc_regular
    def insert_simulator_deal(self, timestamp_ms: int, price: float, size: float, side: str,
                              order_type: str, position_after: float, avg_entry_price: float,
                              realized_pnl: float, balance: float, fees: float,
                              diagnostics: dict = None):
        """Insert a simulator deal for later comparison with real deals."""
        if self._has_diag_col('simulator_deals') and diagnostics:
            diag_json = json.dumps(diagnostics)
            self.cursor.execute(
                "INSERT INTO simulator_deals (timestamp, price, size, side, order_type, position_after, avg_entry_price, realized_pnl, balance, fees, diagnostics) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (timestamp_ms, price, size, side, order_type, position_after, avg_entry_price,
                 realized_pnl, balance, fees, diag_json)
            )
        else:
            self.cursor.execute(
                "INSERT INTO simulator_deals (timestamp, price, size, side, order_type, position_after, avg_entry_price, realized_pnl, balance, fees) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (timestamp_ms, price, size, side, order_type, position_after, avg_entry_price,
                 realized_pnl, balance, fees)
            )
        self.conn.commit()

    @try_exc_regular
    def get_simulator_deals(self, limit: int = 100) -> list:
        """Get recent simulator deals for comparison."""
        self.cursor.execute(f"SELECT * FROM simulator_deals ORDER BY timestamp DESC LIMIT {limit}")
        return self.cursor.fetchall()

    @try_exc_async
    async def insert_deal(self, order_result, position, balance, target_price, ping, reason='Unknown', diagnostics: dict = None):
        timestamp = int(time.time() * 1000)
        side = order_result['side']
        price = order_result['factual_price']
        size = order_result['factual_amount_coin']
        order_id = order_result['order_id']
        client_id = order_result['client_id']
        order_type = order_result['order_type']
        factual_fee = order_result['factual_fee']
        entry_price = self.get_real_entry_price(position, timestamp)
        profit = self.get_profit(price, entry_price, position, side)
        if order_type == 'limit' and reason == 'Unknown':
            if profit != 0:
                reason = 'limit closing'
            elif profit == 0:
                reason = 'limit order'
        table_name = 'buy_deals' if side == 'buy' else 'sell_deals'
        if self._has_diag_col(table_name) and diagnostics:
            diag_json = json.dumps(diagnostics)
            self.cursor.execute(
                f"INSERT INTO {table_name} (timestamp, price, size, side, expect_price, order_id, profit, client_id, order_type, reason, balance, position_after, avg_entry_price, diagnostics) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (timestamp, price, size, side, target_price, order_id, profit, client_id,
                 order_type, reason, balance, position['amount'], entry_price, diag_json)
            )
        else:
            self.cursor.execute(
                f"INSERT INTO {table_name} (timestamp, price, size, side, expect_price, order_id, profit, client_id, order_type, reason, balance, position_after, avg_entry_price) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (timestamp, price, size, side, target_price, order_id, profit, client_id,
                 order_type, reason, balance, position['amount'], entry_price)
            )
        # hedged, profit, hedged_size = self.update_hedged_deal(table_name, price, size, timestamp, position)
        self.conn.commit()
        if side == 'buy':
            slippage = round((price - target_price) / price, 6)
        else:
            slippage = round((target_price - price) / price, 6)
        total_deals = self.cursor.execute(f"SELECT COUNT(*) FROM buy_deals").fetchone()[0]
        total_deals += self.cursor.execute(f"SELECT COUNT(*) FROM sell_deals").fetchone()[0]
        size_usdt = round(size * price, 2)
        profit_usdt = round(profit * size_usdt, 2)
        deal = {
            'order_type': order_type,
            'deal_number': total_deals,
            'timestamp': timestamp,
            'ping seconds': ping,
            'price': price,
            'target_price': target_price,
            'slippage': slippage,
            'size, coin': size,
            'size, usdt': size_usdt,
            'side': side,
            'order_id': order_id,
            'profit, relative': profit,
            'profit, usdt': profit_usdt,
            'position': position['amount'],
            'pos_entry_price': entry_price,
            'balance': balance,
            'fee rate': factual_fee,
            'fee, usdt': round(factual_fee * size_usdt, 2),
            'client_id': client_id,
            'reason': reason
        }
        await self.telegram.send_deal(deal)

    # @try_exc_regular
    # def update_hedged_deal(self, table_name, price, size, timestamp, position):
    #     table_name_find = 'buy_deals' if table_name == 'sell_deals' else 'sell_deals'
    #     self.cursor.execute(f"SELECT * FROM {table_name} ORDER BY timestamp DESC")
    #     deals = self.cursor.fetchall()
    #     rest_size = 0
    #     profit = 0
    #     size_to_compare = size
    #     for deal in deals:
    #         if deal[6] == False:
    #             if table_name == 'buy_deals':
    #                 if position and position['side'] == 'SHORT':
    #                     profit = (position['entry_price'] - deal[1]) / deal[1]
    #                 else:
    #                     profit = 0
    #             elif table_name == 'sell_deals':
    #                 if position and position['side'] == 'LONG':
    #                     profit = (deal[1] - position['entry_price']) / position['entry_price']
    #                 else:
    #                     profit = 0
    #             last_hedged_size = deal[8] if deal[8] else 0
    #             if rest_size:
    #                 size_to_compare = rest_size
    #             if size_to_compare + last_hedged_size == deal[2]:                        
    #                 self.cursor.execute(f"UPDATE {table_name} SET hedged = {True}, profit = {profit}, hedged_size = {size} WHERE timestamp = {timestamp}")
    #                 self.cursor.execute(f"UPDATE {table_name_find} SET hedged = {True}, profit = {profit}, hedged_size = {deal[2]} WHERE timestamp = {deal[0]}")
    #                 return True, profit, size
    #             elif size_to_compare + last_hedged_size < deal[2]:
    #                 self.cursor.execute(f"UPDATE {table_name} SET hedged = {True}, profit = {profit}, hedged_size = {size} WHERE timestamp = {timestamp}")
    #                 self.cursor.execute(f"UPDATE {table_name_find} SET profit = {profit}, hedged_size = {last_hedged_size + size} WHERE timestamp = {deal[0]}")
    #                 return True, profit, size
    #             elif size_to_compare + last_hedged_size > deal[2]:
    #                 rest_size = size - (deal[2] + last_hedged_size)
    #                 self.cursor.execute(f"UPDATE {table_name_find} SET hedged = {True}, profit = {profit}, hedged_size = {deal[2]} WHERE timestamp = {deal[0]}")
    #                 continue
    #     return False, profit, size - rest_size

    @try_exc_regular
    def close(self):
        """Close all thread-local connections."""
        if hasattr(self._local, 'conn'):
            self._local.conn.close()
            delattr(self._local, 'conn')
            if hasattr(self._local, 'cursor'):
                delattr(self._local, 'cursor')

    @try_exc_regular
    def get_last_deal(self):
        self.cursor.execute("SELECT * FROM buy_deals ORDER BY timestamp DESC LIMIT 1")
        last_buy_deal = self.cursor.fetchone()
        self.cursor.execute("SELECT * FROM sell_deals ORDER BY timestamp DESC LIMIT 1")
        last_sell_deal = self.cursor.fetchone()
        if last_buy_deal and last_sell_deal:
            # comparing buy and sell deal by timestamp and choosing newer one
            if last_buy_deal[0] > last_sell_deal[0]:
                # DEBUGGING
                if last_buy_deal[1] > last_sell_deal[1]:
                    print("DEBUGGING: buy deal price is greater than sell deal price")
                    print(last_buy_deal)
                    print(last_sell_deal)
                return last_buy_deal
            else:
                # DEBUGGING
                if last_sell_deal[1] < last_buy_deal[1]:
                    print("DEBUGGING: sell deal price is smaller than buy deal price")
                    print(last_sell_deal)
                    print(last_buy_deal)
                return last_sell_deal
        elif last_buy_deal:
            return last_buy_deal
        elif last_sell_deal:
            return last_sell_deal
        else:
            return None

    @try_exc_regular
    def create_main_tables(self):
        deal_columns = ['timestamp INTEGER', # 0
                        'price REAL',        # 1
                        'size REAL',         # 2
                        'side TEXT',         # 3
                        'expect_price REAL', # 4
                        'order_id TEXT',     # 5
                        'profit REAL',       # 6
                        'client_id TEXT',    # 7
                        'order_type TEXT',   # 8
                        'reason TEXT',       # 9 - reason for the deal
                        'balance REAL',      # 10
                        'position_after REAL', # 11
                        'avg_entry_price REAL', # 12
                        'diagnostics TEXT'   # 13 - JSON blob with prediction/params/indicators
                        ]
                        # 'market TEXT']     # 7
        self.create_table("buy_deals", ", ".join(deal_columns))
        self.create_table("sell_deals", ", ".join(deal_columns))

        # Simulator deals table for comparing with real deals
        sim_deal_columns = ['timestamp INTEGER',      # 0 - execution timestamp in ms
                           'price REAL',              # 1 - execution price
                           'size REAL',               # 2 - size in coin
                           'side TEXT',               # 3 - 'buy' or 'sell'
                           'order_type TEXT',         # 4 - order subtype (limit, trigger_limit, etc.)
                           'position_after REAL',     # 5 - position size after execution
                           'avg_entry_price REAL',    # 6 - average entry price after execution
                           'realized_pnl REAL',       # 7 - realized PnL from this order
                           'balance REAL',            # 8 - balance after execution
                           'fees REAL',              # 9 - fees paid
                           'diagnostics TEXT'         # 10 - JSON blob with prediction/params/indicators
                           ]
        self.create_table("simulator_deals", ", ".join(sim_deal_columns))

        snapshot_columns = [
            'timestamp INTEGER',
            'source TEXT',
            'current_price REAL',
            'position REAL',
            'balance REAL',
            'first_ask_price REAL',
            'first_bid_price REAL',
            # trading parameters
            'bid_spread REAL',
            'ask_spread REAL',
            'profit_spread REAL',
            'base_size REAL',
            'max_position REAL',
            'web_depth INTEGER',
            'tp_trend_strength REAL',
            # market indicators
            'bb_upper REAL',
            'bb_lower REAL',
            'bb_middle REAL',
            'bb_position REAL',
            # prediction
            'pred_timestamp TEXT',
            'pred_current_price REAL',
            'volatility_score_short REAL',
            'volatility_score_medium REAL',
            'volatility_score_long REAL',
            'volatility_score_global REAL',
            'trend_strength_short REAL',
            'trend_strength_medium REAL',
            'trend_strength_long REAL',
            'trend_strength_global REAL',
            'atr_short REAL',
            'atr_medium REAL',
            'atr_long REAL',
            'atr_global REAL',
            'resistance_short REAL',
            'resistance_medium REAL',
            'resistance_long REAL',
            'resistance_global REAL',
            'support_short REAL',
            'support_medium REAL',
            'support_long REAL',
            'support_global REAL',
            'bb_upper_short REAL',
            'bb_upper_medium REAL',
            'bb_upper_long REAL',
            'bb_upper_global REAL',
            'bb_lower_short REAL',
            'bb_lower_medium REAL',
            'bb_lower_long REAL',
            'bb_lower_global REAL',
        ]
        self.create_table("candle_snapshots", ", ".join(snapshot_columns))
        self._migrate_diagnostics_column()

    @try_exc_regular
    def _migrate_diagnostics_column(self):
        """Add diagnostics column to existing tables using a SEPARATE connection
        so a failure can never poison the main connection."""
        self._diag_col_cache = {}
        try:
            mig_conn = sqlite3.connect(self.db_path)
            mig_cur = mig_conn.cursor()
            for table in ('buy_deals', 'sell_deals', 'simulator_deals'):
                try:
                    existing = [row[1] for row in mig_cur.execute(f"PRAGMA table_info({table})").fetchall()]
                    if 'diagnostics' not in existing:
                        mig_cur.execute(f"ALTER TABLE {table} ADD COLUMN diagnostics TEXT")
                        mig_conn.commit()
                        self._diag_col_cache[table] = True
                    else:
                        self._diag_col_cache[table] = True
                except Exception:
                    self._diag_col_cache[table] = False
                    try:
                        mig_conn.rollback()
                    except Exception:
                        pass
            mig_conn.close()
        except Exception:
            pass

    def _has_diag_col(self, table: str) -> bool:
        """Check if a table has the diagnostics column (cached)."""
        if not hasattr(self, '_diag_col_cache'):
            self._diag_col_cache = {}
        if table not in self._diag_col_cache:
            try:
                existing = [row[1] for row in self.cursor.execute(f"PRAGMA table_info({table})").fetchall()]
                self._diag_col_cache[table] = 'diagnostics' in existing
            except Exception:
                self._diag_col_cache[table] = False
        return self._diag_col_cache[table]

    @try_exc_regular
    def insert_candle_snapshot(self, timestamp_ms: int, source: str,
                               current_price: float, position: float, balance: float,
                               first_ask_price: float, first_bid_price: float,
                               trading_params: dict, market_indicators: dict,
                               prediction):
        """Insert a per-candle snapshot of prediction + trading parameters + prices."""
        tp = trading_params or {}
        mi = market_indicators or {}
        pred = prediction
        cols = (
            'timestamp, source, current_price, position, balance, '
            'first_ask_price, first_bid_price, '
            'bid_spread, ask_spread, profit_spread, base_size, max_position, web_depth, tp_trend_strength, '
            'bb_upper, bb_lower, bb_middle, bb_position, '
            'pred_timestamp, pred_current_price, '
            'volatility_score_short, volatility_score_medium, volatility_score_long, volatility_score_global, '
            'trend_strength_short, trend_strength_medium, trend_strength_long, trend_strength_global, '
            'atr_short, atr_medium, atr_long, atr_global, '
            'resistance_short, resistance_medium, resistance_long, resistance_global, '
            'support_short, support_medium, support_long, support_global, '
            'bb_upper_short, bb_upper_medium, bb_upper_long, bb_upper_global, '
            'bb_lower_short, bb_lower_medium, bb_lower_long, bb_lower_global'
        )
        vals = (
            timestamp_ms, source, current_price, position, balance,
            first_ask_price, first_bid_price,
            tp.get('bid_spread'), tp.get('ask_spread'), tp.get('profit_spread'),
            tp.get('base_size'), tp.get('max_position'), tp.get('web_depth'), tp.get('trend_strength'),
            mi.get('bb_upper'), mi.get('bb_lower'), mi.get('bb_middle'), mi.get('bb_position'),
            str(pred.timestamp) if pred and pred.timestamp else None,
            pred.current_price if pred else None,
            pred.volatility_score_short if pred else None,
            pred.volatility_score_medium if pred else None,
            pred.volatility_score_long if pred else None,
            pred.volatility_score_global if pred else None,
            pred.trend_strength_short if pred else None,
            pred.trend_strength_medium if pred else None,
            pred.trend_strength_long if pred else None,
            pred.trend_strength_global if pred else None,
            pred.atr_short if pred else None,
            pred.atr_medium if pred else None,
            pred.atr_long if pred else None,
            pred.atr_global if pred else None,
            pred.resistance_short if pred else None,
            pred.resistance_medium if pred else None,
            pred.resistance_long if pred else None,
            pred.resistance_global if pred else None,
            pred.support_short if pred else None,
            pred.support_medium if pred else None,
            pred.support_long if pred else None,
            pred.support_global if pred else None,
            pred.bb_upper_short if pred else None,
            pred.bb_upper_medium if pred else None,
            pred.bb_upper_long if pred else None,
            pred.bb_upper_global if pred else None,
            pred.bb_lower_short if pred else None,
            pred.bb_lower_medium if pred else None,
            pred.bb_lower_long if pred else None,
            pred.bb_lower_global if pred else None,
        )
        placeholders = ', '.join(['?'] * len(vals))
        self.cursor.execute(f"INSERT INTO candle_snapshots ({cols}) VALUES ({placeholders})", vals)
        self.conn.commit()

    @try_exc_regular
    def get_total_orders_value_usdt(self):
        query = (
            """
            SELECT COALESCE(SUM(val), 0) AS total_usdt
            FROM (
                SELECT price * size AS val FROM buy_deals
                UNION ALL
                SELECT price * size AS val FROM sell_deals
            );
            """
        )
        row = self.cursor.execute(query).fetchone()
        return float(row[0]) if row and row[0] is not None else 0.0
   
    @try_exc_regular
    def get_average_slippage(self, weighted: bool = True) -> float:
        """Compute average price slippage across all deals.
        
        Definition (per deal):
        - buy:  (price - expect_price) / price
        - sell: (expect_price - price) / price
        
        If weighted is True, weight by notional (price * size).
        """
        base_union = (
            """
            SELECT (price - expect_price) / price AS slippage,
                   (price * size) AS notional
            FROM buy_deals
            WHERE price > 0 AND size > 0 AND expect_price > 0
            UNION ALL
            SELECT (expect_price - price) / price AS slippage,
                   (price * size) AS notional
            FROM sell_deals
            WHERE price > 0 AND size > 0 AND expect_price > 0
            """
        )
        if weighted:
            query = (
                f"""
                SELECT COALESCE(SUM(slippage * notional) / NULLIF(SUM(notional), 0), 0)
                FROM ({base_union}) AS all_deals
                """
            )
        else:
            query = (
                f"""
                SELECT COALESCE(AVG(slippage), 0)
                FROM ({base_union}) AS all_deals
                """
            )
        row = self.cursor.execute(query).fetchone()
        return float(row[0]) if row and row[0] is not None else 0.0

    @try_exc_regular
    def get_report(self, period='day', fee_maker=0.0002, fee_taker=0.0005):
        """Build daily report string for REAL vs SIMULATOR (deal counts, volume, PnL, buy/sell breakdown).
        If date is None, uses the last 24 hours from now (UTC). Otherwise date can be datetime.date or datetime.datetime for that calendar day.
        """
        end_dt = datetime.datetime.utcnow()
        if period == 'day':
            # Last 24 hours from now (UTC)
            start_dt = end_dt - datetime.timedelta(hours=24)
            start_ts = int(start_dt.timestamp() * 1000)
            end_ts = int(end_dt.timestamp() * 1000)
        else:
            start_dt = end_dt - datetime.timedelta(days=30)
            start_ts = int(start_dt.timestamp() * 1000)
            end_ts = int(end_dt.timestamp() * 1000)

        def _row0(q):
            r = self.cursor.execute(q).fetchone()
            return float(r[0]) if r and r[0] is not None else 0.0

        def _realized_pnl_from_deals(deals):
            """Compute realized USD PnL by replaying deals in time order. deals = [(timestamp, side, price, size), ...]."""
            position = 0.0
            entry = 0.0
            pnl = 0.0
            for row in deals:
                _ts, side, price, size = row[0], row[1], float(row[2]), float(row[3])
                if side == 'buy':
                    if position >= 0:
                        position += size
                        entry = (entry * (position - size) + price * size) / position if position else price
                    else:
                        close_size = min(size, -position)
                        pnl += (entry - price) * close_size
                        position += size
                        if position >= 0:
                            entry = price
                else:  # sell
                    if position <= 0:
                        prev_abs = abs(position)
                        position -= size
                        new_abs = abs(position)
                        entry = (entry * prev_abs + price * size) / new_abs if new_abs else price
                    else:
                        close_size = min(size, position)
                        pnl += (price - entry) * close_size
                        position -= size
                        if position <= 0:
                            entry = price
            return pnl

        # Real: fetch ALL rows in period (each row = one fill, possibly partial); replay and fees use all rows
        self.cursor.execute(
            "SELECT timestamp, 'buy', price, size, order_type FROM buy_deals WHERE timestamp >= ? AND timestamp < ? "
            "UNION ALL SELECT timestamp, 'sell', price, size, order_type FROM sell_deals WHERE timestamp >= ? AND timestamp < ? "
            "ORDER BY 1",
            (start_ts, end_ts, start_ts, end_ts),
        )
        real_deals = self.cursor.fetchall()
        real_deals_replay = [(r[0], r[1], r[2], r[3]) for r in real_deals]
        # Fees: sum over every fill (partial fills included)
        real_fees = sum(
            float(r[2]) * float(r[3]) * (fee_maker if (r[4] or '').lower() == 'limit' else fee_taker)
            for r in real_deals
        )
        # Count = unique order_id only. Volume = sum(price*size) over ALL rows (partial fills included)
        self.cursor.execute(
            "SELECT COUNT(DISTINCT order_id), COALESCE(SUM(price * size), 0) FROM buy_deals WHERE timestamp >= ? AND timestamp < ?",
            (start_ts, end_ts),
        )
        r_buy = self.cursor.fetchone()
        self.cursor.execute(
            "SELECT COUNT(DISTINCT order_id), COALESCE(SUM(price * size), 0) FROM sell_deals WHERE timestamp >= ? AND timestamp < ?",
            (start_ts, end_ts),
        )
        r_sell = self.cursor.fetchone()
        real_count = (r_buy[0] or 0) + (r_sell[0] or 0)   # unique orders
        real_volume = (r_buy[1] or 0) + (r_sell[1] or 0)   # all volume (all fills)
        real_pnl = _realized_pnl_from_deals(real_deals_replay) - real_fees

        # Simulator: fetch deals, replay to get PnL, then subtract total fees (stored per deal)
        self.cursor.execute(
            "SELECT timestamp, side, price, size FROM simulator_deals WHERE timestamp >= ? AND timestamp < ? ORDER BY timestamp",
            (start_ts, end_ts),
        )
        sim_deals = self.cursor.fetchall()
        self.cursor.execute(
            "SELECT COUNT(*), COALESCE(SUM(price * size), 0), COALESCE(SUM(fees), 0) FROM simulator_deals WHERE timestamp >= ? AND timestamp < ?",
            (start_ts, end_ts),
        )
        sim = self.cursor.fetchone()
        sim_count = sim[0] or 0
        sim_volume = sim[1] or 0
        sim_total_fees = sim[2] or 0
        sim_pnl = _realized_pnl_from_deals(sim_deals) - sim_total_fees

        # Buy deals: real — n = unique order_id, vol/size/avg = all rows (partial fills included)
        buy_real_n = r_buy[0] or 0
        buy_real_vol = r_buy[1] or 0
        buy_real_size = _row0("SELECT COALESCE(SUM(size), 0) FROM buy_deals WHERE timestamp >= %d AND timestamp < %d" % (start_ts, end_ts))
        buy_real_avg_px = (buy_real_vol / buy_real_size) if buy_real_size else 0

        self.cursor.execute(
            "SELECT COUNT(*), COALESCE(SUM(price * size), 0), COALESCE(SUM(size), 0) FROM simulator_deals WHERE timestamp >= ? AND timestamp < ? AND side = 'buy'",
            (start_ts, end_ts),
        )
        row = self.cursor.fetchone()
        buy_sim_n = row[0] or 0
        buy_sim_vol = float(row[1]) if row and row[1] is not None else 0.0
        buy_sim_size = float(row[2]) if row and row[2] is not None else 0.0
        buy_sim_avg_px = (buy_sim_vol / buy_sim_size) if buy_sim_size else 0

        # Sell deals: real — n = unique order_id, vol/size/avg = all rows (partial fills included)
        sell_real_n = r_sell[0] or 0
        sell_real_vol = r_sell[1] or 0
        sell_real_size = _row0("SELECT COALESCE(SUM(size), 0) FROM sell_deals WHERE timestamp >= %d AND timestamp < %d" % (start_ts, end_ts))
        sell_real_avg_px = (sell_real_vol / sell_real_size) if sell_real_size else 0

        self.cursor.execute(
            "SELECT COUNT(*), COALESCE(SUM(price * size), 0), COALESCE(SUM(size), 0) FROM simulator_deals WHERE timestamp >= ? AND timestamp < ? AND side = 'sell'",
            (start_ts, end_ts),
        )
        row = self.cursor.fetchone()
        sell_sim_n = row[0] or 0
        sell_sim_vol = float(row[1]) if row and row[1] is not None else 0.0
        sell_sim_size = float(row[2]) if row and row[2] is not None else 0.0
        sell_sim_avg_px = (sell_sim_vol / sell_sim_size) if sell_sim_size else 0

        # SL/TP stats — real deals (reason column, deduplicate by order_id)
        # Includes 'Stop loss reached' (manual) and 'Sim stop_loss' (simulator-triggered sync)
        self.cursor.execute(
            "SELECT COUNT(DISTINCT order_id), COALESCE(SUM(price * size), 0) FROM buy_deals WHERE timestamp >= ? AND timestamp < ? AND reason IN ('Stop loss reached', 'Sim stop_loss')",
            (start_ts, end_ts),
        )
        sl_buy = self.cursor.fetchone()
        self.cursor.execute(
            "SELECT COUNT(DISTINCT order_id), COALESCE(SUM(price * size), 0) FROM sell_deals WHERE timestamp >= ? AND timestamp < ? AND reason IN ('Stop loss reached', 'Sim stop_loss')",
            (start_ts, end_ts),
        )
        sl_sell = self.cursor.fetchone()
        sl_real_n = (sl_buy[0] or 0) + (sl_sell[0] or 0)
        sl_real_vol = (sl_buy[1] or 0) + (sl_sell[1] or 0)

        # Includes 'take_profit' (TP order fill) and 'Sim take_profit' (simulator-triggered sync)
        self.cursor.execute(
            "SELECT COUNT(DISTINCT order_id), COALESCE(SUM(price * size), 0) FROM buy_deals WHERE timestamp >= ? AND timestamp < ? AND reason IN ('take_profit', 'Sim take_profit')",
            (start_ts, end_ts),
        )
        tp_buy = self.cursor.fetchone()
        self.cursor.execute(
            "SELECT COUNT(DISTINCT order_id), COALESCE(SUM(price * size), 0) FROM sell_deals WHERE timestamp >= ? AND timestamp < ? AND reason IN ('take_profit', 'Sim take_profit')",
            (start_ts, end_ts),
        )
        tp_sell = self.cursor.fetchone()
        tp_real_n = (tp_buy[0] or 0) + (tp_sell[0] or 0)
        tp_real_vol = (tp_buy[1] or 0) + (tp_sell[1] or 0)

        # SL/TP stats — simulator deals (order_type column)
        self.cursor.execute(
            "SELECT COUNT(*), COALESCE(SUM(price * size), 0), COALESCE(SUM(realized_pnl), 0) FROM simulator_deals WHERE timestamp >= ? AND timestamp < ? AND order_type = 'stop_loss'",
            (start_ts, end_ts),
        )
        sl_sim = self.cursor.fetchone()
        sl_sim_n = sl_sim[0] or 0
        sl_sim_vol = sl_sim[1] or 0

        self.cursor.execute(
            "SELECT COUNT(*), COALESCE(SUM(price * size), 0), COALESCE(SUM(realized_pnl), 0) FROM simulator_deals WHERE timestamp >= ? AND timestamp < ? AND order_type = 'take_profit'",
            (start_ts, end_ts),
        )
        tp_sim = self.cursor.fetchone()
        tp_sim_n = tp_sim[0] or 0
        tp_sim_vol = tp_sim[1] or 0

        # Timeout stats — real deals
        self.cursor.execute(
            "SELECT COUNT(DISTINCT order_id), COALESCE(SUM(price * size), 0) FROM buy_deals WHERE timestamp >= ? AND timestamp < ? AND reason LIKE 'Position timeout%'",
            (start_ts, end_ts),
        )
        to_buy = self.cursor.fetchone()
        self.cursor.execute(
            "SELECT COUNT(DISTINCT order_id), COALESCE(SUM(price * size), 0) FROM sell_deals WHERE timestamp >= ? AND timestamp < ? AND reason LIKE 'Position timeout%'",
            (start_ts, end_ts),
        )
        to_sell = self.cursor.fetchone()
        to_real_n = (to_buy[0] or 0) + (to_sell[0] or 0)

        # Timeout stats — simulator deals
        self.cursor.execute(
            "SELECT COUNT(*) FROM simulator_deals WHERE timestamp >= ? AND timestamp < ? AND order_type = 'timeout_close'",
            (start_ts, end_ts),
        )
        to_sim_n = self.cursor.fetchone()[0] or 0

        lines = [
            "num deals real %s" % real_count,
            "num deals simulator %s" % sim_count,
            "volume real, usdt %.2f" % real_volume,
            "volume simulator, usdt %.2f" % sim_volume,
            "total pnl real, usdt %.2f" % real_pnl,
            "total pnl simulator, usdt %.2f" % sim_pnl,
            "",
            "BUY deals:",
            "number real %s" % buy_real_n,
            "number simulator %s" % buy_sim_n,
            "volume real, usdt %.2f" % buy_real_vol,
            "volume simulator, usdt %.2f" % buy_sim_vol,
            "avg px real %.4f" % buy_real_avg_px,
            "avg px simulator %.4f" % buy_sim_avg_px,
            "",
            "SELL deals:",
            "number real %s" % sell_real_n,
            "number simulator %s" % sell_sim_n,
            "volume real, usdt %.2f" % sell_real_vol,
            "volume simulator, usdt %.2f" % sell_sim_vol,
            "avg px real %.4f" % sell_real_avg_px,
            "avg px simulator %.4f" % sell_sim_avg_px,
            "",
            "SL/TP/Timeout:",
            "stop loss real %s | sim %s" % (sl_real_n, sl_sim_n),
            "take profit real %s | sim %s" % (tp_real_n, tp_sim_n),
            "timeout real %s | sim %s" % (to_real_n, to_sim_n),
            "SL volume real %.2f | sim %.2f" % (sl_real_vol, sl_sim_vol),
            "TP volume real %.2f | sim %.2f" % (tp_real_vol, tp_sim_vol),
        ]
        return "\n".join(lines)

    @try_exc_regular
    def send_daily_report_to_telegram(self, fee_maker, fee_taker, date=None):
        """Build daily report and send it to Telegram (MainGroup). Called on bot initialization."""
        daily_report = self.get_report(period='day', fee_maker=fee_maker, fee_taker=fee_taker)
        monthly_report = self.get_report(period='month', fee_maker=fee_maker, fee_taker=fee_taker)
        title = f"Daily report {self.coin}"
        title += " " + datetime.datetime.utcnow().date().isoformat()
        message = title + "\n\nLAST 24 HOURS:\n" + daily_report + "\n\n30 DAYS:\n" + monthly_report
        self.telegram.send_message(message, TG_Groups.Reports)

if __name__ == "__main__":
    database = Database('BTC')
    print(database.get_total_orders_value_usdt())
    print(database.get_average_slippage())
    print(database.get_average_slippage(weighted=False))