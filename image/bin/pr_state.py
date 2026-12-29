#!/usr/bin/env python3
"""GitHub side of pr-autopilot. Runs inside the session's sandbox; the agent calls it.

  pr_state.py status URL          JSON: head, strandly's verdict on the head, CI, and what to do next
  pr_state.py request-review URL  ask @strandly-the-agent to review, unless it already has been for this head
  pr_state.py wait URL [SECONDS]  poll until strandly has answered and CI has settled, or SECONDS pass
  pr_state.py feedback URL        strandly's review, inline comments and failing-job logs as Markdown

The GitHub token comes from AWS Secrets Manager on each call (see github-token) and is passed to `gh`
through its environment only.

URL is the PR URL with an optional `#since=<ISO time>` the launcher adds; the revision cap counts from it.
"""

import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone

REVIEWER = "strandly-the-agent"
MENTION = f"@{REVIEWER} please review this PR"
POLL_SECONDS = 30
# Strandly may answer a mention with comments instead of a review; take them as its answer after this.
COMMENT_GRACE_SECONDS = 15 * 60
LOG_TAIL_LINES = 120
MAX_REVISIONS = 6
# Stop when strandly hasn't answered a request in this long.
ANSWER_TIMEOUT_SECONDS = 90 * 60
PASS = {"SUCCESS", "NEUTRAL", "SKIPPED"}

CHECKS_QUERY = """
query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) {
      commits(last: 1) { nodes { commit { statusCheckRollup { contexts(first: 100) { nodes {
        ... on CheckRun { name status conclusion detailsUrl isRequired(pullRequestNumber: $number) }
        ... on StatusContext { context state targetUrl isRequired(pullRequestNumber: $number) }
      } } } } } }
    }
  }
}
"""

_env = None


def gh(*args: str, check: bool = True) -> str:
    global _env
    if _env is None:
        token = subprocess.run(["github-token"], check=True, capture_output=True, text=True).stdout.strip()
        _env = {**os.environ, "GH_TOKEN": token, "GH_PROMPT_DISABLED": "1"}
    result = subprocess.run(["gh", *args], capture_output=True, text=True, env=_env)
    if check and result.returncode != 0:
        sys.exit(f"gh {' '.join(args[:2])} failed: {result.stderr.strip()}")
    return result.stdout


def api(path: str, paginate: bool = False):
    if not paginate:
        return json.loads(gh("api", path))
    out = gh("api", "--paginate", f"{path}?per_page=100", "--jq", ".[]")
    return [json.loads(line) for line in out.splitlines() if line]


def parse(url: str) -> tuple[str, int]:
    match = re.match(r"https://github\.com/([^/]+/[^/]+)/pull/(\d+)", url)
    if not match:
        sys.exit(f"not a PR URL: {url}")
    return match.group(1), int(match.group(2))


def since(url: str) -> str | None:
    match = re.search(r"#since=([0-9T:.\-]+Z)", url)
    return match.group(1) if match else None


def age_seconds(iso: str) -> float:
    return (datetime.now(timezone.utc) - datetime.fromisoformat(iso.replace("Z", "+00:00"))).total_seconds()


# Strandly leads with a bold verdict: "**Approve.** ..." or, on a re-review comment, "... nothing left from me."
APPROVAL_VERDICT = re.compile(r"\W*approve|.*\bnothing (left|more|further|else)\b|.*\bno (remaining|further|new) "
                              r"(findings|issues|comments)\b", re.I)


def verdict_approves(body: str) -> bool:
    return bool(APPROVAL_VERDICT.match((body or "").strip().split("\n", 1)[0]))


def is_approval(review: dict) -> bool:
    return review["state"] == "APPROVED" or verdict_approves(review["body"])


def checks(repo: str, number: int) -> list[dict]:
    owner, name = repo.split("/")
    data = json.loads(gh("api", "graphql", "-F", f"owner={owner}", "-F", f"name={name}",
                         "-F", f"number={number}", "-f", f"query={CHECKS_QUERY}"))
    rollup = data["data"]["repository"]["pullRequest"]["commits"]["nodes"][0]["commit"]["statusCheckRollup"]
    found = []
    for node in (rollup or {}).get("contexts", {}).get("nodes", []):
        if node.get("status") == "WAITING":
            continue  # held for a deployment-environment approval; never finishes on its own
        if "context" in node:
            state = node["state"]
            bucket = "pending" if state in ("PENDING", "EXPECTED") else "pass" if state == "SUCCESS" else "fail"
            found.append({"name": node["context"], "bucket": bucket, "link": node.get("targetUrl"),
                          "required": node["isRequired"]})
        elif node:
            done = node["status"] == "COMPLETED"
            bucket = "pending" if not done else "pass" if node["conclusion"] in PASS else "fail"
            found.append({"name": node["name"], "bucket": bucket, "link": node.get("detailsUrl"),
                          "required": node["isRequired"]})
    return found


def status(url: str) -> dict:
    repo, number = parse(url)
    pr = api(f"repos/{repo}/pulls/{number}")
    sha = pr["head"]["sha"]
    head_commit = api(f"repos/{repo}/commits/{sha}")["commit"]
    me = api("user")["login"]

    reviews = [r for r in api(f"repos/{repo}/pulls/{number}/reviews", paginate=True)
               if r["user"]["login"] == REVIEWER and (r.get("body") or "").strip() and r["commit_id"] == sha]
    review = reviews[-1] if reviews else None

    comments = api(f"repos/{repo}/issues/{number}/comments", paginate=True)
    pushed_at = head_commit["committer"]["date"]
    my_mentions = [c for c in comments if c["user"]["login"] == me and f"@{REVIEWER}" in c["body"]]
    mentions = [c for c in my_mentions if c["created_at"] >= pushed_at]
    asked_at = mentions[-1]["created_at"] if mentions else None
    started = since(url)
    # Revisions pushed this run: one request per head, and the run's first request came before any push.
    revisions = max(0, len([c for c in my_mentions if started and c["created_at"] >= started]) - 1)
    answers = [c for c in comments if c["user"]["login"] == REVIEWER and asked_at and c["created_at"] > asked_at]

    all_checks = checks(repo, number)
    gate = [c for c in all_checks if c["required"]] or all_checks
    if not gate or any(c["bucket"] == "pending" for c in gate):
        ci = "pending"
    else:
        ci = "red" if any(c["bucket"] == "fail" for c in gate) else "green"

    answered = review is not None or bool(answers and (verdict_approves(answers[-1]["body"])
                                                       or age_seconds(answers[-1]["created_at"]) > COMMENT_GRACE_SECONDS))
    # A re-review can come back as a comment instead of a review.
    approved = is_approval(review) if review else bool(answers) and verdict_approves(answers[-1]["body"])
    if pr["state"] != "open":
        next_step = "stop_pr_closed"
    elif approved and ci == "green":
        next_step = "done"
    elif not review and not asked_at:
        next_step = "request_review"
    elif not answered and age_seconds(asked_at) > ANSWER_TIMEOUT_SECONDS:
        next_step = "stop_no_answer"
    elif not answered or ci == "pending":
        next_step = "wait"
    elif revisions >= MAX_REVISIONS:
        next_step = "stop_revision_limit"
    else:
        next_step = "revise"

    return {
        "pr": url, "state": pr["state"], "head_sha": sha, "head_ref": pr["head"]["ref"],
        "head_repo": pr["head"]["repo"]["full_name"],
        "commit_author": {"name": head_commit["author"]["name"], "email": head_commit["author"]["email"]},
        "strandly": {"asked_at": asked_at, "review_state": review["state"] if review else None,
                     "approved": approved, "comment_answers": len(answers)},
        "ci": ci, "failing": [c["name"] for c in all_checks if c["bucket"] == "fail"],
        "revisions": revisions, "next": next_step,
    }


def request_review(url: str) -> None:
    current = status(url)
    if current["next"] != "request_review":
        print(json.dumps({"posted": False, "next": current["next"]}))
        return
    repo, number = parse(url)
    comment = json.loads(gh("api", f"repos/{repo}/issues/{number}/comments", "-f", f"body={MENTION}"))
    print(json.dumps({"posted": True, "comment": comment["html_url"]}))


def wait(url: str, seconds: int) -> None:
    deadline = time.monotonic() + seconds
    while True:
        current = status(url)
        if current["next"] != "wait" or time.monotonic() >= deadline:
            print(json.dumps(current))
            return
        time.sleep(POLL_SECONDS)


def job_log_tail(repo: str, link: str | None) -> str:
    match = re.search(r"/actions/runs/\d+/job/(\d+)", link or "")
    if not match:
        return "(not a GitHub Actions job; see the link)"
    lines = gh("api", f"repos/{repo}/actions/jobs/{match.group(1)}/logs", check=False).splitlines()
    return "\n".join(lines[-LOG_TAIL_LINES:]) or "(log unavailable)"


def feedback(url: str) -> None:
    repo, number = parse(url)
    current = status(url)
    parts = []
    reviews = [r for r in api(f"repos/{repo}/pulls/{number}/reviews", paginate=True)
               if r["user"]["login"] == REVIEWER and (r.get("body") or "").strip()
               and r["commit_id"] == current["head_sha"]]
    if reviews and not is_approval(reviews[-1]):
        review = reviews[-1]
        parts.append(f"## Review from @{REVIEWER} ({review['state']})\n\n{review['body']}")
        for c in api(f"repos/{repo}/pulls/{number}/reviews/{review['id']}/comments", paginate=True):
            parts.append(f"### Inline: {c['path']}:{c.get('line') or c.get('original_line')}\n\n{c['body']}")
    if not reviews and current["strandly"]["asked_at"]:
        for c in api(f"repos/{repo}/issues/{number}/comments", paginate=True):
            if c["user"]["login"] == REVIEWER and c["created_at"] > current["strandly"]["asked_at"]:
                parts.append(f"## Comment from @{REVIEWER}\n\n{c['body']}")
    if current["ci"] == "red":
        for check in checks(repo, number):
            if check["bucket"] == "fail":
                parts.append(f"## Failing check: {check['name']}\n{check['link']}\n\n"
                             f"```\n{job_log_tail(repo, check['link'])}\n```")
    print("\n\n".join(parts) or "(no outstanding feedback)")


def main() -> None:
    if len(sys.argv) < 3:
        sys.exit(__doc__)
    command, url = sys.argv[1], sys.argv[2]
    if command == "status":
        print(json.dumps(status(url)))
    elif command == "request-review":
        request_review(url)
    elif command == "wait":
        wait(url, int(sys.argv[3]) if len(sys.argv) > 3 else 270)
    elif command == "feedback":
        feedback(url)
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main()
