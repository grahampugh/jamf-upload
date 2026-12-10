#!/usr/local/autopkg/python

"""
JamfSoftwareRestrictionUploader processor for uploading computer restrictions
to Jamf Pro using AutoPkg
    by G Pugh
"""

import os.path
import sys

# to use a base module in AutoPkg we need to add this path to the sys.path.
# this violates flake8 E402 (PEP8 imports) but is unavoidable, so the following
# imports require noqa comments for E402
sys.path.insert(0, os.path.dirname(__file__))

from JamfUploaderLib.JamfSoftwareRestrictionUploaderBase import (  # noqa: E402
    JamfSoftwareRestrictionUploaderBase,
)

__all__ = ["JamfSoftwareRestrictionUploader"]


class JamfSoftwareRestrictionUploader(JamfSoftwareRestrictionUploaderBase):
    description = (
        "A processor for AutoPkg that will upload a restricted software record "
        "to a Jamf Cloud or on-prem server."
    )
    input_variables = {
        "JSS_URL": {
            "required": False,
            "description": "URL to a Jamf Pro server that the API user has write access "
            "to, optionally set as a key in the com.github.autopkg "
            "preference file.",
        },
        "API_USERNAME": {
            "required": False,
            "description": "Username of account with appropriate access to "
            "jss, optionally set as a key in the com.github.autopkg "
            "preference file.",
        },
        "API_PASSWORD": {
            "required": False,
            "description": "Password of api user, optionally set as a key in "
            "the com.github.autopkg preference file.",
        },
        "CLIENT_ID": {
            "required": False,
            "description": "Client ID with access to "
            "jss, optionally set as a key in the com.github.autopkg "
            "preference file.",
        },
        "CLIENT_SECRET": {
            "required": False,
            "description": "Secret associated with the Client ID, optionally set as a key in "
            "the com.github.autopkg preference file.",
        },
        "BEARER_TOKEN": {
            "required": False,
            "description": "A pre-existing bearer token for the Jamf Pro API. "
            "If provided, the token will be validated and used directly, "
            "bypassing credential-based authentication.",
        },
        "JAMF_CLI_PROFILE": {
            "required": False,
            "description": "A jamf-cli profile to use to obtain a bearer token. "
            "Requires jamf-cli to be installed and in the PATH. "
            "Set to a profile name to enable.",
            "default": "",
        },
        "PLATFORM_API_REGION": {
            "required": False,
            "description": "Region for Jamf Platform API Gateway (e.g., 'us1', 'eu1', 'au1'). "
            "Required for Platform API authentication.",
            "default": "",
        },
        "PLATFORM_API_ENVIRONMENT_ID": {
            "required": False,
            "description": "Environment ID for Jamf Platform API Gateway. "
            "Takes precedence over PLATFORM_API_TENANT_ID if both are set.",
            "default": "",
        },
        "PLATFORM_API_TENANT_ID": {
            "required": False,
            "description": "Tenant ID for Jamf Platform API Gateway. "
            "Required for Platform API authentication.",
            "default": "",
        },
        "find_assets_in_parent_repos": {
            "required": False,
            "description": "If True, search the whole recipe repo hierarchy (the repos of "
            "parent recipes, nearest first) for templates and other assets, "
            "in addition to the default search locations.",
            "default": False,
        },
        "dry_run": {
            "required": False,
            "description": "If True, perform read-only checks and report what would change "
            "without making any writes.",
            "default": False,
        },
        "restriction_name": {
            "required": True,
            "description": "Software Restriction name",
            "default": "",
        },
        "restriction_template": {
            "required": True,
            "description": "Path to Software Restriction XML template file",
            "default": "RestrictionTemplate-no-scope.xml",
        },
        "restriction_computergroup": {
            "required": False,
            "description": "A single computer group to add to the scope.",
            "default": "",
        },
        "process_name": {"required": False, "description": "Process name to restrict"},
        "display_message": {
            "required": False,
            "description": "Message to display to users when the restriction is invoked",
        },
        "match_exact_process_name": {
            "required": False,
            "description": "Match only the exact process name if True",
            "default": False,
        },
        "restriction_send_notification": {
            "required": False,
            "description": "Send a notification when the restriction is invoked if True",
            "default": False,
        },
        "kill_process": {
            "required": False,
            "description": "Kill the process when the restriction is invoked if True",
            "default": False,
        },
        "delete_executable": {
            "required": False,
            "description": "Delete the executable when the restriction is invoked if True",
            "default": False,
        },
        "replace_restriction": {
            "required": False,
            "description": "overwrite an existing Software Restriction if True",
            "default": False,
        },
        "sleep": {
            "required": False,
            "description": "Pause after running this processor for specified seconds.",
            "default": "0",
        },
        "max_tries": {
            "required": False,
            "description": (
                "Maximum number of attempts to upload the account. "
                "Must be an integer between 1 and 10."
            ),
            "default": "5",
        },
        "skip_if": {
            "required": False,
            "description": "Skip the process if the supplied predicate evaluates to True.",
            "default": False,
        },
    }

    output_variables = {
        "jamfsoftwarerestrictiontest_summary_result": {
            "description": "Description of interesting results.",
        },
        "process_skipped": {
            "description": "Boolean - True if the process was skipped due to "
            "skip_if predicate resolved to True.",
        },
        "dry_run_summary_result": {
            "description": "Summary of what would have been changed (only set when dry_run "
            "is True).",
        },
    }

    def main(self):
        """Run the execute function"""

        self.execute()


if __name__ == "__main__":
    PROCESSOR = JamfSoftwareRestrictionUploader()
    PROCESSOR.execute_shell()
