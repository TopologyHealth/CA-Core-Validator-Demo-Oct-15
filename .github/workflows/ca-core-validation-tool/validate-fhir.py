###### v1.0

import argparse
import os
import re
import subprocess
import sys
import time
from pathlib import Path
import json
import logging
from urllib import request, error
import atexit
import uuid

SCRIPT_DIR = Path(__file__).resolve().parent
COMPOSE_FILE = SCRIPT_DIR / "docker-compose.yml"
BASE_URL = "http://localhost:8080/fhir"
ARTIFACTS_DIR = SCRIPT_DIR / "validation-artifacts"
ANNOTATIONS_FILE = SCRIPT_DIR / "annotations-for-github.json"
PR_COMMENT_FILE = SCRIPT_DIR / "validation-summary-for-github.md"
SETTINGS_FILE = SCRIPT_DIR / "settings.json"

def load_settings(settings_path: Path):
    """
    Load settings.json.

    Keys:
      - input_dir: str (required)
      - ignore: list[str] (optional)
        Entries are exact POSIX-style paths relative to input_dir.
        If an entry ends with '/', the whole subdirectory is ignored.
    Returns:
      (input_dir: Path, ignore_spec: {'files': set[str], 'dirs': set[str]})
    """
    if not settings_path.exists():
        logging.error(f"Missing settings file: {settings_path}")
        sys.exit(1)

    try:
        raw = json.loads(settings_path.read_text())
    except Exception as e:
        logging.error(f"Failed to parse {settings_path}: {e}")
        sys.exit(1)

    input_dir = raw.get("input_dir")
    if not input_dir:
        logging.error(f"'input_dir' is required in {settings_path}")
        sys.exit(1)

    ignore_list = raw.get("ignore", [])
    if ignore_list is None:
        ignore_list = []
    if not isinstance(ignore_list, list):
        logging.error(f"'ignore' must be a list in {settings_path}")
        sys.exit(1)

    exact_files: set[str] = set()
    dir_prefixes: set[str] = set()

    for entry in ignore_list:
        if not isinstance(entry, str):
            logging.error(f"Ignore entry must be a string: {entry!r}")
            sys.exit(1)

        raw_entry = entry.strip()

        # Detect trailing slash before any path normalization.
        is_dir_pattern = raw_entry.endswith("/")

        # Normalize separators and leading './' or '/' but keep internal slashes.
        # Avoid Path(...) here because it will drop a trailing slash.
        norm = raw_entry.replace("\\", "/").lstrip("./").lstrip("/")

        if not norm:
            continue

        if is_dir_pattern:
            dir_prefixes.add(norm.rstrip("/"))
        else:
            exact_files.add(norm)

    if exact_files or dir_prefixes:
        logging.info(
            "Loaded ignore patterns: files=%s dirs=%s",
            sorted(exact_files),
            sorted(dir_prefixes),
        )
    else:
        logging.info("No ignore patterns configured.")

    return Path(input_dir), {"files": exact_files, "dirs": dir_prefixes}

def _should_ignore(rel_posix: str, ignore_spec: dict) -> bool:
    """
    rel_posix: path to a candidate file relative to input_dir, POSIX-style.

    Ignore rules:
      - If rel_posix exactly matches an entry in ignore_spec['files'].
      - If rel_posix is within any directory prefix in ignore_spec['dirs'].
        A directory match triggers if rel_posix == prefix or starts with 'prefix/'.
    """
    if not ignore_spec:
        return False

    files = ignore_spec.get("files", set())
    dirs = ignore_spec.get("dirs", set())

    if rel_posix in files:
        return True

    for d in dirs:
        if rel_posix.startswith(d + "/"):
            return True

    return False

def start_server(compose_file):
    logging.info("Starting HAPI FHIR server via Docker Compose...")
    subprocess.check_call(
        ["docker", "compose", "-f", compose_file, "up", "--build", "-d"]
    )


def wait_for_server(base_url, timeout=240):
    logging.info(f"Waiting for FHIR server at {base_url}...")
    end_time = time.time() + timeout
    while time.time() < end_time:
        try:
            req = request.Request(f"{base_url}/metadata", method="GET")
            with request.urlopen(req) as resp:
                if resp.getcode() < 400:
                    logging.info("FHIR server is up.")
                    return
        except error.URLError:
            pass
        except Exception:
            pass
        time.sleep(2)
    logging.error("FHIR server did not start within timeout")
    sys.exit(1)


def stop_server(compose_file):
    logging.info("Stopping Docker Compose services...")
    subprocess.call(["docker", "compose", "-f", compose_file, "down"])


def generate_manifest(fhir_dir, manifest_path, ignore_spec=None):
    logging.info(f"Generating manifest from directory: {fhir_dir}")
    files = sorted(Path(fhir_dir).rglob("*.json"))
    entries = []
    for p in files:
        # Relativize to input_dir and convert to POSIX for stable matching
        rel = p.relative_to(fhir_dir).as_posix()
        if _should_ignore(rel, ignore_spec):
            logging.info(f"Skipping (ignored): {rel}")
            continue
        try:
            data = json.loads(p.read_text())
            rtype = data.get("resourceType")
            target_type = data.get("type")
            if rtype:
                entries.append((str(p), rtype, target_type))
        except Exception as e:
            logging.warning(f"Skipping {p}: {e}")
    if not entries:
        logging.error(f"No FHIR JSON resources found under '{fhir_dir}'")
        sys.exit(1)

    # ─── Reorder entries by category ─────────────────────────────────────────────
    vocabulary_resource_types = ("ValueSet", "CodeSystem")
    vocabulary = [e for e in entries if e[1] in vocabulary_resource_types]
    structure_def_resource_types = ("StructureDefinition",)
    structure_defs = [e for e in entries if e[1] in structure_def_resource_types]
    # Sort structure defs so that all with "type": "Extension" are first
    structure_defs = sorted(
        structure_defs, key=lambda x: x[2] == "Extension", reverse=True
    )
    conformance_resources = (
        # Order matters here, since vocabulary is typically referenced by StructureDefinitions
        vocabulary + structure_defs
    )
    instance_resources = [
        e
        for e in entries
        if e[1] not in (vocabulary_resource_types + structure_def_resource_types)
    ]
    # Strip out last element of each tuple, to match expected format of manifest
    conformance_resources = [(e[0], e[1]) for e in conformance_resources]
    instance_resources = [(e[0], e[1]) for e in instance_resources]
    # ──────────────────────────────────────────────────────────────────────────────

    # Write a manifest for CI/audit
    manifest_entries = conformance_resources + instance_resources
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    with open(manifest_path, "w") as mf:
        for file_path, rtype in manifest_entries:
            mf.write(f"{file_path}\t{rtype}\n")
    return conformance_resources, instance_resources


def validate_manifest(
    baseline, instances, base_url, instance_bundle_file, annotations_file=None
):
    logging.info(f"Validating {len(baseline) + len(instances)} resources…")
    base = base_url.rstrip("/")
    validation_failures = 0
    annotations = []
    problems_by_file = {}  # path -> list[{"severity","code","diagnostics","location"}]

    def _issue_locations(issue):
        locs = issue.get("location") or []
        exprs = issue.get("expression") or []
        # Normalize to strings and combine (preserving order)
        seen = set()
        out = []
        for seq in (locs, exprs):
            for s in seq:
                if s not in seen:
                    seen.add(s)
                    out.append(s)
        return out

    def add_problem(path, issue):
        # filter to errors + warnings for the PR comment
        sev = issue.get("severity", "")
        if sev not in ("error", "warning"):
            return
        where = ", ".join(_issue_locations(issue))
        problems_by_file.setdefault(path, []).append({
            "severity": sev,
            "code": issue.get("code", ""),
            "diagnostics": issue.get("diagnostics", "").replace("\n", " "),
            "location": where
        })

    def record_validation_failure(path, detail):
        nonlocal validation_failures
        validation_failures += 1

        # Determine range of lines to annotate (the whole file)
        try:
            with open(path, "rb") as f:
                line_count = sum(1 for _ in f)
            if line_count < 1:
                line_count = 1
        except Exception as e:
            logging.warning(f"Could not count lines in {path}: {e}")
            line_count = 1

        msg = f"{detail}"
        logging.error(f"Upload failed for {path}: {msg}")

        # Remove the "HTTP {code}: " prefix from the message
        json_text = re.sub(r"^HTTP\s+\d+:\s*", "", msg)

        data = json.loads(json_text)
        issues = data.get("issue", [])
        lines = [
            "| Severity | Code | Diagnostics |   Line   |",
            "|----------|------|-------------|----------|",
        ]
        for issue in issues:
            sev = issue.get("severity", "")
            code = issue.get("code", "")
            diag = issue.get("diagnostics", "").replace("\n", " ")
            loc = ", ".join(issue.get("location", []))
            lines.append(f"| {sev} | {code} | {diag} | {loc} |")
            add_problem(path, issue)

        ann = {
            "path": path,
            "annotation_level": "failure",
            "message": msg[:256],
            "start_line": 1,
            "end_line": line_count,
            "raw_details": msg,
            "markdown_table": "\n".join(lines),
        }
        annotations.append(ann)

    def _parse_outcome_header(resp):
        """
        Try to parse an OperationOutcome JSON object from HAPI's validation header.
        """
        h = "X-FHIR-Request-Validation"
        val = resp.headers.get(h)
        if not val:
            logging.warning("No validation header found in response")
            logging.warning(resp.headers)
            return None
        val = val.strip()
        if val.startswith("{"):
            try:
                return json.loads(val)
            except Exception:
                # Avoid dumping huge header bodies to logs
                preview = f"{val[:256]} ... {val[-256:]}" if len(val) > 512 else val
                logging.error(
                        "Failed to parse validation header (len=%d): %s\n"
                        "If this was unexpectedly truncated at the end, try adjusting "
                        "setMaximumHeaderLength(...) in the Java interceptor.",
                        len(val), preview
                    )
        return None

    def _collect_issues_from_outcome_for_path(path, outcome_dict):
        if not outcome_dict:
            return
        for issue in outcome_dict.get("issue", []):
            add_problem(path, issue)

    def _collect_issues_from_outcome_for_bundle(idx_map, outcome_dict):
        """
        Map bundle-level locations like 'Bundle.entry[3]' back to the source file.
        """
        if not outcome_dict:
            return
        for issue in outcome_dict.get("issue", []):
            matched_any = False
            for location in _issue_locations(issue):
                m = re.match(r"Bundle\.entry\[(\d+)\]", location)
                if m:
                    src = idx_map.get(int(m.group(1)))
                    if src:
                        add_problem(src, issue)
                        matched_any = True
            # If no Bundle entry matched, ignore (it may be a top-level, non-specific warning)

    # Post baseline resources one by one
    for path, rtype in baseline:
        logging.info(f"POST {rtype} from {path}")
        data = Path(path).read_bytes()
        req = request.Request(
            f"{base}/{rtype}",
            data=data,
            headers={"Content-Type": "application/fhir+json"},
            method="POST",
        )
        try:
            with request.urlopen(req) as resp:
                # Success (2xx) — still may have warnings in the validation header
                outcome = _parse_outcome_header(resp)
                _collect_issues_from_outcome_for_path(path, outcome)
        except error.HTTPError as e:
            # Thrown when the server returns a non-2xx response - assume validation failed
            detail = e.read().decode(errors="replace")
            record_validation_failure(path, f"HTTP {e.code}: {detail}")
        except Exception as e:
            logging.error(f"Upload failed for {path}: {e}")

    def post_resource_and_collect_validation_failures(resource_type, path_to_resource):
        logging.info(f"POST {resource_type} from {path_to_resource}")
        data = Path(path_to_resource).read_bytes()
        req = request.Request(
            f"{base}/{resource_type}",
            data=data,
            headers={"Content-Type": "application/fhir+json"},
            method="POST",
        )
        try:
            with request.urlopen(req) as resp:
                # Success (2xx) — collect any warnings
                outcome = _parse_outcome_header(resp)
                _collect_issues_from_outcome_for_path(path_to_resource, outcome)
        except error.HTTPError as e:
            # Thrown when the server returns a non-2xx response - assume validation failed
            detail = e.read().decode(errors="replace")
            record_validation_failure(path_to_resource, f"HTTP {e.code}: {detail}")
        except Exception as e:
            logging.error(f"Upload failed for {path_to_resource}: {e}")

    """ Post instance resources
    - Collect all non-Bundle resources and place them in a transaction Bundle.
      This is useful since HAPI FHIR can automatically resolve internal references in the correct order within a Bundle.
    - HAPI FHIR does not appear to validate Bundles inside of Bundles, so we need to POST those separately.
    """
    if instances:
        instance_transaction_resource_count = 0
        instance_transaction_bundle = {
            "resourceType": "Bundle",
            "type": "transaction",
            "entry": [],
        }
        idx_map = {}
        for _, (path, rtype) in enumerate(instances):
            if rtype == "Bundle":
                # if rtype == "Bundle":
                # HAPI FHIR does not appear to validate Bundles inside of Bundles, so we need to POST these separately.
                post_resource_and_collect_validation_failures(rtype, path)
                continue
            resource = json.loads(Path(path).read_text())
            if "id" in resource:
                resource_id = f"{resource['id']}"
            else:
                resource_id = f"{uuid.uuid4()}"
            instance_transaction_bundle["entry"].append(
                {
                    "fullUrl": f"https://bundle.invalid/{rtype}/{resource_id}",
                    "resource": resource,
                    "request": {"method": "PUT", "url": f"{rtype}/{resource_id}"},
                }
            )
            idx_map[instance_transaction_resource_count] = path
            instance_transaction_resource_count += 1

        # Write the bundle for CI/audit
        logging.info(
            f"Writing transaction bundle for {instance_transaction_resource_count} instances to {instance_bundle_file}"
        )
        with open(instance_bundle_file, "w") as bf:
            json.dump(instance_transaction_bundle, bf, indent=2)
        logging.info(f"POST Bundle from {instance_bundle_file}")
        payload = json.dumps(instance_transaction_bundle).encode()
        req = request.Request(
            base,
            data=payload,
            headers={"Content-Type": "application/fhir+json"},
            method="POST",
        )
        try:
            with request.urlopen(req) as resp:
                # Success (2xx) — collect bundle-wide warnings from header and map them
                outcome = _parse_outcome_header(resp)
                _collect_issues_from_outcome_for_bundle(idx_map, outcome)
        except error.HTTPError as e:
            # Thrown when the server returns a non-2xx response - assume validation failed
            body = e.read().decode(errors="replace")
            try:
                outcome = json.loads(body)
                issues = outcome.get("issue", [])
            except Exception:
                issues = []
            for issue in issues:
                severity = issue.get("severity", "")
                if severity != "error":
                    continue
                if "location" not in issue:
                    # Case where we don't know which resource is the issue (This may happen if there is a referential integrity issue)
                    # record_vaidation_failure(None, json.dumps(issue, indent=2))
                    pass
                else:
                    for location in issue.get("location", []):
                        m = re.match(r"Bundle\.entry\[(\d+)\]", location)
                        if m:
                            path = idx_map[int(m.group(1))]
                            record_validation_failure(
                                path, json.dumps({"issue": [issue]}, indent=2)
                            )
                            add_problem(path, issue)

    if annotations_file:
        with open(annotations_file, "w") as af:
            json.dump(annotations, af, indent=2)
        logging.info(f"Wrote {len(annotations)} annotations to {annotations_file}")

    try:
        total_errors = sum(1 for v in problems_by_file.values() for i in v if i["severity"] == "error")
        total_warnings = sum(1 for v in problems_by_file.values() for i in v if i["severity"] == "warning")
        files_with_issues = len(problems_by_file)

        # only write the PR comment if there are issues
        if files_with_issues > 0:
            with open(PR_COMMENT_FILE, "w") as md:
                md.write(f"## FHIR Validation Results\n\n")
                md.write(f"- **Files with issues:** {files_with_issues}\n")
                md.write(f"- **Errors:** {total_errors}\n")
                md.write(f"- **Warnings:** {total_warnings}\n\n")

                # Per-file sections (collapsible)
                for path, issues in sorted(problems_by_file.items()):
                    errs = sum(1 for i in issues if i['severity'] == 'error')
                    warns = sum(1 for i in issues if i['severity'] == 'warning')
                    md.write(f"<details>\n<summary><code>{path}</code> — Errors: {errs}, Warnings: {warns}</summary>\n\n")
                    md.write("| Severity | Code | Message | Location |\n")
                    md.write("|---|---|---|---|\n")
                    for i in issues:
                        md.write(f"| {i['severity']} | {i['code']} | {i['diagnostics']} | {i['location']} |\n")
                    md.write("\n</details>\n\n")
            logging.info(f"Wrote PR comment markdown to {PR_COMMENT_FILE}")
        else:
            logging.info("No issues found, skipping PR comment markdown")
    except Exception as e:
        logging.warning(f"Failed to write PR comment markdown: {e}")

    if validation_failures:
        sys.exit(1)


def main():
    parser = argparse.ArgumentParser(
        description="Validate FHIR resources via HAPI FHIR server"
    )
    parser.add_argument(
        "--settings",
        default=str(SETTINGS_FILE),
        help="Path to settings.json (default: %(default)s)"
    )
    args = parser.parse_args()

    settings_path = Path(args.settings)
    fhir_dir, ignore_spec = load_settings(settings_path)
    base_url = BASE_URL
    artifacts_dir = ARTIFACTS_DIR
    artifacts_dir.mkdir(parents=True, exist_ok=True)
    manifest_file = artifacts_dir / "validation-manifest"
    log_file = artifacts_dir / "validate-fhir.log"
    instance_bundle_file = artifacts_dir / "instance-bundle.json"

    logger = logging.getLogger()
    logger.setLevel(logging.INFO)
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(logging.Formatter("%(levelname)-8s %(message)s"))
    logger.addHandler(sh)
    fh = logging.FileHandler(log_file, mode="w")
    fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)-8s %(message)s"))
    logger.addHandler(fh)

    # Check that TH_INFOWAY_TS_API_KEY is set
    if not os.environ.get("TH_INFOWAY_TS_API_KEY"):
        logging.error("TH_INFOWAY_TS_API_KEY is not set")
        sys.exit(1)

    compose_file_path = str(COMPOSE_FILE.resolve())
    # Ensure cleanup happens even if the script exits early
    atexit.register(stop_server, compose_file_path)

    start_server(compose_file_path)
    wait_for_server(base_url)
    baseline, instances = generate_manifest(fhir_dir, manifest_file, ignore_spec)
    validate_manifest(
        baseline,
        instances,
        base_url,
        instance_bundle_file,
        annotations_file=str(ANNOTATIONS_FILE.resolve()),
    )


if __name__ == "__main__":
    main()
