import sqlite3
import time
import inspect
import datetime
import threading
from core.wrappers import try_exc_regular, try_exc_async
from core.telegram import Telegram, TG_Groups
import asyncio

class Database:

    def __init__(self, coin: str):
        self.file_name = str(__file__).split('/')[-1].split('.')[0]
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
                              realized_pnl: float, balance: float, fees: float):
        """Insert a simulator deal for later comparison with real deals."""
        columns = 'timestamp, price, size, side, order_type, position_after, avg_entry_price, realized_pnl, balance, fees'
        values = f"{timestamp_ms}, {price}, {size}, '{side}', '{order_type}', {position_after}, {avg_entry_price}, {realized_pnl}, {balance}, {fees}"
        self.cursor.execute(f"INSERT INTO simulator_deals ({columns}) VALUES ({values})")
        self.conn.commit()
        
    @try_exc_regular
    def get_simulator_deals(self, limit: int = 100) -> list:
        """Get recent simulator deals for comparison."""
        self.cursor.execute(f"SELECT * FROM simulator_deals ORDER BY timestamp DESC LIMIT {limit}")
        return self.cursor.fetchall()

    @try_exc_async
    async def insert_deal(self, order_result, position, balance, target_price, ping, reason='Unknown'):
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
        table_name = 'buy_deals' if side == 'buy' else 'sell_deals'
        columns = 'timestamp, price, size, side, expect_price, order_id, profit, client_id, order_type'
        values = f"{timestamp}, {price}, {size}, '{side}', {target_price}, '{order_id}', {profit}, '{client_id}', '{order_type}'"
        self.cursor.execute(f"INSERT INTO {table_name} ({columns}) VALUES ({values})")
        # hedged, profit, hedged_size = self.update_hedged_deal(table_name, price, size, timestamp, position)
        self.conn.commit()
        if side == 'buy':
            slippage = round((price - target_price) / price, 6)
        else:
            slippage = round((target_price - price) / price, 6)
        total_deals = self.cursor.execute(f"SELECT COUNT(*) FROM buy_deals").fetchone()[0]
        total_deals += self.cursor.execute(f"SELECT COUNT(*) FROM sell_deals").fetchone()[0]
        if order_type == 'limit':
            if profit != 0:
                reason = 'limit closing' 
            elif profit == 0:
                reason = 'limit order'
        size_usdt = round(size * price, 2)
        pos = position['amount'] + size if side == 'buy' else position['amount'] - size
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
            'profit, usdt': round(profit * size_usdt, 2),
            'position': pos,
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
                        'order_type TEXT'   # 8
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
                           'fees REAL'                # 9 - fees paid
                           ]
        self.create_table("simulator_deals", ", ".join(sim_deal_columns))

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
    
if __name__ == "__main__":
    database = Database('BTC')
    print(database.get_total_orders_value_usdt())
    print(database.get_average_slippage())
    print(database.get_average_slippage(weighted=False))