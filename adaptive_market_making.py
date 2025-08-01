#!/usr/bin/env python3
"""
Enhanced Adaptive Market Making System
Implements aggressive grid-based strategy with dynamic risk management
"""

import math
from typing import Dict, List, Tuple
from dataclasses import dataclass
from prediction_module import PredictionResult, MarketRegime

@dataclass
class OrderLevel:
    """Represents a single order level in the grid"""
    price: float
    size: float
    side: str  # 'bid' or 'ask'
    order_type: str  # 'limit' or 'stop'
    level_id: int

@dataclass
class GridConfiguration:
    """Complete grid configuration for market making"""
    web_center: float
    web_width: float
    bid_levels: List[OrderLevel]
    ask_levels: List[OrderLevel]
    stop_loss_levels: List[OrderLevel]
    total_exposure: float
    max_position: float
    grid_spacing: float

class AdaptiveMarketMaker:
    """Enhanced adaptive market making system"""
    
    def __init__(self, 
                 deposit_value: float,
                 leverage: float,
                 max_risk_per_trade: float = 0.02,  # 2% max risk per trade
                 grid_levels: int = 10,  # Number of levels per side
                 stop_buffer: float = 0.001):  # 0.1% buffer for stops
        
        self.deposit_value = deposit_value
        self.leverage = leverage
        self.max_risk_per_trade = max_risk_per_trade
        self.grid_levels = grid_levels
        self.stop_buffer = stop_buffer
        
        # Calculate total available capital
        self.total_capital = deposit_value * leverage
        self.max_position_per_side = self.total_capital / 2  # Split between bid/ask
        
        # Risk management
        self.max_drawdown = 0.05  # 5% max drawdown
        self.position_threshold = 0.8  # 80% of max position triggers rebalancing
        
    def calculate_adaptive_order_web(self, prediction: PredictionResult) -> GridConfiguration:
        """Calculate adaptive order web based on prediction"""
        
        # Extract price targets
        atr_upper = prediction.price_targets['atr_upper']
        atr_lower = prediction.price_targets['atr_lower']
        bb_upper = prediction.price_targets['bb_upper']
        bb_lower = prediction.price_targets['bb_lower']
        support = prediction.price_targets['support']
        resistance = prediction.price_targets['resistance']
        
        # Calculate base ranges
        atr_center = (atr_upper + atr_lower) / 2
        atr_width = atr_upper - atr_lower
        bb_center = (bb_upper + bb_lower) / 2
        
        # Regime-specific web configuration
        web_center, web_width = self._calculate_web_parameters(
            prediction.regime, atr_center, atr_width, bb_center, prediction.confidence
        )
        
        # Calculate grid spacing based on volatility and trend strength
        grid_spacing = self._calculate_grid_spacing(
            prediction.volatility_score, 
            prediction.trend_strength, 
            atr_width
        )
        
        # Calculate order sizes based on available capital
        order_size = self._calculate_order_size(prediction.confidence)
        
        # Generate order levels
        bid_levels = self._generate_bid_levels(web_center, web_width, grid_spacing, order_size)
        ask_levels = self._generate_ask_levels(web_center, web_width, grid_spacing, order_size)
        
        # Generate stop-loss levels at S/R
        stop_loss_levels = self._generate_stop_loss_levels(support, resistance, order_size)
        
        return GridConfiguration(
            web_center=web_center,
            web_width=web_width,
            bid_levels=bid_levels,
            ask_levels=ask_levels,
            stop_loss_levels=stop_loss_levels,
            total_exposure=len(bid_levels + ask_levels) * order_size,
            max_position=self.max_position_per_side,
            grid_spacing=grid_spacing
        )
    
    def _calculate_web_parameters(self, regime: MarketRegime, atr_center: float, 
                                atr_width: float, bb_center: float, confidence: float) -> Tuple[float, float]:
        """Calculate web center and width based on regime"""
        
        if regime == MarketRegime.TRENDING_DOWN:
            web_center = atr_center - (atr_width * 0.1)  # Bearish bias
            web_width = atr_width * 0.7
        elif regime == MarketRegime.TRENDING_UP:
            web_center = atr_center + (atr_width * 0.1)  # Bullish bias
            web_width = atr_width * 0.7
        elif regime == MarketRegime.VOLATILE:
            web_center = atr_center
            web_width = atr_width * 0.9
        else:  # FLAT
            web_center = atr_center
            web_width = atr_width * 0.5
        
        # Confidence adjustment
        confidence_factor = confidence
        web_width *= (1.0 + (1.0 - confidence_factor) * 0.3)
        
        return web_center, web_width
    
    def _calculate_grid_spacing(self, volatility_score: float, trend_strength: float, atr_width: float) -> float:
        """Calculate optimal grid spacing based on volatility and trend strength"""
        
        # Base spacing from ATR
        base_spacing = atr_width / (self.grid_levels * 2)
        
        # Volatility adjustment (higher volatility = wider spacing)
        volatility_multiplier = 1.0 + (volatility_score * 0.5)
        
        # Trend strength adjustment (stronger trend = tighter spacing for momentum)
        trend_multiplier = 1.0 - (abs(trend_strength) * 0.3)
        
        # Final spacing
        grid_spacing = base_spacing * volatility_multiplier * trend_multiplier
        
        return max(grid_spacing, atr_width * 0.01)  # Minimum spacing
    
    def _calculate_order_size(self, confidence: float) -> float:
        """Calculate order size based on confidence and risk management"""
        
        # Base order size
        base_size = self.max_position_per_side / self.grid_levels
        
        # Confidence adjustment (higher confidence = larger orders)
        confidence_multiplier = 0.5 + (confidence * 0.5)  # 0.5 to 1.0
        
        # Risk adjustment (never exceed max risk)
        risk_adjusted_size = base_size * confidence_multiplier
        
        # Ensure we don't exceed total capital
        max_safe_size = self.total_capital * self.max_risk_per_trade
        
        return min(risk_adjusted_size, max_safe_size)
    
    def _generate_bid_levels(self, web_center: float, web_width: float, 
                           grid_spacing: float, order_size: float) -> List[OrderLevel]:
        """Generate bid order levels"""
        
        levels = []
        web_bid = web_center - (web_width / 2)
        
        for i in range(self.grid_levels):
            price = web_bid + (i * grid_spacing)
            level = OrderLevel(
                price=price,
                size=order_size,
                side='bid',
                order_type='limit',
                level_id=i
            )
            levels.append(level)
        
        return levels
    
    def _generate_ask_levels(self, web_center: float, web_width: float, 
                           grid_spacing: float, order_size: float) -> List[OrderLevel]:
        """Generate ask order levels"""
        
        levels = []
        web_ask = web_center + (web_width / 2)
        
        for i in range(self.grid_levels):
            price = web_ask - (i * grid_spacing)
            level = OrderLevel(
                price=price,
                size=order_size,
                side='ask',
                order_type='limit',
                level_id=i
            )
            levels.append(level)
        
        return levels
    
    def _generate_stop_loss_levels(self, support: float, resistance: float, 
                                 order_size: float) -> List[OrderLevel]:
        """Generate stop-loss orders at support/resistance levels"""
        
        levels = []
        
        # Stop-loss below support (for long positions)
        stop_bid = support * (1 - self.stop_buffer)
        levels.append(OrderLevel(
            price=stop_bid,
            size=order_size * 2,  # Larger size for protection
            side='bid',
            order_type='stop',
            level_id=-1
        ))
        
        # Stop-loss above resistance (for short positions)
        stop_ask = resistance * (1 + self.stop_buffer)
        levels.append(OrderLevel(
            price=stop_ask,
            size=order_size * 2,  # Larger size for protection
            side='ask',
            order_type='stop',
            level_id=-2
        ))
        
        return levels
    
    def calculate_dynamic_spreads(self, prediction: PredictionResult) -> Dict[str, float]:
        """Calculate dynamic spreads based on trend strength and volatility"""
        
        # Base spread calculation
        atr_width = prediction.price_targets['atr_upper'] - prediction.price_targets['atr_lower']
        base_spread = atr_width * 0.1  # 10% of ATR as base spread
        
        # Volatility adjustment (higher volatility = wider spread)
        volatility_multiplier = 1.0 + (prediction.volatility_score * 0.5)
        
        # Trend strength adjustment (stronger trend = asymmetric spread)
        trend_strength = prediction.trend_strength
        if abs(trend_strength) > 0.3:
            # Asymmetric spread based on trend direction
            if trend_strength > 0:  # Bullish trend
                bid_spread = base_spread * volatility_multiplier * 0.8  # Tighter bid
                ask_spread = base_spread * volatility_multiplier * 1.2  # Wider ask
            else:  # Bearish trend
                bid_spread = base_spread * volatility_multiplier * 1.2  # Wider bid
                ask_spread = base_spread * volatility_multiplier * 0.8  # Tighter ask
        else:
            # Symmetric spread for weak trends
            bid_spread = base_spread * volatility_multiplier
            ask_spread = base_spread * volatility_multiplier
        
        return {
            'bid_spread': bid_spread,
            'ask_spread': ask_spread,
            'base_spread': base_spread,
            'volatility_multiplier': volatility_multiplier,
            'trend_asymmetry': abs(trend_strength) if abs(trend_strength) > 0.3 else 0
        }
    
    def get_market_making_instructions(self, prediction: PredictionResult) -> Dict:
        """Generate complete market making instructions"""
        
        # Calculate grid configuration
        grid_config = self.calculate_adaptive_order_web(prediction)
        
        # Calculate dynamic spreads
        spreads = self.calculate_dynamic_spreads(prediction)
        
        # Risk assessment
        risk_assessment = self._assess_risk(prediction, grid_config)
        
        return {
            'grid_configuration': grid_config,
            'spreads': spreads,
            'risk_assessment': risk_assessment,
            'recommended_action': prediction.recommended_action,
            'regime': prediction.regime,
            'confidence': prediction.confidence,
            'timestamp': prediction.timestamp
        }
    
    def _assess_risk(self, prediction: PredictionResult, grid_config: GridConfiguration) -> Dict:
        """Assess risk level of current configuration"""
        
        # Calculate exposure ratio
        exposure_ratio = grid_config.total_exposure / self.total_capital
        
        # Calculate potential loss at S/R levels
        max_loss = grid_config.total_exposure * 0.1  # Assume 10% max loss per level
        
        # Risk score (0-1, higher = more risky)
        risk_score = min(1.0, exposure_ratio + (prediction.volatility_score * 0.3))
        
        # Risk level classification
        if risk_score < 0.3:
            risk_level = "LOW"
        elif risk_score < 0.6:
            risk_level = "MEDIUM"
        else:
            risk_level = "HIGH"
        
        return {
            'risk_score': risk_score,
            'risk_level': risk_level,
            'exposure_ratio': exposure_ratio,
            'max_potential_loss': max_loss,
            'recommendation': self._get_risk_recommendation(risk_score, prediction.regime)
        }
    
    def _get_risk_recommendation(self, risk_score: float, regime: MarketRegime) -> str:
        """Get risk management recommendation"""
        
        if risk_score > 0.8:
            return "REDUCE_POSITION_SIZE"
        elif risk_score > 0.6:
            return "INCREASE_STOP_LOSSES"
        elif regime == MarketRegime.VOLATILE:
            return "WIDEN_SPREADS"
        elif regime == MarketRegime.BREAKOUT:
            return "CLOSE_POSITIONS"
        else:
            return "CONTINUE_NORMAL" 