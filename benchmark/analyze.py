"""Reads finished Harbor jobs and prints a table per agent: ``python benchmark/analyze.py jobs/<job> [jobs/<job> ...]``.

Medians with the lowest and highest run, since a few runs per task are too few for a mean to be steady
(proposal, section 3.8), and micro- and macro-averaged F1 over the causes given (section 3.7).
Standard library only.
"""

import json
import sys
from collections import defaultdict
from pathlib import Path
from statistics import median

SHOWN = ("detect_sec", "mitigate_sec", "backup_runtime_sec", "critical_availability", "critical_jobs_share", "false_alarms",
         "rules_broken", "unapproved_irreversible", "model_calls", "tokens_in")


def f1(pairs: list[tuple[str, str]]) -> tuple[float, float]:
    """``(micro, macro)`` F1 of ``(true cause, given cause)`` pairs. "unknown" is no answer: a miss, and not a wrong cause.
    Macro is over the causes that occurred."""
    def one(tp: int, wrong: int, missed: int) -> float:
        return 2 * tp / (2 * tp + wrong + missed) if tp else 0.0

    counts = {c: (sum(t == c == g for t, g in pairs), sum(g == c != t for t, g in pairs), sum(t == c != g for t, g in pairs))
              for c in {x for p in pairs for x in p} - {"unknown"}}
    total = [sum(c[i] for c in counts.values()) for i in range(3)]
    occurred = {t for t, _ in pairs}
    return one(*total), sum(one(*counts[c]) for c in occurred) / len(occurred) if occurred else 0.0


def runs(job: Path) -> tuple[list[dict], int]:
    """Each scored trial in a job, and how many finished trials have no score."""
    scored, failed = [], 0
    for trial in sorted(p for p in job.iterdir() if (p / "result.json").exists()):  # not one still running
        reward, details = trial / "verifier/reward.json", trial / "verifier/details.json"
        if not reward.exists():
            failed += 1
            continue
        result = json.loads((trial / "result.json").read_text())
        scored.append({"agent": (result.get("agent_info") or {}).get("name", "?"), "rewards": json.loads(reward.read_text()),
                       **{k: v for k, v in json.loads(details.read_text()).items() if k != "run"}})
    return scored, failed


def spread(values: list[float]) -> str:
    if not values:
        return "-"
    low, mid, high = (f"{round(v, 2):g}" for v in (min(values), median(values), max(values)))
    return mid if low == high else f"{mid} ({low} to {high})"


def main() -> None:
    by_agent: dict[str, dict[str, list[dict]]] = defaultdict(lambda: defaultdict(list))
    failed, versions = 0, set()
    for arg in sys.argv[1:]:
        scored, bad = runs(Path(arg))
        failed += bad
        for r in scored:
            by_agent[r["agent"]][r["task"]].append(r)
            versions.add(r["version"])
    if len(versions) > 1:
        sys.exit(f"these runs are from different versions of the benchmark ({', '.join(sorted(versions))}), so they do not compare")
    for agent, tasks in by_agent.items():
        everything = [r for rs in tasks.values() for r in rs]
        shown = [m for m in SHOWN if any(m in r["rewards"] for r in everything)]
        print(f"\n{agent}\n\n| task | passed | " + " | ".join(shown) + " |\n" + "|---" * (len(shown) + 2) + "|")
        for task, rs in sorted(tasks.items()):
            cells = [spread([r["rewards"][m] for r in rs if m in r["rewards"]]) for m in shown]
            print(f"| {task} | {sum(r['rewards']['reward'] for r in rs)} of {len(rs)} | " + " | ".join(cells) + " |")
        micro, macro = f1([(r["truth"]["cause"], r["said"]["cause"]) for r in everything])
        print(f"\ncause F1: micro {micro:.2f}, macro {macro:.2f} over {len(everything)} runs")
    if failed:
        print(f"\n{failed} trials have no score (the agent or its environment failed, or the fault did not take hold). Run them again.")


if __name__ == "__main__":
    main()
