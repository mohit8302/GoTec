"""
Quick check that the email MCP server works with your Gmail account.
Run from the project root:   python scripts/test_mcp.py
"""

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from backend.mcp_client import EmailMCP  # noqa: E402


async def main():
    mcp = EmailMCP()
    await mcp.start()
    if not mcp.connected:
        print("Could not start the MCP server - check the errors above.")
        return

    res = await mcp.call("list_new_emails", {"since_uid": 0, "limit": 5})
    print(f"\nLatest {len(res['emails'])} emails (last_uid = {res['last_uid']}):")
    for e in res["emails"]:
        print(f"  uid={e['uid']}  thread={e['thread_id']}  {e['from'][:30]:30}  {e['subject']}")

    if res["emails"]:
        latest = res["emails"][-1]
        full = await mcp.call("get_email", {"uid": latest["uid"]})
        print(f"\nBody of uid {latest['uid']} (first 300 chars):\n{full['body'][:300]}")

        thread = await mcp.call("get_thread", {"thread_id": latest["thread_id"]})
        print(f"\nThread has {len(thread)} message(s)")

    print("\nAll good - MCP server works.")
    await mcp.stop()


if __name__ == "__main__":
    asyncio.run(main())
