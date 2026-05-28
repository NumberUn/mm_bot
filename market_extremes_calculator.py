import math
import numpy as np
import pandas as pd
from typing import Dict
import configparser
import sys
from core.enums import timeframes
import inspect
from datetime import datetime

from core.enums import indicators_windows, data_timespan, macd_signal_ratio

config = configparser.ConfigParser()
config.read(sys.argv[1], "utf-8")
settings = config['SETTINGS']

class MarketExtremesCalculator:
    """
    Calculates long-term market extremes for proper indicator normalization.
    Fetches 1 year of historical data and calculates percentiles for all indicators.
    """
    data_timespan = data_timespan

    def __init__(self):
        self.file_name = str(__file__).split('/')[-1].split('.')[0]
        self.extremes = {}
        self.coin = settings['COIN']
        self.short_timeframe = int(config['SETTINGS']['SHORT_TIMEFRAME'])
        self.medium_timeframe = int(config['SETTINGS']['MEDIUM_TIMEFRAME'])
        self.long_timeframe = int(config['SETTINGS']['LONG_TIMEFRAME'])
        self.global_timeframe = int(config['SETTINGS']['GLOBAL_TIMEFRAME'])
        # Initialize counters for tracking normalization calls
        self.normalized_values = {}
        self.normalized_values_splashes = {}
        # Indicator parameters (same as prediction module)
        self.indicators_windows = indicators_windows.copy()
        # Timeframe weights (same as prediction module)
        self.timeframe_weights = {
            'short': float(settings['SHORT_TIMEFRAME_WEIGHT']),
            'medium': float(settings['MEDIUM_TIMEFRAME_WEIGHT']),
            'long': float(settings['LONG_TIMEFRAME_WEIGHT']),
            'global': float(settings['GLOBAL_TIMEFRAME_WEIGHT'])
        }

    def print(self, *args, **kwargs):
        caller_frame = inspect.currentframe().f_back
        line_number = inspect.getframeinfo(caller_frame).lineno
        print(datetime.now().strftime('%m-%d %H:%M:%S'), self.file_name, line_number, *args, **kwargs)

    @staticmethod
    def get_lookback_size_candles() -> int:
        windows = indicators_windows.copy()
        global_w = windows['global']
        global_timeframe = int(config['SETTINGS']['GLOBAL_TIMEFRAME'])
        short_timeframe = int(config['SETTINGS']['SHORT_TIMEFRAME'])
        lookback_size = (global_w * 5) * global_timeframe / short_timeframe
        return int(lookback_size)

    def fetch_and_calculate_extremes(self, dataframe: dict[str, pd.DataFrame]) -> Dict:
        lookback_size = self.get_lookback_size_candles()
        if len(dataframe['short']) < lookback_size:
            self.print(f"Not enough data to calculate extremes. Need {lookback_size} candles, got {len(dataframe)}")
            return None
        self.extremes = self._calculate_all_extremes(dataframe, lookback_size)
        self.print(f"Calculated extremes for {len(self.extremes)} indicator groups")
        return self.extremes
    
    def _calculate_all_extremes(self, df: dict[str, pd.DataFrame], lookback_size: int) -> Dict:
        """Calculate extremes for all indicators used in normalization"""
        extremes = {}
        # Skip initial rows that don't have all indicators calculated
        valid_df = {}
        for timeframe in df.keys():
            timeframe_minutes = int(config['SETTINGS'][timeframe.upper() + '_TIMEFRAME'])
            timeframe_signature = timeframes[timeframe_minutes]
            data_timespan_days = self.data_timespan[timeframe_signature]
            data_timespan_candles = int(data_timespan_days * 1440 / timeframe_minutes) + 1
            valid_df[timeframe] = df[timeframe].iloc[-data_timespan_candles:].copy()
        # 1. ROC Extremes (Rate of Change)
        extremes['roc'] = self._calculate_indicator_extremes(valid_df, 'roc')
        
        # 2. Momentum Extremes
        extremes['momentum'] = self._calculate_indicator_extremes(valid_df, 'momentum')
        
        # 3. Volume Factor Extremes (volume_ratio - 1)
        volume_factor_short = (valid_df['short']['volume_ratio'] - 1).fillna(0)
        volume_factor_medium = (valid_df['medium']['volume_ratio'] - 1).fillna(0)
        volume_factor_long = (valid_df['long']['volume_ratio'] - 1).fillna(0)
        volume_factor_global = (valid_df['global']['volume_ratio'] - 1).fillna(0)
        
        extremes['volume_factor'] = {
            'short': self._get_percentiles(volume_factor_short),
            'medium': self._get_percentiles(volume_factor_medium),
            'long': self._get_percentiles(volume_factor_long),
            'global': self._get_percentiles(volume_factor_global),
            'weighted': self._get_percentiles(
                volume_factor_short * self.timeframe_weights['short'] +
                volume_factor_medium * self.timeframe_weights['medium'] +
                volume_factor_long * self.timeframe_weights['long'] +
                volume_factor_global * self.timeframe_weights['global']
            )
        }
        
        # 4. Price Acceleration Extremes (vectorized second derivative of smoothed price)
        def _vec_acc(series: pd.Series, window: int) -> pd.Series:
            if window < 3:
                window = 3
            smoothed = series.rolling(window, min_periods=window).mean()
            g1 = np.gradient(smoothed.to_numpy(), edge_order=1)
            g2 = np.gradient(g1, edge_order=1)
            return pd.Series(g2, index=series.index)

        short_window = self.indicators_windows['short'] * 3
        medium_window = self.indicators_windows['medium'] * 3
        long_window = self.indicators_windows['long'] * 3
        global_window = self.indicators_windows['global'] * 3

        acc_short = _vec_acc(valid_df['short']['close'], short_window)
        acc_medium = _vec_acc(valid_df['medium']['close'], medium_window)
        acc_long = _vec_acc(valid_df['long']['close'], long_window)
        acc_global = _vec_acc(valid_df['global']['close'], global_window)

        extremes['acceleration'] = {
            'short': self._get_percentiles(acc_short.dropna()),
            'medium': self._get_percentiles(acc_medium.dropna()),
            'long': self._get_percentiles(acc_long.dropna()),
            'global': self._get_percentiles(acc_global.dropna()),
        }
        weighted_acc = (
            acc_short.fillna(0) * self.timeframe_weights['short'] +
            acc_medium.fillna(0) * self.timeframe_weights['medium'] +
            acc_long.fillna(0) * self.timeframe_weights['long'] +
            acc_global.fillna(0) * self.timeframe_weights['global']
        )
        extremes['acceleration']['weighted'] = self._get_percentiles(weighted_acc.dropna())
        
        # 5. MACD Components Extremes (per-timeframe).
        # Windows now derived per-frame from indicators_windows[frame] *
        # macd_signal_ratio (was a flat 20 from indicators_windows['macd_signal'];
        # see core/enums.py note for why).
        extremes['macd_hist_trend'] = {}
        extremes['macd_momentum'] = {}
        for timeframe in ['short', 'medium', 'long', 'global']:
            frame_df = valid_df[timeframe]
            if 'macd' not in frame_df.columns or 'macd_histogram' not in frame_df.columns:
                raise KeyError(f"Missing macd/macd_histogram columns for timeframe='{timeframe}'")

            macd_signal_window = max(2, int(round(self.indicators_windows[timeframe] * macd_signal_ratio)))
            mwin = macd_signal_window * 2

            macd_hist_trend = frame_df['macd_histogram'].diff().rolling(macd_signal_window).mean()
            shifted = frame_df['macd'].shift(mwin)
            macd_momentum = (frame_df['macd'] - shifted).div(shifted.abs())
            macd_momentum = macd_momentum.replace([np.inf, -np.inf], np.nan).fillna(0)

            extremes['macd_hist_trend'][timeframe] = self._get_percentiles(macd_hist_trend.dropna())
            extremes['macd_momentum'][timeframe] = self._get_percentiles(macd_momentum.dropna())
        
        # 6. RSI Level Extremes (RSI - 50)
        rsi_levels_short = (valid_df['short']['rsi'] - 50).fillna(0)
        rsi_levels_medium = (valid_df['medium']['rsi'] - 50).fillna(0)
        rsi_levels_long = (valid_df['long']['rsi'] - 50).fillna(0)
        rsi_levels_global = (valid_df['global']['rsi'] - 50).fillna(0)

        weighted_rsi_levels = (
            rsi_levels_short * self.timeframe_weights['short'] +
            rsi_levels_medium * self.timeframe_weights['medium'] +
            rsi_levels_long * self.timeframe_weights['long'] +
            rsi_levels_global * self.timeframe_weights['global']
        )
        
        extremes['rsi_level'] = {
            'short': self._get_percentiles(rsi_levels_short),
            'medium': self._get_percentiles(rsi_levels_medium),
            'long': self._get_percentiles(rsi_levels_long),
            'global': self._get_percentiles(rsi_levels_global),
            'weighted': self._get_percentiles(weighted_rsi_levels)
        }

        # 6b. RSI Momentum Extremes (RSI[t] - RSI[t-window]) per frame.
        # The window for each frame matches indicators_windows[frame] — the same
        # lookback _calculate_rsi_trend uses at prediction time. Without these
        # percentiles, rsi_momentum was a raw delta on a [-100, 100] RSI scale
        # while rsi_level (also normalized through extremes) sat in roughly [-1, 1].
        # Measurement on 500 1m predictions: std(rsi_momentum) was 6–8 vs
        # std(rsi_level) ~0.2–0.6 — that's a 10–40× imbalance, so rsi_momentum
        # was absorbing ~94–100% of the rsi_trend variance regardless of weights.
        rsi_momentum_short = valid_df['short']['rsi'].diff(self.indicators_windows['short']).fillna(0)
        rsi_momentum_medium = valid_df['medium']['rsi'].diff(self.indicators_windows['medium']).fillna(0)
        rsi_momentum_long = valid_df['long']['rsi'].diff(self.indicators_windows['long']).fillna(0)
        rsi_momentum_global = valid_df['global']['rsi'].diff(self.indicators_windows['global']).fillna(0)

        weighted_rsi_momentum = (
            rsi_momentum_short * self.timeframe_weights['short'] +
            rsi_momentum_medium * self.timeframe_weights['medium'] +
            rsi_momentum_long * self.timeframe_weights['long'] +
            rsi_momentum_global * self.timeframe_weights['global']
        )

        extremes['rsi_momentum'] = {
            'short': self._get_percentiles(rsi_momentum_short),
            'medium': self._get_percentiles(rsi_momentum_medium),
            'long': self._get_percentiles(rsi_momentum_long),
            'global': self._get_percentiles(rsi_momentum_global),
            'weighted': self._get_percentiles(weighted_rsi_momentum)
        }

        # 7. Price vs SMA Extremes
        extremes['price_vs_sma'] = self._calculate_indicator_extremes(valid_df, 'sma', price_vs=True)
        # Print summary
        self._print_extremes_summary(extremes)
        
        return extremes
    
    def _calculate_indicator_extremes(self, df: dict[str, pd.DataFrame], column: str, price_vs: bool = False) -> Dict:
        """Calculate extremes for a group of related indicators"""
        extremes = {}
        
        for timeframe in ['short', 'medium', 'long', 'global']:
            _df = df[timeframe]
            if price_vs:
                values = (_df['close'] - _df[column]) / _df[column]
                extremes[timeframe] = self._get_percentiles(values.fillna(0))
            else:
                extremes[timeframe] = self._get_percentiles(_df[column].fillna(0))

        if all(k in extremes for k in ('short', 'medium', 'long', 'global')):
            # Weighted summary is computed by averaging per-frame percentile statistics
            # with their respective timeframe weights.  Direct cross-frame Series
            # arithmetic (e.g. short_roc + medium_roc) produces mostly-NaN output due
            # to pandas index alignment across incompatible timestamps (3-min vs 15-min
            # vs 60-min vs 1440-min), and the subsequent fillna(0) collapses the
            # distribution to nearly all zeros → p1=p5=p95=p99≈0.  Averaging the
            # already-correct per-frame stats avoids that problem entirely.
            w = self.timeframe_weights
            w_total = sum(w[tf] for tf in ('short', 'medium', 'long', 'global'))
            per_frame = [extremes[tf] for tf in ('short', 'medium', 'long', 'global')]
            per_frame_w = [w[tf] / w_total for tf in ('short', 'medium', 'long', 'global')]
            extremes['weighted'] = {
                key: sum(stats[key] * wt for stats, wt in zip(per_frame, per_frame_w))
                for key in per_frame[0].keys()
            }

        return extremes
    
    def _get_percentiles(self, series: pd.Series) -> Dict:
        """Calculate key percentiles for normalization"""
        clean_series = series.dropna()
        if len(clean_series) == 0:
            return {'min': 0, 'max': 0, 'p1': 0, 'p5': 0, 'p25': 0, 'p50': 0, 'p75': 0, 'p95': 0, 'p99': 0, 'mean': 0, 'std': 0}
        
        percentiles = clean_series.quantile([0.01, 0.05, 0.25, 0.5, 0.75, 0.95, 0.99])
        
        return {
            'min': float(clean_series.min()),
            'max': float(clean_series.max()),
            'p1': float(percentiles[0.01]),
            'p5': float(percentiles[0.05]),
            'p25': float(percentiles[0.25]),
            'p50': float(percentiles[0.5]),
            'p75': float(percentiles[0.75]),
            'p95': float(percentiles[0.95]),
            'p99': float(percentiles[0.99]),
            'mean': float(clean_series.mean()),
            'std': float(clean_series.std())
        }

    def _directional_normalize_from_extremes(self, value: float, ex: Dict) -> float:
        """Map value to an (unclipped) directional score using p5/p95."""
        try:
            p5 = float(ex.get('p5', 0.0))
            p95 = float(ex.get('p95', 0.0))
            if p95 <= p5:
                return 0.0
            return 2.0 * (float(value) - p5) / (p95 - p5) - 1.0
        except Exception:
            return 0.0
    
    def _print_extremes_summary(self, extremes: Dict):
        """Print summary of calculated extremes"""
        self.print("=== MARKET EXTREMES SUMMARY ===")
        
        for indicator_group, data in extremes.items():
            self.print(f"\n{indicator_group.upper()}:")
            # Scalar values
            if not isinstance(data, dict):
                self.print(f"  {indicator_group}: {data}")
                continue

            # Dict-shaped indicators:
            # Print weighted summary if available
            if 'weighted' in data and isinstance(data.get('weighted'), dict) and 'p1' in data['weighted']:
                weighted = data['weighted']
                self.print(f"  Weighted Range: [{weighted['p1']}, {weighted['p99']}]")
                self.print(f"  Weighted Mean±Std: {weighted['mean']} ± {weighted['std']}")

            # Print any sub-keys that look like percentile dicts (covers MACD, acceleration, etc.)
            for k, v in data.items():
                if k == 'weighted':
                    continue
                if isinstance(v, dict) and 'p5' in v and 'p95' in v:
                    try:
                        self.print(f"  {k}: [{v['p5']}, {v['p95']}]")
                    except Exception:
                        pass
    
    def normalize_value(self, value: float, indicator_group: str, timeframe: str = 'weighted', method: str = 'directional') -> float:
        """
        Normalize a value using long-term extremes to meaningful ranges
        
        Args:
            value: Value to normalize
            indicator_group: Group name (roc, momentum, volume_factor, etc.)
            timeframe: Timeframe (short, medium, long, weighted)
            method: Normalization method:
                - 'directional': Maps to -1:1 for trend indicators (ROC, momentum, acceleration, price_vs_sma, rsi_level)
                - 'strength': Maps to 0:1 for strength indicators (volume_factor)
                - 'tanh_scaled': Uses tanh for smooth -1:1 mapping
        """
        # Fail-fast behavior: if extremes are missing/misaligned, raise loudly.
        if indicator_group not in self.normalized_values:
            self.normalized_values[indicator_group] = 0
        self.normalized_values[indicator_group] += 1

        if not self.extremes:
            raise RuntimeError("Market extremes are not initialized on MarketExtremesCalculator")
        if indicator_group not in self.extremes:
            raise KeyError(f"Missing extremes for indicator_group='{indicator_group}'")
        if timeframe not in self.extremes[indicator_group]:
            raise KeyError(f"Missing extremes for indicator_group='{indicator_group}', timeframe='{timeframe}'")

        extremes = self.extremes[indicator_group][timeframe]
        
        # Determine if this is a directional or strength indicator
        directional_indicators = ['roc', 'momentum', 'acceleration', 'price_vs_sma', 'rsi_level']
        strength_indicators = ['volume_factor']
        
        if method == 'directional' or indicator_group in directional_indicators:
            # Map to -1:1 range using 5th-95th percentiles to avoid outliers
            p5 = extremes['p5']
            p95 = extremes['p95']
            
            if p95 > p5:
                # Normalize to -1:1 range but DON'T clip - preserve full strength
                normalized = 2 * (value - p5) / (p95 - p5) - 1
                return normalized  # Return unclamped value to preserve real strength
            else:
                return 0.0
                
        elif method == 'strength' or indicator_group in strength_indicators:
            # Map to 0:1 range for strength indicators
            p1 = extremes['p1']
            p99 = extremes['p99']
            
            if p99 > p1:
                # Normalize to 0:1 range but DON'T clip - preserve full strength
                normalized = (value - p1) / (p99 - p1)
                #         self.print(f"   This may indicate corrupted data or massive volume events")
                return normalized  # Return unclamped value to preserve real strength
            else:
                return 0.0
                
        elif method == 'tanh_scaled':
            # Use tanh for smooth sigmoid-like mapping to -1:1
            import math
            # Scale by standard deviation to get reasonable tanh input
            if extremes['std'] > 0:
                scaled_value = (value - extremes['mean']) / (extremes['std'] * 2)  # Divide by 2*std for gentler curve
                return math.tanh(scaled_value)
            else:
                return 0.0
                
        elif method == 'percentile_rank':
            # Map to 0-1 based on percentile ranking
            if value <= extremes['p1']:
                return 0.0
            elif value >= extremes['p99']:
                return 1.0
            else:
                # Linear interpolation between percentiles
                total_range = extremes['p99'] - extremes['p1']
                if total_range > 0:
                    return (value - extremes['p1']) / total_range
                else:
                    return 0.5
        
        raise ValueError(f"Unknown normalization method='{method}' for indicator_group='{indicator_group}'")

if __name__ == "__main__":
    import configparser
    import sys
    extremes_calculator = MarketExtremesCalculator()
    extremes = extremes_calculator.fetch_and_calculate_extremes()