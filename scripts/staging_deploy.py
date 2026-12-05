"""Publish the scan backend to pre-provisioned staging resources only."""
import argparse
import json
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
import zipfile


ROOT = Path(__file__).resolve().parents[1]
DEFINITION = ROOT / "stepfunction/api_awsornot_com_scan.asl.json"
SCAN_SOURCE = ROOT / "lambda/functions/check_url.py"
SCAN = "awsornot-staging-scan"
TTL = "awsornot-staging-check-ttl"
TABLE = "awsornot-staging-scans"
MACHINE = "awsornot-staging-scan"
LEGACY_CONTRACT = {
    "domain": str, "message": str, "url": str, "aws_hosted": bool,
    "cached": bool, "timestamp": str,
}


def aws(*args):
    output = subprocess.check_output(
        ["aws", "--no-cli-pager", "--output", "json", *args], text=True,
    )
    return json.loads(output) if output.strip() else None


def render(account, region):
    if not re.fullmatch(r"[0-9]{12}", account) or not re.fullmatch(r"[a-z]{2}-[a-z]+-[0-9]+", region):
        raise ValueError("Invalid staging account or AWS region")
    definition = json.loads(DEFINITION.read_text())
    prefix = f"arn:aws:lambda:{region}:{account}:function:"
    seen = set()
    for name, state in definition["States"].items():
        if state["Type"] != "Task":
            continue
        resource = state["Resource"]
        if resource.startswith("arn:aws:lambda:"):
            current = resource.rsplit(":", 1)[-1]
            target = {
                "api_awsornot_com_scan_Clean_Request": SCAN,
                "api_awsornot_com_scan_CheckTTL": TTL,
            }.get(current)
            if target is None:
                raise ValueError(f"Unmapped Lambda in {name}")
            state["Resource"] = prefix + target
            seen.add(target)
        elif resource in ("arn:aws:states:::dynamodb:getItem", "arn:aws:states:::dynamodb:putItem"):
            if state["Parameters"]["TableName"] != "scan":
                raise ValueError(f"Unexpected table in {name}")
            state["Parameters"]["TableName"] = TABLE
            seen.add(TABLE)
        else:
            raise ValueError(f"Unreviewed Task integration in {name}")
    if seen != {SCAN, TTL, TABLE}:
        raise ValueError("Expected scan/TTL Lambda and DynamoDB integrations")
    return definition


def smoke(arn):
    urls = ("https://example.com/awsornot-staging-first", "https://example.com/awsornot-staging-second")
    for index, url in enumerate(urls):
        execution = aws(
            "stepfunctions", "start-sync-execution", "--state-machine-arn", arn,
            "--input", json.dumps({"url": url}),
        )
        if execution["status"] != "SUCCEEDED":
            raise RuntimeError(f"Staging scan failed: {execution.get('error', execution['status'])}")
        payload = json.loads(execution["output"])
        if any(type(payload.get(key)) is not kind for key, kind in LEGACY_CONTRACT.items()):
            raise RuntimeError("Staging scan broke the legacy iOS field contract")
        if payload["url"] != url or payload["domain"] != "example.com":
            raise RuntimeError("Staging scan did not echo the original URL and domain")
        if index == 1 and not payload["cached"]:
            raise RuntimeError("Second staging scan did not reuse the hostname result")


def run(mode, account, region):
    definition = render(account, region)
    if aws("sts", "get-caller-identity")["Account"] != account:
        raise RuntimeError("Credentials do not belong to the configured staging account")
    arn = f"arn:aws:states:{region}:{account}:stateMachine:{MACHINE}"
    current = aws("stepfunctions", "describe-state-machine", "--state-machine-arn", arn)
    if current["type"] != "EXPRESS":
        raise RuntimeError("Staging smoke checks require a Synchronous Express workflow")
    function = aws("lambda", "get-function-configuration", "--function-name", SCAN)
    if (function["PackageType"] != "Zip" or function["Handler"] != "check_url.lambda_handler"
            or not function["Runtime"].startswith("python")):
        raise RuntimeError("Staging scan Lambda must be Zip/Python with handler check_url.lambda_handler")

    with TemporaryDirectory() as temp_dir:
        definition_path = Path(temp_dir) / "definition.json"
        definition_path.write_text(json.dumps(definition))
        definition_arg = f"file://{definition_path}"
        validation = aws(
            "stepfunctions", "validate-state-machine-definition",
            "--type", "EXPRESS", "--definition", definition_arg,
        )
        if validation["result"] != "OK":
            raise RuntimeError(f"AWS rejected the staging definition: {validation.get('diagnostics', [])}")
        if mode == "validate":
            print("Staging definition accepted. No resources were updated.")
            return

        package = Path(temp_dir) / "scan.zip"
        with zipfile.ZipFile(package, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.write(SCAN_SOURCE, arcname="check_url.py")
        aws("lambda", "update-function-code", "--function-name", SCAN,
            "--zip-file", f"fileb://{package}", "--revision-id", function["RevisionId"])
        aws("lambda", "wait", "function-updated", "--function-name", SCAN)
        aws("stepfunctions", "update-state-machine", "--state-machine-arn", arn,
            "--definition", definition_arg)

    smoke(arn)
    print("Staging deployment passed the two-request iOS contract smoke check.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("validate", "deploy"))
    args = parser.parse_args()
    run(args.mode, os.environ["STAGING_ACCOUNT_ID"], os.environ["AWS_REGION"])
