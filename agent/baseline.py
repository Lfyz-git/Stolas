"""Protected per-series throughput baseline; independent of legacy result formats."""
from dataclasses import dataclass
import math
import time


@dataclass(frozen=True)
class BaselinePolicy:
    window_days: int = 30
    calibration_days: int = 7
    min_samples: int = 40
    quantile: float = 0.90
    normal_ratio: float = 0.80
    warning_ratio: float = 0.60
    degraded_ratio: float = 0.40

    def __post_init__(self):
        if not (0 < self.calibration_days <= self.window_days and self.min_samples >= 2
                and 0 < self.quantile <= 1
                and 0 < self.degraded_ratio < self.warning_ratio < self.normal_ratio <= 1):
            raise ValueError("Invalid baseline policy")


class Baselines:
    """Use the Core's existing SQLite connection factory; no historical import."""
    def __init__(self, store, policy=None):
        self.store = store
        self.policy = policy or BaselinePolicy()
        with store.connect() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS baseline_samples (
                series TEXT NOT NULL, sample_id TEXT NOT NULL, measured REAL NOT NULL,
                mbps REAL NOT NULL, PRIMARY KEY(series, sample_id))""")
            db.execute("""CREATE INDEX IF NOT EXISTS baseline_samples_window
                ON baseline_samples(series, measured)""")
            db.execute("""CREATE TABLE IF NOT EXISTS baseline_state (
                series TEXT PRIMARY KEY, first_valid REAL NOT NULL,
                reference REAL, evaluated_day INTEGER)""")

    def get(self, series):
        with self.store.connect() as db:
            row = db.execute("SELECT reference FROM baseline_state WHERE series=?",
                             (series,)).fetchone()
        return row[0] if row else None

    def observe(self, series, sample_id, mbps, eligible, now=None):
        """Only verified, completed measurements enter the calibration window."""
        if not eligible:
            return self.get(series)
        now = time.time() if now is None else now
        if not math.isfinite(mbps) or mbps <= 0 or not math.isfinite(now):
            raise ValueError("Invalid throughput sample")
        p = self.policy
        day = int(now // 86400)
        cutoff = now - p.window_days * 86400
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("""INSERT OR IGNORE INTO baseline_state(series,first_valid)
                VALUES (?,?)""", (series, now))
            db.execute("""INSERT OR IGNORE INTO baseline_samples
                (series,sample_id,measured,mbps) VALUES (?,?,?,?)""",
                       (series, sample_id, now, mbps))
            db.execute("DELETE FROM baseline_samples WHERE measured<?", (cutoff,))
            first, previous, evaluated = db.execute(
                "SELECT first_valid,reference,evaluated_day FROM baseline_state WHERE series=?",
                (series,)).fetchone()
            if now - first < p.calibration_days * 86400:
                return previous
            if evaluated is not None and day <= evaluated:
                return previous
            values = [row[0] for row in db.execute(
                """SELECT mbps FROM baseline_samples WHERE series=? AND measured>=?
                   AND measured<=? ORDER BY mbps""", (series, cutoff, now))]
            if len(values) < p.min_samples:
                return previous
            candidate = values[math.ceil(p.quantile * len(values)) - 1]
            reference = candidate if previous is None else max(previous, candidate)
            db.execute("UPDATE baseline_state SET reference=?,evaluated_day=? WHERE series=?",
                       (reference, day, series))
            return reference

    def reset(self, series):
        """Explicit administrative recalibration; never called automatically."""
        with self.store.connect() as db:
            db.execute("DELETE FROM baseline_samples WHERE series=?", (series,))
            db.execute("DELETE FROM baseline_state WHERE series=?", (series,))


def grade(mbps, reference, policy=None):
    if reference is None:
        return None
    if not math.isfinite(reference) or reference <= 0:
        raise ValueError("Invalid reference")
    p = policy or BaselinePolicy()
    ratio = mbps / reference
    if ratio >= p.normal_ratio:
        status = "normal"
    elif ratio >= p.warning_ratio:
        status = "warning"
    elif ratio >= p.degraded_ratio:
        status = "degraded"
    else:
        status = "critical"
    return {"reference_mbps": reference, "ratio": ratio, "status": status}


def evaluate_direction(samples, nominal, policy=None):
    """Samples represent one node/direction/cycle.

    Each sample supplies operator, mbps, eligible and historical_mbps.
    Operator is a configured independent network, not an arbitrary hostname.
    Result separates capacity evidence from per-provider health.
    """
    p = policy or BaselinePolicy()
    if not math.isfinite(nominal) or nominal <= 0:
        raise ValueError("Invalid nominal capacity")
    evaluated = []
    healthy_capacity = False
    low_operators = set()
    low_samples = []
    valid = 0
    calibrated = 0
    for sample in samples:
        item = dict(sample)
        speed = sample.get("mbps")
        if (not sample.get("eligible") or not isinstance(speed, (int, float))
                or not math.isfinite(speed) or speed <= 0):
            item.update(nominal=None, historical=None)
            evaluated.append(item)
            continue
        valid += 1
        absolute = grade(speed, nominal, p)
        historical = grade(speed, sample.get("historical_mbps"), p)
        item.update(nominal=absolute, historical=historical)
        evaluated.append(item)
        if absolute["status"] == "normal":
            healthy_capacity = True
        if historical is not None:
            calibrated += 1
            if absolute["status"] != "normal" and historical["status"] != "normal":
                low_operators.add(sample["operator"])
                low_samples.append(item)
    # An operator label is necessary but not sufficient if two configured
    # endpoints actually connect to the same IP. Require disjoint observed IPs.
    independent_degradation = any(
        a["operator"] != b["operator"]
        and not set(a.get("addresses", ())) & set(b.get("addresses", ()))
        and max(a["historical"]["reference_mbps"], b["historical"]["reference_mbps"])
            >= nominal * p.normal_ratio
        for i, a in enumerate(low_samples) for b in low_samples[i + 1:]
    )
    if healthy_capacity:
        channel = "normal"
    elif not valid:
        channel = "measurement_failed"
    elif independent_degradation:
        channel = "channel_degraded"
    elif not calibrated:
        channel = "calibrating"
    else:
        channel = "capacity_unverified"
    return {"channel_status": channel, "nominal_mbps": nominal,
            "degraded_operators": sorted(low_operators), "measurements": evaluated}
