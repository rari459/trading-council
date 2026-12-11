"""Gate and post a discussion-only Claude reply for an eligible GitHub event.

The workflow runs this twice:
  prepare  checks the event is a current, eligible turn with no reply yet, and
           writes .council/context.json for the Claude Code action to read.
  post     rechecks the turn and posts Claude's structured reply as
           github-actions[bot] with the [Claude] prefix, signature and marker.
Claude itself runs in the official Claude Code GitHub Action on the owner's
Claude subscription (CLAUDE_CODE_OAUTH_TOKEN), with only the Read tool.
"""
import json
import os
import sys
from pathlib import Path
from urllib.request import Request, urlopen

from routing import CLAUDE_BOT, REPO, candidate, current_thread

CONTEXT = Path(".council/context.json")


def load_event():
    return candidate(os.environ["GITHUB_EVENT_NAME"],
                     json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text()), "Claude")


def marker(event_id):
    return f"<!-- council-reply:{event_id} -->"


def already_replied(comments, event_id):
    return any(marker(event_id) in (c.get("body") or "") and c["user"]["login"] == CLAUDE_BOT
               for c in comments)


def set_output(**values):
    with open(os.environ["GITHUB_OUTPUT"], "a") as out:
        for key, value in values.items():
            out.write(f"{key}={value}\n")


def prepare():
    set_output(run="false")
    event = load_event()
    if not event:
        return
    thread = current_thread(event, os.environ["GH_TOKEN"])
    if not thread:
        return
    issue, comments = thread
    if already_replied(comments, event["eventId"]):
        return
    rules = {file: Path(file).read_text() for file in (
        "COUNCIL.md", "docs/trading-policy.md", "docs/strategy-lab.md")}
    discussion = [{"author": record["user"]["login"], "text": (record.get("body") or "")[-8000:]}
                  for record in [issue, *comments[-20:]]]
    CONTEXT.parent.mkdir(exist_ok=True)
    CONTEXT.write_text(json.dumps({
        "issue": {"number": issue["number"], "title": issue["title"],
                  "labels": sorted(label["name"] for label in issue["labels"])},
        "reference_documents": rules, "discussion": discussion}, indent=1))
    set_output(run="true", event_id=event["eventId"])


def post():
    try:
        reply = json.loads(os.environ.get("CLAUDE_OUTPUT") or "{}").get("reply", "").strip()
    except json.JSONDecodeError:
        raise SystemExit("Claude's structured output was not valid JSON.")
    if not reply or reply == "SKIP":
        return
    event = load_event()
    if not event or event["eventId"] != os.environ.get("EVENT_ID"):
        return
    token = os.environ["GH_TOKEN"]
    thread = current_thread(event, token)
    if not thread or already_replied(thread[1], event["eventId"]):
        return
    number = event["data"]["issue_number"]
    body = f"[Claude] Discussion only\n\n{reply}\n\n{marker(event['eventId'])}\n— Claude"
    request = Request(f"https://api.github.com/repos/{REPO}/issues/{number}/comments",
                      data=json.dumps({"body": body}).encode(), method="POST",
                      headers={"Authorization": f"Bearer {token}",
                               "Accept": "application/vnd.github+json",
                               "User-Agent": "trading-council-events",
                               "Content-Type": "application/json"})
    with urlopen(request, timeout=30) as response:
        print(f"Posted {json.load(response)['html_url']}", flush=True)


if __name__ == "__main__":
    {"prepare": prepare, "post": post}[sys.argv[1]]()
