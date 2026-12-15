"""Create the AgentCore Memory resource for the router (one-time, short-term only).

Short-term (session) memory ONLY — no `memoryStrategies`, so nothing is extracted
into long-term/cross-session memory. That keeps conversations isolated per session.

Usage:
    python scripts/setup_memory.py            # region from AWS_REGION or us-west-2
    python scripts/setup_memory.py us-east-1

Prints the memory id and the export line to set AGENTCORE_MEMORY_ID.
"""

import os
import sys
import time

import boto3
from botocore.exceptions import ClientError

REGION = (sys.argv[1] if len(sys.argv) > 1
          else os.getenv("AWS_REGION") or os.getenv("AWS_DEFAULT_REGION") or "us-west-2")
NAME = os.getenv("MEMORY_NAME", "RouterSessionMemory")
EXPIRY_DAYS = int(os.getenv("MEMORY_EXPIRY_DAYS", "3"))  # short-term retention (min 3 days)

ctrl = boto3.client("bedrock-agentcore-control", region_name=REGION)


def find_existing():
    try:
        p = ctrl.get_paginator("list_memories")
        for page in p.paginate():
            for m in page.get("memories", []):
                if m.get("name") == NAME or m.get("id", "").startswith(NAME):
                    return m.get("id") or m.get("memoryId")
    except Exception:
        pass
    return None


def main():
    print(f"Region: {REGION}   Memory name: {NAME}   Event retention: {EXPIRY_DAYS} day(s)")

    existing = find_existing()
    if existing:
        print(f"\nReusing existing memory: {existing}")
        mem_id = existing
    else:
        try:
            resp = ctrl.create_memory(
                name=NAME,
                description="Session conversation context for the Model Escalation Router (short-term only).",
                eventExpiryDuration=EXPIRY_DAYS,
                # no memoryStrategies → short-term (session) memory only
            )
        except ClientError as e:
            print(f"\ncreate_memory failed: {e}", file=sys.stderr)
            sys.exit(1)
        mem = resp.get("memory", resp)
        mem_id = mem.get("id") or mem.get("memoryId")
        print(f"\nCreated memory: {mem_id}")

    # Wait for ACTIVE
    for _ in range(30):
        try:
            d = ctrl.get_memory(memoryId=mem_id)
            status = (d.get("memory", d)).get("status", "UNKNOWN")
            print(f"  status: {status}")
            if status == "ACTIVE":
                break
            if status == "FAILED":
                print("Memory creation FAILED.", file=sys.stderr); sys.exit(1)
        except Exception as e:
            print(f"  (poll error: {e})")
        time.sleep(5)

    print("\n=== Set this before running the agent / UI ===")
    print(f"export AGENTCORE_MEMORY_ID={mem_id}")
    print(f"export AWS_REGION={REGION}")


if __name__ == "__main__":
    main()
