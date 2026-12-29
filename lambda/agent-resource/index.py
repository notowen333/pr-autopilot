"""CloudFormation custom resource for the PR babysitter's Claude Managed Agents agent on Amazon Bedrock.

Create makes the agent, Update makes a new agent version, Delete archives it (archiving is permanent).
The physical ID is the agent ID. A changed session role can't be set on an existing agent, so it creates a
new agent and CloudFormation archives the old one.
"""

import logging

from anthropic import AnthropicBedrock

logger = logging.getLogger()
logger.setLevel(logging.INFO)

client = AnthropicBedrock()


def config(props: dict) -> dict:
    return {
        "model": props["Model"],
        "system": props["System"],
        # Sessions run unattended, with no client to approve calls, so the built-in tools run without asking.
        # Web search and fetch don't exist on Bedrock; naming them, even disabled, is a 400.
        "tools": [{"type": "agent_toolset_20260401",
                   "default_config": {"enabled": True, "permission_policy": {"type": "always_allow"}}}],
        "metadata": {"environment_arn": props["EnvironmentArn"]},
    }


def create(props: dict) -> dict:
    agent = client.beta.agents.create(
        name=props["Name"],
        execution_identity={"type": "aws_role", "role_arn": props["SessionRoleArn"]},
        **config(props),
    )
    logger.info("agent_id=<%s>, version=<%s> | created agent", agent.id, agent.version)
    return {"PhysicalResourceId": agent.id, "Data": {"AgentId": agent.id, "Version": str(agent.version)}}


def update(agent_id: str, props: dict, old: dict) -> dict:
    if props["SessionRoleArn"] != old.get("SessionRoleArn") or props["Name"] != old.get("Name"):
        return create(props)
    current = client.beta.agents.retrieve(agent_id)
    agent = client.beta.agents.update(agent_id, version=current.version, **config(props))
    logger.info("agent_id=<%s>, version=<%s> | updated agent", agent.id, agent.version)
    return {"PhysicalResourceId": agent.id, "Data": {"AgentId": agent.id, "Version": str(agent.version)}}


def delete(agent_id: str) -> dict:
    if agent_id.startswith("agent_"):
        client.beta.agents.archive(agent_id)
        logger.info("agent_id=<%s> | archived agent", agent_id)
    return {"PhysicalResourceId": agent_id}


def handler(event: dict, _context) -> dict:
    props = event["ResourceProperties"]
    kind = event["RequestType"]
    if kind == "Create":
        return create(props)
    if kind == "Update":
        return update(event["PhysicalResourceId"], props, event.get("OldResourceProperties", {}))
    return delete(event["PhysicalResourceId"])
