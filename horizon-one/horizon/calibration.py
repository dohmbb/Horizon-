"""Causal probability calibration with a chronological validation holdout."""
from datetime import datetime, timezone
from .model import logit, sigmoid, BASE_MODEL_WEIGHT

MIN_CALIBRATION_SAMPLES = 300
MIN_VALIDATION_DAYS = 20
MIN_VALIDATION_BRIER_GAIN = .002


def _features(raw, market):
    offset = logit(market)
    return offset, logit(raw) - offset


def _fit(rows):
    intercept = 0.0
    slope = BASE_MODEL_WEIGHT
    penalty = .02
    for _ in range(60):
        g0 = g1 = h00 = h01 = h11 = 0.0
        n = len(rows)
        for row in rows:
            raw, market, outcome = row[:3]
            offset, x = _features(raw, market)
            p = sigmoid(offset + intercept + slope * x)
            residual = p - outcome
            weight = p * (1 - p)
            g0 += residual
            g1 += residual * x
            h00 += weight
            h01 += weight * x
            h11 += weight * x * x
        g0 = g0 / n + penalty * intercept
        g1 = g1 / n + penalty * (slope - BASE_MODEL_WEIGHT)
        h00 = h00 / n + penalty
        h01 /= n
        h11 = h11 / n + penalty
        determinant = h00 * h11 - h01 * h01
        if determinant <= 1e-12:
            return None
        step0 = (h11 * g0 - h01 * g1) / determinant
        step1 = (h00 * g1 - h01 * g0) / determinant
        intercept = max(-2.0, min(2.0, intercept - step0))
        slope = max(0.0, min(2.0, slope - step1))
        if max(abs(step0), abs(step1)) < 1e-7:
            break
    return intercept, slope


def _brier(rows, intercept=0.0, slope=BASE_MODEL_WEIGHT):
    scores = []
    for row in rows:
        raw, market, outcome = row[:3]
        offset, x = _features(raw, market)
        probability = sigmoid(offset + intercept + slope * x)
        scores.append((probability - outcome) ** 2)
    return sum(scores) / len(scores) if scores else None


def calibrate_probability(raw, market, observations):
    """Apply calibration only when a past-only holdout beats both current baselines.

    observations are chronological (raw, market, outcome) rows for one horizon
    bucket and one model version. The latest 20% is never used to fit parameters.
    """
    count = len(observations)
    result = {"samples": count, "active": False}
    if count < MIN_CALIBRATION_SAMPLES:
        return None, result
    split = int(count * .8)
    training, validation = observations[:split], observations[split:]
    validation_days = {
        datetime.fromtimestamp(row[3], timezone.utc).date()
        for row in validation if len(row) > 3
    }
    if len(validation_days) < MIN_VALIDATION_DAYS:
        result["validation_days"] = len(validation_days)
        return None, result
    params = _fit(training)
    if params is None or not validation:
        return None, result
    intercept, slope = params
    model_brier = _brier(validation)
    # On the actual engine, compare against the previously recorded deployed
    # probabilities too (including directional shrinkage), not merely a fixed
    # weight that can be weaker than the real cold-start policy.
    if all(len(row)>4 for row in validation):
        model_brier=min(model_brier,sum((row[4]-row[2])**2 for row in validation)/len(validation))
    market_brier = sum((row[1] - row[2]) ** 2 for row in validation) / len(validation)
    calibrated_brier = _brier(validation, intercept, slope)
    result.update(validation_samples=len(validation),
                  validation_days=len(validation_days),
                  baseline_brier=model_brier,
                  market_brier=market_brier,
                  calibrated_brier=calibrated_brier)
    if min(model_brier, market_brier) - calibrated_brier < MIN_VALIDATION_BRIER_GAIN:
        return None, result
    offset, x = _features(raw, market)
    result.update(active=True, intercept=intercept, slope=slope)
    return sigmoid(offset + intercept + slope * x), result


