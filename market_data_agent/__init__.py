"""A budget-aware agent that sources and validates equity market data.

Retrieves a quote for a ticker from several free providers, cross-references
them to judge data quality, uses Claude to decide what to query next and which
figure to trust, and stops when a self-imposed budget is reached — then reports
exactly what the run cost.
"""

__version__ = "1.0.0"
