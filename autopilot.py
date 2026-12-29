#!/usr/bin/env python3
"""Start pr-autopilot on a PR: one Managed Agents session on Bedrock that loops until @strandly-the-agent approves
and CI is green. Returns as soon as the session is started; it runs on its own.

  AWS_PROFILE=... AWS_REGION=us-west-2 python autopilot.py https://github.com/OWNER/REPO/pull/N [--follow]

Needs AWS role credentials with the ClaudeManagedAgentsCaller policy.
"""

import argparse
import re
import sys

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
    parser.add_argument("pr_url")
    parser.add_argument("--follow", action="store_true", help="stream the agent's messages until it stops")
    args = parser.parse_args()
    match = re.fullmatch(r"https://github\.com/([^/]+/[^/]+)/pull/(\d+)", args.pr_url.rstrip("/"))
    if not match:
        sys.exit(f"not a PR URL: {args.pr_url}")
    pr_url = match.group(0)

    client = AnthropicBedrock()
    agent = find_agent(client)
    title = f"autopilot {match.group(1)}#{match.group(2)}"
    existing = running_session_for(client, agent.id, title)
    if existing:
        sys.exit(f"pr-autopilot is already running on {pr_url} in session {existing.id}")

    session = client.beta.sessions.create(
        agent=agent.id,
        environment_id=agent.metadata["environment_arn"],
        title=title,
        metadata={"pr": pr_url},
        initial_events=[{
            "type": "user.message",
            "content": [{"type": "text", "text": f"Get {pr_url} approved by @strandly-the-agent with CI green."}],
        }],
    )
    print(f"pr-autopilot started on {pr_url} in session {session.id}")
    if args.follow:
        follow(client, session.id)


if __name__ == "__main__":
    main()
