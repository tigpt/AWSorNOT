import json
import unittest
from unittest.mock import patch

from scripts import staging_deploy as deploy


ACCOUNT = "123456789012"
REGION = "eu-west-1"
MACHINE_ARN = f"arn:aws:states:{REGION}:{ACCOUNT}:stateMachine:{deploy.MACHINE}"


class StagingDeployTest(unittest.TestCase):
    @staticmethod
    def aws_response(*args):
        return {
            ("sts", "get-caller-identity"): {"Account": ACCOUNT},
            ("stepfunctions", "describe-state-machine"): {"type": "EXPRESS"},
            ("lambda", "get-function-configuration"): {
                "PackageType": "Zip", "Handler": "check_url.lambda_handler",
                "Runtime": "python3.12", "RevisionId": "previous-revision",
            },
            ("stepfunctions", "validate-state-machine-definition"): {"result": "OK"},
        }.get(args[:2])

    def test_render_uses_only_staging_lambda_and_table_targets(self):
        definition = deploy.render(ACCOUNT, REGION)
        tasks = [s for s in definition["States"].values() if s["Type"] == "Task"]
        lambda_arns = {s["Resource"] for s in tasks if ":lambda:" in s["Resource"]}
        self.assertEqual(lambda_arns, {
            f"arn:aws:lambda:{REGION}:{ACCOUNT}:function:{deploy.SCAN}",
            f"arn:aws:lambda:{REGION}:{ACCOUNT}:function:{deploy.TTL}",
        })
        tables = {s["Parameters"]["TableName"] for s in tasks if ":dynamodb:" in s["Resource"]}
        self.assertEqual(tables, {deploy.TABLE})

    def test_validate_only_does_not_mutate_or_execute(self):
        with patch.object(deploy, "aws", side_effect=self.aws_response) as aws, \
             patch.object(deploy, "smoke") as smoke:
            deploy.run("validate", ACCOUNT, REGION)
        self.assertEqual(len(aws.call_args_list), 4)
        self.assertEqual(aws.call_args.args[:2], ("stepfunctions", "validate-state-machine-definition"))
        smoke.assert_not_called()

    def test_deploy_waits_for_lambda_before_updating_workflow(self):
        with patch.object(deploy, "aws", side_effect=self.aws_response) as aws, \
             patch.object(deploy, "smoke") as smoke:
            deploy.run("deploy", ACCOUNT, REGION)
        self.assertEqual([call.args[:2] for call in aws.call_args_list][-3:], [
            ("lambda", "update-function-code"),
            ("lambda", "wait"),
            ("stepfunctions", "update-state-machine"),
        ])
        self.assertIn("previous-revision", aws.call_args_list[-3].args)
        smoke.assert_called_once_with(MACHINE_ARN)

    def test_wrong_aws_account_blocks_deployment_before_editing(self):
        with patch.object(deploy, "aws", return_value={"Account": "000000000000"}) as aws:
            with self.assertRaisesRegex(RuntimeError, "staging account"):
                deploy.run("deploy", ACCOUNT, REGION)
        aws.assert_called_once_with("sts", "get-caller-identity")

    def test_failed_aws_validation_blocks_mutations(self):
        def rejects(*args):
            if args[:2] == ("stepfunctions", "validate-state-machine-definition"):
                return {"result": "FAIL"}
            return self.aws_response(*args)

        with patch.object(deploy, "aws", side_effect=rejects) as aws:
            with self.assertRaisesRegex(RuntimeError, "rejected"):
                deploy.run("deploy", ACCOUNT, REGION)
        self.assertEqual(len(aws.call_args_list), 4)

    def test_smoke_checks_legacy_types_and_second_request_cache(self):
        def invoke(*args):
            url = json.loads(args[-1])["url"]
            return {"status": "SUCCEEDED", "output": json.dumps({
                "url": url, "domain": "example.com", "message": "No match",
                "timestamp": "2026-01-01T00:00:00Z", "aws_hosted": False,
                "cached": "second" in url,
            })}

        with patch.object(deploy, "aws", side_effect=invoke):
            deploy.smoke(MACHINE_ARN)
        with patch.object(deploy, "aws", side_effect=lambda *a: {
            **invoke(*a),
            "output": invoke(*a)["output"].replace('"aws_hosted": false', '"aws_hosted": "false"'),
        }):
            with self.assertRaisesRegex(RuntimeError, "legacy iOS"):
                deploy.smoke(MACHINE_ARN)
