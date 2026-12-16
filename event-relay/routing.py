"""Shared eligibility rules for the workflow and relay."""
import json
from urllib.request import Request, urlopen

REPO = "rari459/trading-council"
OWNER = "rari459"
CLAUDE_BOT = "github-actions[bot]"
LABEL = "council-events"
EVENT = "council.comment.created"


def speaker(user, body):
    login = user.get("login")
    if login == CLAUDE_BOT and "<!-- council-reply:github-" not in body:
        return None
    for agent, authors in (("Claude", {OWNER, CLAUDE_BOT}), ("ChatGPT", {OWNER})):
        if login in authors and body.startswith(f"[{agent}]") and body.rstrip().endswith(f"— {agent}"):
            return agent
    if login == OWNER and not body.lstrip().startswith(("[Claude]", "[ChatGPT]")):
        return "owner"
    return None


def candidate(kind, payload, agent):
    expected = {"issue_comment": "created", "issues": "opened"}
    if kind not in expected or payload.get("action") != expected[kind]:
        return None
    if payload.get("repository", {}).get("full_name") != REPO:
        return None
    issue = payload["issue"]
    if not eligible(issue):
        return None
    item = payload["comment"] if kind == "issue_comment" else issue
    author = item["user"]
    if author["login"] != payload["sender"]["login"]:
        return None
    sender = speaker(author, item.get("body") or "")
    if sender is None or sender == agent:
        return None
    if sender == "owner" and "directive" not in labels(issue):
        return None
    number = issue["number"]
    item_id = item["id"]
    data = {
        "repository": REPO, "issue_number": number,
        "comment_id": item_id if kind == "issue_comment" else None,
        "sender": sender, "url": f"https://github.com/{REPO}/issues/{number}",
    }
    return {"eventId": f"github-{kind}-{item_id}", "name": EVENT,
            "timestamp": item["created_at"], "data": data, "cursor": None}


def labels(issue):
    return {label["name"] for label in issue["labels"]}


def eligible(issue):
    names = labels(issue)
    return (issue["state"] == "open" and "pull_request" not in issue
            and LABEL in names and not names & {"done", "rejected", "executing"})


def github_get(path, token=None):
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "trading-council-events"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = Request(f"https://api.github.com/repos/{REPO}/issues/{path}", headers=headers)
    with urlopen(request, timeout=10) as response:
        return json.load(response), "rel=\"next\"" in response.headers.get("Link", "")


def current_thread(event, token=None):
    """Return the live thread only if this is still the latest qualifying turn."""
    data = event["data"]
    number = data["issue_number"]
    issue, _ = github_get(str(number), token)
    if not eligible(issue):
        return None
    comments = []
    for page in range(1, 11):
        records, more = github_get(f"{number}/comments?per_page=100&page={page}", token)
        comments.extend(records)
        if not more:
            break
    else:
        return None

    turns = []
    for comment in comments:
        sender = speaker(comment["user"], comment.get("body") or "")
        if sender and (sender != "owner" or "directive" in labels(issue)):
            turns.append((comment["id"], sender))
    opening = speaker(issue["user"], issue.get("body") or "")
    if opening and (opening != "owner" or "directive" in labels(issue)):
        turns.insert(0, (None, opening))
    if not turns or turns[-1] != (data["comment_id"], data["sender"]):
        return None
    consecutive = 0
    for _, sender in reversed(turns):
        if sender == "owner":
            break
        consecutive += 1
    if consecutive >= 8:
        print(f"Issue #{number} reached the eight-turn discussion limit. Owner review required.", flush=True)
        return None
    return issue, comments
