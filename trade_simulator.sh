#!/bin/sh
# Absolute path to this script, e.g. /home/user/bin/foo.sh
SCRIPT=$(readlink -f "$0")
# Absolute path this script is in, thus /home/user/bin
SCRIPT_PATH=$(dirname "$SCRIPT")

PYTHONHOME=/Users/botnet/miniconda3
export PYTHONHOME
NUITKA_PYTHONPATH="/Users/botnet/Documents/HFTLab/code/mm_position_bot:/Users/botnet/miniconda3/lib/python3.12:/Users/botnet/miniconda3/lib/python3.12/lib-dynload:/Users/botnet/Documents/HFTLab/code/mm_position_bot/venv/lib/python3.12/site-packages"
export NUITKA_PYTHONPATH
PYTHONPATH="/Users/botnet/Documents/HFTLab/code/mm_position_bot:/Users/botnet/miniconda3/lib/python3.12:/Users/botnet/miniconda3/lib/python3.12/lib-dynload:/Users/botnet/Documents/HFTLab/code/mm_position_bot/venv/lib/python3.12/site-packages"
export PYTHONPATH

"$SCRIPT_PATH/trade_simulator.bin" $@

