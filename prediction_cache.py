import sqlite3
import pandas as pd
import numpy as np
import os
from typing import Optional, List, Tuple
from core.enums import PredictionResult, Candle
import time

class PredictionCacheDB:
    def __init__(self, db_path: str):
        self.db_path = db_path
        with sqlite3.connect(self.db_path) as conn:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS predictions (
                    ts INTEGER PRIMARY KEY, -- epoch ms
                    i INTEGER,
                    volatility_score REAL,
                    trend_strength REAL,
                    timestamp TEXT,
                    resistance REAL,
                    support REAL,
                    bb_upper REAL,
                    bb_lower REAL,
                    atr_upper REAL,
                    atr_lower REAL,
                    extreme_low REAL,
                    extreme_high REAL,
                    atr_long REAL,
                    bb_upper_long REAL,
                    bb_lower_long REAL,
                    start_price REAL
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_predictions_i ON predictions(i)")

    def existing_keys(self) -> set:
        with sqlite3.connect(self.db_path) as conn:
            cur = conn.execute("SELECT ts FROM predictions")
            return {int(r[0]) for r in cur.fetchall()}

    def last_ts(self) -> Optional[int]:
        with sqlite3.connect(self.db_path) as conn:
            cur = conn.execute("SELECT MAX(ts) FROM predictions")
            row = cur.fetchone()
            return int(row[0]) if row and row[0] is not None else None

    def load_last_n(self, n: int) -> List[Tuple]:
        with sqlite3.connect(self.db_path) as conn:
            cur = conn.execute(
                "SELECT ts,i,volatility_score,trend_strength,timestamp,resistance,support,bb_upper,bb_lower,atr_upper,atr_lower,extreme_low,extreme_high,atr_long,bb_upper_long,bb_lower_long,start_price "
                "FROM predictions ORDER BY ts DESC LIMIT ?",
                (int(n),)
            )
            return cur.fetchall()

    def get_prediction_by_ts(self, ts_ms: int, conn: Optional[sqlite3.Connection] = None) -> Optional[PredictionResult]:
        close_conn = False
        if conn is None:
            conn = sqlite3.connect(self.db_path)
            close_conn = True
        try:
            cur = conn.execute(
                "SELECT volatility_score, trend_strength, timestamp, resistance, support, bb_upper, bb_lower, atr_upper, atr_lower, extreme_low, extreme_high, atr_long, bb_upper_long, bb_lower_long, start_price FROM predictions WHERE ts=?",
                (int(ts_ms),)
            )
            row = cur.fetchone()
            if not row:
                return None
            vol, trend, ts, res, sup, bb_u, bb_l, atr_u, atr_l, extreme_low, extreme_high, atr_long, bb_u_l, bb_l_l = row
            ts_parsed = pd.to_datetime(ts) if ts else None
            return PredictionResult(
                volatility_score=float(vol) if vol is not None else 0.0,
                trend_strength=float(trend) if trend is not None else 0.0,
                timestamp=ts_parsed,
                resistance=float(res) if res is not None else None,
                support=float(sup) if sup is not None else None,
                bb_upper=float(bb_u) if bb_u is not None else None,
                bb_lower=float(bb_l) if bb_l is not None else None,
                atr_upper=float(atr_u) if atr_u is not None else None,
                atr_lower=float(atr_l) if atr_l is not None else None,
                extreme_low=float(extreme_low) if extreme_low is not None else None,
                extreme_high=float(extreme_high) if extreme_high is not None else None,
                atr_long=float(atr_long) if atr_long is not None else None,
                bb_upper_long=float(bb_u_l) if bb_u_l is not None else None,
                bb_lower_long=float(bb_l_l) if bb_l_l is not None else None
            )
        except Exception:
            print(f"Error getting prediction by ts PREDICTION CACHE: {ts_ms}")
        finally:
            if close_conn:
                conn.close()

    def insert_predictions(self, rows: list, conn: sqlite3.Connection):
        if not rows:
            return
        conn.executemany(
            """
            INSERT OR REPLACE INTO predictions(
                ts, i, volatility_score, trend_strength, timestamp, resistance, support, bb_upper, bb_lower, atr_upper, atr_lower, extreme_low, extreme_high, atr_long, bb_upper_long, bb_lower_long, start_price
            ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows
        )
        # print(f"Inserted/updated {len(rows)} predictions to {self.db_path}")
        conn.commit()


class PredictionCacheManager:
    def __init__(self, prediction_module, okx_client, settings, db_path: str):
        self.prediction_module = prediction_module
        self.okx_client = okx_client
        self.settings = settings
        self.db = PredictionCacheDB(db_path)

    def _ts_ms(self, ts) -> int:
        return self._to_epoch_ms(ts)

    def _to_epoch_ms(self, ts) -> int:
        """Coerce many timestamp representations to epoch milliseconds.

        Handles:
        - pd.Timestamp / np.datetime64 / datetime
        - integer/str epoch in seconds, milliseconds, or nanoseconds
        - ISO8601-like strings
        """
        if ts is None:
            raise ValueError("Timestamp is None")
        # Fast paths for pandas/np datetime
        if isinstance(ts, pd.Timestamp):
            return int(ts.value // 1_000_000)
        if isinstance(ts, np.datetime64):
            return int(pd.Timestamp(ts).value // 1_000_000)
        # Numeric-like inputs
        if isinstance(ts, (int, np.integer)):
            v = int(ts)
            # Detect seconds/ms/ns by magnitude
            if v >= 10**15:  # nanoseconds
                return v // 1_000_000
            if v >= 10**12:  # milliseconds
                return v
            # assume seconds
            return v * 1000
        if isinstance(ts, (float,)):
            v = float(ts)
            # Heuristic similar to int case
            if v >= 10**15:
                return int(v // 1_000_000)
            if v >= 10**12:
                return int(v)
            return int(v * 1000)
        if isinstance(ts, str):
            s = ts.strip()
            # If purely digits, treat as epoch with magnitude heuristic
            if s.isdigit():
                v = int(s)
                if v >= 10**15:
                    return v // 1_000_000
                if v >= 10**12:
                    return v
                return v * 1000
            # Fallback to parsing datetime string
            return int(pd.to_datetime(s).value // 1_000_000)
        # Fallback generic
        return int(pd.Timestamp(ts).value // 1_000_000)

    def _db_last_ts(self) -> Optional[int]:
        return self.db.last_ts()

    def _lookback_size(self) -> int:
        return getattr(self.prediction_module, 'lookback_size', 120)

    def _ensure_candles(self, start_ts: pd.Timestamp, end_ts: pd.Timestamp, historical_df: Optional[pd.DataFrame] = None):
        # Prefer provided historical_df (simulator) otherwise fetch from OKX
        print(f"PREDICTION CACHE: ensuring candles")
        if historical_df is not None:
            df = historical_df
            # Ensure index is datetime
            if not isinstance(df.index, pd.DatetimeIndex):
                df.index = pd.to_datetime(df.index)
            need = df[(df.index >= start_ts) & (df.index <= end_ts)]
            if len(need) == 0:
                # fallback to OKX
                historical_df = None
            else:
                # Extend PM candles df with missing tail if any
                for ts, row in need.iterrows():
                    candle = Candle([
                        ts,
                        float(row['open']),
                        float(row['high']),
                        float(row['low']),
                        float(row['close']),
                        float(row.get('volume', 0.0)),
                        float(row.get('volume_coin', 0.0)),
                        float(row.get('volume_usd', 0.0)),
                    ])
                    self.prediction_module.extend_dataframe_with_candle(candle)
                return

        # Fetch from OKX by days span
        timeframe = int(self.settings.get('TIMEFRAME', 0))
        span_s = max(1, self._lookback_size())
        print(f"PREDICTION CACHE: start_ts: {start_ts}")
        print(f"PREDICTION CACHE: end_ts: {end_ts}")
        print(f"PREDICTION CACHE: lookback_size: {self._lookback_size()}")
        print(f"PREDICTION CACHE: span_s: {span_s}")
        days = max(0.001, span_s / 86400.0)
        print(f"PREDICTION CACHE: days: {days}")
        if days > 1:
            print(f"PREDICTION CACHE: fetching candles from OKX")
            candles = self.okx_client.get_candles(timeframe=timeframe, days=days)
        # Sort by timestamp ascending and extend PM df
            candles_sorted = sorted(candles, key=lambda c: c.timestamp)
            self.prediction_module.candles_df = self.prediction_module.get_start_candles_dataframe(candles_sorted)
        print(f"PREDICTION CACHE: done ensuring candles")

    def ensure_up_to_date(self, historical_df: Optional[pd.DataFrame] = None):
        print(f"PREDICTION CACHE: ensuring up to date")
        df = getattr(self.prediction_module, 'candles_df', None)
        if df is None or df.empty:
            return
        lookback = self._lookback_size()
        last_db_ts = self._db_last_ts()
        end_ts = df.index[-1]
        # If no DB data, start from earliest with lookback
        if last_db_ts is None:
            start_ts = df.index[max(0, len(df) - lookback - 1)]
        else:
            last_dt = pd.to_datetime(last_db_ts, unit='ms')
            start_ts = last_dt - pd.Timedelta(seconds=lookback)
        # Ensure we have candles for [start_ts, end_ts]
        print(f"PREDICTION CACHE: ensuring candles for {start_ts} to {end_ts}")
        self._ensure_candles(start_ts, end_ts, historical_df)
        # Precompute missing predictions between last_db_ts and end
        df = self.prediction_module.candles_df
        # Determine start index to compute
        if last_db_ts is None:
            start_i = lookback
        else:
            last_dt = pd.to_datetime(last_db_ts, unit='ms')
            start_i = int(df.index.searchsorted(last_dt))
            start_i = max(start_i, lookback)
        with sqlite3.connect(self.db.db_path) as conn:
            for i in range(start_i, len(df)):
                if not self.db.get_prediction_by_ts(self._ts_ms(df.index[i]), conn):
                    pr = self.prediction_module._predict_single_candle(i)
                    ts_ms = self._ts_ms(df.index[i])
                    pred =(ts_ms,
                            i,
                            float(pr.volatility_score),
                            float(pr.trend_strength),
                            pr.timestamp.isoformat() if pr.timestamp is not None else None,
                            pr.resistance,
                            pr.support,
                            getattr(pr, 'bb_upper', None),
                            getattr(pr, 'bb_lower', None),
                            getattr(pr, 'atr_upper', None),
                            getattr(pr, 'atr_lower', None),
                            getattr(pr, 'extreme_low', None),
                            getattr(pr, 'extreme_high', None),
                            getattr(pr, 'atr_long', None),
                            getattr(pr, 'bb_upper_long', None),
                            getattr(pr, 'bb_lower_long', None),
                            getattr(pr, 'start_price', None))
                    self.db.insert_predictions([pred], conn)
        print(f"PREDICTION CACHE: done ensuring up to date")

    def get_prediction_for_candle(self, candle: Candle) -> PredictionResult:
        # Try cache first
        # ts_ms = self._to_epoch_ms(candle.timestamp)
        # with sqlite3.connect(self.db.db_path) as conn:
        #     pr = self.db.get_prediction_by_ts(ts_ms, conn)
        # if pr is not None:
        #     return pr
        # Fallback: compute and upsert
        pr = self.prediction_module.predict(candle)
        time_start = time.time()
        row = [(
            self._to_epoch_ms(pr.timestamp),
            None,
            float(pr.volatility_score),
            float(pr.trend_strength),
            pr.timestamp.isoformat() if pr.timestamp is not None else None,
            pr.resistance,
            pr.support,
            getattr(pr, 'bb_upper', None),
            getattr(pr, 'bb_lower', None),
            getattr(pr, 'atr_upper', None),
            getattr(pr, 'atr_lower', None),
            getattr(pr, 'extreme_low', None),
            getattr(pr, 'extreme_high', None),
            getattr(pr, 'atr_long', None),
            getattr(pr, 'bb_upper_long', None),
            getattr(pr, 'bb_lower_long', None),
            getattr(pr, 'start_price', None)
        )]
        with sqlite3.connect(self.db.db_path) as conn:
            self.db.insert_predictions(row, conn)
        print(f"PREDICTION CACHE: get_prediction_for_candle time: {time.time() - time_start}")
        return pr


