#!/usr/local/autopkg/python

"""
Copyright 2023 Graham Pugh

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.

NOTES:
All functions are in JamfUploaderLib/JamfExtensionAttributeUploaderBase.py
"""

import os
import sys

# to use a base module in AutoPkg we need to add this path to the sys.path.
# this violates flake8 E402 (PEP8 imports) but is unavoidable, so the following
# imports require noqa comments for E402
sys.path.insert(0, os.path.dirname(__file__))

from JamfUploaderLib.JamfExtensionAttributeUploaderBase import (  # noqa: E402
    JamfExtensionAttributeUploaderBase,
)

__all__ = ["JamfExtensionAttributeUploader"]


class JamfExtensionAttributeUploader(JamfExtensionAttributeUploaderBase):
    description = (
        "A processor for AutoPkg that will upload an Extension Attribute item to a "
        "Jamf Cloud or on-prem server."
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
        "ea_name": {
            "required": False,
            "description": "Extension Attribute name",
            "default": "",
        },
        "ea_input_type": {
            "required": False,
            "description": ("Type of EA. One of script, popup, text, or ldap."),
            "default": "script",
        },
        "ea_script_path": {
            "required": False,
            "description": "Full path to the script to be uploaded",
        },
        "ea_popup_choices": {
            "required": False,
            "description": "A comma-separated list of choices for a popup EA.",
        },
        "ea_inventory_display": {
            "required": False,
            "description": (
                "Inventory Display value for the EA. One of GENERAL, HARDWARE, "
                "OPERATING_SYSTEM, USER_AND_LOCATION, PURCHASING, EXTENSION_ATTRIBUTES."
            ),
            "default": "EXTENSION_ATTRIBUTES",
        },
        "ea_data_type": {
            "required": False,
            "description": "Data type for the EA. One of String, Integer or Date.",
            "default": "String",
        },
        "ea_description": {
            "required": False,
            "description": "Description for the EA.",
        },
        "ea_directory_service_attribute_mapping": {
            "required": False,
            "description": (
                "Directory Service (LDAP) attribute mapping. "
                "Currently this must be manaully set."
            ),
        },
        "ea_enabled": {
            "required": False,
            "description": "String-based EAs can be disabled.",
            "default": True,
        },
        "skip_script_key_substitution": {
            "required": False,
            "description": "Skip key substitution in processing the script",
            "default": False,
        },
        "replace_ea": {
            "required": False,
            "description": "Overwrite an existing category if True.",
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
        "jamfextensionattributeuploader_summary_result": {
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
    PROCESSOR = JamfExtensionAttributeUploader()
    PROCESSOR.execute_shell()
