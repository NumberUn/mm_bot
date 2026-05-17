"""Pin the current best_config.ini under the updated simulator code:
re-parse the latest sim log, write its metrics + checkpoints into state.json
as the new best, replace history with this single entry, and reset phase_state.
"""
import datetime as dt
import json
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(PROJECT_ROOT / ".claude" / "skills" / "auto-tune-config" / "scripts"))

import tuner  # noqa: E402

STATE_FILE = PROJECT_ROOT / "tuning_state" / "state.json"
BEST_CONFIG = PROJECT_ROOT / "tuning_state" / "best_config.ini"
PINNED_CFG = PROJECT_ROOT / "config_fft_best_pinned.ini"
LOG_PATH = PROJECT_ROOT / Path((PROJECT_ROOT / ".sim_state" / "log_path").read_text().strip())

assert LOG_PATH.exists(), f"log not found: {LOG_PATH}"
assert STATE_FILE.exists(), "state.json missing"

metrics = tuner.parse_log_metrics(LOG_PATH)
checkpoints = tuner.extract_checkpoints(LOG_PATH)
score = tuner.compute_score(metrics)

print(f"pinned metrics: final=${metrics.get('final_balance')} dd={metrics.get('max_drawdown_pct')}% "
      f"trades={metrics.get('total_trades')} pf={metrics.get('profit_factor')}  score={score:.3f}")

state = json.loads(STATE_FILE.read_text())

cfg = tuner.read_template(PINNED_CFG)
cfg_dict = tuner.cfg_to_dict(cfg)

now = dt.datetime.utcnow().isoformat() + "Z"

trial_entry = {
    "iter_id": 1,
    "phase": "baseline",
    "param": "PINNED",
    "status": "done",
    "score": score,
    "metrics": metrics,
    "config_path": str(PINNED_CFG),
    "log_path": str(LOG_PATH),
    "started_at": now,
    "ended_at": now,
}

state["history"] = [trial_entry]
state["best"] = {
    "iter_id": 1,
    "score": score,
    "metrics": metrics,
    "checkpoints": checkpoints,
    "config_dict": cfg_dict,
    "config_path": str(PINNED_CFG),
}
state["phase"] = "coarse"
state["phase_state"] = {
    "random_attempts": 0,
    "coarse_param_idx": 0,
    "fine_param_idx": 0,
}

STATE_FILE.write_text(json.dumps(state, indent=2))

# Persist best config copy
tuner.write_config(cfg, BEST_CONFIG)

print(f"OK: pinned. best.score={score:.3f}, history len={len(state['history'])}, phase=coarse")
