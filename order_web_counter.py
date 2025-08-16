from prediction_module import PredictionModule, MarketRegime, PredictionResult
import inspect
import datetime
from typing import Dict
import pandas as pd
from dataclasses import dataclass
from typing import Optional
from core.enums import OrderType, Order

class OrderWebCounter:
        
    regime_multipliers = {
            MarketRegime.FLAT: {
                'bid_multiplier': 1.0,
                'ask_multiplier': 1.0,
                'profit_multiplier': 0.5,
                'bid_size_multiplier': 1.0,
                'ask_size_multiplier': 1.0
            },
            MarketRegime.TRENDING_UP: {
                'bid_multiplier': 0.8,  # Tighter bid spreads in uptrend
                'ask_multiplier': 1.5,  # Wider ask spreads in uptrend
                'profit_multiplier': 0.8,
                'bid_size_multiplier': 1.2,  # Larger sizes in trending markets
                'ask_size_multiplier': 0.8
            },
            MarketRegime.TRENDING_DOWN: {
                'bid_multiplier': 1.5,  # Wider bid spreads in downtrend
                'ask_multiplier': 0.8,  # Tighter ask spreads in downtrend
                'profit_multiplier': 0.8,
                'bid_size_multiplier': 0.8,
                'ask_size_multiplier': 1.2
            },
            MarketRegime.VOLATILE: {
                'bid_multiplier': 2.0,  # Much wider spreads in volatility
                'ask_multiplier': 2.0,
                'profit_multiplier': 1.5,
                'bid_size_multiplier': 0.6,
                'ask_size_multiplier': 0.6
            },
            MarketRegime.BREAKOUT: {
                'bid_multiplier': 3.0,  # Very wide spreads in breakout
                'ask_multiplier': 3.0,
                'profit_multiplier': 2.0,
                'bid_size_multiplier': 0.4,
                'ask_size_multiplier': 0.4
            }
        }
    
    def __init__(self, 
                 prediction_module: PredictionModule, 
                 settings: dict, 
                 fee: float,
                 min_size: float,
                 last_id: int):
        self.file_name = str(__file__).split('/')[-1].split('.')[0]
        self.prediction_module = prediction_module
            # Regime tracking
        self.current_regime = MarketRegime.FLAT
        self.current_multipliers = self.regime_multipliers[self.current_regime]
        self.use_regime = False
        self.exchange_fee = fee
        self.max_leverage = float(settings['LEVERAGE'])
        self.min_web_depth = int(settings['MIN_ORDER_WEB'])
        self.max_web_depth = int(settings['MAX_ORDER_WEB'])
            # Market state tracking
        self.current_atr = 0.0
        self.bb_upper = 0.0
        self.bb_lower = 0.0
        self.bb_middle = 0.0
        self.bb_position = 0.0
        self.trade_params = None
            # Indicator-driven mode configuration
        self.max_exposure_pct = float(settings['MAX_EXPOSURE_PCT'])
        self.inventory_skew_strength = float(settings['INVENTORY_SKEW_STRENGTH'])
        self.trend_spread_influence = float(settings['TREND_SPREAD_INFLUENCE'])
        self.bb_spread_influence = float(settings['BB_SPREAD_INFLUENCE'])
        self.atr_multiplier = float(settings['ATR_MULTIPLIER'])
        self.profit_multiplier = float(settings['PROFIT_MULTIPLIER'])
        self.base_multiplier = float(settings['BASE_MULTIPLIER'])
            # Order management
        self.next_order_id = last_id + 1
        self.min_size = min_size

    def print(self, *args, **kwargs):
        caller_frame = inspect.currentframe().f_back
        line_number = inspect.getframeinfo(caller_frame).lineno
        print(str(datetime.datetime.now()).split('2025-')[1][:-2], self.file_name, line_number, *args, **kwargs)

    def _get_current_params(self) -> Dict[str, float]:
        """Get current trading parameters"""
        return self.trade_params

    def calculate_trading_parameters(self, 
            current_price: float, 
            regime: MarketRegime, 
            volatility_score: float, 
            trend_strength: float,
            position: float,
            balance: float,
            risk_widen: float) -> Dict[str, float]:
        """Calculate dynamic trading parameters.
        If self.use_regime is True, use regime-based multipliers.
        Otherwise, derive spreads and sizes directly from indicators with risk management.
        """

        atr_relative = self.current_atr / current_price if self.current_atr > 0 else 0.001

        if self.use_regime:
            multipliers = self.regime_multipliers[regime]
            base_spread = atr_relative * self.atr_multiplier
            bid_spread = base_spread * multipliers['bid_multiplier']
            ask_spread = base_spread * multipliers['ask_multiplier']
            profit_spread = base_spread * multipliers['profit_multiplier']
            profit_spread = max(profit_spread, self.exchange_fee * 4)
            max_position_value = balance * self.max_leverage
            base_order_size = max_position_value / current_price / self.max_web_depth
            web_depth = self.calculate_dynamic_web_depth(volatility_score, trend_strength)
            self.trade_params = {
                'bid_spread': bid_spread,
                'ask_spread': ask_spread,
                'profit_spread': profit_spread,
                'bid_size': max(self.min_size, base_order_size * multipliers['bid_size_multiplier']),
                'ask_size': max(self.min_size, base_order_size * multipliers['ask_size_multiplier']),
                'web_depth': web_depth
            }
            return

        # Indicator-driven mode (no regimes)
        base_spread = max(self.exchange_fee * self.base_multiplier, atr_relative * self.atr_multiplier)
        bid_spread = base_spread
        ask_spread = base_spread

        # Volatility widens both sides (above 0.5 widens progressively)
        vol_widen = 1.0 + max(0.0, volatility_score - 0.5) * 0.8
        bid_spread *= vol_widen
        ask_spread *= vol_widen

        # Trend influence: widen side against the trend, tighten with trend
        # trend_strength in [-1, 1]
        if trend_strength >= 0:
            # Uptrend: bids tighter, asks wider
            bid_spread *= 1.0 - min(0.4, trend_strength * self.trend_spread_influence)
            ask_spread *= 1.0 + min(0.8, trend_strength * self.trend_spread_influence)
        else:
            # Downtrend: asks tighter, bids wider
            down = abs(trend_strength)
            ask_spread *= 1.0 - min(0.4, down * self.trend_spread_influence)
            bid_spread *= 1.0 + min(0.8, down * self.trend_spread_influence)

        # Bollinger position influence: near upper band widen asks, near lower widen bids
        bb_bias = (self.bb_position - 0.5) * 2.0  # [-1,1]
        if bb_bias >= 0:
            ask_spread *= 1.0 + min(0.6, bb_bias * self.bb_spread_influence)
        else:
            bid_spread *= 1.0 + min(0.6, abs(bb_bias) * self.bb_spread_influence)

        # Ensure take-profit covers round trip fees; scale with volatility for better RR
        vol_boost = 1.6 + 0.4 * max(0.0, volatility_score - 0.5)
        profit_spread = max(base_spread * vol_boost, self.exchange_fee * self.profit_multiplier)

        # Risk management: cap exposure
        max_position_value = balance * self.max_leverage * self.max_exposure_pct
        current_exposure_value = position * current_price
        remaining_exposure_value = max_position_value - abs(current_exposure_value)
        # base_order_size = remaining_exposure_value / current_price / max(1, self.max_web_depth)
        if current_exposure_value > 0:
            base_bid_size = remaining_exposure_value / current_price / max(1, self.max_web_depth)
            base_ask_size = (current_exposure_value + remaining_exposure_value) / current_price / max(1, self.max_web_depth)
        else:
            base_bid_size = (current_exposure_value + remaining_exposure_value) / current_price / max(1, self.max_web_depth)
            base_ask_size = remaining_exposure_value / current_price / max(1, self.max_web_depth)
        # Apply drawdown-based adaptation
        bid_spread *= risk_widen
        ask_spread *= risk_widen
        profit_spread *= risk_widen
        base_bid_size /= risk_widen
        base_ask_size /= risk_widen

        # Inventory skew (reduce size on the side that increases exposure)
        exposure_ratio = (position * current_price) / max_position_value  # [-1..1]
        long_bias = max(0.0, exposure_ratio)
        short_bias = max(0.0, -exposure_ratio)
        size_bias = self.inventory_skew_strength
        bid_size_mult = max(0.1, 1.0 - long_bias * size_bias + short_bias * size_bias)
        ask_size_mult = max(0.1, 1.0 - short_bias * size_bias + long_bias * size_bias)

        # If already at exposure limit on a side, stop adding orders that increase exposure
        disable_bids = long_bias >= 0.98
        disable_asks = short_bias >= 0.98

        web_depth = self.calculate_dynamic_web_depth(volatility_score, trend_strength)
        bid_size = max(self.min_size, base_bid_size * bid_size_mult)
        ask_size = max(self.min_size, base_ask_size * ask_size_mult)
        self.trade_params = {
            'bid_spread': bid_spread,
            'ask_spread': ask_spread,
            'profit_spread': profit_spread,
            'bid_size': 0.0 if disable_bids else bid_size,
            'ask_size': 0.0 if disable_asks else ask_size,
            'web_depth': web_depth
        }
    
    def update_market_indicators(self, df: pd.DataFrame, candle_index: int):
        """Update market indicators for dynamic parameter calculation"""
        lookback_size = self.prediction_module.lookback_size if self.prediction_module else 120
        if candle_index < lookback_size:  # Need enough data for indicators
            return
            
        # Get ATR
        self.current_atr = df['atr_long'].iloc[candle_index]
        # self.print(f"ATR: {self.current_atr}")
        
        # Get Bollinger Bands
        self.bb_upper = df['bb_upper_long'].iloc[candle_index]
        self.bb_lower = df['bb_lower_long'].iloc[candle_index]
        self.bb_middle = (self.bb_upper + self.bb_lower) / 2
        
        # Get current price
        current_price = df['close'].iloc[candle_index]
        
        # Calculate BB position (0 = at lower band, 1 = at upper band)
        if (self.bb_upper - self.bb_lower) > 0:
            self.bb_position = (current_price - self.bb_lower) / (self.bb_upper - self.bb_lower)
        else:
            self.print(f"WTF: BB upper: {self.bb_upper}, BB lower: {self.bb_lower}")
        # self.print(f"BB position: {self.bb_position}")

    def calculate_dynamic_web_depth(self, volatility_score: float, trend_strength: float) -> int:
        """Calculate dynamic web depth based on market conditions"""
        
        # Base depth
        base_depth = self.min_web_depth
        
        # Increase depth for high volatility (more orders to capture moves)
        volatility_multiplier = 1.0 + volatility_score * 0.5  # 1.0 to 1.5x
        
        # Increase depth for strong trends (longer moves expected)
        trend_multiplier = 1.0 + abs(trend_strength) * 0.3  # 1.0 to 1.3x
        
        # Calculate final depth
        dynamic_depth = int(base_depth * volatility_multiplier * trend_multiplier)
        
        # Clamp to min/max
        return max(self.min_web_depth, min(self.max_web_depth, dynamic_depth))
    
    def compare_params(self, last_params: Dict[str, float], new_params: Dict[str, float]) -> bool:
        """Compare trading parameters"""
        if last_params is None:
            return True
        params_change = sum([abs(last_params[k] - new_params[k]) / abs(last_params[k]) for k in last_params if last_params[k] != 0])
        self.print(f"Params change: {params_change}")
        if params_change > 0.1:
            self.print(f"Params changed: {last_params} -> {new_params}")
            return True
        return False

    def create_order_web(self, 
                         current_price: float, 
                         current_time: pd.Timestamp, 
                         last_executed_order: Order,
                         position: float,
                         balance: float,
                         prediction: PredictionResult,
                         risk_widen: float):
        """Create a new order web around the current price"""
        last_params = self.trade_params.copy() if self.trade_params else None
        self.calculate_trading_parameters(current_price,
                                        prediction.regime,
                                        prediction.volatility_score,
                                        prediction.trend_strength,
                                        position,
                                        balance,
                                        risk_widen)
        
        if not self.compare_params(last_params, self.trade_params):
            self.trade_params = last_params
            return [], []
        self.print(f"Trade params: {self.trade_params}")
        # Clear existing orders
        bid_orders = []
        ask_orders = []
        
        params = self.trade_params
        web_depth = self.trade_params['web_depth']
        # self.print(f"{self.trade_params=}")
        # Check if we have a position (indicating previous executions)
        if last_executed_order:
            # We have a position - place orders based on last execution
            if last_executed_order.order_type == OrderType.BID:
                # Last execution was a bid (we're long) - place profit-taking ask and market-making bid
                first_ask_price = last_executed_order.price * (1 + params['profit_spread'])
                if first_ask_price < current_price:
                    first_ask_price = current_price * (1 + params['ask_spread'])
                first_bid_price = current_price * (1 - params['bid_spread'])
                # Cap profit-taking size to a fraction of current position to avoid flips
                if position > 0:
                    profit_ask_size = min(params['ask_size'], position)
                else:
                    profit_ask_size = params['ask_size']
                params = dict(params)
                params['profit_ask_size'] = profit_ask_size
                # self.print(f"Last order bid:Profit ask at {first_ask_price:.2f}, Market bid at {first_bid_price:.2f}")
            elif last_executed_order.order_type == OrderType.ASK:
                # Last execution was an ask (we're short) - place profit-taking bid and market-making ask
                first_bid_price = last_executed_order.price * (1 - params['profit_spread'])
                if first_bid_price > current_price:
                    first_bid_price = current_price * (1 - params['bid_spread'])
                first_ask_price = current_price * (1 + params['ask_spread'])
                if position < 0:
                    profit_bid_size = min(params['bid_size'], abs(position))
                else:
                    profit_bid_size = params['bid_size']
                params = dict(params)
                params['profit_bid_size'] = profit_bid_size
                # self.print(f"Last order ask: Profit bid at {first_bid_price:.2f}, Market ask at {first_ask_price:.2f}")
        else:
            # No position - initial web placement
            first_bid_price = current_price * (1 - params['profit_spread'] / 2)
            first_ask_price = current_price * (1 + params['profit_spread'] / 2)
            # self.print(f"FLAT position: Initial bid at {first_bid_price:.2f}, ask at {first_ask_price:.2f}")
            # Calculate base spacing using ATR for additional orders
            # base_spacing = self.current_atr * 0.1 if self.current_atr > 0 else current_price * 0.001
            # Create bid orders (below first_bid_price)
        for i in range(web_depth):
            if i == 0:
                # First bid at calculated price
                bid_price = first_bid_price
                last_bid_price = first_bid_price
            else:
                # Progressive spacing for additional bids
                bid_price = last_bid_price * (1 - params['bid_spread'])
                last_bid_price = bid_price

            # Create bid order
            if params['bid_size'] > 0:
                if i == 0 and last_executed_order and last_executed_order.order_type == OrderType.ASK:
                    bid_size = params.get('profit_bid_size', params['bid_size'])  
                else:
                    bid_size = params['bid_size']
                bid_order = Order(
                    client_id=self.next_order_id,
                    order_type=OrderType.BID,
                    price=bid_price,
                    size=bid_size,
                    timestamp=current_time
                )
                bid_orders.append(bid_order)
                self.next_order_id += 1
        
        # Create ask orders (above first_ask_price)
        for i in range(web_depth):
            if i == 0:
                # First ask at calculated price
                ask_price = first_ask_price
                last_ask_price = first_ask_price
            else:
                # Progressive spacing for additional asks
                ask_price = last_ask_price * (1 + params['ask_spread'])
                last_ask_price = ask_price
            
            # Ensure minimum spacing between orders
            
            # Create ask order
            if params['ask_size'] > 0:
                if i == 0 and last_executed_order and last_executed_order.order_type == OrderType.BID:
                    ask_size = params.get('profit_ask_size', params['ask_size'])  
                else:
                    ask_size = params['ask_size']
                ask_order = Order(
                    client_id=self.next_order_id,
                    order_type=OrderType.ASK,
                    price=ask_price,
                    size=ask_size,
                    timestamp=current_time
                )
                ask_orders.append(ask_order)
                self.next_order_id += 1
        return bid_orders, ask_orders
    
    def expand_web_side(self, 
                        side: OrderType, 
                        order_price: float, 
                        current_time: pd.Timestamp, 
                        position: float,
                        bid_orders: list[Order],
                        ask_orders: list[Order]):
        """Add new orders to expand the web on the specified side"""
        
        # Get current parameters
        params = self._get_current_params()
        
        # Calculate base spacing using ATR
        # self.print(f"Expanding web side: {side}, order price: {order_price}")
        # Add safety buffer to prevent immediate execution
        if position > 0:
            top_ask_size = min(params['ask_size'], position)
            top_bid_size = params['bid_size']
        elif position < 0:
            top_ask_size = params['ask_size']
            top_bid_size = min(params['bid_size'], abs(position))
        else:
            top_ask_size = params['ask_size']
            top_bid_size = params['bid_size']
        if side == OrderType.BID:
            # Add new low bid order
            last_bid_web_price = min([x.price for x in bid_orders])
            new_bid_price = last_bid_web_price * (1 - params['bid_spread'])
            # self.print(f"Adding new low bid order: {new_bid_price}")
            bid_orders.append(Order(
                client_id=self.next_order_id,
                order_type=OrderType.BID,
                price=new_bid_price,
                size=params['bid_size'],
                timestamp=current_time
            ))
            self.next_order_id += 1
            
            # Add new top ask order
            new_ask_price = order_price * (1 + params['profit_spread'])
            # self.print(f"Adding new top ask order: {new_ask_price}")
            # Remember previous farthest ask so we don't delete the newly added profit-taking ask
            ask_orders.append(Order(
                client_id=self.next_order_id,
                order_type=OrderType.ASK,
                price=new_ask_price,
                size=top_ask_size,
                timestamp=current_time
            ))
            self.next_order_id += 1
            
            # Delete previous farthest ask (keep the new profit-taking ask)
            prev_max_ask = max([x.price for x in ask_orders]) if ask_orders else None
            if prev_max_ask is not None:
                for o in ask_orders:
                    if o.price == prev_max_ask and o.price != new_ask_price:
                        o.to_delete = True
                        # self.print(f"Deleted previous farthest ask order: {o.price}")
                        break

        elif side == OrderType.ASK:
            # Add new low ask order
            last_ask_web_price = max([x.price for x in ask_orders])
            new_ask_price = last_ask_web_price * (1 + params['ask_spread'])
            # self.print(f"Adding new low ask order: {new_ask_price}"
            ask_orders.append(Order(
                client_id=self.next_order_id,
                order_type=OrderType.ASK,
                price=new_ask_price,
                size=params['ask_size'],
                timestamp=current_time
            ))
            self.next_order_id += 1
            
            # Add new top bid order
            new_bid_price = order_price * (1 - params['profit_spread'])
            # self.print(f"Adding new top bid order: {new_bid_price}")
            bid_orders.append(Order(
                client_id=self.next_order_id,
                order_type=OrderType.BID,
                price=new_bid_price,
                size=top_bid_size,
                timestamp=current_time
            ))
            self.next_order_id += 1
            
            # Delete previous farthest bid (keep the new profit-taking bid)
            prev_min_bid = min([x.price for x in bid_orders]) if bid_orders else None
            if prev_min_bid is not None:
                for o in bid_orders:
                    if o.price == prev_min_bid and o.price != new_bid_price:
                        o.to_delete = True
                        # self.print(f"Deleted previous farthest bid order: {o.price}")
                        break
        return bid_orders, ask_orders
    