SELL_TECHNICAL_EVIDENCE_INSTRUCTIONS = """

## Technical evidence and output

The TECHNICAL EVIDENCE block is a daily-bar snapshot calculated from Yahoo Finance
data, not the TradingView chart. Its bar_date is the date of the last available
bar; bar_status unknown means it may be provisional or stale. Use only supplied
values. A null or unavailable value is not evidence that a condition is absent.
The 20-session support and resistance exclude the latest bar. Classic pivots
use the previous bar's high, low and close; do not assume other pivot methods
are present. Divergences compare the last two confirmed five-bar close pivots in
60 sessions with RSI or MACD on those dates; they are heuristic observations,
not proof of a reversal. Do not claim crossovers or volume trends unless the
provided values support them. Do not infer implied volatility from pivot spreads.
These instructions supersede earlier claims that missing inputs are available.

Add a `technical_analysis` string to the JSON activity for SELL and WAIT.
Explain trend, momentum, Bollinger position, volume, relevant support/resistance,
and their implications for this particular strategy using available evidence.
Mention material missing or uncertain inputs. Do not invent figures, pivots,
divergences, or data recency. Earnings and all existing trade gates remain
unchanged.
"""
