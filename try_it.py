"""Set everything up, start the service and run one real document through it.

    py -3.12 try_it.py          (Windows)
    python3.12 try_it.py        (Mac, Linux)

For trying the project on your own computer only: it creates two test users and keeps their
tokens in test-tokens.json, which Git ignores. Safe to run again.
"""

import json
import os
import subprocess
import sys
import time
import webbrowser
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PYTHON = ROOT / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
TOKENS = ROOT / "test-tokens.json"
LOG = ROOT / ".venv" / "service.log"
SAMPLE = ROOT / "samples" / "sample-nav.pdf"
PORT = int(os.environ.get("TRY_IT_PORT", "8000"))
URL = f"http://127.0.0.1:{PORT}"
REVIEWER_ROLES = ("Fund Operations Manager", "CCO", "Human Reviewer", "Compliance Officer")


def stop(message: str) -> None:
    sys.exit(f"\nSTOPPED: {message}")


def run(step: str, *command: object, hint: str) -> None:
    print(f"\n== {step}", flush=True)
    try:
        code = subprocess.run([str(c) for c in command], cwd=ROOT).returncode
    except FileNotFoundError:
        code = 1
    if code:
        stop(hint)


def load_env() -> None:
    path = ROOT / ".env"
    if not path.exists():
        stop("there is no .env file. Copy .env.example to .env and put your key in it.")
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        name, equals, value = line.partition("=")
        if equals and not name.lstrip().startswith("#"):
            os.environ[name.strip()] = value.strip()
    provider = os.environ.get("INTAKE_PROVIDER") or "anthropic"
    if not os.environ.get(f"{provider.upper()}_API_KEY"):
        stop(f"{provider.upper()}_API_KEY is empty in .env.")
    print(f"Documents will be read by: {provider}")


def add_user(name: str, *access: str) -> str:
    done = subprocess.run(
        [str(PYTHON), "-m", "app.users", "add", name, *access, "--by", "try_it.py", "--reason", "Trying the project"],
        cwd=ROOT, capture_output=True, text=True,
    )
    if done.returncode:
        stop(f"could not create {name}:\n{done.stderr}")
    return done.stdout.split("shown only once: ")[1].split()[0]


def main() -> None:
    import httpx  # installed in .venv by the first half of this script

    def get(path: str, token: str) -> httpx.Response:
        return client.get(path, headers={"Authorization": f"Bearer {token}"})

    client = httpx.Client(base_url=URL, timeout=600, trust_env=False)
    try:
        client.get("/docs")
        stop(f"something is already running on port {PORT}. Close it (Ctrl+C in its window) and try again.")
    except httpx.TransportError:
        pass

    with LOG.open("w") as log:
        service = subprocess.Popen(
            [str(PYTHON), "-m", "uvicorn", "app.main:app", "--port", str(PORT)], cwd=ROOT, stdout=log, stderr=log
        )
    try:
        print("\n== Starting the service", flush=True)
        for _ in range(120):
            if service.poll() is not None:
                stop(f"the service did not start:\n{LOG.read_text(errors='replace')[-3000:]}")
            try:
                client.get("/docs")
                break
            except httpx.TransportError:
                time.sleep(0.5)
        else:
            stop(f"the service did not answer within a minute. See {LOG}")

        tokens = json.loads(TOKENS.read_text()) if TOKENS.exists() else {}
        if not tokens or any(get("/decisions", t).status_code == 401 for t in tokens.values()):
            tokens = {
                "uploader": add_user("Test Uploader", "--can", "upload"),
                "reviewer": add_user(
                    "Test Reviewer", *(a for r in REVIEWER_ROLES for a in ("--role", r)), "--can", "audit"
                ),
            }
            TOKENS.write_text(json.dumps(tokens, indent=2))

        print("== Uploading samples/sample-nav.pdf (it says 10,062,000; we say 10,000,000)", flush=True)
        started = time.monotonic()
        reply = client.post(
            "/upload", headers={"Authorization": f"Bearer {tokens['uploader']}"},
            files={"file": (SAMPLE.name, SAMPLE.read_bytes())}, data={"source_values": '{"nav": 10000000}'},
        )
        if reply.status_code != 200:
            stop(f"upload failed ({reply.status_code}): {reply.text}")
        result = reply.json()
        replay = get(f"/replay/{result['document_id']}", tokens["reviewer"]).json()
        chain = get("/verify-chain", tokens["reviewer"]).json()
        expected = [r["rule_id"] for r in result["fired_rules"]] == ["NAV-MISMATCH-50BPS"] and not result["not_checked"]

        print("\n================ RESULT: safe to copy and share ================")
        print("Read correctly:   ", "YES" if expected else "NO - see below")
        print("Seconds:          ", round(time.monotonic() - started, 1))
        print("Status:           ", result["status"])
        print("Summary:          ", result["summary"])
        print("Document type:    ", result["document_type"], "| as of", result["document_as_of_date"])
        print("Checks:           ", json.dumps(result["checks"]))
        print("Could not check:  ", json.dumps(result["not_checked"]))
        print("Warnings:         ", json.dumps(result["warnings"]))
        print("Replay matches:   ", replay.get("supervisor_decision_reproduced"))
        print("Evidence intact:  ", chain.get("valid"))
        print("=================================================================")
        print(f"\nNow sign it off yourself. Your two tokens are in {TOKENS.name} (keep that file private).")
        print("In the page: paste the reviewer token, click Save, open Decisions, click Decide.")
        print("\nThe service is running. Leave this window open; press Ctrl+C to stop it.", flush=True)
        if "--no-browser" not in sys.argv:
            webbrowser.open((ROOT / "frontend" / "index.html").as_uri())
        service.wait()
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        service.terminate()


def prepare() -> None:
    if sys.version_info[:2] != (3, 12):
        stop(f"this needs Python 3.12, and this is {sys.version.split()[0]}. Install it from python.org.")
    if not PYTHON.exists():
        run("Creating .venv", sys.executable, "-m", "venv", ROOT / ".venv", hint="could not create .venv.")
    run("Installing libraries (a few minutes the first time)", PYTHON, "-m", "pip", "install", "-q",
        "--disable-pip-version-check", "-r", "requirements.txt", hint="the install failed; the reason is above.")
    run("Starting the database", "docker", "compose", "up", "-d", "--wait",
        hint="the database did not start. Open Docker Desktop, wait until it says it is running, and try again.")
    run("Creating the tables", PYTHON, "-m", "alembic", "upgrade", "head", hint="see the error above.")
    run("Loading the example rules", PYTHON, "-m", "app.playbook.seed", hint="see the error above.")


if __name__ == "__main__":
    os.chdir(ROOT)
    load_env()
    if "--ready" in sys.argv:
        main()
    else:
        prepare()
        # Continue inside .venv, where the libraries are.
        try:
            sys.exit(subprocess.run([str(PYTHON), str(Path(__file__).resolve()), "--ready", *sys.argv[1:]]).returncode)
        except KeyboardInterrupt:
            pass
