"""
Try the triage LLM on fake emails - no Gmail, no database needed.
Run from the project root:   python scripts/test_triage.py
"""

import asyncio
import sys
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
load_dotenv(ROOT / ".env")

from backend.llm import triage  # noqa: E402

OPEN_TASKS = [
    {"id": 7, "title": "Send Q3 report to Priya", "deadline": "2026-12-18T17:00:00+05:30", "thread_id": "111"},
]

CASES = {
    "new request with deadline": {
        "uid": 1, "thread_id": "222", "from": "Rahul <rahul@acme.com>", "date": "2026-12-15T10:00:00+05:30",
        "subject": "Contract review", "body": "Hi, can you review the attached contract and send me "
        "your comments by tomorrow 3pm? Legal needs it before signing. Thanks, Rahul",
    },
    "follow-up on open task (should link to task 7)": {
        "uid": 2, "thread_id": "111", "from": "Priya <priya@acme.com>", "date": "2026-12-15T11:00:00+05:30",
        "subject": "Re: Q3 report", "body": "Quick update - the board meeting moved up, so I need the "
        "Q3 report by Wednesday noon instead of Friday.",
    },
    "resolves task 7": {
        "uid": 3, "thread_id": "111", "from": "Priya <priya@acme.com>", "date": "2026-12-15T12:00:00+05:30",
        "subject": "Re: Q3 report", "body": "Never mind, Arjun already sent me the Q3 numbers. All sorted!",
    },
    "not actionable": {
        "uid": 4, "thread_id": "333", "from": "Team <hello@startup.io>", "date": "2026-12-15T09:00:00+05:30",
        "subject": "Thanks!", "body": "Thanks for joining the call yesterday, great to meet you.",
    },
}


async def main():
    for name, email in CASES.items():
        r = await triage(email, [email], OPEN_TASKS)
        print(f"\n=== {name}\n{r.model_dump_json(indent=2)}")


if __name__ == "__main__":
    asyncio.run(main())
