import traceback
import datetime
import requests
import sys
import aiohttp
import asyncio
from configparser import ConfigParser
import time

config = ConfigParser()
config.read(sys.argv[1], "utf-8")


class TG_Groups:
    _main_token = config['TELEGRAM']['TOKEN']
    _main_id = int(config['TELEGRAM']['CHAT_ID'])
    _alert_id = int(config['TELEGRAM']['ALERT_CHAT_ID'])
    _report_id = int(config['TELEGRAM']['DAILY_REPORT_CHAT_ID'])
    _balances_id = int(config['TELEGRAM']['BALANCES_CHAT_ID'])

    MainGroup = {'chat_id': _main_id, 'bot_token': _main_token}
    Alerts = {'chat_id': _alert_id, 'bot_token': _main_token}
    Reports = {'chat_id': _report_id, 'bot_token': _main_token}
    Balances = {'chat_id': _balances_id, 'bot_token': _main_token}



class Telegram:
    def __init__(self):
        self.tg_url = "https://api.telegram.org/bot"
        self.env = config['SETTINGS']['ENV']
        self.last_message = time.time()

    def check_time_between_messages(self):
        if time.time() - self.last_message < 3.5:
            return False
        self.last_message = time.time()
        return True

    async def async_send_message(self, message: str, tg_group_obj: TG_Groups = None):
        url, message_data = self.prepare_message_data(message, tg_group_obj)
        loop = asyncio.get_event_loop()
        loop.create_task(self.task_send_message(url, message_data))
        await asyncio.sleep(0)

    async def task_send_message(self, url, message_data):
        while not self.check_time_between_messages():
            await asyncio.sleep(1)
        async with aiohttp.ClientSession() as session:
            data = await session.get(url=url, json=message_data)
            # print(await data.json())
            await session.close()

    def prepare_message_data(self, message: str, tg_group_obj: TG_Groups = None):
        url = self.tg_url + tg_group_obj['bot_token'] + "/sendMessage"
        message_data = {"chat_id": tg_group_obj['chat_id'], "parse_mode": "HTML",
                        "text": f"<pre>ENV: {self.env}\n{str(message)}</pre>"}
        return url, message_data

    def send_message(self, message: str, tg_group_obj: TG_Groups = None):
        url, message_data = self.prepare_message_data(message, tg_group_obj)
        try:
            while not self.check_time_between_messages():
                time.sleep(1)
            r = requests.post(url, json=message_data)
            # print(r.json())
            return r.json()
        except Exception as e:
            print(f'TELEGRAM MESSAGE NOT SENT:')
            traceback.print_exc()
    
    async def send_deal(self, deal):
        message = 'Order executed\n'
        message += f"Datetime: {datetime.datetime.now()}\n"
        message += ''.join([f'{key}: {value}\n' for key, value in deal.items()])
        await self.async_send_message(message, TG_Groups.MainGroup)

    def send_start_message(self, settings, client, num_orders, tot_size):
        message = 'MMBot started\n'
        message += f"Datetime: {str(datetime.datetime.now()).split('.')[0]}\n"
        message += f"   SETTINGS:\n"
        message += ''.join([f'{str(key)}: {str(value)}\n' for key, value in settings.items() if 'candles' not in str(key)])
        message += f"   POSITION: {round(client.get_position(), 4)} {settings['COIN']}\n"
        message += f"   POSITION ENTRY PRICE: {round(client.position.get('entry_price', 0), 2)}\n"
        message += f"   BALANCE: {round(client.get_balance(), 2)} USD\n"
        message += f"   OPEN ORDERS: {num_orders}\n"
        message += f"   OPEN ORDERS VOLUME: {round(tot_size, 4)} {settings['COIN']}\n"
        self.send_message(message, TG_Groups.MainGroup)

    async def balances_and_positions_message(self, all_positions, balance):
        message = 'Balances and Positions\n'
        message += f"Total balance: {round(balance, 2)} USD\n"
        for market, position in all_positions.items():
            message += f"    {market}:\n"
            message += f"Side: {position['side']}\n"
            message += f"Amount: {position['amount']}\n"
            message += f"Amount USD: {position['amount_usd']}\n"
            message += f"Entry price: {position['entry_price']}\n"
            message += f"Mark price: {position['mark_px']}\n"
        await self.async_send_message(message, TG_Groups.Balances)




if __name__ == '__main__':
    tg = Telegram()
    tg.send_message('Hi All', TG_Groups.MainGroup)
