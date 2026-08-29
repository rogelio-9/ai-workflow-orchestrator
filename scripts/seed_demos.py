"""Create the demo workflows in demos/*.json.

Goes through the GraphQL API rather than writing to Postgres directly. That is
slower and needs a token, and it is the right trade: the seeder then exercises
the same validation, ownership and versioning path a user does, so a demo that
seeds cleanly is a demo that can actually be created. Seeding straight into the
database would happily insert a workflow the API would reject.

Idempotent by name. Re-running updates the definition in place, which bumps the
version through the ordinary copy-on-write path and leaves earlier runs pinned
to the graph they executed.

    JWT_SECRET=$(grep ^JWT_SECRET .env | cut -d= -f2-) \
      python scripts/seed_demos.py <user-uuid>

SEED_MODEL picks the model the demos use. It defaults to mock:echo so the
demos work for someone who has cloned the repo and has no API key at all --
the graph, the chaining and the routing are all still real, only the text is
canned. Set SEED_MODEL=gemini:gemini-flash-lite-latest for real output.
"""

import json
import os
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

DEMOS = Path(__file__).resolve().parent.parent / "demos"
GATEWAY = os.environ.get("GATEWAY_URL", "http://localhost:4000/graphql")
MODEL = os.environ.get("SEED_MODEL", "mock:echo")

LIST = "{ workflows { id name } }"
CREATE = """
mutation ($name: String!, $dag: JSON!) {
  createWorkflow(name: $name, dagJson: $dag) { id name version }
}
"""
UPDATE = """
mutation ($id: UUID!, $dag: JSON!) {
  updateWorkflow(id: $id, dagJson: $dag) { id name version }
}
"""


def mint(subject: str) -> str:
    from jose import jwt

    secret = os.environ.get("JWT_SECRET")
    if not secret:
        sys.exit("JWT_SECRET is not set")
    now = datetime.now(timezone.utc)
    return jwt.encode(
        {"sub": subject, "iat": now, "exp": now + timedelta(hours=1)},
        secret,
        algorithm=os.environ.get("JWT_ALGORITHM", "HS256"),
    )


def call(token: str, query: str, **variables) -> dict:
    request = urllib.request.Request(
        GATEWAY,
        data=json.dumps({"query": query, "variables": variables or None}).encode(),
        headers={"content-type": "application/json", "authorization": f"Bearer {token}"},
    )
    try:
        body = json.load(urllib.request.urlopen(request))
    except urllib.error.HTTPError as exc:
        sys.exit(f"{GATEWAY} returned {exc.code}: {exc.read().decode()[:300]}")

    if body.get("errors"):
        sys.exit(f"graphql error: {body['errors'][0]['message']}")
    return body["data"]


def load(path: Path) -> dict:
    demo = json.loads(path.read_text())
    # The model is substituted rather than hardcoded so the same file serves
    # both a keyless clone and a real run.
    dag = json.loads(json.dumps(demo["dag_json"]).replace("$MODEL", MODEL))
    return {"name": demo["name"], "dag_json": dag}


def main() -> int:
    subject = sys.argv[1] if len(sys.argv) > 1 else os.environ.get("SEED_USER_ID")
    if not subject:
        sys.exit("usage: seed_demos.py <user-uuid>")

    token = mint(subject)
    existing = {w["name"]: w["id"] for w in call(token, LIST)["workflows"]}

    print(f"model: {MODEL}")
    for path in sorted(DEMOS.glob("*.json")):
        demo = load(path)
        name = demo["name"]

        if name in existing:
            result = call(token, UPDATE, id=existing[name], dag=demo["dag_json"])
            row = result["updateWorkflow"]
            print(f"  updated  {row['name']}  (now v{row['version']})")
        else:
            result = call(token, CREATE, name=name, dag=demo["dag_json"])
            row = result["createWorkflow"]
            print(f"  created  {row['name']}  {row['id']}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
