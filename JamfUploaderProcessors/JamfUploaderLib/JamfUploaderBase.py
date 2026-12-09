#!/usr/local/autopkg/python
# pylint: disable=invalid-name, too-many-lines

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
"""

import html
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import xml.etree.ElementTree as ET

from base64 import b64encode
from collections import abc
from types import SimpleNamespace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from shutil import rmtree
from time import sleep
from urllib.parse import quote, urlparse
from uuid import UUID
from xml.sax.saxutils import escape
from Foundation import (  # pylint: disable=import-error  # type: ignore[import]
    NSPredicate,
)

from autopkglib import (  # pylint: disable=import-error  # type: ignore[import]
    Processor,
    ProcessorError,
)

from JamfSchemaRegistry import (  # pylint: disable=import-error
    CLASSIC_ALIAS_TABLE,
    CLASSIC_LIST_KEY_OVERRIDES,
    JPAPI_ALIAS_TABLE,
    JPAPI_KEY_OVERRIDES,
    JamfSchemaRegistry,
)


class JamfUploaderBase(Processor):
    """Common functions used by at least two JamfUploader processors."""

    # Global version
    __version__ = "2026.11.17.0"

    # Schema registry instance — lazily initialised per processor run
    _registry = None

    # Maps a bearer token the server rejected (401) to the token that replaced it.
    # Shared by all processors in the process, so that callers still holding the old
    # token do not trigger a re-authentication on every subsequent request.
    _renewed_tokens = {}

    def predicate_evaluates_as_true(self, predicate_string):
        """Evaluates predicate against our environment dictionary."""
        try:
            predicate = NSPredicate.predicateWithFormat_(predicate_string)
        except (ValueError, TypeError) as err:
            raise ProcessorError(
                f"Predicate error for '{predicate_string}': {err}"
            ) from err
        result = predicate.evaluateWithObject_(self.env)
        self.output(f"({predicate_string}) is {result}", verbose_level=2)
        return result

    def get_and_clear_skip_if(self):
        """Read skip_if from env and immediately remove it so subsequent processors
        cannot inherit the value through the shared AutoPkg environment."""
        skip_if = self.env.get("skip_if")
        self.env.pop("skip_if", None)
        return skip_if

    def _get_registry(self, jamf_url):
        """Return the shared JamfSchemaRegistry, creating it on first use.

        Uses a deterministic cache directory so that schema files are shared
        across all processor invocations for the same Jamf Pro instance.
        """
        if self._registry is None or self._registry.jamf_url != jamf_url.rstrip("/"):
            instance_id = self.get_netloc(jamf_url)
            cache_dir = os.path.join("/tmp/jamf_upload", "schema_cache", instance_id)
            os.makedirs(cache_dir, exist_ok=True)
            self._registry = JamfSchemaRegistry(
                jamf_url=jamf_url,
                cache_dir=cache_dir,
                log_fn=lambda msg, verbose_level=2: self.output(
                    msg, verbose_level=verbose_level
                ),
            )
        return self._registry

    def _ensure_registry_loaded(self, jamf_url):
        """Ensure the schema registry has loaded its schemas."""
        registry = self._get_registry(jamf_url)
        if not registry.schemas_loaded:

            def _schema_fetch(url):
                """Fetch a URL via curl and return (status, data).
                Schema endpoints are public and do not require auth."""
                try:
                    r = self.curl(
                        api_type="none",
                        request="GET",
                        url=url,
                    )
                    data = r.output
                    if isinstance(data, (bytes, str)):
                        pass  # raw string — registry will parse
                    return (r.status_code, data)
                except (OSError, ProcessorError) as e:
                    self.output(
                        f"WARNING: Schema fetch failed for {url}: {e}",
                        verbose_level=1,
                    )
                    return (0, None)

            registry.load_schemas(_schema_fetch)
        return registry

    def api_type(self, object_type):
        """Return the API type from the object type.

        Uses the alias tables for offline resolution (needed pre-auth),
        with schema registry as a final fallback for unknown types.
        If the type is unknown and not platform, authenticates first to
        enable live schema fetching.
        """
        # 1. Classic alias table
        if object_type in CLASSIC_ALIAS_TABLE:
            return "classic"
        # 2. JPAPI alias table
        if object_type in JPAPI_ALIAS_TABLE:
            return "jpapi"
        # 3. JPAPI auto-resolve types (those not in the alias table but
        #    that resolve via simple hyphenation + pluralisation)
        #    We can check this offline by seeing if JPAPI_KEY_OVERRIDES
        #    has an entry, which implies it's a known JPAPI type.
        if object_type in JPAPI_KEY_OVERRIDES:
            return "jpapi"
        # 4. Schema registry fallback — since the type is not in the
        #    platform list (step 3), it must be classic or JPAPI.
        #    Authenticate if needed so the registry can fetch live schemas.
        jamf_url = self.env.get("JSS_URL", self.env.get("jamf_url", ""))
        if jamf_url:
            try:
                registry = self._ensure_registry_loaded(jamf_url)
                resolved = registry.resolve(object_type)
                if resolved:
                    if resolved.get("deprecated"):
                        dep_date = resolved.get("deprecation_date", "")
                        date_msg = (
                            f" (deprecated {dep_date})" if dep_date else " (deprecated)"
                        )
                        self.output(
                            f"WARNING: {object_type} is a deprecated endpoint{date_msg}",
                            verbose_level=1,
                        )
                    return resolved["api_type"]
            except (KeyError, ProcessorError) as e:
                self.output(
                    f"WARNING: Schema registry lookup failed: {e}",
                    verbose_level=2,
                )
        raise ProcessorError(f"ERROR: Unknown object type {object_type}")

    def construct_api_url(self, jamf_url=None, region=None):
        """Construct the platform gateway URL from the region."""
        if region:
            return f"https://{region}.api.jamfcloud.com"
        elif jamf_url:
            return jamf_url
        raise ProcessorError("ERROR: No Jamf URL or region provided")

    def construct_api_endpoint(self, api_endpoint, platform_level_id=None):
        """transform the api endpoint for the platform gateway if a tenant ID is set."""
        # When platform_level_id is set we are targeting the GA Platform API gateway. The tenant
        # is now carried in the X-Tenant-Id request header (not the path), and there is no
        # leading `api/` segment. We only support the `pro` and `proclassic` gateway types.
        # `api/vx/object`  -> `pro/vx/object`
        # `JSSResource/object` -> `proclassic/object`
        if platform_level_id:
            self.output(
                "Tenant ID provided, transforming API endpoint for platform gateway",
                verbose_level=2,
            )
            if "JSSResource" in api_endpoint:
                api_endpoint = api_endpoint.replace("JSSResource", "proclassic")
            elif api_endpoint.startswith("api/"):
                # first extract the version number (e.g. v1, v2) from the endpoint
                match = re.match(r"api/(v\d+)/(.+)", api_endpoint)
                if match:
                    version = match.group(1)
                    rest_of_endpoint = match.group(2)
                    api_endpoint = f"pro/{version}/{rest_of_endpoint}"
                else:
                    # if the endpoint doesn't match the expected pattern, we can either raise an error or return it unchanged. Here, we'll choose to return it unchanged and log a warning.
                    self.output(
                        f"WARNING: API endpoint {api_endpoint} does not match expected pattern for transformation. Returning unchanged.",
                        verbose_level=2,
                    )
        return api_endpoint

    def api_endpoints(self, object_type, platform_level_id=None, uuid=""):
        """Return the endpoint URL from the object type.

        Uses alias tables for derivation. Platform endpoints and a few
        special cases (uuid interpolation, non-standard paths) are kept
        inline; everything else is derived from the alias tables or the
        schema registry.
        """
        # Pre-auth / auth-flow endpoints
        if object_type == "oauth":
            return "api/v1/oauth/token"
        if object_type == "token":
            return "api/v1/auth/token"
        if object_type == "platform_api_token":
            return "auth/token"

        # Special cases: non-standard path not derivable from alias tables
        if object_type == "policy_icon":
            endpoint = "JSSResource/fileuploads/policies"

            return self.construct_api_endpoint(endpoint, platform_level_id)

        # Classic API: derive from alias table
        if object_type in CLASSIC_ALIAS_TABLE:
            endpoint = f"JSSResource/{CLASSIC_ALIAS_TABLE[object_type]}"
            return self.construct_api_endpoint(endpoint, platform_level_id)

        # JPAPI: derive from alias table (with {id} → uuid substitution)
        if object_type in JPAPI_ALIAS_TABLE:
            base_path = JPAPI_ALIAS_TABLE[object_type]
            endpoint = f"api/{base_path}"
            if "{id}" in endpoint:
                endpoint = endpoint.replace("{id}", uuid)
            return self.construct_api_endpoint(endpoint, platform_level_id)

        # Schema registry fallback (works from cache without token)
        jamf_url = self.env.get("JSS_URL", self.env.get("jamf_url", ""))
        if jamf_url:
            try:
                registry = self._ensure_registry_loaded(jamf_url)
                resolved = registry.resolve(object_type)
                if resolved:
                    return resolved["endpoint"]
            except (KeyError, ProcessorError) as e:
                self.output(
                    f"WARNING: Schema registry endpoint lookup failed: {e}",
                    verbose_level=2,
                )
        raise ProcessorError(f"ERROR: Unknown endpoint for object type {object_type}")

    def object_list_types(self, object_type):
        """Return the list wrapper key for the object type.

        Derives the key from alias tables and the schema registry
        instead of a large hardcoded dict.
        """
        # Special overrides that can't be derived
        special = {
            "account_user": "users",
            "account_group": "groups",
            "blueprint_deploy_command": "blueprints",
            "blueprint_undeploy_command": "blueprints",
            "computer_inventory": "computers-inventory",
            "mobile_device_detail": "mobile-devices-detail",
        }
        if object_type in special:
            return special[object_type]

        # Classic API: use CLASSIC_LIST_KEY_OVERRIDES via the alias table
        if object_type in CLASSIC_ALIAS_TABLE:
            resource = CLASSIC_ALIAS_TABLE[object_type]
            return CLASSIC_LIST_KEY_OVERRIDES.get(resource, resource)

        # JPAPI / other: try registry, then auto-derive
        jamf_url = self.env.get("JSS_URL", self.env.get("jamf_url", ""))
        if jamf_url:
            try:
                registry = self._ensure_registry_loaded(jamf_url)
                resolved = registry.resolve(object_type)
                if resolved:
                    return resolved.get("list_key", object_type)
            except (KeyError, ProcessorError):
                pass

        # Auto-derive: strip version suffix, then pluralise
        base = object_type
        # strip _v1, _v2 etc.
        if re.match(r".*_v\d+$", base):
            base = re.sub(r"_v\d+$", "", base)
        # _membership types stay as-is
        if base.endswith("_membership"):
            return base
        # pluralise: y → ies, otherwise + s (if not already plural)
        if base.endswith("y"):
            return base[:-1] + "ies"
        if not base.endswith("s"):
            return base + "s"
        return base

    def to_bool(self, value):
        """Convert a value to a boolean"""
        if value is None:
            return False
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            return value.strip().lower() == "true"
        raise ValueError(f"Cannot convert {value!r} to boolean")

    def get_namekey(self, object_type):
        """Return the name key that identifies the object.

        Uses JPAPI_KEY_OVERRIDES, then schema registry, defaulting to 'name'.
        """
        overrides = JPAPI_KEY_OVERRIDES.get(object_type, {})
        if "name_key" in overrides:
            return overrides["name_key"]

        # Schema registry fallback (works from cache without token)
        jamf_url = self.env.get("JSS_URL", self.env.get("jamf_url", ""))
        if jamf_url:
            try:
                registry = self._ensure_registry_loaded(jamf_url)
                resolved = registry.resolve(object_type)
                if resolved:
                    return resolved.get("name_key", "name")
            except (KeyError, ProcessorError):
                pass
        return "name"

    def get_idkey(self, object_type):
        """Return the ID key that identifies the object.

        Uses JPAPI_KEY_OVERRIDES, then schema registry, defaulting to 'id'.
        """
        overrides = JPAPI_KEY_OVERRIDES.get(object_type, {})
        if "id_key" in overrides:
            return overrides["id_key"]

        # Schema registry fallback (works from cache without token)
        jamf_url = self.env.get("JSS_URL", self.env.get("jamf_url", ""))
        if jamf_url:
            try:
                registry = self._ensure_registry_loaded(jamf_url)
                resolved = registry.resolve(object_type)
                if resolved:
                    return resolved.get("id_key", "id")
            except (KeyError, ProcessorError):
                pass
        return "id"

    def determine_request_method(self, object_type, object_id=None):
        """Determine the HTTP method (PUT, PATCH, or POST) for an upload.

        Uses schema-resolved methods when available, otherwise falls back to
        the standard convention:
          - Classic: PUT if updating (object_id), POST if creating
          - JPAPI:   PATCH if available and updating, else PUT, else POST
          - Default: PUT if object_id or _settings suffix, else POST
        """
        # Try registry first
        jamf_url = self.env.get("JSS_URL", self.env.get("jamf_url", ""))
        resolved = None
        if jamf_url:
            try:
                registry = self._ensure_registry_loaded(jamf_url)
                resolved = registry.resolve(object_type)
            except (KeyError, ProcessorError):
                pass

        if resolved:
            methods = resolved.get("methods", set())
            api = resolved["api_type"]
            if api == "classic":
                return "PUT" if object_id else "POST"
            if api in ("jpapi", "platform"):
                if object_id or "_settings" in object_type:
                    if "patch" in methods:
                        return "PATCH"
                    if "put" in methods:
                        return "PUT"
                return "POST"

        # Fallback: no schema data
        if object_id or "_settings" in object_type:
            return "PUT"
        return "POST"

    def get_namekey_path(self, object_type, namekey):
        """Return the namekey path in Xpath format"""
        # define xpath for name based on object type
        if object_type in (
            "policy",
            "os_x_configuration_profile",
            "configuration_profile",
            "mac_application",
            "mobile_device_application",
            "patch_policy",
            "restricted_software",
        ):
            namekey_path = f"general/{namekey}"
        else:
            namekey_path = namekey
        return namekey_path

    def write_json_file(self, jamf_url, data):
        """dump some json to a temporary file"""
        tf = self.init_temp_file(jamf_url, suffix=".json")
        with open(tf, "w", encoding="utf-8") as fp:
            json.dump(data, fp)
        return tf

    def write_token_to_json_file(self, api_url, identifier, data):
        """dump the token, expiry, url and user as json to an instance-specific token file"""
        tmp_dir = self.make_tmp_dir(api_url)
        token_file = os.path.join(tmp_dir, "token_from_jamf_upload.txt")
        data["url"] = api_url
        data["user"] = identifier
        with open(token_file, "w", encoding="utf-8") as fp:
            json.dump(data, fp)
        self.env["jamfupload_token_file"] = token_file

    def write_xml_file(self, jamf_url, data):
        """dump some xml to a temporary file"""
        xml_tree = ET.ElementTree(data)
        tf = self.init_temp_file(jamf_url, suffix=".xml")
        xml_tree.write(tf)
        return tf

    def write_temp_file(self, jamf_url, data):
        """dump some text to a temporary file"""
        tf = self.init_temp_file(jamf_url, suffix=".txt")
        with open(tf, "w", encoding="utf-8") as fp:
            fp.write(data)
        return tf

    def make_tmp_dir(self, jamf_url, tmp_dir="/tmp/jamf_upload"):
        """make the tmp directory"""
        cust_id = self.get_netloc(jamf_url)
        if not self.env.get("jamfupload_tmp_dir"):
            os.makedirs(tmp_dir, exist_ok=True)
            self.env["jamfupload_tmp_dir"] = tempfile.mkdtemp(
                dir=tmp_dir, prefix=cust_id + "_"
            )
        return self.env["jamfupload_tmp_dir"]

    def invalidate_cached_token(self, jamf_url):
        """Delete the cached token file, so that the next authentication fetches a new token
        rather than reusing one the server may already have rejected"""
        token_file = os.path.join(
            self.make_tmp_dir(jamf_url), "token_from_jamf_upload.txt"
        )
        try:
            os.remove(token_file)
        except OSError:
            pass

    def get_netloc(self, jamf_url):
        """get the FQDN from any URL and replace dots with underscores"""
        # Parse the URL and extract the netloc (domain)
        netloc = urlparse(jamf_url).netloc
        # Replace non-alphanumeric characters with underscores
        instance_id = re.sub(r"\W+", "_", netloc).strip("_")
        return instance_id

    def init_temp_file(
        self,
        jamf_url,
        prefix=None,
        suffix=None,
        dir_name="/tmp/jamf_upload",
        text=True,
    ):
        """dump some text to a temporary file"""
        if self.env.get("jamfupload_tmp_dir"):
            dir_name = self.env.get("jamfupload_tmp_dir")
        if not os.path.exists(dir_name):
            dir_name = self.make_tmp_dir(jamf_url=jamf_url, tmp_dir=dir_name)
        return tempfile.mkstemp(
            prefix=prefix,
            suffix=suffix,
            dir=dir_name,
            text=text,
        )[1]

    def get_enc_creds(self, user, password):
        """encode the username and password into a b64-encoded string"""
        credentials = f"{user}:{password}"
        enc_creds = str(b64encode(credentials.encode("utf-8")), "utf-8")
        return enc_creds

    def check_api_token(self, jamf_url, jamf_user):
        """Check validity of an existing token"""
        tmp_dir = self.make_tmp_dir(jamf_url)
        token_file = os.path.join(tmp_dir, "token_from_jamf_upload.txt")
        token = ""

        if os.path.exists(token_file):
            self.env["jamfupload_token_file"] = token_file
            with open(token_file, "rb") as file:
                data = json.load(file)
                # check that there is a 'token' key
                try:
                    self.output(
                        f"Checking {data['url']} against {jamf_url}", verbose_level=2
                    )
                    if data["url"] == jamf_url and data["user"] == jamf_user:
                        self.output(
                            "URL and user for token matches current request",
                            verbose_level=2,
                        )
                        if data.get("token"):
                            try:
                                # check if it's expired or not
                                # this may not always work due to inconsistent
                                # ISO 8601 time format in the expiry token,
                                # so we look for a ValueError

                                # Convert the strings to datetime objects with UTC timezone
                                expires_datetime = datetime.strptime(
                                    data["expires"], "%Y-%m-%dT%H:%M:%S.%fZ"
                                ).replace(tzinfo=timezone.utc)

                                now_datetime = datetime.now(timezone.utc)

                                if expires_datetime > now_datetime:
                                    self.output("Existing token is valid")
                                    token = data["token"]
                                else:
                                    self.output(
                                        f"Existing token expired - {data['expires']} "
                                        f"vs {datetime.now(timezone.utc)}"
                                    )

                            except ValueError:
                                self.output(
                                    "Token expiry could not be parsed", verbose_level=2
                                )
                        else:
                            self.output("Token not found in file", verbose_level=2)
                    else:
                        self.output(
                            "URL or user do not match current token request",
                            verbose_level=2,
                        )
                except KeyError as e:
                    self.output(
                        f"Some other error: {e}",
                        verbose_level=2,
                    )
        else:
            self.output("No existing valid token found", verbose_level=2)
        return token

    def get_api_token_from_oauth(self, jamf_url="", client_id="", client_secret=""):
        """get a token for the Jamf Pro API or Classic API using OAuth"""
        if client_id and client_secret:
            url = jamf_url + "/" + self.api_endpoints("oauth")
            additional_curl_opts = [
                "--data-urlencode",
                f"client_id={client_id}",
                "--data-urlencode",
                "grant_type=client_credentials",
                "--data-urlencode",
                f"client_secret={client_secret}",
            ]
            r = self.curl(
                api_type="jpapi",
                request="POST",
                url=url,
                additional_curl_opts=additional_curl_opts,
                endpoint_type="oauth",
            )
            output = r.output
            if r.status_code == 200:
                try:
                    token = str(output["access_token"])
                    expires_in = output["expires_in"]
                    # convert "expires_in" value to a timestamp to match basic auth method
                    expires_timestamp = datetime.now(timezone.utc) + timedelta(
                        seconds=expires_in
                    )
                    expires_str = datetime.strptime(
                        str(expires_timestamp).removesuffix("+00:00"),
                        "%Y-%m-%d %H:%M:%S.%f",
                    )
                    expires = expires_str.strftime("%Y-%m-%dT%H:%M:%S.%fZ")

                    # write the data to a file
                    self.write_token_to_json_file(
                        api_url=jamf_url, identifier=client_id, data=output
                    )
                    self.output("Session token received")
                    self.output(f"Token: {token}", verbose_level=2)
                    self.output(f"Expires: {expires}", verbose_level=2)
                    return token
                except KeyError:
                    self.output("ERROR: No token received")
            else:
                self.output("ERROR: No token received")
        else:
            self.output("ERROR: Insufficient credentials provided")

    def get_api_token_from_basic_auth(self, jamf_url="", jamf_user="", password=""):
        """get a token for the Jamf Pro API or Classic API using basic auth"""
        enc_creds = self.get_enc_creds(jamf_user, password)
        url = jamf_url + "/" + self.api_endpoints("token")
        r = self.curl(
            api_type="jpapi",
            request="POST",
            url=url,
            enc_creds=enc_creds,
            endpoint_type="token",
        )
        output = r.output
        if r.status_code == 200:
            try:
                token = str(output["token"])
                expires = str(output["expires"])

                # write the data to a file
                self.write_token_to_json_file(
                    api_url=jamf_url, identifier=jamf_user, data=output
                )
                self.output("Session token received")
                self.output(f"Token: {token}", verbose_level=2)
                self.output(f"Expires: {expires}", verbose_level=2)
                return token
            except KeyError:
                self.output("ERROR: No token received")
        else:
            self.output(f"ERROR: No token received (HTTP response {r.status_code})")

    def get_jamf_cli_profile_config(self, jamf_cli_profile):
        """Get profile configuration from jamf-cli config show.

        Calls 'jamf-cli config show' and returns a dict for the matching
        profile.  The dict may contain keys such as 'name', 'url',
        'auth-method', 'tenant-id', 'client-id', 'client-secret'.

        Returns None if jamf-cli is not found or the profile is not present.
        """
        jamf_cli_path = shutil.which("jamf-cli")
        if not jamf_cli_path or not os.path.isfile(jamf_cli_path):
            self.output(
                "jamf-cli not found, cannot read profile config",
                verbose_level=2,
            )
            return None

        cmd = [jamf_cli_path, "config", "show"]
        try:
            result = subprocess.run(
                cmd, capture_output=True, text=True, timeout=30, check=False
            )
        except FileNotFoundError:
            self.output("jamf-cli not found on PATH", verbose_level=2)
            return None

        if result.returncode != 0:
            self.output(
                f"jamf-cli config show failed (exit {result.returncode}): "
                f"{result.stderr.strip()}",
                verbose_level=2,
            )
            return None

        try:
            config = json.loads(result.stdout)
        except json.JSONDecodeError as e:
            self.output(
                f"jamf-cli config show returned invalid JSON: {e}",
                verbose_level=2,
            )
            return None

        profiles = config.get("profiles", [])
        for profile in profiles:
            if profile.get("name") == jamf_cli_profile:
                self.output(
                    f"Found jamf-cli profile '{jamf_cli_profile}': "
                    f"auth-method={profile.get('auth-method')}, "
                    f"url={profile.get('url')}",
                    verbose_level=2,
                )
                return profile

        self.output(
            f"Profile '{jamf_cli_profile}' not found in jamf-cli config",
            verbose_level=1,
        )
        return None

    def get_token_from_jamf_cli(self, jamf_cli_profile=""):
        """Get a bearer token using jamf-cli.

        Calls jamf-cli with the supplied profile. The auth-method in the
        profile config determines the jamf-cli subcommand used. The token
        is stored in a profile-keyed directory under /tmp/jamf_upload so
        it can be reused by check_jamf_cli_token on subsequent runs."""

        # get jamf-cli path from user path
        jamf_cli_path = shutil.which("jamf-cli")
        if not jamf_cli_path or not os.path.isfile(jamf_cli_path):
            raise ProcessorError(f"jamf-cli not found at {jamf_cli_path}")

        if not jamf_cli_profile:
            raise ProcessorError(
                "A Jamf CLI profile is required for jamf-cli "
                "authentication, but none was provided"
            )

        # get auth-method from jamf-cli profile config
        jamf_cli_profile_config = self.get_jamf_cli_profile_config(jamf_cli_profile)
        if not jamf_cli_profile_config:
            raise ProcessorError(
                f"jamf-cli profile '{jamf_cli_profile}' not found or invalid"
            )
        api_url = jamf_cli_profile_config.get("url", "")
        jamf_cli_profile_auth_method = jamf_cli_profile_config.get("auth-method", "")

        self.output(
            f"Using jamf-cli to get token for {api_url} "
            f"({jamf_cli_profile_auth_method} API)",
            verbose_level=1,
        )

        cmd = [
            jamf_cli_path,
            "pro",
            "auth",
            "token",
            "--profile",
            jamf_cli_profile,
        ]
        self.output(
            f"Requesting token from jamf-cli for profile " f"{jamf_cli_profile}",
            verbose_level=1,
        )

        self.output(
            f"Using command: {' '.join(cmd)}",
            verbose_level=3,
        )

        result = subprocess.run(
            cmd, capture_output=True, text=True, timeout=60, check=False
        )
        if result.returncode != 0:
            raise ProcessorError(
                f"jamf-cli failed (exit {result.returncode}): "
                f"{result.stderr.strip()}"
            )

        try:
            output = json.loads(result.stdout)
        except json.JSONDecodeError as e:
            raise ProcessorError(f"jamf-cli returned invalid JSON: {e}") from e

        # jamf-cli returns a normalized token format:
        # {"token": "...", "expires_at": "2024-01-01T12:00:00.000Z"}
        # The API type is already determined by the profile config lookup
        # in auth(), so we trust the region parameter here.

        if "token" in output:
            try:
                token = str(output["token"])
                expires = str(output["expires_at"])

                # Normalize: convert expires_at to expires
                normalized_output = output.copy()
                normalized_output["expires"] = expires
                if "expires_at" in normalized_output:
                    del normalized_output["expires_at"]

                # Store in profile-keyed directory regardless of auth method
                profile_dir = self.make_profile_dir(jamf_cli_profile)
                token_file = os.path.join(profile_dir, "token_from_jamf_upload.txt")
                normalized_output["profile"] = jamf_cli_profile
                normalized_output.pop("url", None)
                normalized_output.pop("user", None)
                with open(token_file, "w", encoding="utf-8") as fp:
                    json.dump(normalized_output, fp)
                self.output(
                    f"Token received via jamf-cli for profile '{jamf_cli_profile}'"
                )

                self.output(f"Token: {token}", verbose_level=2)
                self.output(f"Expires: {expires}", verbose_level=2)
                return token
            except KeyError as e:
                self.output(f"ERROR: Missing key in jamf-cli token response: {e}")
                self.output(
                    f"jamf-cli output: {result.stdout.strip()}",
                    verbose_level=2,
                )
        else:
            self.output("ERROR: Unexpected response from jamf-cli - " "no token found")
            self.output(
                f"jamf-cli output: {result.stdout.strip()}",
                verbose_level=2,
            )
        return ""

    def validate_existing_token(self, jamf_url, token):
        """Validate an existing bearer token by making a request to api/v1/auth.
        Returns True if the token is valid, False otherwise."""
        url = jamf_url + "/api/v1/auth"
        try:
            r = self.curl(
                api_type="jpapi",
                request="GET",
                url=url,
                token=token,
            )
            if r.status_code == 200:
                self.output("Existing bearer token is valid", verbose_level=1)
                return True
            else:
                self.output(
                    f"Bearer token validation failed (HTTP {r.status_code})",
                    verbose_level=1,
                )
                return False
        except (OSError, ProcessorError) as e:
            self.output(
                f"Bearer token validation error: {e}",
                verbose_level=1,
            )
            return False

    def handle_api_auth(
        self,
        jamf_url,
        jamf_user="",
        password="",
        client_id="",
        client_secret="",
        token="",
        jamf_cli_profile="",
    ):
        """obtain token using basic auth or use a pre-existing token"""

        self.output("Handling authentication for Pro/Classic API", verbose_level=1)

        # if a pre-existing token has been supplied, validate it and return
        if token:
            self.output("Using pre-existing bearer token", verbose_level=1)
            if self.validate_existing_token(jamf_url, token):
                return token
            raise ProcessorError(
                "Supplied bearer token is invalid or expired, cannot continue"
            )

        # if jamf-cli is requested, use it to get a token
        if jamf_cli_profile:
            token = self.check_jamf_cli_token(jamf_cli_profile)
            if not token:
                token = self.get_token_from_jamf_cli(jamf_cli_profile)
            if not token:
                raise ProcessorError("No token received from jamf-cli, cannot continue")
            return token

        # first try to get the account and password from the Keychain
        user_from_kc, pass_from_kc = self.keychain_get_creds(
            jamf_url, jamf_user=jamf_user, client_id=client_id
        )
        if user_from_kc and pass_from_kc:
            if self.is_valid_uuid(user_from_kc):
                client_id = user_from_kc
                client_secret = pass_from_kc
                self.output(
                    "Using API client credentials found in keychain", verbose_level=2
                )
            else:
                jamf_user = user_from_kc
                password = pass_from_kc
                self.output(
                    "Using API account credentials found in keychain", verbose_level=2
                )
        else:
            self.output("Credentials not found in keychain", verbose_level=2)

        # check for existing token
        self.output("Checking for existing authentication token", verbose_level=2)
        if client_id and client_secret:
            token = self.check_api_token(jamf_url, client_id)
            # if no valid token, get one
            if not token:
                self.output(
                    "Getting an authentication token using OAuth", verbose_level=2
                )
                token = self.get_api_token_from_oauth(
                    jamf_url, client_id, client_secret
                )
            if not token:
                raise ProcessorError("No token found, cannot continue")
        elif jamf_user and password:
            token = self.check_api_token(jamf_url, jamf_user)
            # if no valid token, get one
            if not token:
                self.output(
                    "Getting an authentication token using Basic Auth", verbose_level=2
                )
                token = self.get_api_token_from_basic_auth(
                    jamf_url, jamf_user, password
                )
            if not token:
                raise ProcessorError("No token found, cannot continue")
        else:
            raise ProcessorError("Insufficient credentials provided, cannot continue")
        # return token and classic creds
        return token

    def make_profile_dir(self, profile_name, base_dir="/tmp/jamf_upload"):
        """Return (and create) a directory keyed by jamf-cli profile name."""
        safe_name = re.sub(r"\W+", "_", profile_name).strip("_")
        profile_dir = os.path.join(base_dir, "jamf_cli_profiles", safe_name)
        os.makedirs(profile_dir, exist_ok=True)
        return profile_dir

    def make_url_specific_dir(self, api_url, base_dir="/tmp/jamf_upload"):
        """make a directory specific to the API URL"""
        instance_id = self.get_netloc(api_url)
        url_specific_dir = os.path.join(base_dir, instance_id)
        os.makedirs(url_specific_dir, exist_ok=True)
        return url_specific_dir

    def check_platform_api_token(self, api_url, client_id):
        """Check validity of an existing token"""
        url_specific_dir = self.make_url_specific_dir(api_url)
        token_file = os.path.join(url_specific_dir, "token_from_jamf_upload.txt")
        token = ""

        if os.path.exists(token_file):
            with open(token_file, "rb") as file:
                data = json.load(file)
                # check that there is a 'token' key
                try:
                    self.output(
                        f"Checking {data['url']} against {api_url}", verbose_level=2
                    )
                    if data["url"] == api_url and data["user"] == client_id:
                        self.output(
                            "URL and client ID for token matches current request",
                            verbose_level=2,
                        )
                        if data["access_token"]:
                            try:
                                # check if it's expired or not -  the expires_in key represents
                                # how many seconds until the token expires,
                                # from the time the file was created
                                expires_in = data["expires_in"]
                                token_file_creation_epoch = os.path.getctime(token_file)

                                token_file_expiry_epoch = token_file_creation_epoch + (
                                    expires_in
                                )

                                now_epoch = time.time()
                                token_file_expiry_epoch_human = datetime.fromtimestamp(
                                    token_file_expiry_epoch, timezone.utc
                                ).strftime("%Y-%m-%dT%H:%M:%S.%fZ")

                                if token_file_expiry_epoch > now_epoch:
                                    self.output(
                                        f"Existing token is valid ({token_file}) - "
                                        f"expires {token_file_expiry_epoch_human}"
                                    )
                                    token = data["access_token"]
                                else:
                                    self.output(
                                        f"Existing token invalid ({token_file}) - "
                                        f"expired {token_file_expiry_epoch}"
                                    )
                            except ValueError:
                                self.output(
                                    "Token expiry could not be parsed", verbose_level=2
                                )
                        else:
                            self.output("Token not found in file", verbose_level=2)
                    else:
                        self.output(
                            "URL or user do not match current token request",
                            verbose_level=2,
                        )
                except KeyError as e:
                    self.output(
                        f"Some other error: {e}",
                        verbose_level=2,
                    )
        else:
            self.output("No existing valid token found", verbose_level=2)
        return token

    def check_jamf_cli_token(self, jamf_cli_profile):
        """Check validity of a cached token obtained via jamf-cli."""
        profile_dir = self.make_profile_dir(jamf_cli_profile)
        token_file = os.path.join(profile_dir, "token_from_jamf_upload.txt")
        token = ""
        if os.path.exists(token_file):
            with open(token_file, "rb") as file:
                data = json.load(file)
            try:
                if data.get("profile") == jamf_cli_profile and data.get("token"):
                    expires_datetime = datetime.strptime(
                        data["expires"], "%Y-%m-%dT%H:%M:%S.%fZ"
                    ).replace(tzinfo=timezone.utc)
                    if expires_datetime > datetime.now(timezone.utc):
                        self.output("Existing jamf-cli token is valid")
                        token = data["token"]
                    else:
                        self.output("Existing jamf-cli token has expired")
            except (KeyError, ValueError) as e:
                self.output(
                    f"Could not validate cached jamf-cli token: {e}", verbose_level=2
                )
        else:
            self.output("No cached jamf-cli token found", verbose_level=2)
        return token

    def get_platform_api_token(self, api_url="", client_id="", client_secret=""):
        """get a token for the Platform API gateway using client credentials grant flow"""
        url = api_url + "/" + self.api_endpoints("platform_api_token")
        additional_curl_opts = [
            "--header",
            "Content-Type: application/x-www-form-urlencoded",
            "--data-urlencode",
            f"client_id={client_id}",
            "--data-urlencode",
            f"client_secret={client_secret}",
            "--data-urlencode",
            "grant_type=client_credentials",
        ]
        r = self.curl(
            api_type="platform",
            endpoint_type="auth",
            request="POST",
            url=url,
            additional_curl_opts=additional_curl_opts,
        )
        output = r.output
        if r.status_code == 200:
            try:
                token = output["access_token"]
                expires_in = output["expires_in"]

                # write the data to a file
                self.write_token_to_json_file(api_url, client_id, output)
                self.output("Session token received")
                self.output(f"Token: {token}", verbose_level=2)
                self.output(f"Expires: {expires_in}", verbose_level=2)
                return token
            except KeyError:
                self.output("ERROR: No token received")
        else:
            self.output(f"ERROR: No token received (HTTP response {r.status_code})")

    def handle_platform_api_auth(
        self,
        region="",
        platform_level_id="",
        client_id="",
        client_secret="",
        token="",
        jamf_cli_profile="",
    ):
        """obtain token for Platform API"""

        self.output("Handling authentication for Platform API", verbose_level=1)

        # obtain region from jamf-cli profile if present (overrides any region supplied on the command line)
        if jamf_cli_profile:
            profile_cfg = self.get_jamf_cli_profile_config(jamf_cli_profile)
            if profile_cfg:
                auth_method = profile_cfg.get("auth-method", "")
                if auth_method == "platform":
                    # an environment id takes precedence over a tenant id
                    environment_id = profile_cfg.get("environment-id", "")
                    tenant_id = profile_cfg.get("tenant-id", "")
                    platform_level_id = environment_id or tenant_id
                    id_label = "environment ID" if environment_id else "tenant ID"
                    api_url = profile_cfg.get("url", "")
                    self.output(
                        f"Auto-detected URL '{api_url}' and {id_label} "
                        f"'{platform_level_id}' from jamf-cli profile "
                        f"'{jamf_cli_profile}'",
                        verbose_level=1,
                    )
                else:
                    raise ProcessorError(
                        f"jamf-cli profile '{jamf_cli_profile}' is not configured "
                        "for Platform API (auth-method != 'platform')"
                    )

            token = self.check_jamf_cli_token(jamf_cli_profile)
            if not token:
                token = self.get_token_from_jamf_cli(jamf_cli_profile)
            if not token:
                raise ProcessorError("No token received from jamf-cli, cannot continue")
            return token

        # construct the API URL based on the region (if supplied)
        if region:
            api_url = self.construct_api_url(region=region)
            self.output(
                f"Constructed API URL {api_url} from region {region}", verbose_level=2
            )
        else:
            raise ProcessorError(
                "Region must be supplied for Platform API authentication"
            )

        # if a pre-existing token has been supplied, validate it and return
        if token:
            self.output(
                "Using pre-existing bearer token for Platform API", verbose_level=1
            )
            if self.validate_existing_token(api_url, token):
                return token
            raise ProcessorError(
                "Supplied bearer token is invalid or expired, cannot continue"
            )

        # check for existing token
        self.output("Checking for existing authentication token", verbose_level=2)
        if client_id and client_secret:
            token = self.check_platform_api_token(api_url, client_id)
            # if no valid token, get one
            if not token:
                self.output(
                    "Getting a Platform API authentication token", verbose_level=2
                )
                token = self.get_platform_api_token(api_url, client_id, client_secret)
            if not token:
                raise ProcessorError("No token found, cannot continue")
        else:
            raise ProcessorError("Insufficient credentials provided, cannot continue")
        # return token and classic creds
        return token

    def auth(
        self,
        jamf_url="",
        jamf_user="",
        password="",
        client_id="",
        client_secret="",
        platform_level_id="",
        region="",
        token="",
        jamf_cli_profile="",
    ):
        """Authenticate to the API and return (token, jamf_url, region, platform_level_id).

        When a jamf_cli_profile is provided, the profile configuration is
        read from ``jamf-cli config show``.  If the profile is configured
        for Platform API (auth-method == 'platform'), the region and
        platform_level_id are extracted automatically so they do not need to be
        supplied on the command line.  If the profile is configured for
        Pro/Classic API (auth-method == 'oauth2'), the Jamf Pro URL is
        extracted from the profile so it does not need to be supplied
        separately.
        """
        # If a jamf-cli profile is provided, read its config to determine the
        # auth method and URL. The profile is authoritative — any caller-supplied
        # jamf_url is ignored.
        auth_method = ""
        if jamf_cli_profile:
            profile_cfg = self.get_jamf_cli_profile_config(jamf_cli_profile)
            if not profile_cfg:
                raise ProcessorError(f"jamf-cli profile '{jamf_cli_profile}' not found")
            auth_method = profile_cfg.get("auth-method", "")
            profile_url = profile_cfg.get("url", "").rstrip("/")
            if not profile_url:
                raise ProcessorError(
                    f"jamf-cli profile '{jamf_cli_profile}' has no URL"
                )
            jamf_url = profile_url
            self.output(
                f"Using URL '{jamf_url}' from jamf-cli profile '{jamf_cli_profile}'",
                verbose_level=1,
            )
            if auth_method == "platform":
                # an environment id takes precedence over a tenant id
                environment_id = profile_cfg.get("environment-id", "")
                tenant_id = profile_cfg.get("tenant-id", "")
                platform_level_id = environment_id or tenant_id
                if not platform_level_id:
                    raise ProcessorError(
                        f"jamf-cli profile '{jamf_cli_profile}' is configured for "
                        "Platform API but has no environment-id or tenant-id"
                    )
                # record which kind of id it is so curl() can send the right header
                if environment_id:
                    self.env["PLATFORM_API_ENVIRONMENT_ID"] = environment_id
                    self.output(
                        f"Auto-detected environment ID '{environment_id}' "
                        f"from jamf-cli profile '{jamf_cli_profile}'",
                        verbose_level=1,
                    )
                else:
                    self.env["PLATFORM_API_TENANT_ID"] = tenant_id
                    self.output(
                        f"Auto-detected tenant ID '{tenant_id}' "
                        f"from jamf-cli profile '{jamf_cli_profile}'",
                        verbose_level=1,
                    )

        if not jamf_url:
            raise ProcessorError("ERROR: no Jamf Pro URL provided for authentication")

        # Route to the correct auth handler.
        if jamf_cli_profile:
            if auth_method == "platform":
                token = self.handle_platform_api_auth(
                    region=region,
                    platform_level_id=platform_level_id,
                    jamf_cli_profile=jamf_cli_profile,
                )
            else:
                token = self.handle_api_auth(
                    jamf_url,
                    jamf_cli_profile=jamf_cli_profile,
                )
        elif region and (platform_level_id and client_id):
            token = self.handle_platform_api_auth(
                client_id=client_id,
                client_secret=client_secret,
                token=token,
                region=region,
                platform_level_id=platform_level_id,
            )
        elif jamf_url:
            token = self.handle_api_auth(
                jamf_url,
                jamf_user=jamf_user,
                password=password,
                client_id=client_id,
                client_secret=client_secret,
                token=token,
            )
        else:
            raise ProcessorError("ERROR: Insufficient credentials supplied")

        # Note: the platform level id is persisted into self.env by the profile
        # auto-detection block above (or supplied directly via PLATFORM_API_*
        # env vars), so curl() can add the correct X-Environment-Id / X-Tenant-Id
        # header on subsequent Platform API gateway requests.
        return token, jamf_url, region, platform_level_id

    def clear_tmp_dir(self, tmp_dir="/tmp/jamf_upload"):
        """remove the tmp directory"""
        if os.path.exists(tmp_dir):
            rmtree(tmp_dir)
        return tmp_dir

    def current_token(self, token):
        """Return the token that has replaced the given one after a 401, or the token itself"""
        seen = set()
        while token in self._renewed_tokens and token not in seen:
            seen.add(token)
            token = self._renewed_tokens[token]
        return token

    def curl(
        self,
        api_type,
        request="",
        url="",
        token="",
        enc_creds="",
        data="",
        additional_curl_opts=None,
        endpoint_type="",
        accept_header="",
        _retry=False,
    ):
        """
        Build a curl command based on request type (GET, POST, PUT, PATCH, DELETE).

        This function handles 4 different API types:
        1. classic: The Jamf Pro Classic API. These endpoints are under the 'JSSResource' URL.
        2. jpapi: The Jamf Pro API. These endpoints are under the 'api'/'uapi' URL.
        3. platform: Jamf Platform API.
        4. none: URLs that do not require authentication, for example ics.services.jamfcloud.com.

        For the Jamf Pro API and Classic API, basic authentication is used to obtain a
        bearer token, which we write to a file along with its expiry datetime.
        Subsequent requests to the same URL use the bearer token until it expires.
        Jamf Pro versions older than 10.35 use basic auth for all Classic API requests.
        The Jamf Platform API uses OAuth 2.0 for authentication.
        """
        # use the replacement if this token was already rejected and renewed by an earlier call
        if token and not enc_creds:
            token = self.current_token(token)

        tmp_dir = self.make_tmp_dir(jamf_url=url)

        # dry-run: skip write operations but allow auth/token requests
        if self.to_bool(self.env.get("dry_run")) and request in (
            "POST",
            "PUT",
            "PATCH",
            "DELETE",
        ):
            if endpoint_type not in ("oauth", "token", "auth", "platform_api_token"):
                self.output(f"DRY RUN: Would {request} to {url}")
                return SimpleNamespace(headers=[], status_code=200, output={})

        headers_file = os.path.join(tmp_dir, "curl_headers_from_jamf_upload.txt")
        output_file = self.init_temp_file(url, suffix=".txt")
        cookie_jar = os.path.join(tmp_dir, "curl_cookies_from_jamf_upload.txt")

        # build the curl command based on supplied endpoint_types
        if url:
            curl_cmd = [
                "/usr/bin/curl",
                "--location",
                "--dump-header",
                headers_file,
                url,
            ]
        else:
            raise ProcessorError("No URL supplied")

        self.output(f"URL: {url}", verbose_level=3)

        # set User-Agent
        user_agent = f"JamfUploader/{self.__version__}"
        curl_cmd.extend(["--header", f"User-Agent: {user_agent}"])

        # allow use of a self-signed certificate
        # insecure mode
        if self.env.get("insecure_mode"):
            curl_cmd.extend(["--insecure"])

        # add request type if specified
        if request:
            curl_cmd.extend(["--request", request])

        # break down by the api types
        if api_type not in (
            "classic",
            "jpapi",
            "platform",
            "none",
        ):
            raise ProcessorError(f"ERROR: Unknown API type {api_type}")

        # fail unknown request types
        elif (
            request not in ("GET", "DELETE", "POST", "PATCH", "PUT")
            and api_type != "none"
        ):
            raise ProcessorError(f"ERROR: HTTP method {request} not supported")

        # operations for classic and jpapi
        if api_type == "classic" or api_type == "jpapi":

            # Jamf Pro API authentication headers
            if enc_creds:
                curl_cmd.extend(["--header", f"authorization: Basic {enc_creds}"])
            elif token:
                curl_cmd.extend(["--header", f"authorization: Bearer {token}"])
            elif endpoint_type != "oauth":
                raise ProcessorError("No token or credentials supplied")

            # when routed through the GA Platform API gateway, the platform level
            # id is carried in a request header rather than the URL path. An
            # environment id takes precedence over a tenant id, and each has its
            # own header name.
            environment_id = self.env.get("PLATFORM_API_ENVIRONMENT_ID")
            tenant_id = self.env.get("PLATFORM_API_TENANT_ID")
            if environment_id:
                curl_cmd.extend(["--header", f"X-Environment-Id: {environment_id}"])
            elif tenant_id:
                curl_cmd.extend(["--header", f"X-Tenant-Id: {tenant_id}"])

            # write session for jamf API requests
            curl_cmd.extend(["--cookie-jar", cookie_jar])
            # look for existing session
            if os.path.exists(cookie_jar):
                self.output("Existing cookie found", verbose_level=2)
                curl_cmd.extend(["--cookie", cookie_jar])
            else:
                self.output(
                    "No existing cookie found - starting new session", verbose_level=2
                )

            # all endpoints can be specified with show-error
            curl_cmd.extend(["--show-error"])

            # we want to be silent except for package uploads with progress enabled
            if endpoint_type != "package_v1" or not self.env.get(
                "show_upload_progress"
            ):
                curl_cmd.extend(["--silent"])

            # icon download
            if endpoint_type == "icon_get":
                output_file = os.path.join(tmp_dir, "icon_download.png")

            # 'Accept' for GET and DELETE requests
            # By default, we obtain json as its easier to parse. However,
            # some endpoints (For example the 'patchsoftwaretitle' endpoint)
            # do not return complete json, so we have to get the xml instead.
            elif request == "GET" or request == "DELETE":
                if endpoint_type == "patch_software_title" or accept_header == "xml":
                    curl_cmd.extend(["--header", "Accept: application/xml"])
                else:
                    curl_cmd.extend(["--header", "Accept: application/json"])

            # package upload (Jamf Pro API)
            elif endpoint_type == "package_v1":
                if self.env.get("show_upload_progress"):
                    curl_cmd.extend(["--progress-bar"])
                curl_cmd.extend(["--header", "Content-type: multipart/form-data"])
                curl_cmd.extend(["--form", f"file=@{data}"])

            # policy icon upload (Classic API)
            elif endpoint_type == "policy_icon":
                curl_cmd.extend(["--header", "Content-type: multipart/form-data"])
                curl_cmd.extend(["--form", f"name=@{data}"])

            # icon upload (Jamf Pro API)
            elif endpoint_type == "icon_upload":
                curl_cmd.extend(["--header", "Content-type: multipart/form-data"])
                curl_cmd.extend(["--form", f"file=@{data};type=image/png"])

            # patch uploads
            elif request == "PATCH":
                curl_cmd.extend(
                    ["--header", "Content-type: application/merge-patch+json"]
                )
                if data:
                    # jamf data upload requires upload-file argument
                    curl_cmd.extend(["--upload-file", data])

            # Content-Type for POST/PUT
            elif request == "POST" or request == "PUT":
                curl_cmd.extend(["--header", "Accept: application/json"])
                if data:
                    # jamf data upload requires upload-file argument
                    curl_cmd.extend(["--upload-file", data])

                if api_type == "classic":
                    # Jamf Pro API posts json, but Classic API posts xml
                    curl_cmd.extend(["--header", "Content-type: application/xml"])
                else:
                    if endpoint_type == "oauth":
                        curl_cmd.extend(
                            [
                                "--header",
                                "Content-Type: application/x-www-form-urlencoded",
                            ]
                        )
                    else:
                        curl_cmd.extend(["--header", "Content-type: application/json"])
            # note: other endpoints should supply their headers via 'additional_curl_opts'

        elif api_type == "platform":
            # platform API requests
            curl_cmd.extend(["--silent", "--show-error"])
            if token:
                curl_cmd.extend(["--header", f"authorization: Bearer {token}"])
            elif endpoint_type != "auth":
                raise ProcessorError("No token supplied for Platform API request")

            # downloads
            # if request == "GET" or request == "DELETE":
            #     curl_cmd.extend(["--header", "Accept: application/json"])
            # # Content-Type for POST/PUT
            # elif request == "POST" or request == "PUT":
            #     curl_cmd.extend(["--header", "Accept: application/json"])
            #     if data:
            #         # jamf data upload requires upload-file argument
            #         curl_cmd.extend(["--upload-file", data])
            #     curl_cmd.extend(["--header", "Content-type: application/json"])

            # patch uploads
            if request == "PATCH":
                curl_cmd.extend(["--header", "Accept: application/json"])
                curl_cmd.extend(
                    ["--header", "Content-type: application/merge-patch+json"]
                )
            if data:
                # jamf data upload requires upload-file argument
                curl_cmd.extend(["--upload-file", data])
                curl_cmd.extend(["--header", "Content-type: application/json"])

            # URL must match {region}.api.jamfcloud.com
            if not re.match(r"^https:\/\/[a-z1-9]{2}\.api\.jamfcloud\.com", url):
                raise ProcessorError(f"Invalid URL for Platform API request: {url}")

        # Content-Type for POST/PUT
        elif request == "POST" or request == "PUT":
            if data:
                # jamf data upload requires upload-file argument
                curl_cmd.extend(["--upload-file", data])

            if "JSSResource" in url:
                # Jamf Pro API posts json, but Classic API posts xml
                curl_cmd.extend(["--header", "Content-type: application/xml"])
            elif endpoint_type == "oauth":
                curl_cmd.extend(
                    ["--header", "Content-Type: application/x-www-form-urlencoded"]
                )
            elif "/api/" in url or "/uapi/" in url:
                curl_cmd.extend(["--header", "Content-type: application/json"])
                curl_cmd.extend(["--header", "Accept: application/json"])
                curl_cmd.extend(["--data", data])
            else:
                raise ProcessorError(
                    f"ERROR: HTTP method {request} not supported for {api_type}"
                )

        elif api_type == "none":
            # no authentication required - for example ics.services.jamfcloud.com
            curl_cmd.extend(["--silent", "--show-error"])
            if request == "POST":
                if not data:
                    raise ProcessorError("No data supplied for POST request")
                curl_cmd.extend(["--header", "Content-type: application/json"])
                curl_cmd.extend(["--data", data])
            elif request != "GET" and request != "DELETE":
                raise ProcessorError(
                    f"ERROR: HTTP method {request} not supported for {api_type}"
                )

        # direct output to a file
        curl_cmd.extend(["--output", output_file])
        self.output(f"Output file is: {output_file}", verbose_level=3)

        # write session for jamf API requests (only when not already handled above)
        if api_type not in ("classic", "jpapi") and (
            "/api/" in url or "/uapi/" in url or "JSSResource" in url
        ):
            curl_cmd.extend(["--cookie-jar", cookie_jar])

            # look for existing session
            if os.path.exists(cookie_jar):
                self.output("Existing cookie found", verbose_level=2)
                curl_cmd.extend(["--cookie", cookie_jar])
            else:
                self.output(
                    "No existing cookie found - starting new session", verbose_level=2
                )

        # additional headers for advanced requests
        if additional_curl_opts:
            curl_cmd.extend(additional_curl_opts)

        # add custom curl options specified
        if self.env.get("custom_curl_opts"):
            custom_curl_opts_list = self.env.get("custom_curl_opts").split()
            curl_cmd.extend(custom_curl_opts_list)

        # Format curl command for shell execution, adding quotes where needed
        formatted_cmd = []
        for arg in curl_cmd:
            # Convert bytes to string if necessary
            arg_str = arg.decode("utf-8") if isinstance(arg, bytes) else str(arg)
            if (
                " " in arg_str
                or '"' in arg_str
                or "'" in arg_str
                or "&" in arg_str
                or "|" in arg_str
            ):
                # Escape any existing quotes and wrap in quotes
                escaped_arg = arg_str.replace('"', '\\"')
                formatted_cmd.append(f'"{escaped_arg}"')
            else:
                formatted_cmd.append(arg_str)

        self.output(f"curl command: {' '.join(formatted_cmd)}", verbose_level=3)

        # now subprocess the curl command and build the r tuple which contains the
        # headers, status code and outputted data
        subprocess.check_output(curl_cmd)

        r = SimpleNamespace(headers=None, status_code=None, output=None)
        try:
            with open(headers_file, "r", encoding="utf-8") as file:
                headers = file.readlines()
            r.headers = [x.strip() for x in headers]
            for header in r.headers:  # pylint: disable=not-an-iterable
                if re.match(r"HTTP/(1.1|2)", header) and "Continue" not in header:
                    r.status_code = int(header.split()[1])
        except IOError as exc:
            raise ProcessorError(f"WARNING: {headers_file} not found") from exc
        if r.status_code is not None:
            self.output(f"HTTP response: {r.status_code}", verbose_level=3)
            # read the output for error responses too, so that status_check can
            # report the error description
            if os.path.exists(output_file) and os.path.getsize(output_file) > 0:
                if "ics.services.jamfcloud.com" in url and int(r.status_code) < 400:
                    r.output = output_file
                else:
                    with open(output_file, "rb") as file:
                        try:
                            file.seek(0)  # Reset file pointer to beginning
                            r.output = json.load(file)
                        except (json.JSONDecodeError, ValueError):
                            file.seek(0)  # Reset file pointer to beginning
                            r.output = file.read()
            elif int(r.status_code) < 400:
                self.output(
                    f"No output from request ({output_file} not found or empty)"
                )
        # On a 401 with a bearer token, fetch a fresh token and retry once
        if r.status_code == 401 and token and not enc_creds and not _retry:
            self.output(
                "Received 401 - attempting to obtain a fresh token", verbose_level=1
            )
            if api_type == "platform":
                new_token = self.handle_platform_api_auth(
                    region=self.env.get("PLATFORM_API_REGION"),
                    platform_level_id=self.env.get("PLATFORM_API_ENVIRONMENT_ID")
                    or self.env.get("PLATFORM_API_TENANT_ID"),
                    client_id=self.env.get("CLIENT_ID"),
                    client_secret=self.env.get("CLIENT_SECRET"),
                    jamf_cli_profile=self.env.get("JAMF_CLI_PROFILE") or "",
                )
            else:
                jamf_url = (self.env.get("JSS_URL") or "").rstrip("/")
                # the cached token may be one the server has rejected despite its expiry
                # time not having passed, so make sure we get a new one
                self.invalidate_cached_token(jamf_url)
                new_token = self.handle_api_auth(
                    jamf_url,
                    jamf_user=self.env.get("API_USERNAME"),
                    password=self.env.get("API_PASSWORD"),
                    client_id=self.env.get("CLIENT_ID"),
                    client_secret=self.env.get("CLIENT_SECRET"),
                    jamf_cli_profile=self.env.get("JAMF_CLI_PROFILE") or "",
                )
            if new_token and new_token != token:
                self.output("Retrying request with fresh token", verbose_level=1)
                # remember the replacement so that later requests made with the old token
                # (held by the caller) use the new one rather than failing with a 401 again
                JamfUploaderBase._renewed_tokens[token] = new_token
                r_retry = self.curl(
                    api_type=api_type,
                    request=request,
                    url=url,
                    token=new_token,
                    enc_creds=enc_creds,
                    data=data,
                    additional_curl_opts=additional_curl_opts,
                    endpoint_type=endpoint_type,
                    accept_header=accept_header,
                    _retry=True,
                )
                if r_retry.status_code == 401:
                    # the new token was rejected too, so do not keep substituting it
                    JamfUploaderBase._renewed_tokens.pop(token, None)
                return r_retry

        return r

    def format_dependency_error(self, description):
        """Rewrite a PREREQUISITE_NOT_MET description to list each dependent object
        by type and name, with an absolute link to it in Jamf Pro"""
        dependencies = re.findall(r"ObjectDependency\{([^}]*)\}", description)
        if not dependencies:
            return description
        jamf_url = (self.env.get("JSS_URL") or "").rstrip("/")
        dependency_lines = []
        for dependency in dependencies:
            fields = dict(re.findall(r"(\w+)='([^']*)'", dependency))
            line = (
                f"{fields.get('nameLocalization', 'UNKNOWN')}: "
                f"'{fields.get('identifiableName', 'unknown')}'"
            )
            if fields.get("hyperlink"):
                line += f" - {jamf_url}{fields['hyperlink']}"
            dependency_lines.append(line)
        summary = description.split(" as it has", 1)[0]
        return f"{summary} as it is referenced by:\n  " + "\n  ".join(dependency_lines)

    def extract_classic_error(self, output):
        """Return the error message lines from a Classic API error response.

        The Classic API returns an HTML status page such as:
            <p style="...">Bad Request</p>
            <p>Error: Duplicate name</p>
            <p>You can get technical details <a href="...">here</a>...</p>
        """
        if isinstance(output, (bytes, bytearray)):
            output = output.decode("utf-8", errors="replace")
        # the usual form
        error_lines = re.findall(r"<p>Error:(.*?)</p>", output, re.S)
        if error_lines:
            return error_lines
        # otherwise use every paragraph except the status line (the first
        # paragraph) and the standard "technical details" footer
        paragraphs = [
            " ".join(html.unescape(re.sub(r"<[^>]+>", " ", p)).split())
            for p in re.findall(r"<p[^>]*>(.*?)</p>", output, re.S | re.I)
        ]
        if paragraphs:
            return [
                p
                for p in paragraphs[1:]
                if p and not p.startswith("You can get technical details")
            ]
        # not HTML: use the plain text, if any, up to a sensible length
        text = " ".join(html.unescape(re.sub(r"<[^>]+>", " ", output)).split())
        return [text[:500]] if text else []

    def status_check(self, r, endpoint_type, object_name, request):
        """Return a message dependent on the HTTP response"""
        if request == "DELETE":
            action = "deletion"
        elif request == "PUT" or request == "PATCH":
            action = "update"
        elif request == "POST":
            action = "upload"
        elif request == "GET":
            action = "download"
        else:
            action = "unknown"

        self.output(f"HTTP response: {r.status_code}", verbose_level=2)
        if r.status_code < 400:
            if endpoint_type == "jcds":
                self.output("JCDS2 credentials successfully received", verbose_level=2)
            elif object_name:
                self.output(f"{endpoint_type} '{object_name}' {action} successful")
            else:
                self.output(f"{endpoint_type} {action} successful")
            return "break"
        else:
            self.output("API response:", verbose_level=2)
            if isinstance(r.output, (bytes, bytearray)):
                self.output(r.output.decode("utf-8"), verbose_level=2)
            else:
                self.output(r.output, verbose_level=2)

            if r.status_code >= 400:
                # extract the error message
                if isinstance(r.output, dict):
                    # Jamf Pro API JSON error, e.g.
                    # {"httpStatus": 400, "errors": [{"description": "..."}]}
                    error_lines = [
                        self.format_dependency_error(
                            str(err.get("description") or err.get("code"))
                        )
                        for err in r.output.get("errors") or []
                        if isinstance(err, dict)
                        and (err.get("description") or err.get("code"))
                    ]
                elif isinstance(r.output, (bytes, bytearray, str)):
                    error_lines = self.extract_classic_error(r.output)
                else:
                    error_lines = []
                if error_lines:
                    error_message = "; ".join(line.strip() for line in error_lines)
                    if object_name:
                        raise ProcessorError(
                            f"ERROR: {endpoint_type} '{object_name}' {action} failed - "
                            f"{error_message} (status code {r.status_code})"
                        )
                    else:
                        raise ProcessorError(
                            f"ERROR: {endpoint_type} {action} failed - "
                            f"{error_message} (status code {r.status_code})"
                        )
                else:
                    self.output(
                        f"ERROR: {endpoint_type} {action} failed - "
                        f"status code {r.status_code}"
                    )

    def get_jamf_pro_version(self, jamf_url, token, platform_level_id=""):
        """get the Jamf Pro version so that we can figure out which auth method to use for the
        Classic API"""
        url = (
            jamf_url
            + "/"
            + self.api_endpoints(
                "jamf_pro_version_settings", platform_level_id=platform_level_id
            )
        )
        r = self.curl(api_type="jpapi", request="GET", url=url, token=token)
        if r.status_code == 200:
            try:
                jamf_pro_version = str(r.output["version"])
                self.output(f"Jamf Pro Version: {jamf_pro_version}")
                return jamf_pro_version
            except KeyError as error:
                self.output(f"ERROR: No version of Jamf Pro received.  Error:\n{error}")
                raise ProcessorError("No version of Jamf Pro received") from error

    def get_api_object_id_from_name(
        self,
        jamf_url,
        object_type,
        object_name,
        token,
        platform_level_id="",
        filter_name="name",
        id_key="id",
    ):
        """check if a Classic or Jamf Pro API object with the same name exists on the server"""
        # define the relationship between the object types and their URL
        # get api type
        api_type = self.api_type(object_type)
        if api_type == "classic":
            # do XML stuff
            url = (
                jamf_url
                + "/"
                + self.api_endpoints(object_type, platform_level_id=platform_level_id)
            )
            r = self.curl(api_type=api_type, request="GET", url=url, token=token)

            if r.status_code == 200:
                # Handle both pre-parsed JSON (dict) and raw JSON string responses
                if isinstance(r.output, dict):
                    response_data = r.output
                else:
                    response_data = json.loads(r.output)
                if object_type == "account_user":
                    object_list = response_data.get("accounts", {}).get("users", [])
                elif object_type == "account_group":
                    object_list = response_data.get("accounts", {}).get("groups", [])
                else:
                    object_list = response_data[self.object_list_types(object_type)]

                self.output(
                    object_list,
                    verbose_level=4,
                )
                object_id = 0
                self.output(
                    f"Looking for {object_type} with {filter_name} '{object_name}'",
                    verbose_level=2,
                )
                for obj in object_list:
                    self.output(
                        obj,
                        verbose_level=4,
                    )
                    # we need to check for a case-insensitive match
                    if isinstance(obj, dict) and "name" in obj:
                        if obj["name"].lower() == object_name.lower():
                            object_id = obj["id"]
                            break
                return object_id
            else:
                raise ProcessorError(
                    f"ERROR: Unable to get {object_type} list from server - "
                    f"status code {r.status_code}"
                )
        else:
            # do JSON stuff
            url_filter = (
                f"?page=0&page-size=100&sort={id_key}&filter={filter_name}"
                f"%3D%3D%22{quote(object_name)}%22"
            )
            url = (
                jamf_url
                + "/"
                + self.api_endpoints(object_type, platform_level_id=platform_level_id)
                + url_filter
            )
            r = self.curl(api_type=api_type, request="GET", url=url, token=token)
            if r.status_code == 200:
                object_id = 0
                output = r.output
                for obj in output["results"]:
                    self.output(
                        f"ID: {obj.get(id_key)} NAME: {obj.get(filter_name)} MATCH: {object_name}",
                        verbose_level=3,
                    )
                    if obj[filter_name] == object_name:
                        object_id = obj[id_key]
                        break
                self.output(
                    f"Object ID for '{object_name}' is: {object_id}", verbose_level=2
                )
                return object_id
            else:
                raise ProcessorError(
                    f"ERROR: Unable to get {object_type} list from server - "
                    f"status code {r.status_code}"
                )

    def substitute_assignable_keys(self, data, xml_escape=False):
        """substitutes any key in the inputted text using the %MY_KEY% nomenclature"""
        # if JSS_INVENTORY_NAME is not given, make it equivalent to %NAME%.app
        # (this is to allow use of legacy JSSImporter group templates)
        try:
            self.env["JSS_INVENTORY_NAME"]
        except KeyError:
            try:
                self.env["JSS_INVENTORY_NAME"] = self.env["NAME"] + ".app"
            except KeyError:
                pass

        # do a four-pass to ensure that all keys are substituted
        loop = 5
        while loop > 0:
            loop = loop - 1
            found_keys = re.findall(r"\%\w+\%", data)
            if not found_keys:
                break
            found_keys = [i.replace("%", "") for i in found_keys]
            for found_key in found_keys:
                if self.env.get(found_key) is not None:
                    self.output(
                        f"Replacing any instances of '{found_key}' with "
                        f"'{str(self.env.get(found_key))}'",
                        verbose_level=2,
                    )
                    if xml_escape and not isinstance(self.env.get(found_key), int):
                        replacement_key = escape(str(self.env.get(found_key)))
                    else:
                        replacement_key = self.env.get(found_key)
                    data = data.replace(f"%{found_key}%", str(replacement_key))
                else:
                    self.output(
                        f"WARNING: '{found_key}' has no replacement object!",
                    )
                    raise ProcessorError(
                        f"Unsubstitutable key in template found: '{found_key}'"
                    )
        return data

    def substitute_limited_assignable_keys(
        self, data, cli_custom_keys, xml_escape=False
    ):
        """substitutes any key in the inputted text using the %MY_KEY% nomenclature, limited to
        an assigned set of replacement keys. This can be used in advance of using
        substitute_assignable_keys, to ensure that a specific set of keys are substituted in the
        right order.
        Whenever %MY_KEY% is found in the provided data, it is replaced with the assigned
        value of MY_KEY. A five-times pass-through is done to ensure that all keys are substituted.

        Optionally, if the xml_escape key is set, the value is escaped for XML special characters.
        This is designed primarily to account for ampersands in the substituted strings.
        """
        loop = 5
        while loop > 0:
            loop = loop - 1
            found_keys = re.findall(r"\%\w+\%", data)
            if not found_keys:
                break
            found_keys = [i.replace("%", "") for i in found_keys]
            for found_key in found_keys:
                if cli_custom_keys.get(found_key):
                    self.output(
                        f"Replacing any instances of '{found_key}' with "
                        f"'{str(cli_custom_keys[found_key])}'",
                        verbose_level=2,
                    )
                    if xml_escape and not isinstance(self.env.get(found_key), int):
                        replacement_key = escape(cli_custom_keys[found_key])
                    else:
                        replacement_key = cli_custom_keys[found_key]
                    data = data.replace(f"%{found_key}%", str(replacement_key))
        return data

    def get_path_to_file(self, filename):
        """Find a file in a recipe without requiring a path. Looks in the following places
        in the following order:
        1. RecipeOverrides directory/ies
        2. Same directory as the recipe
        3. Same repo (recipe search directory) as the recipe
        4. Parent recipe's repo (recipe search directory) if recipe is an override
        5. If find_assets_in_parent_repos is true, the whole recipe repo hierarchy,
           nearest repo first
        Relative paths also work."""
        recipe_dir = self.env.get("RECIPE_DIR")
        recipe_dir_path = Path(os.path.expanduser(recipe_dir))
        filepath = os.path.join(recipe_dir, filename)
        matched_override_dir = ""
        matched_filepath = ""

        # first, look in the overrides directory
        self.output(f"Looking for {filename} in RECIPE_OVERRIDE_DIRS", verbose_level=3)
        if self.env.get("RECIPE_OVERRIDE_DIRS"):
            matched_filepath = ""
            for d in self.env["RECIPE_OVERRIDE_DIRS"]:
                override_dir_path = Path(os.path.expanduser(d))
                if (
                    override_dir_path == recipe_dir_path
                    or override_dir_path in recipe_dir_path.parents
                ):
                    self.output(f"Matching dir: {override_dir_path}", verbose_level=3)
                    matched_override_dir = override_dir_path
                for path in Path(os.path.expanduser(d)).rglob(filename):
                    matched_filepath = str(path)
                    break
            if matched_filepath:
                self.output(f"File found at: {matched_filepath}")
                return matched_filepath
        else:
            self.output("No RECIPE_OVERRIDE_DIRS defined", verbose_level=3)

        # second, look in the same directory as the recipe or any sibling directories
        self.output(
            f"Looking for {filename} in {recipe_dir} or its siblings", verbose_level=3
        )
        # First check the recipe directory itself
        filepath = os.path.join(recipe_dir, filename)
        if os.path.exists(filepath):
            self.output(f"File found at: {filepath}")
            return filepath

        # Then check sibling directories
        self.output(
            f"Checking sibling directories of {recipe_dir_path}", verbose_level=3
        )
        for sibling in recipe_dir_path.parent.iterdir():
            if sibling.is_dir() and sibling != recipe_dir_path:
                self.output(
                    f"Looking for {filename} in sibling directory: {sibling}",
                    verbose_level=3,
                )
                filepath = os.path.join(sibling, filename)
                if os.path.exists(filepath):
                    self.output(f"File found at: {filepath}")
                    return filepath

        # third, try to match the recipe's dir with one of the recipe search dirs
        if self.env.get("RECIPE_SEARCH_DIRS"):
            matched_filepath = ""
            for d in self.env["RECIPE_SEARCH_DIRS"]:
                search_dir_path = Path(os.path.expanduser(d))
                self.output(
                    f"Recipe directory: {recipe_dir_path}",
                    verbose_level=3,
                )
                self.output(
                    f"Looking for {filename} in {search_dir_path}",
                    verbose_level=3,
                )
                if (
                    search_dir_path == recipe_dir_path
                    or search_dir_path.parent == recipe_dir_path.parent
                    or search_dir_path == recipe_dir_path.parent
                    or search_dir_path in recipe_dir_path.parent.parents
                ):
                    # matching search dir, look for file in here
                    self.output(f"Matching dir: {search_dir_path}", verbose_level=3)
                    for path in Path(os.path.expanduser(d)).rglob(filename):
                        matched_filepath = str(path)
                        break
                if matched_filepath:
                    self.output(f"File found at: {matched_filepath}")
                    return matched_filepath
            self.output(
                f"File {filename} not found in any RECIPE_SEARCH_DIRS", verbose_level=3
            )

        # fourth, look in the parent recipe's directory if we are an override
        if matched_override_dir:
            if self.env.get("PARENT_RECIPES"):
                self.output(
                    f"Looking for {filename} in parent recipe's repo",
                    verbose_level=3,
                )
                matched_filepath = ""
                parent = self.env["PARENT_RECIPES"][0]
                self.output(f"Parent Recipe: {parent}", verbose_level=2)
                parent_dir = os.path.dirname(parent)
                # grab the root of this repo
                parent_dir_path = Path(os.path.expanduser(parent_dir))
                for d in self.env["RECIPE_SEARCH_DIRS"]:
                    search_dir_path = Path(os.path.expanduser(d))
                    if (
                        search_dir_path == parent_dir_path
                        or search_dir_path in parent_dir_path.parents
                    ):
                        # matching parent dir, look for file in here
                        self.output(f"Matching dir: {search_dir_path}", verbose_level=3)
                        for path in Path(os.path.expanduser(d)).rglob(filename):
                            matched_filepath = str(path)
                            break
                    if matched_filepath:
                        self.output(f"File found at: {matched_filepath}")
                        return matched_filepath

        # fifth, if requested, search the whole recipe repo hierarchy
        if self.to_bool(self.env.get("find_assets_in_parent_repos")):
            self.output(
                f"Looking for {filename} in parent repos (find_assets_in_parent_repos)",
                verbose_level=3,
            )
            for repo_path in self._get_repo_search_order(recipe_dir_path):
                self.output(f"Looking for {filename} in {repo_path}", verbose_level=3)
                matches = sorted(repo_path.rglob(filename))
                if matches:
                    matched_filepath = str(matches[0])
                    self.output(f"File found at: {matched_filepath}")
                    return matched_filepath
        raise ProcessorError(f"File '{filename}' not found")

    def _get_repo_search_order(self, recipe_dir_path):
        """Return recipe search dirs (repos) ordered nearest first: the repo
        containing the recipe, then the repo of each parent recipe in chain order
        (child to grandparent). Deeper repos win ties. Remaining search dirs follow."""
        search_dirs = [
            Path(os.path.expanduser(d))
            for d in (self.env.get("RECIPE_SEARCH_DIRS") or [])
        ]
        anchors = [recipe_dir_path] + [
            Path(os.path.expanduser(os.path.dirname(p)))
            for p in (self.env.get("PARENT_RECIPES") or [])
        ]
        ordered = []
        for anchor in anchors:
            containing = [
                d for d in search_dirs if d == anchor or d in anchor.parents
            ]
            # deepest (nearest) repo first
            for d in sorted(containing, key=lambda p: len(p.parts), reverse=True):
                if d not in ordered:
                    ordered.append(d)
        for d in search_dirs:
            if d not in ordered:
                ordered.append(d)
        return ordered

    def paginated_get(
        self,
        api_type,
        url,
        token,
        object_type,
        namekey,
        domain,
        sections=None,
    ):
        """get a list of all objects of a particular type, handling pagination if needed.
        For JPAPI endpoints only, as Classic API endpoints do not paginate.

        If `sections` (a list of section names) is supplied, each is appended as a
        repeated `&section=` query parameter. This applies to the inventory list
        object types (`computer_inventory`, `mobile_device_detail`) which return
        full records grouped into sections such as EXTENSION_ATTRIBUTES. When
        sections are requested the `sort` parameter is omitted, because those
        endpoints do not accept the default name key as a sort field."""

        section_qs = ""
        if sections:
            section_qs = "".join(f"&section={s}" for s in sections)

        url_filter = f"?page=0&page-size=1{section_qs}"
        r = self.curl(
            api_type=api_type, request="GET", url=f"{url}{url_filter}", token=token
        )
        self.output(f"Output:\n{r.output}", verbose_level=4)
        # check if there is a totalCount value in the output
        try:
            total_objects = int(r.output["totalCount"])
            self.output(f"Total objects: {total_objects}", verbose_level=2)
            # if total count is 0, return empty list
            if total_objects == 0:
                return []
            # now get all objects in a loop, paginating per 100 objects
            object_list = []

            for page in range(0, (total_objects + 99) // 100):
                if section_qs:
                    url_filter = f"?page={page}&page-size=100{section_qs}"
                else:
                    url_filter = (
                        f"?page={page}&page-size=100&sort={namekey}&sort-order=asc"
                    )
                self.output(f"Getting page {page} of objects", verbose_level=2)
                if page > 0:
                    time.sleep(0.5)  # be nice to the server
                r = self.curl(
                    api_type=api_type,
                    request="GET",
                    url=f"{url}{url_filter}",
                    token=token,
                )
                if r.status_code != 200:
                    raise ProcessorError(
                        f"ERROR: Unable to get list of {object_type} from {domain}"
                    )
                self.output(f"Output:\n{r.output}", verbose_level=4)
                # parse the output to get the list of objects
                if object_type == "managed_software_updates_available_updates":
                    object_list.extend(r.output["availableUpdates"])
                elif object_type == "managed_software_updates_plans_events":
                    object_list.extend(r.output["events"])
                else:
                    object_list.extend(r.output["results"])
                # any null values in the output should be converted to empty strings
                # this is to avoid problems outputting to XML later
                for obj in object_list:
                    for key, value in obj.items():
                        if value is None:
                            obj[key] = ""
        except (KeyError, TypeError):
            # if not, we're not dealing with a paginated endpoint, so just return the
            # results list
            object_list = r.output

        return object_list

    def get_all_api_objects(
        self,
        domain,
        object_type,
        platform_level_id="",
        uuid="",
        token="",
        namekey="",
        sections=None,
    ):
        """get a list of all objects of a particular type.

        `sections`, when supplied, is passed through to `paginated_get` to request
        specific inventory record sections (e.g. EXTENSION_ATTRIBUTES) for the
        inventory list object types."""

        # Resolve the correct name key for this object type if not provided
        if not namekey:
            namekey = self.get_namekey(object_type)

        # Get all objects from Jamf Pro as JSON object
        self.output(
            f"Getting all {self.api_endpoints(object_type, platform_level_id=platform_level_id)} from {domain}"
        )

        # find the number of objects to get so that we can paginate properly
        # get api type
        api_type = self.api_type(object_type)
        if api_type == "classic":
            # Classic API: no pagination, just get all objects at once
            url = f"{domain}/{self.api_endpoints(object_type, uuid=uuid, platform_level_id=platform_level_id)}"
            r = self.curl(api_type=api_type, request="GET", url=url, token=token)
            if r.status_code != 200:
                raise ProcessorError(
                    f"ERROR: Unable to get list of {object_type} from {domain}"
                )
            self.output(f"Output:\n{r.output}", verbose_level=4)
            object_list = r.output[self.object_list_types(object_type)]
        elif api_type == "jpapi" or api_type == "platform":
            # Jamf Pro API: use pagination
            # url_filter = "?page=0&page-size=1"
            url = f"{domain}/{self.api_endpoints(object_type, uuid=uuid, platform_level_id=platform_level_id)}"
            object_list = self.paginated_get(
                api_type,
                url,
                token,
                object_type,
                namekey,
                domain,
                sections=sections,
            )
        else:
            raise ProcessorError(f"ERROR: Unknown API type {api_type}")

        # ensure the list is sorted by namekey if possible
        try:
            object_list = sorted(object_list, key=lambda x: x.get(namekey, "").lower())
        except (KeyError, TypeError, AttributeError):
            # if not, just leave the list as is
            pass
        self.output(f"List of objects:\n{object_list}", verbose_level=3)

        return object_list

    def get_settings_object(
        self, jamf_url, object_type, token="", platform_level_id=""
    ):
        """get the content of a settings-style endpoint"""
        # Get results from Jamf Pro as JSON object
        self.output(
            f"Getting {self.api_endpoints(object_type, platform_level_id=platform_level_id)} from {jamf_url}"
        )

        # get api type
        api_type = self.api_type(object_type)

        # check for existing
        url = f"{jamf_url}/{self.api_endpoints(object_type, platform_level_id=platform_level_id)}"

        # for Classic API
        if api_type == "classic":
            r = self.curl(
                api_type=api_type,
                request="GET",
                url=url,
                token=token,
                accept_header="xml",
            )
            # Parse response as xml
            try:
                object_xml = ET.fromstring(r.output)
            except ET.ParseError as xml_error:
                raise ProcessorError from xml_error
            else:
                ET.indent(object_xml)
                object_content = ET.tostring(object_xml, encoding="UTF-8").decode(
                    "UTF-8"
                )
            self.output(
                object_content,
                verbose_level=4,
            )

        # for Jamf Pro API
        else:
            r = self.curl(
                api_type=api_type,
                request="GET",
                url=url,
                token=token,
                accept_header="json",
            )
            object_content = r.output
            self.output(
                object_content,
                verbose_level=4,
            )

        return object_content

    def get_api_object_contents_from_id(
        self,
        jamf_url,
        object_type,
        object_id,
        object_path="",
        token="",
        platform_level_id="",
    ):
        """get the full contents or the value of an item in a Classic or Jamf Pro API object"""

        # get api type
        api_type = self.api_type(object_type)

        # define the relationship between the object types and their URL
        if api_type == "classic":
            # do XML stuff
            if object_type == "account_user":
                url = f"{jamf_url}/{self.api_endpoints(object_type, platform_level_id=platform_level_id)}/userid/{object_id}"
            elif object_type == "account_group":
                url = f"{jamf_url}/{self.api_endpoints(object_type, platform_level_id=platform_level_id)}/groupid/{object_id}"
            else:
                # for all other Classic API objects, we use the ID
                url = f"{jamf_url}/{self.api_endpoints(object_type, platform_level_id=platform_level_id)}/id/{object_id}"
            r = self.curl(
                api_type=api_type,
                request="GET",
                url=url,
                token=token,
                accept_header="xml",
            )
            if r.status_code == 200:
                # Parse response as xml
                try:
                    object_xml = ET.fromstring(r.output)
                except ET.ParseError as xml_error:
                    raise ProcessorError from xml_error
                if object_path:
                    object_content = object_xml.find(object_path)
                else:
                    ET.indent(object_xml)
                    object_content = ET.tostring(object_xml, encoding="UTF-8").decode(
                        "UTF-8"
                    )
                return object_content
        else:
            # do JSON stuff
            url = f"{jamf_url}/{self.api_endpoints(object_type, platform_level_id=platform_level_id)}/{object_id}"
            r = self.curl(
                api_type=api_type,
                request="GET",
                url=url,
                token=token,
                accept_header="json",
            )
            if r.status_code == 200:
                # Parse response as json
                if isinstance(r.output, dict):
                    object_content = r.output
                else:
                    object_content = json.loads(r.output)
                self.output(
                    object_content,
                    verbose_level=4,
                )
                return object_content

    def get_api_object_value_from_id(
        self, domain, object_type, object_id, object_path, token, platform_level_id=""
    ):
        """get the value of an item in a Classic, Jamf Pro, or Platform API object"""
        # define the relationship between the object types and their URL
        # we could make this shorter with some regex but I think this way is clearer

        # get api type
        api_type = self.api_type(object_type)

        # if we find an object ID or it's an endpoint without IDs, we PUT or PATCH
        # if we're creating a new object, we POST
        value = ""
        if api_type == "classic":
            # do XML stuff
            url = f"{domain}/{self.api_endpoints(object_type, platform_level_id=platform_level_id)}/id/{object_id}"
            r = self.curl(api_type=api_type, request="GET", url=url, token=token)
            if r.status_code == 200:
                # Handle both pre-parsed JSON (dict) and raw JSON string responses
                if isinstance(r.output, dict):
                    object_content = r.output
                else:
                    object_content = json.loads(r.output)
                self.output(object_content, verbose_level=4)

                # convert an xpath to json
                xpath_list = object_path.split("/")
                value = object_content[object_type]

                for _, xpath in enumerate(xpath_list):
                    if xpath:
                        try:
                            value = value[xpath]
                            self.output(value, verbose_level=3)
                        except KeyError:
                            value = ""
                            break
            else:
                raise ProcessorError(
                    f"ERROR: {object_type} of ID {object_id} not found."
                )
        elif api_type == "jpapi" or api_type == "platform":
            url = f"{domain}/{self.api_endpoints(object_type, platform_level_id=platform_level_id)}/{object_id}"
            r = self.curl(api_type=api_type, request="GET", url=url, token=token)
            if r.status_code == 200:
                object_content = r.output
                self.output(object_content, verbose_level=4)

                # convert an xpath to json
                xpath_list = object_path.split("/")
                value = object_content

                for _, xpath in enumerate(xpath_list):
                    if xpath:
                        try:
                            value = value[xpath]
                            self.output(value, verbose_level=3)
                        except KeyError:
                            value = ""
                            break

            else:
                raise ProcessorError(
                    f"ERROR: {object_type} of ID {object_id} not found."
                )
        if value:
            self.output(f"Value of '{object_path}': {value}", verbose_level=2)
        return value

    def get_packages_in_policies(self, api_url, token, platform_level_id=""):
        """get a list of all packages in all policies"""

        # get all policies
        policies = self.get_all_api_objects(
            api_url,
            "policy",
            token=token,
            platform_level_id=platform_level_id,
        )

        # get all package objects from policies and add to a list
        if policies:
            # define a new list
            packages_in_policies = []
            self.output(
                (
                    "Please wait while we gather a list of all packages in all policies "
                    f"(total {len(policies)})..."
                ),
                verbose_level=1,
            )
            for policy in policies:
                generic_info = self.get_api_object_value_from_id(
                    api_url,
                    object_type="policy",
                    object_id=policy["id"],
                    object_path="",
                    token=token,
                    platform_level_id=platform_level_id,
                )
                # a policy with no package_configuration (or an unexpected shape)
                # simply has no packages assigned
                try:
                    pkgs = generic_info["package_configuration"]["packages"]
                except (IndexError, KeyError, TypeError):
                    pkgs = []
                for x in pkgs:
                    # skip a single malformed package entry without dropping the
                    # well-formed entries alongside it in the same policy
                    try:
                        pkg = x["name"]
                    except (IndexError, KeyError, TypeError):
                        self.output(
                            f"WARNING: skipping malformed package entry in policy {policy['id']}",
                            verbose_level=2,
                        )
                        continue
                    if pkg not in packages_in_policies:
                        packages_in_policies.append(pkg)
            return packages_in_policies

    def get_packages_in_patch_titles(
        self, api_url, token, platform_level_id="", fail_on_error=False
    ):
        """get a list of all packages in all patch software titles"""

        # get all patch software titles
        try:
            titles = self.get_all_api_objects(
                api_url,
                "patch_software_title",
                token=token,
                platform_level_id=platform_level_id,
            )
        except ProcessorError:
            if fail_on_error:
                raise
            self.output(
                "Unable to get patch software titles - assuming none exist",
                verbose_level=1,
            )
            return None

        # get all package objects from patch titles and add to a list
        if titles:
            # define a new list
            packages_in_titles = []
            self.output(
                (
                    "Please wait while we gather a list of all packages in all patch titles "
                    f"(total {len(titles)})..."
                ),
                verbose_level=1,
            )
            for title in titles:
                versions = self.get_api_object_value_from_id(
                    api_url,
                    object_type="patch_software_title",
                    object_id=title["id"],
                    object_path="versions",
                    token=token,
                    platform_level_id=platform_level_id,
                )
                try:
                    if len(versions) > 0:
                        for i in range(  # pylint: disable=consider-using-enumerate
                            len(versions)
                        ):
                            try:
                                pkg = versions[i]["package"]["name"]
                                if pkg:
                                    if pkg != "None" and pkg not in packages_in_titles:
                                        packages_in_titles.append(pkg)
                            except (IndexError, KeyError, TypeError):
                                pass
                # a title with no versions list (None or an unexpected shape)
                # contributes no packages; skip it rather than aborting
                except (IndexError, KeyError, TypeError):
                    pass
            return packages_in_titles

    def get_packages_in_prestages(self, api_url, token, platform_level_id=""):
        """get a list of all packages in all PreStage Enrollments"""

        # get all prestages
        prestages = self.get_all_api_objects(
            api_url,
            "computer_prestage",
            token=token,
            platform_level_id=platform_level_id,
        )

        # get all package objects from prestages and add to a list
        if prestages:
            packages_in_prestages = []
            self.output(
                (
                    "Please wait while we gather a list of all packages in all "
                    f"PreStage Enrollments (total {len(prestages)})..."
                ),
                verbose_level=1,
            )
            for _, prestage in enumerate(prestages):
                # a PreStage with no customPackageIds (missing key or null)
                # has no packages assigned
                pkg_ids = prestage.get("customPackageIds") or []
                if len(pkg_ids) > 0:
                    for pkg_id in pkg_ids:
                        pkg = self.get_api_object_value_from_id(
                            api_url,
                            object_type="package",
                            object_id=pkg_id,
                            object_path="name",
                            token=token,
                            platform_level_id=platform_level_id,
                        )
                        if pkg:
                            if pkg not in packages_in_prestages:
                                packages_in_prestages.append(pkg)
            return packages_in_prestages

    def delete_object(
        self, jamf_url, object_type, object_id, token, platform_level_id="", max_tries=5
    ):
        """Delete API object"""

        # get api type
        api_type = self.api_type(object_type)

        self.output(f"Deleting {object_type}...")

        if api_type == "classic":
            # do XML stuff
            if object_type == "account_user":
                url = f"{jamf_url}/{self.api_endpoints(object_type, platform_level_id=platform_level_id)}/userid/{object_id}"
            elif object_type == "account_group":
                url = f"{jamf_url}/{self.api_endpoints(object_type, platform_level_id=platform_level_id)}/groupid/{object_id}"
            else:
                url = f"{jamf_url}/{self.api_endpoints(object_type, platform_level_id=platform_level_id)}/id/{object_id}"
        elif object_type == "cloud_distribution_point":
            # cloud_distribution_point endpoint doesn't use IDs in the URL
            url = f"{jamf_url}/{self.api_endpoints(object_type, platform_level_id=platform_level_id)}"
        else:
            url = f"{jamf_url}/{self.api_endpoints(object_type, platform_level_id=platform_level_id)}/{object_id}"

        count = 0
        while True:
            count += 1
            self.output(f"{object_type} delete attempt {count}", verbose_level=2)
            r = self.curl(api_type=api_type, request="DELETE", url=url, token=token)

            # check HTTP response
            if self.status_check(r, object_type, object_id, "DELETE") == "break":
                break
            if count >= max_tries:
                self.output(
                    f"WARNING: {object_type} deletion did not succeed after {max_tries} attempts"
                )
                self.output(f"\nHTTP POST Response Code: {r.status_code}")
                raise ProcessorError(f"ERROR: {object_type} deletion failed ")
            sleep(10)
        return r.status_code

    def pretty_print_xml(self, xml):
        """prettifies XML"""
        proc = subprocess.Popen(
            ["xmllint", "--format", "/dev/stdin"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
        )
        output, _ = proc.communicate(xml)
        return output

    def get_existing_scope(
        self, jamf_url, object_type, object_id, token, platform_level_id=""
    ):
        """return the existing scope"""
        existing_scope_xml = self.get_api_object_contents_from_id(
            jamf_url,
            object_type,
            object_id,
            "scope",
            token,
            platform_level_id=platform_level_id,
        )
        self.output("Existing scope:", verbose_level=2)
        self.output(existing_scope_xml, verbose_level=2)
        return existing_scope_xml

    def replace_scope(self, template_contents, existing_scope):
        """replace scope with scope from existing item"""
        self.output("Updating the scope in the template", verbose_level=2)

        # Parse response as xml
        try:
            template_contents_xml = ET.fromstring(template_contents)
        except ET.ParseError as xml_error:
            raise ProcessorError from xml_error

        scope_element = template_contents_xml.find("scope")
        if scope_element is not None:
            template_contents_xml.remove(scope_element)
        # Inject scope element into version element
        template_contents_xml.append(existing_scope)
        # write back to xml
        template_contents = ET.tostring(
            template_contents_xml, encoding="UTF-8", method="xml"
        )
        # convert to string
        template_contents = template_contents.decode("UTF-8")
        # Print new scope element for debugging
        self.output(template_contents, verbose_level=2)
        return template_contents

    def mount_smb(self, mount_share, mount_user, mount_pass):
        """Mount distribution point."""
        mount_cmd = [
            "/usr/bin/osascript",
            "-e",
            (
                f'mount volume "{mount_share}" as user name "{mount_user}" '
                f'with password "{mount_pass}"'
            ),
        ]
        self.output(
            f"Mount command: {' '.join(mount_cmd)}",
            verbose_level=4,
        )

        r = subprocess.check_output(mount_cmd)
        self.output(
            r.decode("ascii"),
            # r,
            verbose_level=4,
        )

    def umount_smb(self, mount_share):
        """Unmount distribution point."""
        path = f"/Volumes{urlparse(mount_share).path}"
        cmd = ["/usr/sbin/diskutil", "unmount", path]
        try:
            r = subprocess.check_output(cmd)
            self.output(
                r.decode("ascii"),
                verbose_level=2,
            )
        except subprocess.CalledProcessError:
            self.output("WARNING! Unmount failed.")

    def remove_elements_from_xml(self, object_xml, element):
        """removes all instances of an object from XML"""
        for parent in object_xml.findall(f".//{element}/.."):
            for elem in parent.findall(element):
                parent.remove(elem)

    def substitute_elements_in_xml(self, object_xml, element, replacement_value):
        """substitutes all instances of an object from XML with a provided replacement value"""
        for parent in object_xml.findall(f".//{element}/.."):
            for elem in parent.findall(element):
                elem.text = replacement_value

    def replace_element(self, object_type, existing_object, element_path, new_value):
        """Replaces a specific element from XML using a path such as 'general/id'."""

        # get api type
        api_type = self.api_type(object_type)

        # Split the path into parts
        keys = element_path.split("/")
        if api_type == "classic":
            # do XML stuff
            try:
                # load object
                parsed_xml = ""
                object_xml = ET.fromstring(existing_object)
                parent = object_xml
                found = None

                # Traverse the XML tree to find the parent of the target element
                for key in keys:
                    found = parent.find(key)
                    if found is not None:
                        parent = found
                    else:
                        self.output(
                            f"Path '{element_path}' not found in template.",
                            verbose_level=3,
                        )

                # Find and replace the target element
                if found is not None:
                    parent.text = new_value

                    self.output(
                        f"Successfully replaced '{element_path}' with '{new_value}'.",
                        verbose_level=2,
                    )
                parsed_xml = ET.tostring(object_xml, encoding="UTF-8")
            except ET.ParseError as xml_error:
                raise ProcessorError("Could not extract XML") from xml_error
            return parsed_xml.decode("UTF-8")

        # do json stuff
        if not isinstance(existing_object, dict):
            existing_object = json.loads(existing_object)
        parent = existing_object

        # Traverse the JSON structure to find the target element
        for key in keys[:-1]:
            if key in parent and isinstance(parent[key], dict):
                parent = parent[key]
            else:
                raise KeyError(f"Path '{element_path}' not found.")

        # Replace the element's value with the new value
        last_key = keys[-1]
        if last_key in parent:
            parent[last_key] = new_value
        else:
            raise KeyError(f"Key '{last_key}' not found in path '{element_path}'.")
        self.output(
            f"Successfully replaced '{element_path}' with '{new_value}'.",
            verbose_level=2,
        )
        return json.dumps(existing_object, indent=4)

    def parse_downloaded_api_object(
        self,
        existing_object,
        object_type,
        elements_to_remove=None,
        elements_to_retain=None,
    ):
        """Removes or replaces instance-specific items such as ID and computer objects"""

        # get api type
        api_type = self.api_type(object_type)

        # first determine if this object is using Classic API or Jamf Pro
        if api_type == "classic":
            # do XML stuff
            # Parse response as xml
            parsed_xml = ""
            object_xml = ET.fromstring(existing_object)
            try:
                if elements_to_retain:
                    # Only remove top-level elements not in elements_to_retain
                    # This preserves all sub-elements of retained elements
                    elements_to_remove_from_root = []
                    for child in object_xml:
                        if child.tag not in elements_to_retain:
                            elements_to_remove_from_root.append(child)
                    for elem in elements_to_remove_from_root:
                        self.output(f"Deleting element {elem.tag}...", verbose_level=2)
                        object_xml.remove(elem)
                if elements_to_remove:
                    for elem in elements_to_remove:
                        self.output(f"Deleting element {elem}...", verbose_level=2)
                        self.remove_elements_from_xml(object_xml, elem)

                # for profiles ensure that they are redeployed to all
                self.substitute_elements_in_xml(object_xml, "redeploy_on_update", "All")

                parsed_xml = ET.tostring(object_xml, encoding="UTF-8")
            except ET.ParseError as xml_error:
                raise ProcessorError("Could not extract XML") from xml_error
            return parsed_xml.decode("UTF-8")

        # do json stuff
        if existing_object:
            if not isinstance(existing_object, dict):
                existing_object = json.loads(existing_object)

            if elements_to_retain:
                # Only remove top-level elements not in elements_to_retain
                # This preserves all sub-elements of retained elements
                elements_to_remove_from_root = []
                for key in existing_object.keys():
                    if key not in elements_to_retain:
                        elements_to_remove_from_root.append(key)
                for elem in elements_to_remove_from_root:
                    self.output(f"Deleting element {elem}...", verbose_level=2)
                    existing_object.pop(elem)
            if elements_to_remove:
                for elem in elements_to_remove:
                    for value in existing_object.values():
                        value_check = value
                        if isinstance(value_check, abc.Mapping):
                            if elem in value:
                                value.pop(elem)
            return json.dumps(existing_object, indent=4)
        return ""

    def substitute_existing_version_locks(
        self,
        jamf_url,
        object_type,
        object_id,
        object_template,
        token,
        platform_level_id="",
    ):
        """replace the existing version lock to ensure we don't change it"""
        # first grab the payload from the json object
        existing_object = self.get_api_object_contents_from_id(
            jamf_url,
            object_type,
            object_id,
            "",
            token=token,
            platform_level_id=platform_level_id,
        )

        # import template from file and replace any keys in the template
        if os.path.exists(object_template):
            with open(object_template, "r", encoding="utf-8") as file:
                template_contents = json.load(file)
        else:
            raise ProcessorError("Template does not exist!")

        if not isinstance(existing_object, dict):
            raise ProcessorError(
                f"Could not retrieve existing object for ID {object_id} "
                f"(type {object_type}) — cannot substitute version locks"
            )

        self.output(f"Existing Object: {existing_object}", verbose_level=3)  # TEMP
        # now extract the main version lock from the existing object
        template_contents["versionLock"] = existing_object["versionLock"]
        self.output(
            f"Top level version lock: {existing_object['versionLock']}", verbose_level=2
        )
        template_contents["locationInformation"]["versionLock"] = existing_object[
            "locationInformation"
        ]["versionLock"]
        self.output(
            (
                "locationInformation version lock: "
                f"{existing_object['locationInformation']['versionLock']}"
            ),
            verbose_level=3,
        )
        template_contents["purchasingInformation"]["versionLock"] = existing_object[
            "purchasingInformation"
        ]["versionLock"]
        self.output(
            (
                "purchasingInformation version lock: "
                f"{existing_object['purchasingInformation']['versionLock']}"
            ),
            verbose_level=3,
        )
        template_contents["accountSettings"]["versionLock"] = existing_object[
            "accountSettings"
        ]["versionLock"]
        self.output(
            (
                "accountSettings version lock: "
                f"{existing_object['accountSettings']['versionLock']}"
            ),
            verbose_level=3,
        )

        self.output(f"Prestage: {template_contents}", verbose_level=3)  # TEMP

        with open(object_template, "w", encoding="utf-8") as file:
            json.dump(template_contents, file)

    def prepare_template(
        self,
        jamf_url,
        object_type,
        object_template,
        object_name=None,
        xml_escape=False,
        elements_to_remove=None,
        element_to_replace=None,
        replacement_value=None,
        namekey_path=None,
    ):
        """prepare the object contents"""
        # import template from file and replace any keys in the template
        if os.path.exists(object_template):
            with open(object_template, "r", encoding="utf-8") as file:
                template_contents = file.read()
        else:
            raise ProcessorError("Template does not exist!")

        # parse the template except for settings-style objects
        if "_settings" not in object_type:
            template_contents = self.parse_downloaded_api_object(
                template_contents, object_type, elements_to_remove
            )

        # substitute user-assignable keys
        if object_name:
            object_name = self.substitute_assignable_keys(object_name)

            # also update the name key to match the given name
            if namekey_path:
                template_contents = self.replace_element(
                    object_type, template_contents, namekey_path, object_name
                )
        template_contents = self.substitute_assignable_keys(
            template_contents, xml_escape
        )

        # replace specific element in the template
        if element_to_replace and replacement_value:
            template_contents = self.replace_element(
                object_type,
                template_contents,
                element_to_replace,
                replacement_value,
            )

        self.output("object data:", verbose_level=2)
        self.output(template_contents, verbose_level=2)

        # write the template to temp file
        template_file = self.write_temp_file(jamf_url, template_contents)
        return object_name, template_file

    def remove_non_printable(self, text):
        """Remove non-printable characters.
        This is required when obtaining a password from the keychain
        """
        pattern = r"[\x00-\x1F\x7F-\x9F]"
        return re.sub(pattern, "", text)

    def is_valid_uuid(self, uuid_to_test):
        """Check if a string is a version 4 UUID"""
        try:
            UUID(str(uuid_to_test))
            self.output(f"{uuid_to_test} is a Client ID", verbose_level=3)
            return True
        except ValueError:
            self.output(f"{uuid_to_test} is an account name", verbose_level=3)
            return False

    def keychain_get_creds(self, service, jamf_user="", client_id=""):
        """Get an account name and password from the keychain.

        Note: this is not used for the Platform API, which authenticates
        exclusively via jamf-cli profiles.

        Args:
            service: The service name (the Jamf Pro URL in this case)
            jamf_user: optional user if needed to specify between multiple
                keychain entries of the same server
            client_id: optional API Client ID if needed to specify between multiple
                keychain entries of the same server

        Returns:
            The account name and password, or `None` for both if not found.

        """
        service_basename = service.removeprefix("https://").removesuffix("/")
        acct = None
        passw = None
        label = ""

        if client_id:
            label = f"{service_basename} ({client_id})"
        elif jamf_user:
            label = f"{service_basename} ({jamf_user})"

        if client_id:
            acct = client_id
            self.output(f"Client ID provided: {client_id}", verbose_level=3)
        elif jamf_user:
            acct = jamf_user
            self.output(f"Account name provided: {jamf_user}", verbose_level=3)
        else:
            acct = None
            self.output("Account name or Client ID not provided", verbose_level=2)

        if acct:
            self.output(
                f"Looking for service '{service}' with account '{acct}' in keychain "
                f"where the label matches '{label}'",
                verbose_level=2,
            )
            try:
                result = subprocess.run(
                    [
                        "/usr/bin/security",
                        "find-internet-password",
                        "-s",
                        service,
                        "-a",
                        acct,
                        "-l",
                        f"{label}",
                        "-w",
                        "-g",
                    ],
                    text=True,
                    check=True,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                )
                self.output(result.stdout, verbose_level=4)
                passw = self.remove_non_printable(result.stdout)
            except (subprocess.CalledProcessError, FileNotFoundError):
                pass
        else:
            self.output(
                f"Looking for service '{service}' in keychain "
                f"where the label matches '{service_basename} (*)'",
                verbose_level=2,
            )

            # first we must dump the keychain into a variable so that we may process it
            try:
                result = subprocess.run(
                    [
                        "/usr/bin/security",
                        "dump-keychain",
                        "login.keychain-db",
                    ],
                    capture_output=True,
                    text=True,
                    check=True,
                )
                self.output(result.stdout, verbose_level=4)

                # if result is not empty, parse the keychain dump to find entries matching this instance
                # Split on 'keychain:' to separate entries, then process each entry
                matching_labels = []
                if result.stdout:

                    # Split the keychain dump into individual entries using 'keychain:' as separator
                    entries = result.stdout.split("keychain:")

                    for entry in entries:
                        # Check if this entry contains our target service
                        if f'"srvr"<blob>="{service}"' in entry:
                            # Look for the 0x00000007 line which contains the label
                            lines = entry.split("\n")
                            for line in lines:
                                if "0x00000007" in line and "=" in line:
                                    # Extract the value between quotes
                                    match = re.search(r'"([^"]*)"', line)
                                    if match:
                                        label = match.group(1)
                                        # Check if the label matches the expected pattern
                                        pattern = f"{service_basename} ("
                                        if label.startswith(pattern) and label.endswith(
                                            ")"
                                        ):
                                            matching_labels.append(label)
                                            self.output(
                                                f"Found keychain entry with label: {label}",
                                                verbose_level=2,
                                            )

                    self.output(
                        f"Found {len(matching_labels)} keychain entries for {service_basename}",
                        verbose_level=2,
                    )

                    # For now, if we found any matching entries, use the first one to extract account
                    if matching_labels:
                        # Extract account name from the first matching label
                        first_label = matching_labels[0]
                        # Extract the account name between parentheses
                        account_match = re.search(
                            rf"{re.escape(service_basename)} \(([^)]+)\)", first_label
                        )
                        if account_match:
                            acct = account_match.group(1)
                            self.output(
                                f"Using account '{acct}' from keychain label",
                                verbose_level=2,
                            )

                            # Now try to get the password using the extracted account
                            try:
                                result = subprocess.run(
                                    [
                                        "/usr/bin/security",
                                        "find-internet-password",
                                        "-s",
                                        service,
                                        "-a",
                                        acct,
                                        "-l",
                                        first_label,
                                        "-w",
                                        "-g",
                                    ],
                                    text=True,
                                    check=True,
                                    stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT,
                                )
                                # self.output(result.stdout, verbose_level=3) # this shows the password
                                passw = self.remove_non_printable(result.stdout)
                            except (subprocess.CalledProcessError, FileNotFoundError):
                                pass

            except (subprocess.CalledProcessError, FileNotFoundError):
                pass

        return acct, passw

    def _extract_adam_id(self, store_url):
        """Return the adamId component from an App Store URL."""
        if not store_url:
            return None
        match = re.search(r"id(\d+)", store_url)
        if match:
            return match.group(1)
        cleaned_value = store_url.strip()
        return cleaned_value or None

    def _prioritize_vpp_locations(self, locations, preferred_location):
        """Return the locations list with preferred location matches first."""
        if not preferred_location:
            return locations
        preferred_lower = preferred_location.lower()
        for index, location in enumerate(locations):
            location_name = location.get("locationName") or location.get("name", "")
            if preferred_lower in location_name.lower():
                return [location] + locations[:index] + locations[index + 1 :]
        return locations

    def _get_volume_purchasing_locations(self, api_url, token, platform_level_id=""):
        """Retrieve all Volume Purchasing Locations from Jamf Pro."""
        object_type = "volume_purchasing_location"
        endpoint = self.api_endpoints(object_type, platform_level_id=platform_level_id)
        url = f"{api_url}/{endpoint}"

        object_list = self.paginated_get(
            api_type="jpapi",
            url=url,
            token=token,
            object_type=object_type,
            namekey="name",
            domain=api_url,
        )
        if object_list is None:
            self.output("Unable to retrieve VPP locations", verbose_level=2)
            return []

        locations = object_list
        for obj in locations:
            location_name = obj.get("locationName") or obj.get("name")
            self.output(
                f"VPP Location ID: {obj.get('id')} NAME: {location_name}",
                verbose_level=3,
            )
        return locations

    def _location_contains_app_content(
        self, api_url, token, location_id, target_adam_id, platform_level_id=""
    ):
        """Return True if the supplied location contains content for the adam ID."""
        if not location_id or not target_adam_id:
            return False
        object_type = "volume_purchasing_location"
        endpoint = self.api_endpoints(object_type, platform_level_id=platform_level_id)
        url = f"{api_url}/{endpoint}/{location_id}/content"

        object_list = self.paginated_get(
            api_type="jpapi",
            url=url,
            token=token,
            object_type=object_type,
            namekey="name",
            domain=api_url,
        )

        for content_item in object_list:
            adam_id = str(content_item.get("adamId") or "").strip()
            if not adam_id:
                continue
            if (
                adam_id == target_adam_id
                or adam_id in target_adam_id
                or target_adam_id in adam_id
            ):
                self.output(
                    f"Matched adam ID {target_adam_id} in location {location_id}",
                    verbose_level=2,
                )
                return True
        return False

    def get_vpp_id(
        self,
        api_url,
        token,
        store_url=None,
        preferred_location=None,
        platform_level_id="",
    ):
        """Determine the Volume Purchasing Location ID that hosts the app's content."""
        locations = self._get_volume_purchasing_locations(
            api_url, token, platform_level_id=platform_level_id
        )
        if not locations:
            return None
        ordered_locations = self._prioritize_vpp_locations(
            locations, preferred_location
        )
        target_adam_id = self._extract_adam_id(store_url)
        if not target_adam_id:
            self.output(
                "Unable to determine adam ID from App Store URL; skipping VPP match",
                verbose_level=2,
            )
            return None
        for location in ordered_locations:
            location_id = location.get("id")
            location_name = location.get("name")
            self.output(
                f"Checking VPP location '{location_name}' (ID {location_id}) for adam ID {target_adam_id}",
                verbose_level=3,
            )
            if self._location_contains_app_content(
                api_url,
                token,
                location_id,
                target_adam_id,
                platform_level_id=platform_level_id,
            ):
                return location_id
        self.output(
            f"No VPP location contains content for adam ID '{target_adam_id}'",
            verbose_level=2,
        )
        return None


if __name__ == "__main__":
    PROCESSOR = JamfUploaderBase()
    PROCESSOR.execute_shell()
