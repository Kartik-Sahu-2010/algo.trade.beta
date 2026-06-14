"""Custom exceptions for the trading system."""


class AlgoTradingError(Exception):
    """Base exception for all algo-trading errors."""


class DataError(AlgoTradingError):
    """Raised when data fetching or parsing fails."""


class StrategyError(AlgoTradingError):
    """Raised when strategy logic encounters an invalid state."""


class RiskViolationError(AlgoTradingError):
    """Raised when a trade is rejected by the risk manager."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(f"Risk violation: {reason}")


class BrokerError(AlgoTradingError):
    """Raised when a broker operation fails."""


class LiveTradingNotEnabledError(AlgoTradingError):
    """Raised when live order placement is attempted without the safety gate."""

    def __init__(self) -> None:
        super().__init__(
            "Live trading is disabled. Set ENABLE_LIVE_TRADING=true in your .env "
            "and set mode=LIVE in strategy config to enable it."
        )


class InsufficientDataError(AlgoTradingError):
    """Raised when there is not enough historical data to run strategy."""


class ConfigurationError(AlgoTradingError):
    """Raised for invalid configuration."""


class LookaheadBiasError(AlgoTradingError):
    """Internal guard — raised if future data is accidentally accessed."""
