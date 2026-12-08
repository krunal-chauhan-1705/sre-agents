"""GitHub API basics shared by the plugins that open PRs on the GitOps repo."""
import os

import httpx

GITHUB_API = "https://api.github.com"


def github_headers() -> dict[str, str]:
    return {
        "Authorization": f"Bearer {os.environ['GITHUB_PAT']}",  # header, never in the URL
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }


async def add_reviewers(gh: httpx.AsyncClient, pr: dict) -> str:
    """Assign PR_REVIEWERS and request their review. GitHub refuses a review request to the PR's
    author (the GITHUB_PAT owner), so they are assigned instead; a separate bot identity for the
    agent makes the review request work."""
    people = [u.strip() for u in os.environ.get("PR_REVIEWERS", "").split(",") if u.strip()]
    if not people:
        return ""
    notes = []
    r = await gh.post(f"/issues/{pr['number']}/assignees", json={"assignees": people})
    notes.append("assigned " + ",".join(people) if r.is_success else f"assign failed {r.status_code}")
    reviewers = [u for u in people if u.lower() != pr["user"]["login"].lower()]
    if reviewers:
        r = await gh.post(f"/pulls/{pr['number']}/requested_reviewers", json={"reviewers": reviewers})
        notes.append("review requested " + ",".join(reviewers) if r.is_success else f"review request failed {r.status_code}")
    return " (" + "; ".join(notes) + ")"
