"""Pytest bootstrap for tests that import the live engine.

Every bot module (main, clients.okx, core.telegram -> core.wrappers,
prediction_module, trade_simulator, market_extremes_calculator) reads its
config from ``sys.argv[1]`` at IMPORT time. Under pytest, sys.argv[1] is a test
path, so those imports raise (KeyError on config['TELEGRAM'], or a missing
[SETTINGS] section). We point sys.argv[1] at a throwaway dummy config BEFORE any
test module is collected. Nothing here is a real credential — telegram and the
exchange are never actually called by these unit tests.
"""
import os
import sys
import tempfile

_DUMMY_CONFIG = """\
[SETTINGS]
ENV = TEST
COIN = BTC
SHORT_TIMEFRAME = 1
MEDIUM_TIMEFRAME = 15
LONG_TIMEFRAME = 60
GLOBAL_TIMEFRAME = 240

[TELEGRAM]
TOKEN = 0:dummy
CHAT_ID = 0
ALERT_CHAT_ID = 0
DAILY_REPORT_CHAT_ID = 0
BALANCES_CHAT_ID = 0

[OKX]
API_KEY = dummy
API_SECRET = dummy
PASSPHRASE = dummy
"""

_fd, _cfg_path = tempfile.mkstemp(prefix="mmbot_test_cfg_", suffix=".ini")
with os.fdopen(_fd, "w") as _f:
    _f.write(_DUMMY_CONFIG)

# The engine modules read sys.argv[1] at import — make it the dummy config.
if len(sys.argv) < 2 or not sys.argv[1].endswith(".ini"):
    sys.argv.insert(1, _cfg_path)
