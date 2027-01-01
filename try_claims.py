"""Run the made-up claim files in samples/claims through the AI step and compare each result
with samples/claims/expected.json.

    py -3.12 try_claims.py          (Windows)
    python3.12 try_claims.py        (Mac, Linux)

Needs the same setup as try_it.py: Docker running and an AI key in .env. The key stays on your
computer; each claim's notes are sent to the AI provider you set in .env. The files are fictional.
Full results are saved to claim-results.json, which Git ignores.
"""

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import try_it

ROOT = try_it.ROOT
FOLDER = ROOT / "samples" / "claims"
RESULTS = ROOT / "claim-results.json"


def start_service(client):
    import httpx

    try:
        client.get("/docs")
        try_it.stop(f"something is already running on port {try_it.PORT}. Close it and try again.")
    except httpx.TransportError:
        pass
    with try_it.LOG.open("w") as log:
        service = subprocess.Popen(
            [str(try_it.PYTHON), "-m", "uvicorn", "app.main:app", "--port", str(try_it.PORT)],
            cwd=ROOT, stdout=log, stderr=log,
        )
    print("\n== Starting the service", flush=True)
    for _ in range(120):
        if service.poll() is not None:
            try_it.stop(f"the service did not start:\n{try_it.LOG.read_text(errors='replace')[-3000:]}")
        try:
            client.get("/docs")
            return service
        except httpx.TransportError:
            time.sleep(0.5)
    service.terminate()
    try_it.stop(f"the service did not answer within a minute. See {try_it.LOG}")


def main() -> None:
    import httpx

    expected = {k: v for k, v in json.loads((FOLDER / "expected.json").read_text()).items() if not k.startswith("_")}
    only = [a for a in sys.argv[1:] if a.startswith("CLM-")]
    files = [p for p in sorted(FOLDER.glob("CLM-*.json")) if not only or p.stem in only]
    client = httpx.Client(base_url=try_it.URL, timeout=600, trust_env=False)
    service = start_service(client)
    try:
        token = try_it.add_user("Claim files feed", "--can", "upload")
        results, matched = {}, 0
        print(f"== Sending {len(files)} claim files to the AI step\n", flush=True)
        for path in files:
            want = expected[path.stem]
            reply = client.post("/claims/assess", content=path.read_bytes(),
                                headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
            if reply.status_code != 200:
                print(f"{path.stem}  FAILED ({reply.status_code}): {reply.text[:300]}")
                continue
            body = reply.json()
            results[path.stem] = body
            ai = body["ai_reading"]
            got = {"status": body["status"], "assigned_to": body["assigned_to"],
                   "rules": sorted(r["rule_id"] for r in body["fired_rules"])}
            ok = got == {**want["expected"], "rules": sorted(want["expected"]["rules"])} and not ai["error"]
            matched += ok
            careful = set(want["careful_reader"]["signals"])
            print(f"{path.stem}  {'MATCH' if ok else 'DIFFERENT'}  {want['case']}")
            print(f"   expected: {want['expected']['status']} {want['expected']['assigned_to'] or ''}")
            print(f"   got:      {got['status']} {got['assigned_to'] or ''} {got['rules'] or ''}")
            if ai["error"]:
                print(f"   AI error: {ai['error']}")
            print(f"   AI quoted: {', '.join(sorted(ai['signals'])) or 'no signals'}")
            extra, missed = set(ai["signals"]) - careful, careful - set(ai["signals"])
            if extra:
                print(f"   quoted beyond a careful reader: {', '.join(sorted(extra))}")
                for name in sorted(extra):
                    print(f"      {name}: \"{ai['signals'][name]['quote']}\"")
            if missed:
                print(f"   missed: {', '.join(sorted(missed))}")
            for r in ai["rejected"]:
                print(f"   thrown out: {r['item']} ({r['reason']})")
            print()
        RESULTS.write_text(json.dumps(results, indent=2))
        print(f"== {matched} of {len(files)} matched. Full results are in {RESULTS.name}.")
    finally:
        service.terminate()


if __name__ == "__main__":
    os.chdir(ROOT)
    try_it.load_env()
    if "--ready" in sys.argv:
        main()
    else:
        try_it.prepare()
        sys.exit(subprocess.run([str(try_it.PYTHON), str(Path(__file__).resolve()), "--ready", *sys.argv[1:]]).returncode)
