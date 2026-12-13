from dataclasses import dataclass


@dataclass(frozen=True)
class IndexConfig:
    key: str
    display: str
    token: str
    symbol: str
    exchange: str
    option_exchange: str
    underlying_name: str
    strike_step: int
    vix_token: str = "99926017"
    vix_symbol: str = "INDIA VIX"


# Index tokens are broker instrument identifiers, not guessed from option contracts.
# Confirm token availability from the current Angel One scrip master before trading.
INDICES = {
    "NIFTY": IndexConfig(
        key="NIFTY", display="NIFTY 50", token="99926000", symbol="Nifty 50",
        exchange="NSE", option_exchange="NFO", underlying_name="NIFTY", strike_step=50,
    ),
    "BANKNIFTY": IndexConfig(
        key="BANKNIFTY", display="NIFTY BANK", token="99926009", symbol="Nifty Bank",
        exchange="NSE", option_exchange="NFO", underlying_name="BANKNIFTY", strike_step=100,
    ),
    "SENSEX": IndexConfig(
        key="SENSEX", display="SENSEX", token="99919000", symbol="SENSEX",
        exchange="BSE", option_exchange="BFO", underlying_name="SENSEX", strike_step=100,
    ),
}

MASTER_URL = "https://margincalculator.angelone.in/OpenAPI_File/files/OpenAPIScripMaster.json"
IST_NAME = "Asia/Kolkata"
