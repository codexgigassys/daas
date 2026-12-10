#!/usr/bin/env python3
"""
Minimal Jira helper for the stacktrace watcher agent (credentials stay out of the
agent's commands; they are read from env vars or /root/daas/.envrc).

    jira_cli.py search '<JQL>' [max_results]   # key | type | status | summary + description excerpt
    jira_cli.py get DAAS-123                   # full summary/status/description
    jira_cli.py create '<summary>' [label...] < description.txt   # creates a `bug` in DAAS
"""

import base64
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

PROJECT = "DAAS"
ISSUE_TYPE = "bug"
ENVRC = os.environ.get("STACKTRACE_WATCHER_ENVRC", "/root/daas/.envrc")


def load_envrc(path):
    if not os.path.exists(path):
        return
    with open(path) as f:
        for line in f:
            m = re.match(r"^\s*(?:export\s+)?([A-Za-z_]\w*)=(.*)$", line.strip())
            if m:
                value = m.group(2).strip()
                if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                    value = value[1:-1]
                os.environ.setdefault(m.group(1), value)


def request(method, path, params=None, body=None):
    url = os.environ["JIRA_URL"].rstrip("/") + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    auth = base64.b64encode(
        f"{os.environ['JIRA_USERNAME']}:{os.environ['JIRA_API_TOKEN']}".encode()
    ).decode()
    req = urllib.request.Request(
        url,
        method=method,
        data=json.dumps(body).encode() if body else None,
        headers={
            "Authorization": f"Basic {auth}",
            "Accept": "application/json",
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as e:
        sys.exit(f'Jira HTTP {e.code}: {e.read().decode(errors="replace")[:2000]}')


def search(jql, max_results=20):
    data = request(
        "GET",
        "/rest/api/2/search/jql",
        {
            "jql": jql,
            "maxResults": max_results,
            "fields": "summary,status,issuetype,description",
        },
    )
    issues = data.get("issues", [])
    print(f"{len(issues)} issue(s)")
    for issue in issues:
        f = issue["fields"]
        desc = " ".join((f.get("description") or "").split())[:300]
        print(
            f"{issue['key']} | {f['issuetype']['name']} | {f['status']['name']} | {f['summary']}\n    {desc}"
        )


def get(key):
    f = request(
        "GET",
        f"/rest/api/2/issue/{key}",
        {"fields": "summary,status,issuetype,description,labels"},
    )["fields"]
    print(
        f"{key} | {f['issuetype']['name']} | {f['status']['name']} | labels={f.get('labels')}\n"
        f"Summary: {f['summary']}\n\n{f.get('description') or ''}"
    )


def create(summary, labels):
    if os.environ.get("JIRA_CLI_READONLY") == "1":
        sys.exit("JIRA_CLI_READONLY=1: refusing to create issues (test mode)")
    description = sys.stdin.read()
    if not description.strip():
        sys.exit("description must be given on stdin")
    data = request(
        "POST",
        "/rest/api/2/issue",
        body={
            "fields": {
                "project": {"key": PROJECT},
                "issuetype": {"name": ISSUE_TYPE},
                "summary": summary[:250],
                "description": description,
                "labels": ["stacktrace-watcher", *labels],
            }
        },
    )
    print(f"created {data['key']}")


def main():
    load_envrc(ENVRC)
    args = sys.argv[1:]
    if len(args) >= 2 and args[0] == "search":
        search(args[1], int(args[2]) if len(args) > 2 else 20)
    elif len(args) == 2 and args[0] == "get":
        get(args[1])
    elif len(args) >= 2 and args[0] == "create":
        create(args[1], args[2:])
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main()
