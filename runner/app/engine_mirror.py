"""A release mirror in S3 that keeps a pinned engine version installable while its upstream is down.

The image bakes one Terraform and one OpenTofu release, and any other pinned
version is downloaded from its publisher on every run. After a release has been
downloaded and verified, the runner keeps its SHA256SUMS file, the file's
detached signature and the archive in the provider mirror's bucket under
`engines/`, the archive keyed by the SHA256 the signed SUMS file lists for it.
The next run that pins that version restores all three from the bucket, and
`app.install` verifies the signature against the pinned release key and the
archive against the SUMS file exactly as it does a download, so the bucket is
never trusted on its own. Everything here is best effort: a bucket that cannot be
read or written leaves the install to its upstream, as it would without one.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from botocore.exceptions import BotoCoreError, ClientError

from app.install import InstallError, ReleaseFiles, ReleaseUrls, expected_sum

if TYPE_CHECKING:
    from collections.abc import Callable

    from mypy_boto3_s3.client import S3Client

    from app.models import Engine
else:
    S3Client = object

KEY_PREFIX = "engines"
"""Where the mirror's engine releases live in its bucket."""

MAX_OBJECT_BYTES = 512 * 1024 * 1024
"""The largest kept file a restore reads, well above any engine release archive."""


class EngineMirror:
    """Keeps verified engine releases in, and restores them from, an S3 bucket."""

    def __init__(self, client: S3Client, bucket: str, log: Callable[[str], None]) -> None:
        """Bind the mirror to a bucket.

        Args:
            client: An S3 client allowed to read and write under `KEY_PREFIX`.
            bucket: The mirror bucket.
            log: Where best effort failures are reported.
        """
        self._client = client
        self._bucket = bucket
        self._log = log

    @staticmethod
    def release_prefix(engine: Engine, version: str) -> str:
        """The key prefix one release's files are kept under.

        Args:
            engine: The engine.
            version: The release version.

        Returns:
            `engines/<engine>/<version>`.
        """
        return f"{KEY_PREFIX}/{engine}/{version}"

    @classmethod
    def archive_key(cls, engine: Engine, version: str, digest: str, archive_name: str) -> str:
        """The key one release archive is kept under.

        Args:
            engine: The engine.
            version: The release version.
            digest: The archive's SHA256, as the signed SUMS file lists it.
            archive_name: The archive's file name.

        Returns:
            `engines/<engine>/<version>/<sha256>/<archive name>`.
        """
        return f"{cls.release_prefix(engine, version)}/{digest}/{archive_name}"

    @classmethod
    def file_key(cls, engine: Engine, version: str, url: str) -> str:
        """The key a release's SUMS file or signature is kept under, named as upstream names it.

        Args:
            engine: The engine.
            version: The release version.
            url: The file's upstream location.

        Returns:
            `engines/<engine>/<version>/<file name>`.
        """
        return f"{cls.release_prefix(engine, version)}/{url.rsplit('/', 1)[-1]}"

    def load(self, engine: Engine, version: str, urls: ReleaseUrls) -> ReleaseFiles | None:
        """The release's kept SUMS file, signature and archive, unverified.

        Args:
            engine: The engine.
            version: The release version.
            urls: The release's upstream locations, which name its files.

        Returns:
            The kept files, or None when any of them is missing, unreadable or not listed.
        """
        try:
            sums = self._get(self.file_key(engine, version, urls.sums))
            signature = self._get(self.file_key(engine, version, urls.signature))
            if sums is None or signature is None:
                return None
            digest = expected_sum(sums.decode(errors="replace"), urls.archive_name)
            archive = self._get(self.archive_key(engine, version, digest, urls.archive_name))
        except (BotoCoreError, ClientError, InstallError) as error:
            self._log(f"engine mirror skipped {engine} {version}: {type(error).__name__}")
            return None
        if archive is None:
            return None
        return ReleaseFiles(sums, signature, archive)

    def keep(self, engine: Engine, version: str, urls: ReleaseUrls, files: ReleaseFiles) -> None:
        """Keep a verified release, archive first, so a partly kept release is never restored.

        Args:
            engine: The engine.
            version: The release version.
            urls: The release's upstream locations, which name its files.
            files: The files, already verified.
        """
        try:
            digest = expected_sum(files.sums.decode(errors="replace"), urls.archive_name)
            self._put(self.archive_key(engine, version, digest, urls.archive_name), files.archive)
            self._put(self.file_key(engine, version, urls.signature), files.signature)
            self._put(self.file_key(engine, version, urls.sums), files.sums)
        except (BotoCoreError, ClientError, InstallError) as error:
            self._log(f"engine mirror did not keep {engine} {version}: {type(error).__name__}")
            return
        self._log(f"engine mirror kept {engine} {version}")

    def _get(self, key: str) -> bytes | None:
        """One kept file's bytes, or None when the bucket lacks it or it is too large.

        Args:
            key: The object key.

        Returns:
            The bytes, or None.

        Raises:
            ClientError: The bucket refused the read for a reason other than a missing key.
        """
        try:
            response = self._client.get_object(Bucket=self._bucket, Key=key)
        except ClientError as error:
            if error.response.get("Error", {}).get("Code") in ("404", "NoSuchKey", "NotFound"):
                return None
            raise
        body = response["Body"]
        if response.get("ContentLength", 0) > MAX_OBJECT_BYTES:
            body.close()
            return None
        with body:
            return body.read()

    def _put(self, key: str, content: bytes) -> None:
        """Upload one file under a key.

        Args:
            key: The object key.
            content: The bytes.
        """
        self._client.put_object(Bucket=self._bucket, Key=key, Body=content)
