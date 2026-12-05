"""Sign a packaged application with the checkout's local identity or CI's ad-hoc signature."""

import fcntl
import hashlib
import os
from pathlib import Path
import re
import secrets
import stat
import subprocess
import sys
import tempfile


HELPERS = ("termvia-askpass", "termvia-proxy", "termvia-wireguard", "termvia-ppk")
CERTIFICATE_CONFIG = """[req]
prompt = no
distinguished_name = subject
x509_extensions = code_signing

[subject]
CN = Termvia Local Code Signing

[code_signing]
basicConstraints = critical, CA:FALSE
keyUsage = critical, digitalSignature
extendedKeyUsage = codeSigning
"""


def run(tool, *args, password=None, input_data=None):
    result = subprocess.run(
        [tool, *map(str, args)],
        input=input_data, capture_output=True, check=False,
    )
    if result.returncode:
        detail = (result.stderr or result.stdout).decode("utf-8", errors="replace").strip()
        if password is not None:
            detail = detail.replace(password, "[redacted]")
        raise RuntimeError(f"{tool} exited with status {result.returncode}: {detail}")
    return result.stdout


def require_private(path, info, expected_type):
    if (stat.S_IFMT(info.st_mode) != expected_type
            or info.st_uid != os.geteuid() or info.st_mode & 0o077):
        raise RuntimeError(f"Signing path must be private and owned by the current user: {path}")


def private_path(path, expected_type):
    require_private(path, path.lstat(), expected_type)
    # macOS ACLs can grant access despite owner-only mode bits.
    run("/bin/chmod", "-h", "-N", path)


def create_identity(identity):
    # Publish the certificate, keychain and password together. An interrupted
    # creation cannot replace an established identity or publish a partial one.
    with tempfile.TemporaryDirectory(prefix=".generate-", dir=identity.parent) as temporary:
        build = Path(temporary)
        staged = build / "identity"
        staged.mkdir(mode=0o700)
        certificate = staged / "certificate.pem"
        keychain = staged / "signing.keychain-db"
        password_file = staged / "keychain-password"
        password = secrets.token_hex(32)
        password_file.write_text(password + "\n", encoding="ascii")
        config = build / "openssl.cnf"
        config.write_text(CERTIFICATE_CONFIG, encoding="ascii")
        key = build / "private-key.pem"
        archive = build / "identity.p12"
        run("/usr/bin/openssl", "req", "-new", "-x509", "-sha256", "-newkey", "rsa:3072",
            "-days", "3650", "-config", config, "-keyout", key, "-out", certificate,
            "-passout", f"file:{password_file}")
        # These PKCS#12 algorithms interoperate with macOS's security import.
        run("/usr/bin/openssl", "pkcs12", "-export", "-inkey", key, "-in", certificate,
            "-out", archive, "-keypbe", "PBE-SHA1-3DES", "-certpbe", "PBE-SHA1-3DES", "-macalg", "sha1",
            "-passin", f"file:{password_file}", "-passout", "stdin",
            password=password, input_data=(password + "\n").encode("ascii"))
        run("/usr/bin/security", "create-keychain", "-p", password, keychain, password=password)
        run("/usr/bin/security", "import", archive, "-k", keychain, "-f", "pkcs12",
            "-P", password, "-x", "-T", "/usr/bin/codesign", password=password)
        run("/usr/bin/security", "set-key-partition-list", "-S", "apple:", "-s", "-t", "private",
            "-k", password, keychain, password=password)
        run("/usr/bin/security", "lock-keychain", keychain)
        staged.rename(identity)


def sign_bundle(app, options):
    for helper in HELPERS:
        run("/usr/bin/codesign", "--force", *options, app / "Contents/MacOS" / helper)
    run("/usr/bin/codesign", "--force", *options, app)


def sign_locally(app):
    root = Path(__file__).resolve().parents[1] / ".termvia-signing"
    root.mkdir(mode=0o700, exist_ok=True)
    private_path(root, stat.S_IFDIR)
    lock_path = root / ".lock"
    with os.fdopen(os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600), "r+b") as lock:
        require_private(lock_path, os.fstat(lock.fileno()), stat.S_IFREG)
        fcntl.flock(lock, fcntl.LOCK_EX)
        identity = root / "identity"
        try:
            identity.lstat()
        except FileNotFoundError:
            create_identity(identity)
        private_path(identity, stat.S_IFDIR)
        certificate = identity / "certificate.pem"
        keychain = identity / "signing.keychain-db"
        password_file = identity / "keychain-password"
        for item in (certificate, keychain, password_file):
            private_path(item, stat.S_IFREG)
        password = password_file.read_text(encoding="ascii").strip()
        if not re.fullmatch(r"[0-9a-f]{64}", password):
            raise RuntimeError(f"Invalid signing keychain password file: {password_file}")
        run("/usr/bin/openssl", "x509", "-in", certificate, "-noout", "-checkend", "0")
        der = run("/usr/bin/openssl", "x509", "-in", certificate, "-outform", "DER")
        fingerprint = hashlib.sha1(der, usedforsecurity=False).hexdigest().upper()
        run("/usr/bin/security", "unlock-keychain", "-p", password, keychain, password=password)
        try:
            sign_bundle(app, ["--sign", fingerprint, "--keychain", keychain, "--timestamp=none"])
        finally:
            try:
                run("/usr/bin/security", "lock-keychain", keychain)
            except RuntimeError as error:
                print(f"Termvia signing: {error}", file=sys.stderr)


def main():
    if len(sys.argv) != 2:
        raise RuntimeError("Usage: sign-app.py /path/to/Termvia.app")
    app = Path(sys.argv[1])
    for executable in ("Termvia", *HELPERS):
        if not (app / "Contents/MacOS" / executable).is_file():
            raise RuntimeError(f"Missing executable in bundle: {executable}")
    mode = os.environ.get("TERMVIA_SIGNING_MODE", "local")
    if mode == "adhoc":
        sign_bundle(app, ["--sign", "-"])
    elif mode == "local":
        os.umask(0o077)
        sign_locally(app)
    else:
        raise RuntimeError(f"Unrecognized TERMVIA_SIGNING_MODE: {mode}")
    run("/usr/bin/codesign", "--verify", "--deep", "--strict", app)


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, ValueError) as error:
        sys.exit(f"Termvia signing: {error}")
