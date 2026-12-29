# pr-autopilot

Drives a GitHub PR until **@strandly-the-agent approves it and CI is green**, on **Claude Managed Agents for
Amazon Bedrock**. You set it up once in an AWS account, then start it on any PR (harness-sdk, devtools, forks
included) with one command. Nothing runs on your machine after that.

```sh
python autopilot.py https://github.com/strands-agents/harness-sdk/pull/7577          # starts it and returns
python autopilot.py https://github.com/strands-agents/devtools/pull/169 --follow     # or watch it work
```

## How it works

| Piece | Where it lives | What it does |
|---|---|---|
| Agent `pr-autopilot` | Bedrock (Managed Agents) | The loop and the model. A CDK custom resource: created with the stack, a new version on each deploy that changes it, archived if the stack is deleted |
| Sandbox | AgentCore Runtime `pr_autopilot_sandbox` in your account, image built from `image/` by CDK | One container per session: clones the PR branch, runs the repo's checks, pushes |
| `pr_state.py` | In the image | The agent's only GitHub access: status, review request, waiting, feedback, CI reruns |
| GitHub token | Secrets Manager (stack output `GitHubTokenSecretArn`) | Set once. Only the sandbox's role can read it; `pr_state.py` and the git credential helper fetch it per call |
| `autopilot.py` | Your machine (or anything with the caller policy) | Starts a session for one PR and exits |

All of it is one CDK stack, `PrAutopilot` (`lib/pr-autopilot-stack.ts`). It ports the session role, tool runner
role, runtime and caller policy from AWS's `cma-account.yaml`, with generated names and the session role scoped to
this runtime.

Each session loops on `pr_state.py status`:

1. **Request:** if strandly hasn't been asked about the current head commit, comment
   `@strandly-the-agent please review this PR`. That comment is the only thing pr-autopilot posts on the PR.
2. **Wait:** until strandly posts a review on that commit and CI settles. CI counts as green when the
   required checks pass, or every check when the repo requires none (devtools). Checks stuck `WAITING` on an
   environment approval are ignored.
3. **Revise:** read strandly's review, its inline comments and the end of each failing job's log. Fix what's
   valid, run the repo's local checks, commit as the PR's author and push a new commit, then repeat from step 1.
   If a CI failure has nothing to do with the PR, rerun the failed jobs instead.
4. **Stop:** when strandly approves and CI is green. Also stop after 6 revisions, if strandly hasn't answered
   in 90 minutes, if the agent declines every finding, or if the PR closes. The agent's final report is in
   the session.

## Set up (once)

Prerequisites:

- Node 22+, Python 3.10+ with `pip install "anthropic[bedrock]"`, and the AWS CLI v2.
- Docker running at deploy time, to build the sandbox image (arm64: an Apple silicon Mac, or QEMU).
- Bedrock model access to the Claude model you pick, in a region with Managed Agents (us-east-1, us-east-2,
  us-west-2).
- The account bootstrapped for CDK (`npx cdk bootstrap`).

```sh
npm install
export AWS_PROFILE=<role that can deploy IAM, ECR, Lambda and AgentCore>  AWS_REGION=us-west-2
npx cdk diff                                           # review first
npx cdk deploy                                         # or: npx cdk deploy -c model=us.anthropic.claude-sonnet-5-6

read -rs -p 'GitHub token: ' t && printf %s "$t" | aws secretsmanager put-secret-value \
  --secret-id "<GitHubTokenSecretArn output>" --secret-string file:///dev/stdin; unset t
```

Attach the `CallerPolicyArn` output to the IAM role you run `autopilot.py` as. The Managed Agents API takes only role
credentials, not IAM users. To change the agent, edit `agent/system-prompt.md` or `image/` and run
`npx cdk deploy` again.

**The GitHub token** acts as you, because strandly only answers people on its allow-list. A classic token
with `repo` scope works everywhere. A fine-grained token needs:

- **Contents: read and write** on your forks (to push);
- **Pull requests: read and write** and **Actions: read and write** on the upstream repos (to comment, read
  reviews and logs, and rerun jobs). An org may have to approve the token first.

## Operating it

- **Cost and limits.** Bedrock has no session budgets, so the agent's own limits (6 revisions, the 90-minute
  strandly timeout) bound each session. Watch spend with Bedrock's usage in Cost Explorer. AgentCore caps
  how long a session's container lives (8 hours when this was written; check its quotas). If it ends early, run `autopilot.py` again: all state
  is read from GitHub, so a new session picks up where the old one left off.
- **One at a time per PR.** `autopilot.py` refuses a PR that already has a running session.
- **Changing anything.** Edit the prompt, `image/` or the stack, then `npx cdk diff` and `npx cdk deploy`.
- **Tests.** `npm test` checks the synthesized template (no docker needed).
- **Logs.** Tool runner logs are in CloudWatch under `/aws/bedrock-agentcore/runtimes/`. Session events are
  in the Bedrock console, or with `--follow`.

## Security

- **Unattended approvals.** Sessions run unattended with the built-in tools on `always_allow`: under
  Bedrock's default (`auto`), a call the server can't decide would wait forever with no client attached.
  The limits are the tool runner role (it can read only this one secret, plus the defaults from AWS's
  template) and the GitHub token's scopes.
- **Token exposure.** Commands the agent runs can read the token, and AgentCore's public network mode lets
  them reach any host. Prompt injection through review text or CI logs could exfiltrate the token. Keep its
  scopes minimal, and rotate it with the same `put-secret-value` command.
- **No new listeners.** The launcher is a local CLI signed with IAM. The container's port is reachable only
  through AgentCore's IAM-signed `InvokeAgentRuntime`.
