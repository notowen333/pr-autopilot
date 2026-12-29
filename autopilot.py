#!/usr/bin/env python3
"""Start pr-autopilot on a PR: one Managed Agents session on Bedrock that loops until @strandly-the-agent approves
and CI is green. Returns as soon as the session is started; it runs on its own.

  AWS_PROFILE=... AWS_REGION=us-east-1 python autopilot.py https://github.com/OWNER/REPO/pull/N [--follow]
  AWS_PROFILE=... AWS_REGION=us-east-1 python autopilot.py status https://github.com/OWNER/REPO/pull/N

Needs AWS role credentials with the ClaudeManagedAgentsCaller policy.
"""

import argparse
import re
import sys
from datetime import datetime, timezone

from anthropic import AnthropicBedrock

AGENT_NAME = "pr-autopilot"


def find_agent(client: AnthropicBedrock):
    for agent in client.beta.agents.list():
        if agent.name == AGENT_NAME and not agent.archived_at:
            return client.beta.agents.retrieve(agent.id)  # list items carry no metadata
    sys.exit("no pr-autopilot agent; deploy the PrAutopilot stack first")


def running_session_for(client: AnthropicBedrock, agent_id: str, title: str):
    for session in client.beta.sessions.list(agent_id=agent_id, statuses=["running", "rescheduling"]):
        if session.title == title:
            return session
    return None


def show_status(client: AnthropicBedrock, agent_id: str, title: str, pr_url: str) -> None:
    runs = [s for s in client.beta.sessions.list(agent_id=agent_id, order="desc", limit=100) if s.title == title]
    if not runs:
        sys.exit(f"no pr-autopilot run on {pr_url}")
    run = runs[0]
    print(f"{run.status}: session {run.id}, started {run.created_at}")
    messages = client.beta.sessions.events.list(session_id=run.id, order="desc", types=["agent.message"], limit=1)
    for event in messages:
        text = "".join(b.text for b in event.content if b.type == "text").strip()
        print(f"\nLast message from the agent:\n{text[:2000]}")
        break


def follow(client: AnthropicBedrock, session_id: str) -> None:
    with client.beta.sessions.events.stream(session_id=session_id) as stream:
        for event in stream:
            if event.type == "agent.message":
                print("".join(b.text for b in event.content if b.type == "text"), flush=True)
            elif event.type == "agent.tool_use":
                print(f"  [{event.name}] {str(event.input)[:160]}", flush=True)
            elif event.type == "session.status_idle" and event.stop_reason.type != "requires_action":
                return
            elif event.type == "session.status_terminated":
                return


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("args", nargs="+", metavar="[status] PR_URL")
    parser.add_argument("--follow", action="store_true", help="stream the agent's messages until it stops")
    args = parser.parse_args()
    checking = args.args[0] == "status"
    args.pr_url = args.args[-1]
    match = re.fullmatch(r"https://github\.com/([^/]+/[^/]+)/pull/(\d+)", args.pr_url.rstrip("/"))
    if not match:
        sys.exit(f"not a PR URL: {args.pr_url}")
    pr_url = match.group(0)

    client = AnthropicBedrock()
    agent = find_agent(client)
    title = f"autopilot {match.group(1)}#{match.group(2)}"
    if checking:
        show_status(client, agent.id, title, pr_url)
        return
    existing = running_session_for(client, agent.id, title)
    if existing:
        sys.exit(f"pr-autopilot is already running on {pr_url} in session {existing.id}")

    started = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    run_url = f"{pr_url}#since={started}"  # pr_state.py counts this run's revisions from here
    session = client.beta.sessions.create(
        agent=agent.id,
        environment_id=agent.metadata["environment_arn"],
        title=title,
        metadata={"pr": pr_url},
        initial_events=[{
            "type": "user.message",
            "content": [{"type": "text", "text": f"Get {run_url} approved by @strandly-the-agent with CI green."}],
        }],
    )
    print(f"pr-autopilot started on {pr_url} in session {session.id}")
    if args.follow:
        follow(client, session.id)


if __name__ == "__main__":
    main()
