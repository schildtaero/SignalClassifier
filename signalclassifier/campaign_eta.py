"""Pure, explicitly approximate remaining campaign wall-time intervals."""
import math
import statistics


def _number(value, *, zero=False):
    return (float(value) if not isinstance(value, bool) and isinstance(value, (int, float))
            and math.isfinite(value) and (value >= 0 if zero else value > 0) else None)


def _identity(row):
    return row.get("job_id") or row.get("id")


def _scope(row):
    profile = row.get("profile_id") or row.get("profile")
    topology = row.get("topology_id") or row.get("topology") or row.get("config", {}).get("topology_id")
    return (profile.get("id") if isinstance(profile, dict) else profile,
            topology.get("id") if isinstance(topology, dict) else topology)


def _work_ratio(job, baseline):
    current, previous = job.get("config", {}), baseline.get("config", {})
    ratios = []
    for alternatives in (("training_examples", "training_segments", "samples_per_class", "N"), ("epochs",)):
        for key in alternatives:
            new, old = _number(current.get(key)), _number(previous.get(key))
            if new is not None and old is not None:
                ratios.append(new / old)
                break
        else:
            return None
    return math.prod(ratios)


def estimate_remaining(jobs, results, active_workers):
    """Use same-profile/topology measurements; never borrow another net's cost.

    Completed/failed/timed-out job IDs spend no future time. Cancelled or
    interrupted work remains open if the caller still includes it in jobs.
    Running jobs are conservatively included at their full estimated cost.
    Multipliers are heuristic ranges, not calibrated confidence intervals.
    """
    finished = {_identity(row) for row in results if _identity(row) is not None
                and row.get("status") in {"completed", "failed", "timed_out"}}
    pending = [job for job in jobs if _identity(job) is None or _identity(job) not in finished]
    measured = [row for row in results if row.get("status") == "completed" and _number(row.get("duration_seconds")) is not None]
    if not pending:
        return {"available": True, "lower_seconds": 0., "upper_seconds": 0.,
                "basis": "Alle geplanten Jobs beendet; bestätigte Fehler werden nicht als offene Arbeit geschätzt."}
    phases, methods = {}, set()
    for job in pending:
        scope = _scope(job)
        same = [row for row in measured if None not in scope and _scope(row) == scope]
        exact = [row["duration_seconds"] for row in same if row.get("phase") == job.get("phase")]
        if exact:
            center = statistics.median(exact)
            lower, upper = .75 * center, 1.5 * center
            methods.add("Messung: Median gleicher Datensatzprofil-/Topologie-/Phasenkombination")
        else:
            estimates = []
            for baseline in (row for row in same if row.get("phase") == "baseline"):
                duration = float(baseline["duration_seconds"])
                metrics = baseline.get("metrics") or {}
                training = _number(metrics.get("training_seconds"), zero=True)
                overhead = max(0., duration - training) if training is not None else None
                if job.get("phase") == "optimization":
                    ratio = _work_ratio(job, baseline)
                    if training is not None and ratio is not None:
                        estimates.append(max(0., duration - training) + min(training, duration) * ratio)
                elif job.get("phase") == "final_test":
                    estimates.append(_number(metrics.get("validation_seconds")) or _number(overhead) or duration)
            if not estimates:
                return {"available": False, "lower_seconds": None, "upper_seconds": None,
                        "basis": "Rest bis Kampagnenende unbekannt: Für mindestens eine verbleibende Topologie/Phase fehlt eine eigene passende Messung. Fremde Netze werden nicht gemittelt."}
            center = statistics.median(estimates)
            if job.get("phase") == "optimization":
                lower, upper = .4 * center, 3 * center
                methods.add("Näherung Optimierung: eigene Baseline, Training nach N×Epochen skaliert plus gemessener Restaufwand")
            else:
                lower, upper = .25 * center, 4 * center
                methods.add("Näherung Finaltest: eigene Baseline-Validierung bzw. Restaufwand, ersatzweise volle Baselinezeit")
        if not math.isfinite(lower) or not math.isfinite(upper):
            return {"available": False, "lower_seconds": None, "upper_seconds": None, "basis": "Restdauer nicht endlich abschätzbar."}
        phases.setdefault(job.get("phase", "unknown"), []).append((lower, upper))
    workers = min(8, max(1, int(_number(active_workers) or 1)))
    lower = sum(max(max(lo for lo, _ in values), sum(lo for lo, _ in values) / workers) for values in phases.values())
    upper = sum(max(max(hi for _, hi in values), sum(hi for _, hi in values) / workers) for values in phases.values())
    if not math.isfinite(lower) or not math.isfinite(upper):
        return {"available": False, "lower_seconds": None, "upper_seconds": None, "basis": "Restdauer nicht endlich abschätzbar."}
    return {"available": True, "lower_seconds": lower, "upper_seconds": upper,
            "basis": "; ".join(sorted(methods)) + ". Gesamter verbleibender Plan einschließlich voller Ansätze laufender Jobs; Phasenbarrieren addiert, Parallelisierung vereinfacht. Heuristische Spanne, keine Garantie; fremde Last und ungemessene Parameterwirkungen können abweichen."}
