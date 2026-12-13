#!/usr/bin/env python3
"""Turn finished test results into the receipts and release.json that Release Build checks.

Three steps, each writing into one evidence folder (the folder you later upload with the
Release Qualification Upload workflow):

  window  A finished soak run becomes a window receipt: installer_soak_24h or synthetic_72h from a
          synthetic soak, production_routine_72h from a routine-use soak (--routine-use). The whole
          soak folder (/var/lib/rackmarshal-soak, copied off the container) is checked first:
          unbroken receipt chain, COMPLETE.json present, the right window length and kind of soak.
  gate    A one-line PASS receipt for a check a person did and recorded elsewhere
          (tests, lifecycle, privacy_review, dependency_review, activation_<mode>).
  record  Collect every receipt in the folder into release.json, with the gates still waiting
          marked PENDING.

Every receipt names the commit and the exact release files (from `sha256sum dist/*` output), so
it cannot be reused for another build. Nothing here judges whether the release is good enough:
scripts/release-candidate-gate.py does that inside Release Build. Receipts never include host
names or other machine details from the soak. Nothing outside the evidence folder is changed.

Examples:
  make-qualification-receipts.py window --soak ./rackmarshal-soak --gate synthetic_72h \\
      --artifacts dist.sha256 --out evidence
  make-qualification-receipts.py gate --gate tests --source-commit SHA --artifacts dist.sha256 \\
      --out evidence --note "CI run 123 passed"
  make-qualification-receipts.py record --source-commit SHA --artifacts dist.sha256 --out evidence \\
      --activation local_explicit --activation private_hosted_explicit --pending production_routine_72h
"""
import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[1]
# The soak kit refuses to launch from a folder holding bytecode caches, so never write any there.
sys.dont_write_bytecode = True
sys.path.insert(0, str(ROOT / "qualification" / "soak"))
import driver  # noqa: E402  (the soak kit's own chain check)
from common import load  # noqa: E402

# Window gates this tool can make from a soak run: gate -> (receipt kind, window hours, routine-use soak?).
WINDOW_GATES = {"installer_soak_24h": ("installer_soak", 24, False),
                "synthetic_72h": ("disposable_synthetic", 72, False),
                "production_routine_72h": ("production_routine_use", 72, True)}
SIMPLE_GATES = {"tests", "lifecycle", "privacy_review", "dependency_review"}
ACTIVATIONS = {"local_explicit", "private_hosted_explicit", "desktop", "implicit", "other_clients",
               "broader_distribution"}
COMMIT = re.compile(r"[0-9a-f]{40}")


class ReceiptError(ValueError):
    """A refusal written for the person at the keyboard."""


def need(condition, message):
    if not condition:
        raise ReceiptError(message)


def read_artifacts(path):
    """Parse `sha256sum` output into {file name: sha256}."""
    artifacts = {}
    for line in Path(path).read_text().splitlines():
        if not line.strip():
            continue
        match = re.fullmatch(r"([0-9a-f]{64}) [ *](?:.*/)?([^/]+)", line.strip())
        need(match, "not a sha256sum line in %s: %r" % (path, line))
        need(match.group(2) not in artifacts, "file listed twice in %s: %s" % (path, match.group(2)))
        artifacts[match.group(2)] = match.group(1)
    need(artifacts, "%s lists no files" % path)
    return artifacts


def iso(utc_ns):
    seconds, nanos = divmod(utc_ns, 10**9)
    moment = datetime.fromtimestamp(seconds, timezone.utc).replace(microsecond=nanos // 1000)
    return moment.isoformat().replace("+00:00", "Z")


def write_new(folder, name, value):
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / name
    need(not path.exists(), "%s already exists; refusing to overwrite evidence" % path)
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n")
    return path


def window_receipt(soak, gate, artifacts):
    soak = Path(soak)
    need(gate in WINDOW_GATES, "window gates are %s" % ", ".join(sorted(WINDOW_GATES)))
    kind, hours, routine = WINDOW_GATES[gate]
    need(not (soak / "STOP.json").exists(), "the soak stopped (STOP.json); it cannot be used as evidence")
    need((soak / "COMPLETE.json").is_file(), "the soak has not finished (no COMPLETE.json)")
    config = load(soak / "config.json")
    try:
        rows, head = driver.validate_chain(soak, config)
    except (ValueError, KeyError, OSError) as error:
        raise ReceiptError("the soak's receipt chain does not check out: %s" % error)
    complete = load(soak / "COMPLETE.json")
    window_hours = complete.get("window_hours", config.get("window_hours", 24))
    need(window_hours == hours, "%s needs a %d-hour soak; this one was %d hours" % (gate, hours, window_hours))
    need(complete["source_commit"] == config["source_commit"] and complete["head_sha256"] == head
         and complete["samples"] == len(rows), "COMPLETE.json does not match the receipt chain")
    need(COMMIT.fullmatch(config["source_commit"]), "the soak's source commit is not a full commit id")
    domains = config.get("routine_domains") or []
    if routine:
        need(domains, "%s needs a routine-use soak (started with --routine-use)" % gate)
    else:
        need(not domains, "%s needs a synthetic soak; this one watched real systems (%s)" % (gate, ", ".join(domains)))
    samples = [{"sequence": row["index"], "at": iso(row["start"]["utc_ns"]), "result": "PASS"} for row in rows]
    return {"gate": gate, "result": "PASS", "kind": kind, "source_commit": config["source_commit"],
            "artifacts": artifacts, "start": samples[0]["at"], "finished": samples[-1]["at"], "samples": samples,
            "window_hours": hours, "package_version": config.get("package_version"),
            "soak_head_sha256": head, "retried_samples": sum(1 for row in rows if row["attempts"] == 2),
            "retried_sample_sequences": [row["index"] for row in rows if row["attempts"] == 2],
            "scope": driver.scope(config), **({"domains": domain_cycles(soak, rows, domains)} if routine else {})}


def domain_cycles(soak, rows, domains):
    """For each watched domain: how many different observations the samples saw (proof of repeated collection)."""
    seen = {domain: set() for domain in domains}
    for row in rows:
        body = load(Path(soak) / "samples" / ("%08d" % row["index"]) / row["checks"]["domain_freshness"]["execution_receipt"])
        for domain in domains:
            seen[domain].add(json.dumps(body["domains"][domain]["last_observation"], sort_keys=True))
    for domain, observations in seen.items():
        need(len(observations) > 1, "domain %s showed the same observation in every sample; it never collected again" % domain)
    return {domain: {"distinct_observations": len(observations)} for domain, observations in sorted(seen.items())}


def simple_receipt(gate, source_commit, artifacts, note):
    need(COMMIT.fullmatch(source_commit), "--source-commit must be the full 40-character commit id")
    receipt = {"gate": gate, "result": "PASS", "source_commit": source_commit, "artifacts": artifacts,
               "note": note.strip()}
    need(receipt["note"], "say what was checked and where the details are, with --note")
    if gate.startswith("activation_"):
        mode = gate[len("activation_"):]
        need(mode in ACTIVATIONS, "unknown activation mode: %s" % mode)
        receipt["activation"] = mode
    else:
        need(gate in SIMPLE_GATES, "gate must be one of %s or activation_<mode>" % ", ".join(sorted(SIMPLE_GATES)))
    return receipt


def build_record(folder, source_commit, artifacts, activations, pending):
    folder = Path(folder)
    need(COMMIT.fullmatch(source_commit), "--source-commit must be the full 40-character commit id")
    gates = {}
    for path in sorted(folder.glob("*.json")):
        if path.name == "release.json":
            continue
        receipt = json.loads(path.read_text())
        name = receipt.get("gate")
        need(path.name == "%s.json" % name, "%s should be named %s.json" % (path.name, name))
        need(receipt.get("source_commit") == source_commit, "%s is for another commit" % path.name)
        need(receipt.get("artifacts") == artifacts, "%s is for different release files" % path.name)
        gates[name] = {"status": "PASS", "receipt": path.name,
                       "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
    for name in pending:
        need(name not in gates, "%s has a receipt; it cannot also be PENDING" % name)
        gates[name] = {"status": "PENDING"}
    for mode in activations:
        need(mode in ACTIVATIONS, "unknown activation mode: %s" % mode)
    need(len(set(activations)) == len(activations), "activation mode listed twice")
    return {"source_commit": source_commit, "artifacts": artifacts, "supported_activation": list(activations),
            "gates": gates}


def parse(argv):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    steps = parser.add_subparsers(dest="step", required=True)
    window = steps.add_parser("window", help="receipt from a finished soak run")
    window.add_argument("--soak", required=True, help="the copied /var/lib/rackmarshal-soak folder")
    window.add_argument("--gate", required=True, choices=sorted(WINDOW_GATES))
    gate = steps.add_parser("gate", help="PASS receipt for a check recorded elsewhere")
    gate.add_argument("--gate", required=True)
    gate.add_argument("--source-commit", required=True)
    gate.add_argument("--note", required=True, help="what was checked and where the details are")
    record = steps.add_parser("record", help="collect the receipts into release.json")
    record.add_argument("--source-commit", required=True)
    record.add_argument("--activation", action="append", default=[], help="supported activation mode (repeat)")
    record.add_argument("--pending", action="append", default=[], help="gate still waiting (repeat)")
    for step in (window, gate, record):
        step.add_argument("--artifacts", required=True, help="`sha256sum dist/*` output for the exact release files")
        step.add_argument("--out", required=True, type=Path, help="the evidence folder")
    return parser.parse_args(argv)


def main(argv=None):
    args = parse(argv)
    try:
        artifacts = read_artifacts(args.artifacts)
        if args.step == "window":
            receipt = window_receipt(args.soak, args.gate, artifacts)
            path = write_new(args.out, args.gate + ".json", receipt)
            detail = "%d samples, %s to %s" % (len(receipt["samples"]), receipt["start"], receipt["finished"])
        elif args.step == "gate":
            path = write_new(args.out, args.gate + ".json",
                             simple_receipt(args.gate, args.source_commit, artifacts, args.note))
            detail = "PASS"
        else:
            record = build_record(args.out, args.source_commit, artifacts, args.activation, args.pending)
            path = write_new(args.out, "release.json", record)
            detail = ", ".join("%s %s" % (name, gate["status"]) for name, gate in sorted(record["gates"].items()))
    except (ReceiptError, OSError, KeyError, json.JSONDecodeError) as error:
        print("Refused: %s" % error)
        return 2
    print("Wrote %s (%s)" % (path, detail))
    return 0


if __name__ == "__main__":
    sys.exit(main())
