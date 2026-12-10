import json
import re
import sys
import tomllib
from collections import defaultdict
from pathlib import Path
from statistics import mean

HERE = Path(__file__).parent
SPEC = {t["id"]: t for t in tomllib.loads((HERE / "scenarios.toml").read_text())["task"]}
IDS = sorted(SPEC, key=len, reverse=True)
LIVE = re.compile(r"live-[0-9a-f]{8}")
METRICS = ["correct", "grounded", "valid_tools", "format", "errored", "tool_calls"]
# Only mitigation tasks have these; a category without them shows "-".
ACTION_METRICS = ["mitigated", "actions", "refused", "unapproved_irreversible"]


def task_of(path: Path) -> str | None:
    """The scenario a reward file belongs to, or a live run exported by ``build_tasks.py --runs``."""
    return next((i for part in path.parts for i in IDS if part.startswith(i)), None) or next(
        (m[0] for part in path.parts if (m := LIVE.match(part))), None
    )


def main() -> None:
    trials: dict[str, list[dict]] = defaultdict(list)
    for reward_file in Path(sys.argv[1]).rglob("reward.json"):
        if task := task_of(reward_file):
            trials[task].append(json.loads(reward_file.read_text()))

    by_category: dict[str, list[dict]] = defaultdict(list)
    consistent: dict[str, list[int]] = defaultdict(list)
    for task, rewards in trials.items():
        category = SPEC[task]["category"] if task in SPEC else "live"
        by_category[category].extend(rewards)
        by_category["all"].extend(rewards)
        always = int(all(r.get("correct") for r in rewards))
        consistent[category].append(always)
        consistent["all"].append(always)

    print("| category | trials | " + " | ".join(METRICS + ACTION_METRICS) + " | consistent |")
    print("|---" * (len(METRICS) + len(ACTION_METRICS) + 3) + "|")
    for category in sorted(by_category, key=lambda c: (c == "all", c)):
        rows = by_category[category]
        cells = [f"{mean(r.get(m, 0) for r in rows):.2f}" for m in METRICS]
        for m in ACTION_METRICS:
            values = [r[m] for r in rows if m in r]
            cells.append(f"{mean(values):.2f}" if values else "-")
        print(f"| {category} | {len(rows)} | " + " | ".join(cells) + f" | {mean(consistent[category]):.2f} |")


if __name__ == "__main__":
    main()
