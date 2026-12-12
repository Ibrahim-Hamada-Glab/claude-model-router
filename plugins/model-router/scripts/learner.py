"""Pure-Python ridge-regularized contextual bandit (LinUCB) for model routing."""
from datetime import date
import math

SIZES = ("S", "M", "L", "XL")
WORKS = ("boilerplate", "feature", "refactor", "bugfix")
DIM = 12


def context_vector(size, work, files, same_repo, tag_overlap):
    """Build 12-float feature vector: [1.0, *size(4), *work(4), files_norm, same_repo, tag_overlap]."""
    size_onehot = [1.0 if size == s else 0.0 for s in SIZES]
    work_onehot = [1.0 if work == w else 0.0 for w in WORKS]
    files_norm = min(max(float(files or 0.0), 0.0), 20.0) / 20.0
    return [1.0, *size_onehot, *work_onehot, files_norm, float(same_repo or 0.0), float(tag_overlap or 0.0)]


def record_vector(record, query_repo, query_tags):
    """Build 12-float context vector for a historical score record relative to the current query."""
    same_repo = 1.0 if query_repo and record.get("repo") == query_repo else 0.0
    if query_tags:
        q_set = set(query_tags)
        r_set = set(record.get("tags") or [])
        tag_overlap = len(q_set & r_set) / len(query_tags)
    else:
        tag_overlap = 0.0
    return context_vector(
        record.get("size"),
        record.get("work"),
        record.get("files_changed"),
        same_repo,
        tag_overlap,
    )


def query_vector(size, info, repo):
    """Build 12-float context vector for the incoming task query."""
    info = info or {}
    same_repo = 1.0 if repo else 0.0
    tag_overlap = 1.0 if info.get("tags") else 0.0
    return context_vector(
        size,
        info.get("work"),
        info.get("files"),
        same_repo,
        tag_overlap,
    )


def solve_linear(matrix, rhs):
    """Gaussian elimination with partial pivoting on an n x n positive-definite matrix (non-mutating)."""
    n = len(rhs)
    a = [list(map(float, row)) for row in matrix]
    b = [float(v) for v in rhs]

    for col in range(n):
        pivot = max(range(col, n), key=lambda r: abs(a[r][col]))
        if pivot != col:
            a[col], a[pivot] = a[pivot], a[col]
            b[col], b[pivot] = b[pivot], b[col]
        diag = a[col][col]
        for row in range(col + 1, n):
            factor = a[row][col] / diag
            for k in range(col, n):
                a[row][k] -= factor * a[col][k]
            b[row] -= factor * b[col]

    x = [0.0] * n
    for row in range(n - 1, -1, -1):
        total = b[row] - sum(a[row][k] * x[k] for k in range(row + 1, n))
        x[row] = total / a[row][row]
    return x


def decay_weight(record_date, half_life_days, today=None):
    """Time decay weight: 0.5 ** (max((today - date).days, 0) / half_life_days)."""
    if today is None:
        today = date.today()
    days = max((today - date.fromisoformat(record_date)).days, 0)
    return 0.5 ** (days / half_life_days)


def _dot(u, v):
    return sum(ui * vi for ui, vi in zip(u, v))


def predict(records, model, size, info, repo, cfg):
    """Fit time-decayed ridge regression for model and predict mean, std, ucb on the query context."""
    learner_cfg = cfg.get("learner") or {}
    alpha = float(learner_cfg.get("alpha", 0.35))
    ridge = max(float(learner_cfg.get("ridge", 1.0)), 1e-6)
    prior = float(learner_cfg.get("prior", 0.75))
    half_life = float(cfg["scoring"]["halfLifeDays"])

    info = info or {}
    query_tags = info.get("tags") or []
    today = date.today()

    a = [[ridge if i == j else 0.0 for j in range(DIM)] for i in range(DIM)]
    b = [0.0] * DIM

    model_records = [
        r for r in records
        if r.get("model") == model and "forced" not in (r.get("route_kind") or "").split("+")
    ]
    for r in model_records:
        w = decay_weight(r["date"], half_life, today=today)
        xi = record_vector(r, repo, query_tags)
        yi = float(r["score"])
        diff = w * (yi - prior)
        for i in range(DIM):
            w_xi = w * xi[i]
            row = a[i]
            for j in range(DIM):
                row[j] += w_xi * xi[j]
            b[i] += diff * xi[i]

    x = query_vector(size, info, repo)
    weights = solve_linear(a, b)
    inv_ax = solve_linear(a, x)

    mean = max(0.0, min(1.0, prior + _dot(x, weights)))
    std = math.sqrt(max(0.0, _dot(x, inv_ax)))
    ucb = mean + alpha * std
    n_size = sum(1 for r in model_records if r.get("size") == size)

    return {
        "mean": mean,
        "std": std,
        "ucb": ucb,
        "n": len(model_records),
        "n_size": n_size,
    }


def pick_learned(targets, records, size, info, repo, cfg, costs=None, cost_weight=0.0):
    """Evaluate predict(...) for every target (config order breaks exact ties)."""
    cost_weight = float(cost_weight)
    preds = []
    for i, target in enumerate(targets):
        pred = predict(records, target["model"], size, info, repo, cfg)
        cost = float(costs[i]) if costs is not None else 0.0
        utility = pred["ucb"] - cost_weight * cost
        mean_utility = pred["mean"] - cost_weight * cost
        pred["cost"] = cost
        pred["utility"] = utility
        preds.append((target, pred, mean_utility))

    winner, winner_pred, _ = preds[0]
    best_mean_target, best_mean_pred, _ = preds[0]
    best_mean_util_target, _, best_mean_util = preds[0]
    for target, pred, mean_utility in preds[1:]:
        if pred["utility"] > winner_pred["utility"]:
            winner, winner_pred = target, pred
        if pred["mean"] > best_mean_pred["mean"]:
            best_mean_target, best_mean_pred = target, pred
        if mean_utility > best_mean_util:
            best_mean_util_target, best_mean_util = target, mean_utility

    is_exploring = (winner != best_mean_util_target) or (winner_pred["n_size"] < cfg["scoring"]["minSamples"])
    return winner, winner_pred, is_exploring, best_mean_target, best_mean_pred
