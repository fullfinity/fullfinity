from fullfinity.engine.base import *


class BenchmarkJournal(Model):
    """Simple model for ORM benchmarking.

    Mirrors the standard Journal model used by tortoise-orm-benchmark
    and other ORM comparison suites: 3 user fields (timestamp, level, text).

    Note: Fullfinity adds system fields (created_date, updated_date,
    identifier, active) automatically, which adds overhead vs bare ORMs.
    """

    _verbose_name = "Benchmark Journal"

    timestamp = Datetime(index=True)
    level = Integer(index=True)
    text = Char(max_length=255)
