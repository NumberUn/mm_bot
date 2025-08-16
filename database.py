import sqlite3
import time
import inspect
import datetime
from core.wrappers import try_exc_regular, try_exc_async
from core.telegram import Telegram, TG_Groups

class Database:

    def __init__(self):
        self.file_name = str(__file__).split('/')[-1].split('.')[0]
        self.conn = sqlite3.connect('orders.db')
        self.cursor = self.conn.cursor()
        self.create_main_tables()
        self.telegram = Telegram()

    def print(self, *args, **kwargs):
        caller_frame = inspect.currentframe().f_back
        line_number = inspect.getframeinfo(caller_frame).lineno
        print(str(datetime.datetime.now()).split('2025-')[1][:-2], self.file_name, line_number, *args, **kwargs)

    @try_exc_regular
    def create_table(self, table_name, columns):
        self.cursor.execute(f"CREATE TABLE IF NOT EXISTS {table_name} ({columns})")
        self.conn.commit()

    @try_exc_async
    async def insert_deal(self, side, price, size, exchange, order_id, client_id, position, balance):
        timestamp = int(time.time() * 1000)
        table_name = 'buy_deals' if side == 'buy' else 'sell_deals'
        columns = 'timestamp, price, size, side, exchange, order_id, hedged, hedged_size, client_id'
        values = f"{timestamp}, {price}, {size}, '{side}', '{exchange}', '{order_id}', {False}, {0}, '{client_id}'"
        self.cursor.execute(f"INSERT INTO {table_name} ({columns}) VALUES ({values})")
        hedged, profit, hedged_size = self.update_hedged_deal(table_name, price, size, timestamp, position)
        self.conn.commit()
        total_deals = self.cursor.execute(f"SELECT COUNT(*) FROM buy_deals").fetchone()[0]
        total_deals += self.cursor.execute(f"SELECT COUNT(*) FROM sell_deals").fetchone()[0]
        if position:
            if side == 'buy':
                position_amount = position['amount'] + size
            else:
                position_amount = position['amount'] - size
        else:
            position_amount = 0
        deal = {
            'deal_number': total_deals,
            'timestamp': timestamp,
            'price': price,
            'size': size,
            'side': side,
            'exchange': exchange,
            'order_id': order_id,
            'profit': profit,
            'position': position_amount,
            'pos_entry_price': position['entry_price'] if position else 0,
            'balance': balance,
            'client_id': client_id
        }
        await self.telegram.send_deal(deal)


    @try_exc_regular
    def update_hedged_deal(self, table_name, price, size, timestamp, position):
        table_name_find = 'buy_deals' if table_name == 'sell_deals' else 'sell_deals'
        self.cursor.execute(f"SELECT * FROM {table_name} ORDER BY timestamp DESC")
        deals = self.cursor.fetchall()
        rest_size = 0
        profit = 0
        size_to_compare = size
        for deal in deals:
            if deal[6] == False:
                if table_name == 'buy_deals':
                    if position and position['side'] == 'SHORT':
                        profit = (position['entry_price'] - deal[1]) / deal[1]
                    else:
                        profit = 0
                elif table_name == 'sell_deals':
                    if position and position['side'] == 'LONG':
                        profit = (deal[1] - position['entry_price']) / position['entry_price']
                    else:
                        profit = 0
                last_hedged_size = deal[8] if deal[8] else 0
                if rest_size:
                    size_to_compare = rest_size
                if size_to_compare + last_hedged_size == deal[2]:                        
                    self.cursor.execute(f"UPDATE {table_name} SET hedged = {True}, profit = {profit}, hedged_size = {size} WHERE timestamp = {timestamp}")
                    self.cursor.execute(f"UPDATE {table_name_find} SET hedged = {True}, profit = {profit}, hedged_size = {deal[2]} WHERE timestamp = {deal[0]}")
                    return True, profit, size
                elif size_to_compare + last_hedged_size < deal[2]:
                    self.cursor.execute(f"UPDATE {table_name} SET hedged = {True}, profit = {profit}, hedged_size = {size} WHERE timestamp = {timestamp}")
                    self.cursor.execute(f"UPDATE {table_name_find} SET profit = {profit}, hedged_size = {last_hedged_size + size} WHERE timestamp = {deal[0]}")
                    return True, profit, size
                elif size_to_compare + last_hedged_size > deal[2]:
                    rest_size = size - (deal[2] + last_hedged_size)
                    self.cursor.execute(f"UPDATE {table_name_find} SET hedged = {True}, profit = {profit}, hedged_size = {deal[2]} WHERE timestamp = {deal[0]}")
                    continue
        return False, profit, size - rest_size

    @try_exc_regular
    def close(self):
        self.conn.close()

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
                        'exchange TEXT',     # 4
                        'order_id TEXT',     # 5
                        'hedged BOOLEAN',    # 6
                        'profit REAL',       # 7
                        'hedged_size REAL',  # 8
                        'client_id TEXT'     # 9
                        ] 
                        # 'market TEXT']     # 7
        self.create_table("buy_deals", ", ".join(deal_columns))
        self.create_table("sell_deals", ", ".join(deal_columns))