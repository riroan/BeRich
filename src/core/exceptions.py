class TradingBotError(Exception):
    """Base exception for trading bot"""
    pass


class BrokerError(TradingBotError):
    """Broker-related errors"""
    pass


class AuthenticationError(BrokerError):
    """Authentication failed"""
    pass


class OrderError(BrokerError):
    """Order submission/execution errors.

    ``code`` is the broker's error code when it gave one (KIS ``msg_cd``):
    a stable identity for the failure, unlike the message text.
    """

    def __init__(self, message: str = "", code: str | None = None):
        super().__init__(message)
        self.code = code


class OrderOutcomeUnknown(OrderError):
    """The order request went out and no answer came back (a timeout, a
    dropped connection). The order may or may not be at the broker — which
    is different from a refusal, and must not be answered by sending it
    again before that is known."""


class RiskLimitError(TradingBotError):
    """Risk limit exceeded"""
    pass


class ConfigurationError(TradingBotError):
    """Configuration errors"""
    pass


class DataError(TradingBotError):
    """Data-related errors"""
    pass
