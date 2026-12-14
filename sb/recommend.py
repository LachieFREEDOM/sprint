"""Model recommendation from task type, privacy and pool headroom (14 Dec 2026). Pure functions, no AI, no network.

Reads model_matrix.json (the same table your-ops-repo sprint.py uses). Nothing here submits a job or changes routing:
'sb recommend' and sprint.py only print a ranked list with a one-line reason per pick.

recommend(matrix, task, privacy, headroom, kind=None, exclude_families=()) -> [pick dicts, best first]
  task     one of matrix['tasks']
  privacy  'private' (default; free tier excluded), 'uncensored' (Venice uncensored only), 'public_text' (free tier allowed,
           and preferred when its fit >= free_min_fit)
  headroom {pool: {'remaining': 0..1, 'usable': bool, 'hours_to_reset': float|None, 'reset_in_window': bool}}
           a pool missing from headroom is unknown and excluded (fail closed)
verify_pick(...) returns the best pick from a DIFFERENT family than the worker, task 'review', same privacy rules.
"""
import json, os

PRIVACIES = ("private", "uncensored", "public_text")


def load_matrix(root):
    with open(os.path.join(root, "model_matrix.json")) as f:
        m = json.load(f)
    if not m.get("picks") or not m.get("tasks"):
        raise ValueError("model_matrix.json has no picks/tasks")
    return m


def _expiry(h):
    if h.get("reset_in_window") and h.get("remaining", 0) > 0.1:
        return 1.0
    hr = h.get("hours_to_reset")
    return 0.7 * max(0.0, 1 - hr / 168.0) if hr is not None else 0.0


def recommend(matrix, task, privacy, headroom, kind=None, exclude_families=(), allowed_backends=None):
    if task not in matrix["tasks"]:
        raise ValueError(f"unknown task {task!r}; use one of {', '.join(matrix['tasks'])}")
    if privacy not in PRIVACIES:
        raise ValueError(f"unknown privacy {privacy!r}; use one of {', '.join(PRIVACIES)}")
    w = matrix["weights"]; out = []
    for p in matrix["picks"]:
        skip = None
        if p.get("kinds") and kind and kind not in p["kinds"]:
            skip = f"only for {'/'.join(p['kinds'])} jobs"
        elif p["family"] in exclude_families:
            skip = f"same family as the worker ({p['family']})"
        elif allowed_backends is not None and p["backend"] not in allowed_backends:
            skip = "backend not available"
        elif privacy != "public_text" and p["free"]:
            skip = "free tier is public text only"
        elif privacy == "uncensored" and not p["uncensored"]:
            skip = "uncensored/private work goes to Venice"
        elif not p["private_ok"] and privacy != "public_text":
            skip = "not cleared for private data"
        h = headroom.get(p["pool"])
        if skip is None and (h is None or not h.get("usable")):
            skip = f"pool {p['pool']} has no usable headroom" + (f" ({h.get('note')})" if h and h.get("note") else "")
        if skip:
            out.append(dict(p, eligible=False, score=None, tier=0, skip=skip)); continue
        fit = p["fit"][task] / 5.0
        score = w["fit"] * fit + w["headroom"] * h["remaining"] + w["expiry"] * _expiry(h)
        parts = [p["why"], f"{task} fit {p['fit'][task]}/5", f"{h['remaining'] * 100:.0f}% of {p['pool']} pool left"]
        if h.get("reset_in_window") and h["remaining"] > 0.1:
            parts.append("resets inside the window so spend it first")
        elif h.get("hours_to_reset") is not None and not p["free"]:
            parts.append(f"resets in {h['hours_to_reset']:.0f}h")
        tier = 1 if (privacy == "public_text" and p["free"] and p["fit"][task] >= matrix.get("free_min_fit", 3)) else 0
        if tier:
            parts.insert(0, "public text: free tier first, no pool spent")
        out.append(dict(p, eligible=True, score=round(score, 4), tier=tier, reason="; ".join(parts)))
    el = sorted((x for x in out if x["eligible"]), key=lambda x: (x["tier"], x["score"]), reverse=True)
    return el + [x for x in out if not x["eligible"]]


def verify_pick(matrix, privacy, headroom, worker_family, kind=None):
    """Best reviewer from a different family than the worker. None = no eligible reviewer (verify by tests and mark unverified)."""
    r = [x for x in recommend(matrix, "review", privacy, headroom, kind=kind, exclude_families=(worker_family,))
         if x["eligible"] and x["id"] != "grok_build_cloud"]
    if not r:
        return None
    best = r[0]
    return dict(best, reason=f"verifier from a different family than the worker ({worker_family}): " + best["reason"])


def headroom_from_switchboard(policy, ledger, resets=None, window_h=None, now=None):
    """Build the headroom map from the live ledger/pools (uses sb.pools.headroom). resets = {pool: hours}."""
    from . import pools
    resets = resets or {}
    rep = {"x": "grok", "chatgpt": "codex", "claude": "claude", "venice": "venice"}
    out = {}
    for pool, backend in rep.items():
        rem, src = pools.headroom(backend, policy, ledger, now)
        hr = resets.get(pool)
        out[pool] = {"remaining": round(rem, 3), "usable": rem > 0.05, "hours_to_reset": hr,
                     "reset_in_window": bool(window_h and hr is not None and hr <= window_h), "note": src}
    out["free"] = {"remaining": 1.0, "usable": True, "hours_to_reset": None, "reset_in_window": False, "note": "free tier"}
    return out
