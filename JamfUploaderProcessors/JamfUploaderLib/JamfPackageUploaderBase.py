#!/usr/local/autopkg/python
# pylint: disable=invalid-name
# pylint: disable=too-many-lines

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
Requirements for uploading to the AWS S3 API endpoint:
- boto3

To resolve the dependencies, run: /usr/local/autopkg/python -m pip install boto3
"""

import hashlib
import json
import os.path
import shutil
import subprocess
import sys
from urllib.parse import quote

from shutil import copyfile
from time import sleep
from urllib.parse import urlparse

from autopkglib import ProcessorError, APLooseVersion  # pylint: disable=import-error

# to use a base module in AutoPkg we need to add this path to the sys.path.
# this violates flake8 E402 (PEP8 imports) but is unavoidable, so the following
# imports require noqa comments for E402
sys.path.insert(0, os.path.dirname(__file__))

from JamfUploaderBase import (  # pylint: disable=import-error, wrong-import-position
    JamfUploaderBase,
)


class JamfPackageUploaderBase(JamfUploaderBase):
    """Class for functions used to upload a package to Jamf"""

    # HTTP status of the most recent get_pkg_server_record request
    last_record_status = None

    # server package record hash fields, strongest first
    HASH_PREFERENCE = ("sha3512", "sha256", "md5")

    # seconds a package that is READY at the local file's size is given to show a hash before
    # it is accepted on size alone (Jamf Pro computes no hash for some large packages)
    SIZE_FALLBACK_GRACE = 20

    # hashes of a zero-byte file. The server can report these while it is still receiving
    # or processing an upload, so they mean "not computed yet" rather than a mismatch.
    EMPTY_FILE_HASHES = {
        "sha3512": hashlib.sha3_512(b"").hexdigest(),
        "sha256": hashlib.sha256(b"").hexdigest(),
        "md5": hashlib.md5(b"").hexdigest(),
    }

    def sha512sum(self, filename):
        """calculate the SHA512 hash of the package
        (see https://stackoverflow.com/a/44873382)"""
        h = hashlib.sha512()
        b = bytearray(128 * 1024)
        mv = memoryview(b)
        with open(filename, "rb", buffering=0) as f:
            for n in iter(lambda: f.readinto(mv), 0):
                h.update(mv[:n])
        return h.hexdigest()

    def sha3sum(self, pkg_path):
        """calculate the SHA-3 512 hash of the package"""
        h = hashlib.sha3_512()
        b = bytearray(128 * 1024)
        mv = memoryview(b)
        with open(pkg_path, "rb", buffering=0) as f:
            for n in iter(lambda: f.readinto(mv), 0):
                h.update(mv[:n])
        return h.hexdigest()

    def sha256sum(self, filename):
        """calculate the SHA256 hash of the package"""
        h = hashlib.sha256()
        b = bytearray(128 * 1024)
        mv = memoryview(b)
        with open(filename, "rb", buffering=0) as f:
            for n in iter(lambda: f.readinto(mv), 0):
                h.update(mv[:n])
        return h.hexdigest()

    def md5sum(self, filename):
        """calculate the MD5 hash of the package"""
        h = hashlib.md5()
        b = bytearray(128 * 1024)
        mv = memoryview(b)
        with open(filename, "rb", buffering=0) as f:
            for n in iter(lambda: f.readinto(mv), 0):
                h.update(mv[:n])
        return h.hexdigest()

    def zip_pkg_path(self, bundle_path, recipe_cache_dir):
        """Add files from path to a zip file handle.

        Args:
            path (str): Path to folder to zip.

        Returns:
            (str) name of resulting zip file.
        """

        zip_name = f"{bundle_path}.zip"

        if os.path.exists(zip_name):
            self.output("Package object is a bundle. Zipped archive already exists.")
            return zip_name

        # we need to create a zip that contains the package (not just the contents of the package)
        # to do this, me copy the package into it's own folder, and then zip that folder.
        self.output(
            f"Package object is a bundle. Converting to zip, will be placed at {recipe_cache_dir}"
        )
        pkg_basename = os.path.basename(bundle_path)
        # make a subdirectory
        pkg_dir = os.path.join(recipe_cache_dir, "temp", "pkg")
        os.makedirs(pkg_dir, mode=0o777)
        # copy the package into pkg_dir
        shutil.copytree(bundle_path, os.path.join(pkg_dir, pkg_basename))
        # now rename pkg_dir to the package name (I know, weird)
        temp_dir = os.path.join(recipe_cache_dir, "temp", pkg_basename)
        shutil.move(pkg_dir, temp_dir)
        # now make the zip archive
        zip_path = shutil.make_archive(
            temp_dir,
            "zip",
            temp_dir,
        )
        # move it to the recipe_cache_dir
        shutil.move(zip_path, zip_name)
        # clean up
        shutil.rmtree(os.path.join(recipe_cache_dir, "temp"))

        self.output(f"Zip file {zip_name} created.")
        return zip_name

    # ------------------------------------------------------------------------
    # Beginning of functions for uploading to Local Fileshare Distribution Points

    def check_local_pkg(self, mount_share, pkg_name):
        """Check local DP or mounted share for existing package"""
        dirname = f"/Volumes{urlparse(mount_share).path}"
        if os.path.isdir(dirname):
            existing_pkg_path = os.path.join(dirname, "Packages", pkg_name)
            if os.path.isfile(existing_pkg_path):
                self.output(f"Existing package found: {existing_pkg_path}")
                return existing_pkg_path
            else:
                self.output("No existing package found")
                self.output(
                    f"Expected path: {existing_pkg_path}",
                    verbose_level=2,
                )
                return None
        else:
            self.output(
                f"Expected path not found!: {dirname}",
                verbose_level=2,
            )
            return None

    def copy_pkg(self, mount_share, pkg_path, pkg_name):
        """Copy package from AutoPkg Cache to local or mounted Distribution Point"""
        if os.path.isfile(pkg_path):
            dirname = f"/Volumes{urlparse(mount_share).path}"
            destination_pkg_path = os.path.join(dirname, "Packages", pkg_name)
            self.output(f"Copying {pkg_name} to {destination_pkg_path}")
            copyfile(pkg_path, destination_pkg_path)
        if os.path.isfile(destination_pkg_path):
            self.output("Package copy successful")
        else:
            self.output("Package copy failed")

    # End of functions for upload to Local Fileshare Distribution Points
    # ------------------------------------------------------------------------
    # Beginning of functions for uploading to v1/packages endpoint

    def upload_pkg(
        self,
        api_url,
        pkg_path,
        pkg_name,
        pkg_id,
        sleep_time,
        token,
        max_tries,
        platform_level_id="",
        reauth=None,
    ):
        """Upload a package to a Cloud Distribution Point using the v1/packages endpoint

        reauth is an optional callable returning a fresh token. On a 401 it is called (forcing
        a new token) and the upload is retried with it, as a large upload can outlast the token.
        """

        # if pkg_name does not match the package name in pkg_path we copy the package locally first
        pkg_dirname = os.path.dirname(pkg_path)
        pkg_basename = os.path.basename(pkg_path)
        tmp_pkg_path = ""
        if pkg_basename != pkg_name:
            tmp_pkg_path = os.path.join(pkg_dirname, pkg_name)
            shutil.copyfile(pkg_path, tmp_pkg_path)
            self.output(
                (
                    f"Package name does not match path, so package copied from {pkg_path} to",
                    f"{tmp_pkg_path}",
                ),
                verbose_level=2,
            )
            pkg_path = tmp_pkg_path

        object_type = "package_v1"
        endpoint = self.api_endpoints(object_type, platform_level_id=platform_level_id)
        url = f"{api_url}/{endpoint}/{pkg_id}/upload"
        count = 0
        while True:
            count += 1
            self.output(
                f"Package upload attempt {count}",
                verbose_level=2,
            )

            request = "POST"
            r = self.curl(
                api_type="jpapi",
                request=request,
                url=url,
                token=token,
                data=pkg_path,
                endpoint_type="package_v1",
            )

            # an expired or rejected token needs replacing before the next attempt
            if r.status_code == 401 and reauth:
                self.output(
                    "Package upload returned 401 - obtaining a fresh token", verbose_level=1
                )
                token = reauth(force=True)

            # check HTTP response
            if self.status_check(r, "Package upload", pkg_name, request) == "break":
                break
            if count >= max_tries:
                self.output(
                    f"WARNING: Package upload did not succeed after {max_tries} attempts"
                )
                self.output(
                    f"HTTP POST Response Code: {r.status_code}",
                    verbose_level=1,
                )
                raise ProcessorError("ERROR: Package upload failed ")
            if int(sleep_time) > 10:
                sleep(int(sleep_time))
            else:
                sleep(10)

        self.output(f"HTTP response: {r.status_code}", verbose_level=1)

        # delete temp package
        if tmp_pkg_path:
            self.output(
                f"Removing temporary file {tmp_pkg_path}",
                verbose_level=2,
            )
            try:
                os.remove(tmp_pkg_path)
            except OSError:
                pass
        return r

    # End of function for uploading to v1/packages endpoint
    # ------------------------------------------------------------------------
    # Beginning of function for uploading to AWS CDP (not needed for 11.5+)

    def upload_to_aws_s3_bucket(self, pkg_path, pkg_name):
        """upload the package to an AWS CDP
        Note that this requires the installation of the aws-cli tools on your AutoPkg machine
        and you must set up the connection with 'aws configure'. Alternatively you can create
        the config file manually. See https://aws.amazon.com/cli/ for installation instructions.

        You must also specify the bucket name to the environment ('S3_BUCKET_NAME').
        """

        aws_cmd = [
            "/usr/local/bin/aws",
            "s3",
            "sync",
            os.path.dirname(pkg_path) + "/",
            "s3://" + self.env.get("S3_BUCKET_NAME") + "/",
            "--exclude",
            "*",
            "--include",
            pkg_name,
            "--output",
            "text",
        ]
        # now subprocess the aws cli
        try:
            aws_output = subprocess.check_output(aws_cmd)
        except subprocess.CalledProcessError as exc:
            raise ProcessorError(f"Error from aws: {exc}") from exc

        # if os.path.exists(output_file) and os.path.getsize(output_file) > 0:
        #     with open(output_file, "rb") as file:
        #         aws_output = file.read()

        self.output(
            "AWS response: " + aws_output.decode("ascii"),
            verbose_level=2,
        )

    # End of function for uploading to AWS CDP
    # ------------------------------------------------------------------------
    # Begin function on uploading pkg metadata

    def check_pkg(self, pkg_name, api_url, token, platform_level_id=""):
        """check if a package with the same name exists in the repo
        note that it is possible to have more than one with the same name
        which could mess things up"""

        object_type = "package_v1"
        filter_name = "packageName"
        object_id = self.get_api_object_id_from_name(
            api_url,
            object_type=object_type,
            object_name=pkg_name,
            token=token,
            filter_name=filter_name,
            platform_level_id=platform_level_id,
        )

        if object_id:
            return str(object_id)
        else:
            return "-1"

    def get_category_id(self, api_url, category_name, token="", platform_level_id=""):
        """Get the category ID from the name, or abort if ID not found"""
        # check for existing category
        self.output(f"Checking for '{category_name}' on {api_url}")
        object_id = self.get_api_object_id_from_name(
            api_url,
            object_type="category",
            object_name=category_name,
            token=token,
            platform_level_id=platform_level_id,
        )

        if object_id:
            self.output(f"Category '{category_name}' exists: ID {object_id}")
            return object_id
        else:
            self.output(f"Category '{category_name}' not found")
            raise ProcessorError("Supplied package category does not exist")

    def update_pkg_metadata(  # pylint: disable=too-many-arguments
        self,
        api_url,
        pkg_name,
        pkg_display_name,
        pkg_metadata,
        sleep_time,
        token,
        max_tries,
        pkg_id=0,
        platform_level_id="",
    ):
        """Update package metadata using v1/packages endpoint. Requires 11.5+"""

        # get category ID
        if pkg_metadata["category"]:
            category_id = self.get_category_id(
                api_url, pkg_metadata["category"], token, platform_level_id
            )
        else:
            category_id = "-1"

        # build the package record JSON — omit all hash/size fields; the server
        # computes them from the uploaded binary and they are read-only on PUT
        pkg_data = {
            "packageName": pkg_display_name,
            "fileName": pkg_name,
            "info": pkg_metadata["info"],
            "notes": pkg_metadata["notes"],
            "categoryId": category_id,
            "priority": pkg_metadata["priority"],
            "fillUserTemplate": 0,
            "uninstall": 0,
            "rebootRequired": pkg_metadata["reboot_required"],
            "osInstall": 0,
            "osRequirements": pkg_metadata["os_requirements"],
            "suppressUpdates": 0,
            "suppressFromDock": 0,
            "suppressEula": 0,
            "suppressRegistration": 0,
        }

        self.output(
            "Package metadata:",
            verbose_level=2,
        )
        self.output(
            pkg_data,
            verbose_level=2,
        )

        pkg_json = self.write_json_file(api_url, pkg_data)

        # if we find a pkg ID we put, if not, we post
        object_type = "package_v1"
        endpoint = self.api_endpoints(object_type, platform_level_id=platform_level_id)
        if int(pkg_id) > 0:
            url = f"{api_url}/{endpoint}/{pkg_id}"
        else:
            url = f"{api_url}/{endpoint}"

        count = 0
        while True:
            count += 1
            self.output(
                f"Package metadata upload attempt {count}",
                verbose_level=2,
            )
            request = "PUT" if pkg_id else "POST"
            r = self.curl(
                api_type="jpapi", request=request, url=url, token=token, data=pkg_json
            )
            # check HTTP response
            if self.status_check(r, "Package Metadata", pkg_name, request) == "break":
                break
            if count >= max_tries:
                self.output(
                    f"Package metadata upload did not succeed after {max_tries} attempts"
                )
                self.output(f"\nHTTP POST Response Code: {r.status_code}")
                raise ProcessorError("ERROR: Package metadata upload failed ")
            if int(sleep_time) > 10:
                sleep(int(sleep_time))
            else:
                sleep(10)
        if r.status_code == 201:
            obj = json.loads(json.dumps(r.output))
            self.output(
                obj,
                verbose_level=4,
            )

            try:
                object_id = obj["id"]
            except KeyError:
                object_id = "-1"
        else:
            object_id = "-1"
        return object_id

    # End functions for uploading pkg metadata
    # ------------------------------------------------------------------------
    # Begin function for recalulating inventory on Cloud Distribution Point (for pkg_api_mode)

    def recalculate_packages(self, api_url, token, platform_level_id="", pkg_name=""):
        """Send a request to recalulate the Cloud Distribution Point inventory"""
        # get the Cloud Distribution Point file list
        object_type = "cloud_distribution_point"
        endpoint = self.api_endpoints(object_type, platform_level_id=platform_level_id)
        url = f"{api_url}/{endpoint}/refresh-inventory"
        if pkg_name:
            self.output(
                f"Requesting Cloud Distribution Point inventory refresh for package {pkg_name}",
                verbose_level=1,
            )
            url += f"?file-name={quote(pkg_name)}"

        request = "POST"
        r = self.curl(
            api_type="jpapi",
            request=request,
            url=url,
            token=token,
        )

        if r.status_code == 204:
            if pkg_name:
                self.output(
                    f"Cloud Distribution Point inventory refresh requested for package {pkg_name}",
                    verbose_level=2,
                )
            else:
                self.output(
                    "Cloud Distribution Point global inventory refresh requested",
                    verbose_level=2,
                )
            packages_recalculated = True
        else:
            self.output(
                "WARNING: Cloud Distribution Point inventory NOT successfully "
                f"refreshed (response={r.status_code})",
                verbose_level=1,
            )
            packages_recalculated = False
        return packages_recalculated

    # End functions for recalulating inventory on Cloud Distribution Point
    # ------------------------------------------------------------------------
    # Begin functions for hash verification after JCDS upload

    def get_pkg_server_record(self, api_url, pkg_id, token, platform_level_id=""):
        """Fetch the package record from the server. Returns an empty dict on failure.

        The named sha3512, sha256 and md5 fields are used rather than hashType/hashValue,
        which are only populated by JCDS (an AWS S3 distribution point only computes md5).
        """
        object_type = "package_v1"
        endpoint = self.api_endpoints(object_type, platform_level_id=platform_level_id)
        url = f"{api_url}/{endpoint}/{pkg_id}"
        r = self.curl(api_type="jpapi", request="GET", url=url, token=token)
        self.last_record_status = r.status_code
        if r.status_code == 200:
            return json.loads(json.dumps(r.output))
        return {}

    def get_cdp_file_status(self, api_url, pkg_name, token, platform_level_id=""):
        """Look up a package's entry in the Cloud Distribution Point file inventory.

        Returns the entry dict (with 'status', e.g. READY) or an empty dict if not found.
        Used when Jamf Pro does not return a hash for a package in a timely manner.
        """
        endpoint = self.api_endpoints(
            "cloud_distribution_point", platform_level_id=platform_level_id
        )
        try:
            files = self.paginated_get(
                api_type="jpapi",
                url=f"{api_url}/{endpoint}/files",
                token=token,
                object_type="cloud_distribution_point",
                namekey="fileName",
                domain=api_url,
            )
        except ProcessorError:
            return {}
        for entry in files if isinstance(files, list) else []:
            if entry.get("fileName") == pkg_name:
                return entry
        return {}

    def get_pkg_server_hashes(self, record):
        """Extract the hash fields we verify against from a package record"""
        return {
            field: (record.get(field) or "") for field in self.HASH_PREFERENCE
        }

    def poll_pkg_hash(  # pylint: disable=too-many-arguments, too-many-return-statements
        self,
        api_url,
        pkg_id,
        pkg_name,
        local_hashes,
        previous_hashes,
        token,
        poll_interval=15,
        poll_timeout=300,
        platform_level_id="",
        refresh_pkg_name=None,
        local_size=None,
        previous_size=None,
        reauth=None,
    ):
        """Poll GET /v1/packages/{id} until the server has computed a hash, then verify it.

        If refresh_pkg_name is set, the inventory refresh is requested again before each poll
        after the first (the caller has already requested one), as a single request can fail
        transiently. A failed refresh is not an error.

        local_hashes and previous_hashes are dicts keyed by 'sha3512', 'sha256' and 'md5'.
        The strongest hash the server has populated (in that order) decides:
          - cloudTransferStatus ERROR → failure
          - cloudTransferStatus other than READY → keep waiting
          - no hash populated      → still processing, keep waiting
          - hash of an empty file  → server has not received/processed the file yet, keep waiting
          - equals previous hash   → server has not recomputed yet, keep waiting
          - matches local hash     → success
          - any other value        → corruption / mismatch, fail immediately

        Jamf Pro computes no hash at all for some large packages on an AWS S3 distribution
        point, although it still updates size. So when the package is READY with no usable hash
        and its size equals local_size for SIZE_FALLBACK_GRACE seconds, it is accepted on size
        alone with a warning that integrity was not verified. If previous_size equals local_size
        a replace cannot be confirmed by size, and the warning says so.

        reauth is an optional callable returning a fresh token, called (forcing a new token)
        if the package record request returns 401.
        """
        elapsed = 0
        size_matched_at = None
        while elapsed < poll_timeout:
            if elapsed > 0 and refresh_pkg_name is not None:
                self.recalculate_packages(
                    api_url, token, platform_level_id, pkg_name=refresh_pkg_name or None
                )
            record = self.get_pkg_server_record(
                api_url, pkg_id, token, platform_level_id
            )
            if not record and reauth and self.last_record_status == 401:
                self.output(
                    "Package record request returned 401 - obtaining a fresh token",
                    verbose_level=1,
                )
                token = reauth(force=True)
            status = record.get("cloudTransferStatus") or ""
            self.output(
                f"Package '{pkg_name}' cloudTransferStatus: {status or '(none)'}",
                verbose_level=2,
            )
            server_hashes = self.get_pkg_server_hashes(record)
            if status == "ERROR":
                self.output(
                    f"WARNING: Package '{pkg_name}' — distribution point reports "
                    "the transfer as ERROR",
                    verbose_level=1,
                )
                return False
            if status and status != "READY":
                self.output(
                    f"Waiting for transfer of '{pkg_name}' (status {status}, "
                    f"elapsed {elapsed}s / {poll_timeout}s) …",
                    verbose_level=2,
                )
            else:
                hash_populated = False
                for field in self.HASH_PREFERENCE:
                    server_hash = server_hashes[field]
                    if not server_hash or server_hash == self.EMPTY_FILE_HASHES[field]:
                        continue
                    hash_populated = True
                    # the strongest populated hash decides
                    if server_hash == local_hashes.get(field):
                        self.output(
                            f"Package '{pkg_name}' hash verified after {elapsed}s "
                            f"({field} match)",
                            verbose_level=1,
                        )
                        return True
                    if server_hash != previous_hashes.get(field):
                        self.output(
                            f"WARNING: Package '{pkg_name}' hash mismatch after {elapsed}s — "
                            f"{field}: server={server_hash}, local={local_hashes.get(field)}",
                            verbose_level=1,
                        )
                        return False
                    break  # still the previous file's hash
                # size fallback: only when the server has no usable hash at all
                if (
                    not hash_populated
                    and local_size
                    and str(record.get("size") or "") == str(local_size)
                ):
                    if size_matched_at is None:
                        size_matched_at = elapsed
                    same_size = str(previous_size or "") == str(local_size)
                    # The CDP file inventory status is authoritative: READY means the
                    # package is available, so no need to wait for a hash (or the grace
                    # period). Not trusted alone for a same-size replace, as a stale
                    # READY from the previous file cannot be told apart.
                    cdp_ready = False
                    if not same_size:
                        cdp_file = self.get_cdp_file_status(
                            api_url, pkg_name, token, platform_level_id
                        )
                        cdp_ready = (cdp_file.get("status") or "") == "READY"
                        self.output(
                            f"Package '{pkg_name}' Cloud DP file status: "
                            f"{cdp_file.get('status') or '(none)'}",
                            verbose_level=2,
                        )
                    if cdp_ready or elapsed - size_matched_at >= self.SIZE_FALLBACK_GRACE:
                        reason = (
                            "was replaced by a file of identical size, so the replace "
                            "cannot be confirmed by size, and Jamf Pro computed no new hash"
                            if same_size
                            else "is READY at the expected size, but Jamf Pro computed no hash"
                        )
                        self.output(
                            f"WARNING: Package '{pkg_name}' {reason} ({local_size} bytes); "
                            "integrity NOT verified. Jamf Pro does not hash some large packages."
                        )
                        return True
                else:
                    size_matched_at = None
                self.output(
                    f"Waiting for server to compute hash for '{pkg_name}' "
                    f"(elapsed {elapsed}s / {poll_timeout}s) …",
                    verbose_level=2,
                )
            sleep(poll_interval)
            elapsed += poll_interval

        self.output(
            f"WARNING: Timed out waiting for server hash for '{pkg_name}' after {poll_timeout}s",
            verbose_level=1,
        )
        return False

    # End functions for hash verification after JCDS upload
    # ------------------------------------------------------------------------

    # ------------------------------------------------------------------------
    # MAIN FUNCTION
    def execute(
        self,
    ):  # pylint: disable=too-many-branches, too-many-locals, too-many-statements
        """Perform the package upload"""

        pkg_path = self.env.get("pkg_path")
        if not pkg_path:
            try:
                pathname = self.env.get("pathname")
                if pathname.endswith(".pkg"):
                    pkg_path = pathname
            except KeyError:
                pass
        pkg_name = self.env.get("pkg_name")
        pkg_display_name = self.env.get("pkg_display_name")
        version = self.env.get("version")
        replace = self.to_bool(self.env.get("replace_pkg"))
        sleep_time = self.env.get("sleep")
        replace_metadata = self.to_bool(self.env.get("replace_pkg_metadata"))
        skip_metadata_upload = self.to_bool(self.env.get("skip_metadata_upload"))
        aws_cdp_mode = self.to_bool(self.env.get("aws_cdp_mode"))
        recalculate = self.to_bool(self.env.get("recalculate"))
        recalculate_wait_time = self.env.get("recalculate_wait_time")
        hash_poll_interval = int(self.env.get("hash_poll_interval") or 15)
        hash_poll_timeout = int(self.env.get("hash_poll_timeout") or 300)
        jamf_url = (self.env.get("JSS_URL") or "").rstrip("/")
        jamf_user = self.env.get("API_USERNAME")
        jamf_password = self.env.get("API_PASSWORD")
        jamf_platform_gw_region = self.env.get("PLATFORM_API_REGION")
        platform_level_id = self.env.get("PLATFORM_API_ENVIRONMENT_ID") or self.env.get(
            "PLATFORM_API_TENANT_ID"
        )
        client_id = self.env.get("CLIENT_ID")
        client_secret = self.env.get("CLIENT_SECRET")
        bearer_token = self.env.get("BEARER_TOKEN")
        jamf_cli_profile = self.env.get("JAMF_CLI_PROFILE")
        cloud_dp = self.to_bool(self.env.get("CLOUD_DP"))
        recipe_cache_dir = self.env.get("RECIPE_CACHE_DIR")
        pkg_uploaded = False
        pkg_metadata_updated = False
        max_tries = self.env.get("max_tries")
        skip_if = self.get_and_clear_skip_if()
        dry_run = self.to_bool(self.env.get("dry_run"))

        # verify that max_tries is an integer greater than zero and less than 10
        try:
            max_tries = int(max_tries)
            if max_tries < 1 or max_tries > 10:
                raise ValueError
        except (ValueError, TypeError):
            max_tries = 5

        process_skipped = False

        # skip the process if skip_if is True
        if skip_if and self.predicate_evaluates_as_true(skip_if):
            self.output("Skipping to next process as skip_if evaluated to True")
            process_skipped = True
            self.env["process_skipped"] = process_skipped
            return
        elif skip_if:
            self.output("Not skipping process as skip_if evaluated to False")

        # set pkg_name if not separately defined
        if not pkg_name:
            pkg_name = os.path.basename(pkg_path)

        # handle files with a relative path
        if not pkg_path.startswith("/"):
            found_pkg = self.get_path_to_file(pkg_path)
            if found_pkg:
                pkg_path = found_pkg
            else:
                raise ProcessorError(f"ERROR: pkg {pkg_path} not found")

        # Create a list of smb shares in tuples
        smb_shares = []
        if self.env.get("SMB_URL"):
            if not self.env.get("SMB_USERNAME") or not self.env.get("SMB_PASSWORD"):
                raise ProcessorError("SMB_URL defined but no credentials supplied.")
            self.output(
                (
                    "DP 1:",
                    self.env.get("SMB_URL"),
                    self.env.get("SMB_USERNAME"),
                    "pass len:",
                    len(self.env.get("SMB_PASSWORD")),
                ),
                verbose_level=2,
            )
            smb_shares.append(
                (
                    self.env.get("SMB_URL"),
                    self.env.get("SMB_USERNAME"),
                    self.env.get("SMB_PASSWORD"),
                )
            )
            n = 2
            while n > 0:
                if self.env.get(f"SMB{n}_URL"):
                    if not self.env.get(f"SMB{n}_USERNAME") or not self.env.get(
                        f"SMB{n}_PASSWORD"
                    ):
                        raise ProcessorError(
                            f"SMB{n}_URL defined but no credentials supplied."
                        )
                    self.output(
                        (
                            f"DP {n}:",
                            self.env.get(f"SMB{n}_URL"),
                            self.env.get(f"SMB{n}_USERNAME"),
                            "pass len:",
                            len(self.env.get(f"SMB{n}_PASSWORD")),
                        ),
                        verbose_level=2,
                    )
                    smb_shares.append(
                        (
                            self.env.get(f"SMB{n}_URL"),
                            self.env.get(f"SMB{n}_USERNAME"),
                            self.env.get(f"SMB{n}_PASSWORD"),
                        )
                    )
                    n = n + 1
                else:
                    self.output(f"DP {n}: not defined", verbose_level=3)
                    n = 0
        elif self.env.get("SMB_SHARES"):
            smb_share_array = self.env.get("SMB_SHARES")
            for share in smb_share_array:
                if (
                    not share["SMB_URL"]
                    or not share["SMB_USERNAME"]
                    or not share["SMB_PASSWORD"]
                ):
                    raise ProcessorError("Incorrect SMB credentials supplied.")
                smb_shares.append(
                    (
                        share["SMB_URL"],
                        share["SMB_USERNAME"],
                        share["SMB_PASSWORD"],
                    )
                )

        # create a dictionary of package metadata from the inputs
        pkg_category = self.env.get("pkg_category")

        # substitute values in the package category
        pkg_category = self.substitute_assignable_keys(pkg_category)

        reboot_required = self.env.get("reboot_required")
        if not reboot_required or reboot_required == "False":
            reboot_required = False
        send_notification = self.env.get("send_notification")
        if not send_notification or send_notification == "False":
            send_notification = False

        pkg_metadata = {
            "category": pkg_category,
            "info": self.env.get("pkg_info"),
            "notes": self.env.get("pkg_notes"),
            "reboot_required": reboot_required,
            "priority": self.env.get("pkg_priority"),
            "os_requirements": self.env.get("os_requirements"),
            "required_processor": self.env.get("required_processor"),
            "send_notification": send_notification,
        }

        # clear any pre-existing summary result
        if "jamfpackageuploader_summary_result" in self.env:
            del self.env["jamfpackageuploader_summary_result"]
        if "dry_run_summary_result" in self.env:
            del self.env["dry_run_summary_result"]

        # See if the package is a bundle (directory).
        # If so, zip_pkg_path will look for an existing .zip
        # If that doesn't exist, it will create the zip and return the pkg_path with .zip added
        # In that case, we need to add .zip to the pkg_name key too, if we don't already have it
        if os.path.isdir(pkg_path):
            pkg_path = self.zip_pkg_path(pkg_path, recipe_cache_dir)
            if ".zip" not in pkg_name:
                pkg_name += ".zip"

        # we need to ensure that a zipped package's display name matches the new pkg_name for
        # comparison with an existing package
        if not pkg_display_name:
            pkg_display_name = pkg_name

        # calculate the local hashes for post-upload verification
        local_hashes = {
            "sha3512": self.sha3sum(pkg_path),
            "sha256": self.sha256sum(pkg_path),
            "md5": self.md5sum(pkg_path),
        }

        # now start the process of uploading the package
        self.output(f"Checking for existing package '{pkg_name}' on {jamf_url}")

        # get token using oauth or basic auth depending on the credentials given
        if jamf_url:
            token, jamf_url, jamf_platform_gw_region, platform_level_id = (
                self.auth(
                    jamf_url=jamf_url,
                    jamf_user=jamf_user,
                    password=jamf_password,
                    region=jamf_platform_gw_region,
                    platform_level_id=platform_level_id,
                    client_id=client_id,
                    client_secret=client_secret,
                    token=bearer_token,
                    jamf_cli_profile=jamf_cli_profile,
                )
            )
        else:
            raise ProcessorError("ERROR: Jamf Pro URL not supplied")

        # construct the api_url based on the API type
        api_url = self.construct_api_url(
            jamf_url=jamf_url, region=jamf_platform_gw_region
        )
        self.output(f"API URL is {api_url}", verbose_level=3)

        # get Jamf Pro version to determine default mode
        # Version 11.5+ will use the v1/packages endpoint
        # Version 11.4- is not supported any more
        jamf_pro_version = self.get_jamf_pro_version(
            api_url, token, platform_level_id=platform_level_id
        )

        if APLooseVersion(jamf_pro_version) < APLooseVersion("11.5"):
            raise ProcessorError(
                f"ERROR: Jamf Pro version {jamf_pro_version} does not support the "
                "v1/packages API endpoint required for this processor"
            )

        filter_name = "packageName"
        object_id = self.get_api_object_id_from_name(
            api_url,
            object_type="package_v1",
            object_name=pkg_name,
            token=token,
            filter_name=filter_name,
            platform_level_id=platform_level_id,
        )
        if object_id:
            self.output(f"Package '{pkg_name}' already exists: ID {object_id}")
            pkg_id = object_id  # assign pkg_id for smb runs - JCDS runs get it from the pkg upload
        else:
            self.output(f"Package '{pkg_name}' not found on server")
            pkg_id = 0
        self.output(f"Package ID: {object_id}", verbose_level=3)  # TEMP

        if dry_run:
            if object_id:
                action = "UPDATE metadata for"
            else:
                action = "CREATE"
            self.output(f"DRY RUN: Would {action} package '{pkg_name}'")
            self.env["pkg_name"] = pkg_name
            self.env["pkg_uploaded"] = False
            self.env["pkg_metadata_updated"] = False
            self.env["dry_run_summary_result"] = {
                "summary_text": "DRY RUN: The following changes would be made in Jamf Pro:",
                "report_fields": ["action", "type", "name"],
                "data": {
                    "action": action,
                    "type": "package",
                    "name": pkg_name,
                },
            }
            self.env["process_skipped"] = process_skipped
            return

        # Process for SMB shares if defined
        self.output(
            "Number of File Share DPs: " + str(len(smb_shares)), verbose_level=2
        )
        for smb_share in smb_shares:
            smb_url, smb_user, smb_password = smb_share[0], smb_share[1], smb_share[2]
            self.output(f"Begin upload to File Share DP {smb_url}", verbose_level=1)
            if "smb://" in smb_url:
                # mount the share
                self.mount_smb(smb_url, smb_user, smb_password)
            # check for existing package
            local_pkg = self.check_local_pkg(smb_url, pkg_name)
            if not local_pkg or replace:
                if local_pkg and replace:
                    self.output(
                        "Replacing existing package as 'replace_pkg' is set to True",
                        verbose_level=1,
                    )
                # copy the file
                self.copy_pkg(smb_url, pkg_path, pkg_name)
                if "smb://" in smb_url:
                    # unmount the share
                    self.umount_smb(smb_url)
                # Don't set this property if
                # 1. We need to upload to the cloud (cloud_dp == True)
                # 2. We have more SMB shares to process
                if not cloud_dp and (len(smb_shares) - 1) == smb_shares.index(
                    smb_share
                ):
                    pkg_uploaded = True
            else:
                self.output(
                    (
                        f"Not replacing existing {pkg_name} as 'replace_pkg' is set to "
                        "False. Use replace_pkg='True' to enforce."
                    ),
                    verbose_level=1,
                )
                if "smb://" in smb_url:
                    # unmount the share
                    self.umount_smb(smb_url)
                if smb_shares and not replace_metadata:
                    # even if we don't upload a package, we still need to pass it on so that a
                    # subsequent processor can use it
                    self.env["pkg_name"] = pkg_name
                    pkg_uploaded = False

        # otherwise process for cloud DP
        if cloud_dp or not smb_shares:
            self.output("Handling Cloud Distribution Point", verbose_level=2)
            if not pkg_id or replace:
                if pkg_id and replace:
                    self.output(
                        "Replacing existing package as 'replace_pkg' is set to True",
                        verbose_level=1,
                    )
                if aws_cdp_mode:
                    # upload the package - this uses sync so we don't need to check if it's changed
                    self.upload_to_aws_s3_bucket(pkg_path, pkg_name)

                    # fake that the package was replaced even if it wasn't
                    # so that the metadata gets replaced
                    pkg_uploaded = True

            else:
                self.output(
                    (
                        f"Not replacing existing {pkg_name} as 'replace_pkg' is set to "
                        f"{replace}. Use replace_pkg='True' to enforce."
                    ),
                    verbose_level=1,
                )
                pkg_uploaded = False

        # check token again using oauth or basic auth depending on the credentials given
        # as package upload may have taken some time
        # (not required for standard mode)
        if smb_shares or aws_cdp_mode:
            # get token using oauth or basic auth depending on the credentials given
            if jamf_url:
                token, jamf_url, jamf_platform_gw_region, platform_level_id = (
                    self.auth(
                        jamf_url=jamf_url,
                        jamf_user=jamf_user,
                        password=jamf_password,
                        region=jamf_platform_gw_region,
                        platform_level_id=platform_level_id,
                        client_id=client_id,
                        client_secret=client_secret,
                        token=bearer_token,
                        jamf_cli_profile=jamf_cli_profile,
                    )
                )
            else:
                raise ProcessorError("ERROR: Jamf Pro URL not supplied")

        # capture the hashes the server currently holds for an existing package so we can
        # detect when they change. This must happen before the metadata update, as that PUT
        # can blank the server-computed hash fields.
        previous_hashes = {}
        previous_size = None
        if int(pkg_id) > 0:
            previous_record = self.get_pkg_server_record(
                api_url, pkg_id, token, platform_level_id
            )
            previous_hashes = self.get_pkg_server_hashes(previous_record)
            previous_size = previous_record.get("size")

        def reauth(force=False):
            """Return a current token, forcing a new one if the cached one was rejected"""
            if force:
                self.invalidate_cached_token(jamf_url)
            new_token, _, _, _ = self.auth(
                jamf_url=jamf_url,
                jamf_user=jamf_user,
                password=jamf_password,
                region=jamf_platform_gw_region,
                platform_level_id=platform_level_id,
                client_id=client_id,
                client_secret=client_secret,
                token=bearer_token,
                jamf_cli_profile=jamf_cli_profile,
            )
            return new_token

        # now process the package metadata
        if (
            int(pkg_id) > 0
            and (pkg_uploaded or replace_metadata or replace)
            and not skip_metadata_upload
        ):
            # replace existing package metadata
            self.output(
                f"Updating package metadata for {pkg_id}",
                verbose_level=1,
            )
            self.update_pkg_metadata(
                api_url,
                pkg_name,
                pkg_display_name,
                pkg_metadata,
                sleep_time,
                token=token,
                max_tries=max_tries,
                pkg_id=pkg_id,
                platform_level_id=platform_level_id,
            )
            pkg_metadata_updated = True
        elif int(pkg_id) <= 0 and (
            pkg_uploaded or replace_metadata or not aws_cdp_mode
        ):
            # create new package metadata object when no existing package found
            self.output(
                "Creating package metadata",
                verbose_level=1,
            )
            object_id = self.update_pkg_metadata(
                api_url,
                pkg_name,
                pkg_display_name,
                pkg_metadata,
                sleep_time,
                token=token,
                max_tries=max_tries,
                pkg_id=pkg_id,
                platform_level_id=platform_level_id,
            )
            pkg_metadata_updated = True
        elif not skip_metadata_upload:
            self.output(
                "Not updating package metadata",
                verbose_level=1,
            )
            pkg_metadata_updated = False

        # upload package if the metadata was updated - has to be done last with v1/packages
        # (already done with smb_shares or aws_cdp_mode)
        packages_recalculated = False
        if not aws_cdp_mode and (not smb_shares or cloud_dp) and pkg_metadata_updated:
            self.output(f"ID: {object_id}", verbose_level=3)  # TEMP
            if object_id != "-1":
                self.output(f"Package '{pkg_name}' metadata exists: ID {object_id}")
                pkg_id = object_id  # assign pkg_id for v1/packages runs
            else:
                raise ProcessorError(
                    "ERROR: Package ID not obtained so cannot upload package"
                )

            self.output(
                f"Server hashes before upload: {previous_hashes} (size {previous_size})",
                verbose_level=2,
            )

            upload_verified = False
            upload_attempt = 0
            while not upload_verified and upload_attempt < max_tries:
                upload_attempt += 1
                if upload_attempt > 1:
                    # the previous attempt and its hash polling may have outlasted the token
                    token = reauth()
                self.output(
                    f"Uploading package to Cloud DP (attempt {upload_attempt})",
                    verbose_level=1,
                )
                self.upload_pkg(
                    api_url=api_url,
                    pkg_path=pkg_path,
                    pkg_name=pkg_name,
                    pkg_id=pkg_id,
                    sleep_time=sleep_time,
                    token=token,
                    max_tries=max_tries,
                    platform_level_id=platform_level_id,
                    reauth=reauth,
                )
                pkg_uploaded = True

                # trigger JCDS inventory refresh so the server starts computing the new hash
                if APLooseVersion(jamf_pro_version) >= APLooseVersion("11.10"):
                    if recalculate_wait_time and int(recalculate_wait_time) > 0:
                        self.output(
                            f"Waiting {recalculate_wait_time} seconds before sending "
                            "Cloud DP inventory refresh request",
                            verbose_level=2,
                        )
                        sleep(int(recalculate_wait_time))
                    if jamf_url:
                        token, jamf_url, jamf_platform_gw_region, platform_level_id = (
                            self.auth(
                                jamf_url=jamf_url,
                                jamf_user=jamf_user,
                                password=jamf_password,
                                region=jamf_platform_gw_region,
                                platform_level_id=platform_level_id,
                                client_id=client_id,
                                client_secret=client_secret,
                                token=bearer_token,
                                jamf_cli_profile=jamf_cli_profile,
                            )
                        )
                    else:
                        raise ProcessorError("ERROR: Jamf Pro URL not supplied")
                    packages_recalculated = self.recalculate_packages(
                        api_url,
                        token,
                        platform_level_id,
                        pkg_name=None if recalculate else pkg_name,
                    )

                    # poll until the server has computed a fresh hash, then verify it
                    upload_verified = self.poll_pkg_hash(
                        api_url=api_url,
                        pkg_id=pkg_id,
                        pkg_name=pkg_name,
                        local_hashes=local_hashes,
                        previous_hashes=previous_hashes,
                        token=token,
                        poll_interval=hash_poll_interval,
                        poll_timeout=hash_poll_timeout,
                        platform_level_id=platform_level_id,
                        refresh_pkg_name="" if recalculate else pkg_name,
                        local_size=os.path.getsize(pkg_path),
                        previous_size=previous_size,
                        reauth=reauth,
                    )
                    if not upload_verified and upload_attempt < max_tries:
                        self.output(
                            f"Hash verification failed — retrying upload "
                            f"(attempt {upload_attempt + 1}/{max_tries})",
                            verbose_level=1,
                        )
                        # use the now-stale server hashes as the new baseline for next poll
                        previous_record = self.get_pkg_server_record(
                            api_url, pkg_id, token, platform_level_id
                        )
                        previous_hashes = self.get_pkg_server_hashes(previous_record)
                        previous_size = previous_record.get("size")
                else:
                    # Jamf Pro < 11.10 — no refresh endpoint, skip verification
                    upload_verified = True

            if not upload_verified:
                raise ProcessorError(
                    f"ERROR: Package '{pkg_name}' hash verification failed after "
                    f"{upload_attempt} upload attempt(s)"
                )

        # output the summary
        self.env["pkg_name"] = pkg_name
        self.env["pkg_display_name"] = pkg_display_name
        self.env["pkg_uploaded"] = pkg_uploaded
        self.env["pkg_metadata_updated"] = pkg_metadata_updated
        if pkg_metadata_updated or pkg_uploaded:
            self.env["jamfpackageuploader_summary_result"] = {
                "summary_text": "The following packages were uploaded to or updated in Jamf Pro:",
                "report_fields": [
                    "category",
                    "name",
                    "pkg_name",
                    "pkg_display_name",
                    "pkg_path",
                    "version",
                    "packages_recalculated",
                ],
                "data": {
                    "category": pkg_category,
                    "name": str(self.env.get("NAME")),
                    "pkg_name": pkg_name,
                    "pkg_display_name": pkg_display_name,
                    "pkg_path": pkg_path,
                    "version": version,
                    "packages_recalculated": str(packages_recalculated),
                },
            }
        self.env["process_skipped"] = process_skipped
