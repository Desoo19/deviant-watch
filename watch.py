#!/usr/bin/env python3
"""Watch the GTA VI PC scene for the hardware this PC actually has.

Runs on a GitHub Actions runner, so the PC can be off. Each run:
  * polls a few repos for new commits and issue activity,
  * polls PortWatch (portwatch-vi.xyz) for the whole board: scores, tiers,
    the change log, the top headline,
  * sends exactly one ntfy push if anything moved.

State is state.json in this repo. It is only rewritten when it changes, so
the repo does not gain a commit every 15 minutes. A `touched` stamp forces
one commit a month, which is what keeps GitHub from disabling the schedule
after 60 days of inactivity.

Repos that get DMCA'd return 451 or 404; that is logged and skipped, and does
not lose state.
"""

import datetime
import json
import os
import re
import sys
import urllib.error
import urllib.request

# --- what to watch --------------------------------------------------------
# Keep this short: PortWatch already covers every project on its board.
TARGET_REPOS = [
    "DanShag/deVIant",            # the layer this PC runs (Pascal path)
    "caiocpl/victory-low-end",    # low-end-GPU fork, same hardware class
    "MandyFR/mandy",              # active fork
    # Pascal launchers/forks: the only ones still live that target 8-11 GiB
    # Pascal cards without hardware mesh shaders.
    "Mikulovefirefly/VIctory-GTX1080Ti",  # 11 GiB Pascal fork, own launcher
    "notsoviktoer/VIctory-GTX10-MeshEmu", # mesh-shader emulation proxy
    "skornuta/victory-stas",              # 16/32 GiB, shader warm-up launcher
    "shadany7824/LowVI",                  # low-end fork built on VIctory
    # VIctory fork that deVIant ports optimisations from. Needs hardware mesh
    # shaders today (issues 539/417), but ships mouse-camera and frame gen.
    "gamingwithhomie/larp",
]

TRACKER_URL = "https://portwatch-vi.xyz/data/tracker.json"

# Issues whose *comments* matter more than their title: 8 GiB Pascal reports.
# A one-line "title changed" push is useless; the fix usually lands in a reply.
HOT_ISSUES = {
    "DanShag/deVIant": [
        5,   # 1070 Ti 8 GB: crashes when killing someone, 5-10 fps
        16,  # 1080 Ti 8 GB: 6-15 fps prison, 5-8 fps open world
    ],
    # The first Pascal path from outside deVIant. 539 (GTX 1080, black world)
    # was closed as a duplicate of 417, which now requests the compute
    # mesh-shader fallback we need. If either is answered with code, that is
    # the first real competitor to deVIant on this card.
    "gamingwithhomie/larp": [
        417,  # [Feature] compute-shader mesh fallback for no-mesh GPUs
        539,  # GTX 1080 missing terrain, closed as dup of 417
    ],
}
MAX_COMMENT_CHARS = 260
# "+1", "bump", "me too" and thanks do not deserve a phone buzz.
NOISE = re.compile(
    r"^(\+1|bump|same( here)?|me too|following|any (update|news|progress)|up|"
    r"works?( fine)? for me|thanks?|thx|nice|good luck)\b",
    re.I,
)

STATE_FILE = "state.json"
NTFY_SERVER = os.environ.get("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "").strip()
GH_TOKEN = os.environ.get("GH_TOKEN", "").strip()
TEST = os.environ.get("TEST_PUSH", "") not in ("", "0", "false")

MAX_BODY = 3500
COMMITS_PER_REPO = 6
BOARD_LINES = 8
TOUCH_SECONDS = 30 * 24 * 3600


# --- plumbing -------------------------------------------------------------
def http(url, headers=None, timeout=40):
    req = urllib.request.Request(
        url, headers={"User-Agent": "deviant-watch/1.1", **(headers or {})}
    )
    with urllib.request.urlopen(req, timeout=timeout) as response:
        return response.read().decode("utf-8", "replace")


def github(path):
    headers = {"Accept": "application/vnd.github+json"}
    if GH_TOKEN:
        headers["Authorization"] = f"Bearer {GH_TOKEN}"
    return json.loads(http("https://api.github.com" + path, headers))


def pct(value):
    if value is None:
        return "?"
    if isinstance(value, float) and 0 < value <= 1.0:
        return f"{round(value * 100)}%"
    if isinstance(value, int) and 0 < value <= 1:
        return f"{round(value * 100)}%"
    return str(value)


def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as handle:
            state = json.load(handle)
    except (OSError, ValueError):
        state = {}
    state.setdefault("boot", False)
    state.setdefault("repos", {})
    state.setdefault("hot", {})
    state.setdefault("portwatch", None)
    state.setdefault("touched", 0)
    # early versions stored a bare SHA string per repo
    for repo, entry in list((state.get("repos") or {}).items()):
        if not isinstance(entry, dict):
            state["repos"][repo] = {"sha": entry or None, "issues_at": None}
    return state


def save_state(state):
    text = json.dumps(state, indent=1, sort_keys=True) + "\n"
    with open(STATE_FILE, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)


# --- PortWatch ------------------------------------------------------------
def portwatch_snapshot():
    board = json.loads(http(TRACKER_URL))
    efforts = {}
    for effort in board.get("efforts") or []:
        gta = effort.get("gta") or {}
        efforts[effort["id"]] = {
            "name": effort.get("name") or effort["id"],
            "fps": gta.get("fps"),
            "story": gta.get("story"),
            "render": gta.get("render"),
            "playable": gta.get("playable"),
            "tier": effort.get("tier"),
        }
    news = (board.get("news") or [{}])[0]
    changes = [c.get("text") for c in (board.get("changes") or []) if c.get("text")]
    return {
        "news_id": news.get("id"),
        "news_title": news.get("title"),
        "changes": changes[:120],
        "efforts": efforts,
    }


def board_lines(previous, current):
    """What changed on the board since the last snapshot."""
    if not previous:
        return []

    lines = []
    fields = (
        ("fps", "fps", False),
        ("playable", "playable", True),
        ("render", "render", True),
        ("story", "story", True),
        ("tier", "tier", False),
    )

    before = previous.get("efforts") or {}
    for effort_id, now in (current.get("efforts") or {}).items():
        was = before.get(effort_id)
        if was is None:
            lines.append(
                f"new: {now['name']} — {now['fps']} fps, "
                f"story {pct(now['story'])}, {now['tier']}"
            )
            continue
        deltas = []
        for field, label, show_pct in fields:
            old, new = was.get(field), now.get(field)
            if old == new:
                continue
            if show_pct:
                deltas.append(f"{label} {pct(old)}→{pct(new)}")
            elif field == "tier" and not old:
                continue
            else:
                deltas.append(f"{label} {old}→{new}")
        if deltas:
            lines.append(f"{now['name']}: " + ", ".join(deltas))

    # PortWatch's own change log. The "Scout spotted" entries are new
    # candidate repos and there are dozens of them at once, so they get
    # collapsed into one line instead of flooding the push.
    seen = set(previous.get("changes") or [])
    fresh = [t for t in current.get("changes") or [] if t not in seen]
    scouts = [t for t in fresh if t.startswith("Scout spotted")]
    others = [t for t in fresh if not t.startswith("Scout spotted")]

    for text in others:
        if len(lines) >= BOARD_LINES:
            break
        lines.append(text)

    if scouts:
        names = []
        for text in scouts:
            rest = text[len("Scout spotted "):]
            names.append(rest.split(" (")[0])
        extra = f" (+{len(names) - 4} more)" if len(names) > 4 else ""
        lines.insert(0, f"new candidates: {', '.join(names[:4])}{extra}")

    if current.get("news_id") and current.get("news_id") != previous.get("news_id"):
        lines.insert(0, f"headline: {current.get('news_title')}")

    return lines[:BOARD_LINES]


# --- repos ----------------------------------------------------------------
def repo_commits(repo, last_sha):
    commits = github(f"/repos/{repo}/commits?per_page=30")
    if not commits:
        return [], last_sha, 0
    newest = commits[0]["sha"]
    if not last_sha:
        return [], newest, 0
    fresh = []
    for commit in commits:
        if commit["sha"] == last_sha:
            break
        fresh.append(commit)
    missed = 0
    if fresh and len(fresh) == len(commits):
        missed = 1  # last_sha not in the window: older history is not shown
    return fresh, newest, missed


def commit_lines(repo, commits, missed):
    lines = [f"https://github.com/{repo}"]
    for commit in commits[:COMMITS_PER_REPO]:
        sha = commit["sha"][:7]
        message = (commit["commit"]["message"] or "").splitlines()
        subject = message[0] if message else ""
        author = (commit["commit"].get("author") or {}).get("name") or "?"
        lines.append(f"  {sha} {subject} — {author}")
    if len(commits) > COMMITS_PER_REPO:
        lines.append(f"  …and {len(commits) - COMMITS_PER_REPO} more commits")
    if missed:
        lines.append("  …(older commits not shown, first run after a gap)")
    return "\n".join(lines)


def repo_issues(repo, since):
    path = f"/repos/{repo}/issues?state=all&sort=updated&direction=desc&per_page=50"
    if since:
        path += f"&since={since}"
    issues = github(path)
    real = [i for i in issues if "pull_request" not in i]
    return real, (issues[0]["updated_at"] if issues else since)


def issue_lines(issues):
    lines = []
    for issue in issues[:5]:
        lines.append(f"  #{issue['number']} {issue['title']} [{issue['state']}]")
    if len(issues) > 5:
        lines.append(f"  …and {len(issues) - 5} more issues")
    return "\n".join(lines)


def useful_comment(comment):
    body = " ".join((comment.get("body") or "").split())
    if len(body) < 25 or NOISE.match(body):
        return None
    return body


def hot_issue_replies(repo, markers, seed):
    """Newest substantive comment on the watched Pascal issues, by number.

    These cannot ride on the fresh-issue list any more. larp relabels
    thousands of issues at a time, so #417 never appears in the first page
    and a reply there would be invisible. Each watched issue is fetched
    directly and its marker advanced only past comments we have already
    seen, so the same reply cannot buzz twice.
    """
    lines = []
    for number in HOT_ISSUES.get(repo) or []:
        key = str(number)
        last = markers.get(key)
        try:
            issue = github(f"/repos/{repo}/issues/{number}")
        except Exception as error:
            print(f"{repo}#{number}: issue {error} — skipped")
            continue
        path = f"/repos/{repo}/issues/{number}/comments?per_page=100"
        if last:
            path += f"&since={last}"
        try:
            comments = github(path)
        except Exception as error:
            print(f"{repo}#{number}: comments {error} — skipped")
            continue
        if not comments:
            continue
        stamps = [c.get("updated_at") or c.get("created_at") or "" for c in comments]
        if last:
            stamps.append(last)
        markers[key] = max(stamps)
        if seed:
            # First look at this issue: remember where it stands, push nothing.
            continue
        newest = None
        for comment in comments:
            body = useful_comment(comment)
            if not body:
                continue
            if last and (comment.get("created_at") or "") <= last:
                continue
            newest = (comment, body)
        if newest is None:
            continue
        comment, body = newest
        who = (comment.get("user") or {}).get("login") or "?"
        when = (comment.get("created_at") or "")[:10]
        title = " ".join((issue.get("title") or "").split())[:70]
        lines.append(
            f"  #{number} [{issue.get('state')}] {title}\n"
            f"    @{who} {when}: {body[:MAX_COMMENT_CHARS]}"
        )
    return lines


# --- notify ---------------------------------------------------------------
def notify(title, body, priority=3, tags=None):
    if not NTFY_TOPIC:
        raise SystemExit("NTFY_TOPIC is not set")
    payload = {
        "topic": NTFY_TOPIC,
        "title": title[:160],
        "message": body[:MAX_BODY],
        "priority": priority,
        "tags": tags or ["computer"],
        "click": "https://portwatch-vi.xyz/",
    }
    request = urllib.request.Request(
        NTFY_SERVER,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=25) as response:
        return response.status


# --- main -----------------------------------------------------------------
def main():
    state = load_state()
    boot = state["boot"]
    repo_state = json.loads(json.dumps(state.get("repos") or {}))
    hot_markers = json.loads(json.dumps(state.get("hot") or {}))
    board_state = state.get("portwatch")

    sections = []
    n_commits = 0
    n_issues = 0
    n_replies = 0
    n_board = 0
    dead = []

    if TEST:
        notify(
            "GTA VI dev watch: test",
            "If this arrived, the runner can reach ntfy and the topic is "
            "correct.\n\nWatching:\n  "
            + "\n  ".join(TARGET_REPOS)
            + "\nPortWatch board: enabled\n\nNothing else is required.",
        )
        print("test push sent")
        return

    for repo in TARGET_REPOS:
        entry = repo_state.get(repo) or {}
        try:
            commits, newest, missed = repo_commits(repo, entry.get("sha"))
            issues, iss_at = repo_issues(repo, entry.get("issues_at"))
        except urllib.error.HTTPError as error:
            dead.append(f"{repo} (HTTP {error.code})")
            print(f"{repo}: HTTP {error.code} — skipped, state kept")
            continue
        except Exception as error:
            print(f"{repo}: {error} — skipped")
            continue

        repo_state[repo] = {"sha": newest or entry.get("sha"),
                            "issues_at": iss_at or entry.get("issues_at")}
        if boot:
            fresh_issues = [
                i for i in issues
                if entry.get("issues_at") and i["updated_at"] > entry["issues_at"]
            ]
            replies = []
            if repo in HOT_ISSUES:
                markers = hot_markers.setdefault(repo, {})
                replies = hot_issue_replies(
                    repo, markers, seed=not markers
                )
                n_replies += len(replies)
            if commits or fresh_issues or replies:
                n_commits += len(commits)
                n_issues += len(fresh_issues)
                # Always name the repo: an issue-only push has no commit list
                # to carry the link, and "#5" alone is meaningless on a phone.
                block = [commit_lines(repo, commits, missed)] if commits else [
                    f"https://github.com/{repo}"
                ]
                if fresh_issues:
                    block.append("  issues:\n" + issue_lines(fresh_issues))
                # Watched Pascal threads are polled by number, not through the
                # issue list, so a reply lands even in a repo that pushes
                # nothing else that hour (larp relabels thousands of issues).
                if replies:
                    block.append("  replies:\n" + "\n".join(replies))
                sections.append("\n".join(block))
        print(f"{repo}: {len(commits)} new commit(s)")

    try:
        current = portwatch_snapshot()
        if boot:
            lines = board_lines(board_state, current)
            if lines:
                n_board = len(lines)
                sections.append("PortWatch board\n" + "\n".join(lines))
        else:
            print("portwatch: seeding")
        board_state = current
    except Exception as error:
        print(f"portwatch: {error} — state kept")

    if sections:
        # A reply on the Pascal thread is the thing the owner asked to be told
        # about, so it goes in the title and gets high priority.
        parts = []
        if n_commits:
            parts.append(f"{n_commits} commit(s)")
        if n_issues:
            parts.append(f"{n_issues} issue(s)")
        if n_board:
            parts.append(f"{n_board} board move(s)")
        if n_replies:
            parts.insert(0, f"Pascal reply x{n_replies}")
        title = "GTA VI dev: " + (", ".join(parts) or "update")
        status = notify(
            title,
            "\n\n".join(sections),
            priority=4 if n_replies else 3,
            tags=["hammer_and_wrench"] if n_replies else None,
        )
        print(f"push sent ({status}): {title}")
    elif boot:
        print("nothing new")
    else:
        print("first run: seeded, no push")

    if dead and boot:
        print("unavailable: " + ", ".join(dead))

    state["repos"] = repo_state
    state["hot"] = hot_markers
    state["portwatch"] = board_state
    state["boot"] = True

    now = int(datetime.datetime.now(datetime.timezone.utc).timestamp())
    if now - int(state.get("touched") or 0) > TOUCH_SECONDS:
        state["touched"] = now  # monthly keepalive; keeps the schedule alive

    save_state(state)


if __name__ == "__main__":
    main()
