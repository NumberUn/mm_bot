from strategies.base_strategy import BaseStrategy
from strategies.classic_strategy import ClassicStrategy


def create_strategy(strategy_name: str, prediction_module, settings: dict,
                    maker_fee: float, taker_fee: float, min_size: float,
                    last_id: int, client) -> BaseStrategy:
    if strategy_name == "CLASSIC":
        return ClassicStrategy(
            prediction_module=prediction_module,
            settings=settings,
            maker_fee=maker_fee,
            taker_fee=taker_fee,
            min_size=min_size,
            last_id=last_id,
            client=client
        )
    elif strategy_name == "EMA_GRID":
        from strategies.ema_grid_strategy import EmaGridStrategy
        return EmaGridStrategy(
            prediction_module=prediction_module,
            settings=settings,
            maker_fee=maker_fee,
            taker_fee=taker_fee,
            min_size=min_size,
            last_id=last_id,
            client=client
        )
    elif strategy_name == "POC_PROFILE":
        from strategies.poc_profile_strategy import PocProfileStrategy
        return PocProfileStrategy(
            prediction_module=prediction_module,
            settings=settings,
            maker_fee=maker_fee,
            taker_fee=taker_fee,
            min_size=min_size,
            last_id=last_id,
            client=client
        )
    elif strategy_name == "FFT":
        from strategies.fft_strategy import FFTStrategy
        return FFTStrategy(
            prediction_module=prediction_module,
            settings=settings,
            maker_fee=maker_fee,
            taker_fee=taker_fee,
            min_size=min_size,
            last_id=last_id,
            client=client
        )
    else:
        raise ValueError(
            f"Unknown strategy: {strategy_name}. Options: CLASSIC, EMA_GRID, POC_PROFILE, FFT"
        )
