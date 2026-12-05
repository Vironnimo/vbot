"""Per-Model ratio between Provider-measured and locally estimated request input.

vBot counts every Model's text with one shared local encoding, while Providers
tokenize privately (Claude, Gemini and others count the same text differently).
Each image-free request with Provider-measured input (a Chat step, a Compaction or
Decision Model request) yields one sample: the measured input and the local
estimate of exactly that request. The ratio of their
exponentially decayed, size-weighted sums corrects later estimates for the same
Model. It absorbs Provider framing and systematic reserve bias as well; it is an
average over recent requests, not a tokenizer. Sums learned against another
version of the local estimator (``ESTIMATOR_VERSION``) correct a different
estimate, so they are ignored and the next sample starts the Model afresh.
"""

from __future__ import annotations

import math
import sqlite3
import threading
from typing import NamedTuple

from core.database import Database
from core.usage._request_usage import request_token_count
from core.utils.timestamps import utc_now_timestamp
from core.utils.tokens import ESTIMATOR_VERSION

# Weight of the previous sums per new sample: about the last fifty requests count.
_DECAY = 0.98
# A Model without samples starts at 1.0; early samples move it only gradually.
_PRIOR_TOKENS = 20_000.0
_MIN_FACTOR = 0.5
_MAX_FACTOR = 2.0
# Tiny requests are dominated by framing; implausible ratios are reporting defects.
_MIN_SAMPLE_ESTIMATE = 1_000
_MAX_SAMPLE_RATIO = 4.0
_MAX_SAMPLES = 2**63 - 1


class _Sums(NamedTuple):
    measured: float
    estimated: float
    samples: int


class LearnedSample(NamedTuple):
    """A written sample: the calibrated Model and its new sums, adopted after commit."""

    model: str
    sums: _Sums


def _stored_sums(row: sqlite3.Row) -> _Sums | None:
    measured, estimated = row["measured_tokens"], row["estimated_tokens"]
    samples = row["samples"]
    if (
        not 0 < measured < math.inf
        or not 0 < estimated < math.inf
        or not 0 < samples < _MAX_SAMPLES
    ):
        return None
    return _Sums(measured, estimated, samples)


def model_key(model: str) -> str:
    """The calibrated identity: ``provider/model`` without its Connection scope."""
    return model.split("::", 1)[0]


def _factor(sums: _Sums) -> float:
    ratio = (sums.measured + _PRIOR_TOKENS) / (sums.estimated + _PRIOR_TOKENS)
    return min(_MAX_FACTOR, max(_MIN_FACTOR, ratio))


def is_usable_sample(measured: int, estimated: int) -> bool:
    return (
        request_token_count(measured) is not None
        and estimated >= _MIN_SAMPLE_ESTIMATE
        and measured > 0
        and 1 / _MAX_SAMPLE_RATIO <= measured / estimated <= _MAX_SAMPLE_RATIO
    )


class InputEstimateCalibration:
    """In-memory factors backed by one ``model-usage.db`` row per Model."""

    def __init__(self, database: Database) -> None:
        self._database = database
        self._lock = threading.Lock()
        with database.read() as connection:
            rows = connection.execute(
                "SELECT model,measured_tokens,estimated_tokens,samples "
                "FROM input_estimate_calibration WHERE estimator_version=?",
                (ESTIMATOR_VERSION,),
            ).fetchall()
        self._sums = {row["model"]: sums for row in rows if (sums := _stored_sums(row)) is not None}

    def factor(self, model: str) -> float:
        sums = self._sums.get(model_key(model))
        return 1.0 if sums is None else _factor(sums)

    def record(self, model: str, measured: int, estimated: int) -> None:
        """Add one sample; blocking (database write), so call it off the Event Loop."""
        if is_usable_sample(measured, estimated):
            self.adopt(
                self._database.write(
                    lambda connection: self.write(connection, model, measured, estimated)
                )
            )

    def write(
        self, connection: sqlite3.Connection, model: str, measured: int, estimated: int
    ) -> LearnedSample | None:
        """Add one sample inside the caller's write transaction.

        Pass the result to :meth:`adopt` once that transaction committed;
        ``None`` means the sample was not usable and nothing was written.
        """
        if not is_usable_sample(measured, estimated):
            return None
        key = model_key(model)
        row = connection.execute(
            "SELECT measured_tokens,estimated_tokens,samples "
            "FROM input_estimate_calibration WHERE model=? AND estimator_version=?",
            (key, ESTIMATOR_VERSION),
        ).fetchone()
        stored = _stored_sums(row) if row is not None else None
        previous = stored or _Sums(0.0, 0.0, 0)
        sums = _Sums(
            previous.measured * _DECAY + measured,
            previous.estimated * _DECAY + estimated,
            previous.samples + 1,
        )
        connection.execute(
            "INSERT INTO input_estimate_calibration "
            "(model,measured_tokens,estimated_tokens,samples,updated_at,estimator_version) "
            "VALUES (?,?,?,?,?,?) ON CONFLICT(model) DO UPDATE SET "
            "measured_tokens=excluded.measured_tokens,"
            "estimated_tokens=excluded.estimated_tokens,"
            "samples=excluded.samples,updated_at=excluded.updated_at,"
            "estimator_version=excluded.estimator_version",
            (
                key,
                sums.measured,
                sums.estimated,
                sums.samples,
                utc_now_timestamp(),
                ESTIMATOR_VERSION,
            ),
        )
        return LearnedSample(key, sums)

    def adopt(self, learned: LearnedSample | None) -> None:
        """Serve a committed sample's sums from memory."""
        if learned is None:
            return
        with self._lock:
            # Concurrent Runs may finish their writes out of order.
            current = self._sums.get(learned.model)
            if (
                current is None
                or current.samples == _MAX_SAMPLES
                or learned.sums.samples > current.samples
            ):
                self._sums[learned.model] = learned.sums
