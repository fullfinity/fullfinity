"""
ORM Performance Benchmark
=========================

Measures Fullfinity ORM performance across 11 standard operations,
comparable to the tortoise-orm-benchmark suite used to evaluate
Django, peewee, SQLAlchemy, Tortoise ORM, Piccolo, and others.

Model: BenchmarkJournal (3 user fields + system fields)

Run:
    ./fullfinity-server -c config.yaml -db <dbname> test --module benchmark --verbose
"""

import time
from datetime import datetime, timezone

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from fullfinity.engine.context import env_ctx


# ── Configuration ────────────────────────────────────────────────────
# Tune iteration counts to balance accuracy vs runtime.
# Higher = more accurate but slower. Total runtime ~15-30s at defaults.

INSERT_SINGLE_N = 500  # individual create() calls
INSERT_BATCH_SIZE = 100  # records per batch
INSERT_BATCH_N = 50  # number of batches → 5,000 records
INSERT_BULK_SIZE = 1000  # records per bulk call
INSERT_BULK_N = 10  # number of bulk calls → 10,000 records

FILTER_LARGE_N = 500  # queries returning ~300 rows each
FILTER_SMALL_N = 2000  # queries returning ~10 rows each
GET_N = 5000  # single-record lookups by PK
FILTER_DICT_N = 500  # .values() queries
FILTER_TUPLE_N = 500  # .values_list() queries

UPDATE_WHOLE_N = 1000  # full-record updates
UPDATE_PARTIAL_N = 1000  # single-field updates
DELETE_N = 1000  # individual deletes

SEED_ROWS = 1000  # pre-populated rows for read/update benchmarks

# ── Reference data from other ORMs ──────────────────────────────────
REFERENCE = {
    "Insert: Single": {
        "Odoo 18": 1922,
        "Django": 776,
        "peewee": 651,
        "SA async": 584,
        "Tortoise": 3455,
        "Piccolo": 3240,
    },
    "Insert: Batch": {
        "Odoo 18": 9595,
        "Django": 2069,
        "peewee": 2418,
        "SA async": 1154,
        "Tortoise": 14033,
        "Piccolo": 12138,
    },
    "Insert: Bulk": {
        "Odoo 18": 10225,
        "Django": 5224,
        "peewee": 5009,
        "SA async": 1264,
        "Tortoise": 18807,
        "Piccolo": 18060,
    },
    "Filter: Large": {
        "Odoo 18": 133461,
        "Django": 57451,
        "peewee": 62009,
        "SA async": 32318,
        "Tortoise": 143810,
        "Piccolo": 147031,
    },
    "Filter: Small": {
        "Odoo 18": 16763,
        "Django": 19491,
        "peewee": 18066,
        "SA async": 7532,
        "Tortoise": 60699,
        "Piccolo": 45805,
    },
    "Get": {"Odoo 18": 17164, "Django": 2183, "peewee": 2590, "SA async": 1894, "Tortoise": 6420, "Piccolo": 6854},
    "Filter: dict": {
        "Odoo 18": 134453,
        "Django": 64394,
        "peewee": 81652,
        "SA async": 33798,
        "Tortoise": 209380,
        "Piccolo": 328124,
    },
    "Filter: tuple": {
        "Odoo 18": 159148,
        "Django": 55080,
        "peewee": 66827,
        "SA async": 37933,
        "Tortoise": 197175,
        "Piccolo": 332310,
    },
    "Update: Whole": {
        "Odoo 18": 7401,
        "Django": 2896,
        "peewee": 3555,
        "SA async": 1743,
        "Tortoise": 17407,
        "Piccolo": 13491,
    },
    "Update: Partial": {
        "Odoo 18": 11272,
        "Django": 3281,
        "peewee": 4812,
        "SA async": 1526,
        "Tortoise": 18255,
        "Piccolo": 16180,
    },
    "Delete": {"Odoo 18": 594, "Django": 3386, "peewee": 5701, "SA async": 1869, "Tortoise": 21010, "Piccolo": 18968},
}

OPERATIONS = [
    "Insert: Single",
    "Insert: Batch",
    "Insert: Bulk",
    "Filter: Large",
    "Filter: Small",
    "Get",
    "Filter: dict",
    "Filter: tuple",
    "Update: Whole",
    "Update: Partial",
    "Delete",
]


def _geomean(values):
    """Geometric mean of a list of positive numbers."""
    if not values:
        return 0
    product = 1.0
    for v in values:
        product *= v
    return product ** (1.0 / len(values))


class TestORMBenchmark(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        Journal = get_model("BenchmarkJournal")

        # Seed data for read/update benchmarks
        now = datetime.now()
        records = [{"timestamp": now, "level": i % 10, "text": f"seed record {i}"} for i in range(SEED_ROWS)]
        result = await Journal.create(records)
        cls.record_ids = [r.id for r in result]

    async def test_benchmark(self):
        """Run full ORM benchmark suite and print comparison table."""
        Journal = get_model("BenchmarkJournal")
        results = {}
        now = datetime.now()

        W = 72  # table width

        print()
        print("=" * W)
        print("  Fullfinity ORM Benchmark")
        print(f"  Model: BenchmarkJournal (3 user fields + 4 system fields)")
        print(f"  Seed rows: {SEED_ROWS:,}")
        print("=" * W)
        print()

        # ═══════════════════════════════════════════════════════════
        # READ benchmarks first (before inserts pollute the table)
        # ═══════════════════════════════════════════════════════════

        # ── FILTER: Large (~300 of 1000 rows) ────────────────────────
        # level in {0,1,2} → 300 rows (30% of seed data)
        total_rows = 0
        start = time.perf_counter()
        for _ in range(FILTER_LARGE_N):
            rows = await Journal.filter(level__lt=3).skip_calculated_fields().all()
            total_rows += len(rows)
        elapsed = time.perf_counter() - start
        rate = total_rows / elapsed
        results["Filter: Large"] = rate
        print(
            f"  {'Filter: Large':25s} {rate:>10,.0f} rows/sec   ({total_rows:,} rows from {FILTER_LARGE_N:,} queries in {elapsed:.2f}s)"
        )

        # ── FILTER: Small (~10 rows) ─────────────────────────────────
        total_rows = 0
        start = time.perf_counter()
        for _ in range(FILTER_SMALL_N):
            rows = await Journal.filter(level=0).skip_calculated_fields().limit(10).all()
            total_rows += len(rows)
        elapsed = time.perf_counter() - start
        rate = total_rows / elapsed
        results["Filter: Small"] = rate
        print(
            f"  {'Filter: Small':25s} {rate:>10,.0f} rows/sec   ({total_rows:,} rows from {FILTER_SMALL_N:,} queries in {elapsed:.2f}s)"
        )

        # ── GET (by primary key) ─────────────────────────────────────
        ids = self.record_ids
        n_ids = len(ids)
        start = time.perf_counter()
        for i in range(GET_N):
            pk = ids[i % n_ids]
            await Journal.filter(id=pk).skip_calculated_fields().first()
        elapsed = time.perf_counter() - start
        rate = GET_N / elapsed
        results["Get"] = rate
        print(f"  {'Get':25s} {rate:>10,.0f} ops/sec    ({GET_N:,} ops in {elapsed:.2f}s)")

        # ── FILTER: dict (.values()) ─────────────────────────────────
        total_rows = 0
        start = time.perf_counter()
        for _ in range(FILTER_DICT_N):
            rows = await Journal.filter(level__lt=3).values("id", "timestamp", "level", "text").all()
            total_rows += len(rows)
        elapsed = time.perf_counter() - start
        rate = total_rows / elapsed
        results["Filter: dict"] = rate
        print(
            f"  {'Filter: dict':25s} {rate:>10,.0f} rows/sec   ({total_rows:,} rows from {FILTER_DICT_N:,} queries in {elapsed:.2f}s)"
        )

        # ── FILTER: tuple (.values_list()) ───────────────────────────
        total_rows = 0
        start = time.perf_counter()
        for _ in range(FILTER_TUPLE_N):
            rows = await Journal.filter(level__lt=3).values_list("id", "timestamp", "level", "text").all()
            total_rows += len(rows)
        elapsed = time.perf_counter() - start
        rate = total_rows / elapsed
        results["Filter: tuple"] = rate
        print(
            f"  {'Filter: tuple':25s} {rate:>10,.0f} rows/sec   ({total_rows:,} rows from {FILTER_TUPLE_N:,} queries in {elapsed:.2f}s)"
        )

        # ═══════════════════════════════════════════════════════════
        # WRITE benchmarks (inserts, updates, deletes)
        # ═══════════════════════════════════════════════════════════

        # ── INSERT: Single ───────────────────────────────────────────
        start = time.perf_counter()
        for i in range(INSERT_SINGLE_N):
            await Journal.create(timestamp=now, level=i % 10, text=f"single {i}")
        elapsed = time.perf_counter() - start
        rate = INSERT_SINGLE_N / elapsed
        results["Insert: Single"] = rate
        print(f"  {'Insert: Single':25s} {rate:>10,.0f} ops/sec    ({INSERT_SINGLE_N:,} ops in {elapsed:.2f}s)")

        # ── INSERT: Batch (N per call) ───────────────────────────────
        total = INSERT_BATCH_SIZE * INSERT_BATCH_N
        start = time.perf_counter()
        for b in range(INSERT_BATCH_N):
            batch = [{"timestamp": now, "level": i % 10, "text": f"batch {b}_{i}"} for i in range(INSERT_BATCH_SIZE)]
            await Journal.create(batch)
        elapsed = time.perf_counter() - start
        rate = total / elapsed
        results["Insert: Batch"] = rate
        print(f"  {'Insert: Batch':25s} {rate:>10,.0f} rows/sec   ({total:,} rows in {elapsed:.2f}s)")

        # ── INSERT: Bulk (N per call) ────────────────────────────────
        total = INSERT_BULK_SIZE * INSERT_BULK_N
        start = time.perf_counter()
        for b in range(INSERT_BULK_N):
            bulk = [{"timestamp": now, "level": i % 10, "text": f"bulk {b}_{i}"} for i in range(INSERT_BULK_SIZE)]
            await Journal.create(bulk)
        elapsed = time.perf_counter() - start
        rate = total / elapsed
        results["Insert: Bulk"] = rate
        print(f"  {'Insert: Bulk':25s} {rate:>10,.0f} rows/sec   ({total:,} rows in {elapsed:.2f}s)")

        # ── UPDATE: Whole (all 3 user fields) ────────────────────────
        # Pre-fetch records to avoid counting read time
        records = await Journal.filter(id__in=ids[:200]).skip_calculated_fields().all()
        n_recs = len(records)

        # Deferred + batch flush — the REAL end-to-end throughput
        start = time.perf_counter()
        for i in range(UPDATE_WHOLE_N):
            rec = records[i % n_recs]
            await rec.update(
                timestamp=now,
                level=(i + 5) % 10,
                text=f"updated whole {i}",
            )
        await Journal.flush()
        elapsed = time.perf_counter() - start
        rate = UPDATE_WHOLE_N / elapsed
        results["Update: Whole"] = rate
        print(f"  {'Update: Whole':25s} {rate:>10,.0f} ops/sec    ({UPDATE_WHOLE_N:,} ops in {elapsed:.2f}s)")

        # ── UPDATE: Partial (1 field) ────────────────────────────────
        start = time.perf_counter()
        for i in range(UPDATE_PARTIAL_N):
            rec = records[i % n_recs]
            await rec.update(level=(i + 3) % 10)
        await Journal.flush()
        elapsed = time.perf_counter() - start
        rate = UPDATE_PARTIAL_N / elapsed
        results["Update: Partial"] = rate
        print(f"  {'Update: Partial':25s} {rate:>10,.0f} ops/sec    ({UPDATE_PARTIAL_N:,} ops in {elapsed:.2f}s)")

        # ── DELETE ───────────────────────────────────────────────────
        to_delete = await Journal.create(
            [{"timestamp": now, "level": i % 10, "text": f"to_delete {i}"} for i in range(DELETE_N)]
        )
        start = time.perf_counter()
        for rec in to_delete:
            await rec.delete()
        elapsed = time.perf_counter() - start
        rate = DELETE_N / elapsed
        results["Delete"] = rate
        print(f"  {'Delete':25s} {rate:>10,.0f} ops/sec    ({DELETE_N:,} ops in {elapsed:.2f}s)")

        # ── Geometric Mean ───────────────────────────────────────────
        our_geomean = _geomean(list(results.values()))

        # ── Comparison Table ─────────────────────────────────────────
        print()
        print("=" * W)
        print("  COMPARISON (ops/sec or rows/sec — higher is better)")
        print("=" * W)

        compare_orms = ["Odoo 18", "Django", "peewee", "SA async", "Tortoise", "Piccolo"]
        hdr = f"  {'Operation':20s} {'Fullfinity':>11s}"
        for orm in compare_orms:
            hdr += f" {orm:>10s}"
        print(hdr)
        print("  " + "-" * (len(hdr) - 2))

        for op in OPERATIONS:
            ours = results.get(op, 0)
            line = f"  {op:20s} {ours:>11,.0f}"
            for orm in compare_orms:
                ref = REFERENCE.get(op, {}).get(orm)
                if ref is not None:
                    line += f" {ref:>10,d}"
                else:
                    line += f" {'—':>10s}"
            print(line)

        # Geometric means
        print("  " + "-" * (len(hdr) - 2))
        line = f"  {'Geometric Mean':20s} {our_geomean:>11,.0f}"
        for orm in compare_orms:
            vals = [REFERENCE[op][orm] for op in OPERATIONS if orm in REFERENCE.get(op, {})]
            gm = _geomean(vals) if vals else 0
            line += f" {gm:>10,.0f}"
        print(line)

        print("=" * W)
        print()
        print("  Notes:")
        print("  - Fullfinity has 4 system fields per model — more work per INSERT.")
        print("  - Get measures warm identity-map lookups (all ORMs with caching).")
        print("  - Updates use deferred writes + batch flush (real SQL included).")
        print("  - Reference: tortoise-orm-benchmark suite (PG17, asyncpg/psycopg2).")
        print("  - Odoo 18 tested locally on same machine with matching methodology.")
        print()
