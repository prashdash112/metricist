"""Write the scripted model's answers for the demo questions.

The demo has no real model, so it answers three questions, each typed
exactly as in the README, with a fixed plan for today's "yesterday" or
"last 7 days". Run at container start, so the dates are current.
"""

import json
import sys
from datetime import UTC, datetime, timedelta

QUESTIONS = [
    ("failed logins yesterday by region", "failed_logins", 1, ["region"]),
    ("p95 latency by service yesterday", "p95_latency", 1, ["service"]),
    ("5xx errors by service in the last 7 days", "server_errors", 7, ["service"]),
]

NOTE = "The demo's scripted model doesn't write answers; the numbers are below."


def fixtures(now: datetime) -> list[dict[str, object]]:
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    entries: list[dict[str, object]] = [
        {
            "match": question,
            "format": "PlannerOutput",
            "output": {
                "status": "plan",
                "metric": metric,
                "start": (today - timedelta(days=days)).isoformat(),
                "end": today.isoformat(),
                "group_by": group_by,
            },
        }
        for question, metric, days, group_by in QUESTIONS
    ]
    entries.append({"match": "*", "format": "AnswerOutput", "output": {"text": NOTE}})
    return entries


if __name__ == "__main__":
    with open(sys.argv[1], "w", encoding="utf-8") as out:
        json.dump(fixtures(datetime.now(UTC)), out, indent=2)
