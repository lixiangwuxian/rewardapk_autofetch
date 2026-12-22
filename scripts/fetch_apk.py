#!/usr/bin/env python3
"""Fetch and verify HSBC HK Reward+ APK directly from Google Play via apkeep."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

DEVICE_PROPERTIES_URL = (
    "https://raw.githubusercontent.com/EFForg/rs-google-play/master/gpapi/device.properties"
)
AURORA_DISPENSER_URL = "https://auroraoss.com/api/auth"
AURORA_USER_AGENT = "com.aurora.store-4.6.2-64"


def fetch_text(url: str, headers: dict[str, str] | None = None, timeout: int = 20) -> str:
    req = urllib.request.Request(url, headers=headers or {})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")


def cmd_play_version(args: argparse.Namespace) -> int:
    url = f"https://play.google.com/store/apps/details?id={args.package}&hl=en&gl={args.gl}"
    html = fetch_text(
        url,
        headers={
            "User-Agent": (
                "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            )
        },
    )
    # Match Google Play AF_initDataCallback version payload like [[["3.18"]]]
    matches = re.findall(r'\[\[\["(\d+\.\d+(?:\.\d+)*)"\]\]', html)
    version = matches[0] if matches else ""
    print(version)
    return 0


def load_px9a_device_props(profile: str = "px_9a") -> dict[str, str]:
    raw = fetch_text(DEVICE_PROPERTIES_URL)
    props: dict[str, str] = {}
    in_section = False
    target = f"[{profile}]"
    for line in raw.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        if s.startswith("[") and s.endswith("]"):
            in_section = s == target
            continue
        if in_section and "=" in s:
            k, v = s.split("=", 1)
            props[k.strip()] = v.strip()
    if not props:
        raise RuntimeError(f"Failed to parse [{profile}] from {DEVICE_PROPERTIES_URL}")
    return props


def request_aurora_token(device_props: dict[str, str]) -> tuple[str, str]:
    payload = json.dumps(device_props).encode("utf-8")
    req = urllib.request.Request(
        AURORA_DISPENSER_URL,
        data=payload,
        headers={
            "Content-Type": "application/json",
            "User-Agent": AURORA_USER_AGENT,
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        data = json.loads(resp.read().decode("utf-8", errors="replace"))
    email = data.get("email") or ""
    auth_token = data.get("authToken") or ""
    if not email or not auth_token:
        raise RuntimeError("Aurora dispenser response missing email or authToken")
    return email, auth_token


def find_downloaded_apk(out_dir: Path) -> Path | None:
    candidates = sorted(
        (p for p in out_dir.iterdir() if p.is_file() and p.suffix.lower() in {".apk", ".xapk"}),
        key=lambda p: p.stat().st_size,
        reverse=True,
    )
    for c in candidates:
        if c.stat().st_size > 1024 * 1024:
            return c
    return None


def cmd_download(args: argparse.Namespace) -> int:
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    apkeep_bin = str(Path(args.apkeep).resolve())
    opts = f"locale={args.locale},timezone={args.timezone}"

    google_email = os.environ.get("GOOGLE_EMAIL", "").strip()
    google_aas_token = os.environ.get("GOOGLE_AAS_TOKEN", "").strip()

    if google_email and google_aas_token:
        print("Using configured personal Google Play credentials (GOOGLE_EMAIL / GOOGLE_AAS_TOKEN).")
        cmd = [
            apkeep_bin,
            "-a",
            args.package,
            "-d",
            "google-play",
            "-e",
            google_email,
            "-t",
            google_aas_token,
            "--accept-tos",
            "-o",
            opts,
            str(out_dir),
        ]
        res = subprocess.run(cmd, check=False)
        apk = find_downloaded_apk(out_dir)
        if res.returncode == 0 and apk is not None:
            print(f"Downloaded successfully: {apk.name} ({apk.stat().st_size} bytes)")
            return 0
        print("Download failed using personal Google Play credentials.", file=sys.stderr)
        return 1

    print(
        f"Using Aurora anonymous dispenser to pull {args.package} from Google Play "
        f"(max {args.max_attempts} attempts)."
    )
    device_props = load_px9a_device_props(args.device)

    for attempt in range(1, args.max_attempts + 1):
        print(f"Attempt {attempt}/{args.max_attempts}: requesting anonymous token...")
        try:
            email, auth_token = request_aurora_token(device_props)
        except Exception as exc:
            print(f"Attempt {attempt}: dispenser error: {exc}", file=sys.stderr)
            if attempt < args.max_attempts:
                time.sleep(args.retry_delay)
            continue

        cmd = [
            apkeep_bin,
            "-a",
            args.package,
            "-d",
            "google-play",
            "-e",
            email,
            "--auth-token",
            auth_token,
            "--accept-tos",
            "-o",
            opts,
            str(out_dir),
        ]
        res = subprocess.run(cmd, check=False)
        apk = find_downloaded_apk(out_dir)
        if res.returncode == 0 and apk is not None:
            print(f"Downloaded successfully on attempt {attempt}: {apk.name} ({apk.stat().st_size} bytes)")
            return 0

        print(
            f"Attempt {attempt}: no APK returned by this anonymous pool account (exit={res.returncode}).",
            file=sys.stderr,
        )
        if attempt < args.max_attempts:
            time.sleep(args.retry_delay)

    print(
        f"Failed to download {args.package} after {args.max_attempts} anonymous attempts.",
        file=sys.stderr,
    )
    return 1


def find_android_build_tool(name: str) -> str | None:
    on_path = shutil.which(name)
    if on_path:
        return on_path
    sdk_roots = [
        os.environ.get("ANDROID_SDK_ROOT"),
        os.environ.get("ANDROID_HOME"),
        "/usr/local/lib/android/sdk",
    ]
    for root in sdk_roots:
        if not root:
            continue
        bt = Path(root) / "build-tools"
        if not bt.is_dir():
            continue
        candidates = sorted(
            bt.glob(f"*/{name}"),
            key=lambda p: [int(x) if x.isdigit() else 0 for x in re.split(r"[^0-9]+", p.parent.name) if x],
        )
        if candidates:
            return str(candidates[-1])
    return None


def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest().upper()


def cmd_verify(args: argparse.Namespace) -> int:
    apk_path = Path(args.apk).resolve()
    if not apk_path.is_file():
        print(f"APK file not found: {apk_path}", file=sys.stderr)
        return 1

    # 1. Inspect ZIP archive structure & ABIs
    with zipfile.ZipFile(apk_path, "r") as zf:
        names = zf.namelist()
        if "AndroidManifest.xml" not in names:
            print("Invalid APK: missing AndroidManifest.xml", file=sys.stderr)
            return 1
        manifest_bytes = zf.read("AndroidManifest.xml")
        abis = sorted(
            {
                n.split("/")[1]
                for n in names
                if n.startswith("lib/") and len(n.split("/")) > 2
            }
        )

    # 2. Extract package/version via aapt2 when available; fallback to manifest string check
    pkg_name = ""
    version_name = ""
    version_code = ""
    aapt2 = find_android_build_tool("aapt2")
    if aapt2:
        badging = subprocess.run(
            [aapt2, "dump", "badging", str(apk_path)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=True,
        ).stdout
        m = re.search(
            r"package:\s+name='([^']+)'\s+versionCode='([^']+)'\s+versionName='([^']+)'",
            badging,
        )
        if m:
            pkg_name, version_code, version_name = m.group(1), m.group(2), m.group(3)
    else:
        pkg_utf16 = args.expected_package.encode("utf-16le")
        if pkg_utf16 in manifest_bytes:
            pkg_name = args.expected_package

    if pkg_name != args.expected_package:
        print(
            f"Package mismatch: expected {args.expected_package!r}, got {pkg_name!r}",
            file=sys.stderr,
        )
        return 1

    # 3. Verify v1 signature with jarsigner
    env = os.environ.copy()
    env["LC_ALL"] = "C"
    jarsigner = shutil.which("jarsigner")
    if not jarsigner:
        print("jarsigner not found on PATH", file=sys.stderr)
        return 1
    js = subprocess.run(
        [jarsigner, "-verify", str(apk_path)],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if js.returncode != 0:
        print(f"jarsigner verification failed:\n{js.stdout}\n{js.stderr}", file=sys.stderr)
        return 1

    # 4. Verify v1/v2/v3 signatures with apksigner when available
    apksigner = find_android_build_tool("apksigner")
    apksigner_verified = False
    if apksigner:
        apks = subprocess.run(
            [apksigner, "verify", "--print-certs", str(apk_path)],
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        if apks.returncode != 0:
            print(
                f"apksigner verification failed:\n{apks.stdout}\n{apks.stderr}",
                file=sys.stderr,
            )
            return 1
        apksigner_verified = True

    # 5. Extract and compare signing certificate SHA-256 fingerprint
    keytool = shutil.which("keytool")
    if not keytool:
        print("keytool not found on PATH", file=sys.stderr)
        return 1
    kt = subprocess.run(
        [keytool, "-printcert", "-jarfile", str(apk_path)],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )
    m_sha256 = re.search(r"SHA256:\s*([0-9A-Fa-f:]+)", kt.stdout)
    if not m_sha256:
        print(f"Failed to parse SHA256 cert fingerprint from keytool output:\n{kt.stdout}", file=sys.stderr)
        return 1
    actual_cert_sha256 = m_sha256.group(1).upper()
    expected_cert_sha256 = args.expected_cert_sha256.upper()
    if actual_cert_sha256 != expected_cert_sha256:
        print(
            f"Signing certificate SHA-256 mismatch!\n"
            f"  Expected: {expected_cert_sha256}\n"
            f"  Actual:   {actual_cert_sha256}",
            file=sys.stderr,
        )
        return 1

    meta = {
        "package": pkg_name,
        "version_name": version_name,
        "version_code": version_code,
        "size_bytes": apk_path.stat().st_size,
        "file_sha256": file_sha256(apk_path),
        "cert_sha256": actual_cert_sha256,
        "abis": abis,
        "apksigner_verified": apksigner_verified,
    }
    print(json.dumps(meta, indent=2))
    return 0


def parse_version_tuple(v: str) -> tuple[int, ...]:
    return tuple(int(part) for part in v.split("."))


def cmd_apkpure_version(args: argparse.Namespace) -> int:
    apkeep_bin = str(Path(args.apkeep).resolve())
    res = subprocess.run(
        [apkeep_bin, "-a", args.package, "-d", "apk-pure", "-l", "."],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if res.returncode != 0:
        print(
            f"apkeep -l failed (exit={res.returncode}):\n{res.stdout}\n{res.stderr}",
            file=sys.stderr,
        )
        return 1
    versions: list[str] = []
    for line in res.stdout.splitlines():
        s = line.strip()
        if s.startswith("|"):
            for token in s.lstrip("|").split(","):
                v = token.strip()
                if re.fullmatch(r"\d+(?:\.\d+)*", v):
                    versions.append(v)
    if not versions:
        print(
            f"No versions parsed from apkeep output:\n{res.stdout}\n{res.stderr}",
            file=sys.stderr,
        )
        return 1
    print(max(versions, key=parse_version_tuple))
    return 0


def cmd_download_apkpure(args: argparse.Namespace) -> int:
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    apkeep_bin = str(Path(args.apkeep).resolve())
    app_spec = f"{args.package}@{args.version}" if args.version else args.package

    for attempt in range(1, args.max_attempts + 1):
        print(f"Attempt {attempt}/{args.max_attempts}: downloading {app_spec} from APKPure...")
        cmd = [
            apkeep_bin,
            "-a",
            app_spec,
            "-d",
            "apk-pure",
            "-o",
            "acknowledge_dangers=true",
            str(out_dir),
        ]
        res = subprocess.run(cmd, check=False)
        apk = find_downloaded_apk(out_dir)
        if res.returncode == 0 and apk is not None:
            print(
                f"Downloaded successfully on attempt {attempt}: "
                f"{apk.name} ({apk.stat().st_size} bytes)"
            )
            return 0
        print(
            f"Attempt {attempt}: APKPure download failed or produced no APK (exit={res.returncode}).",
            file=sys.stderr,
        )
        if attempt < args.max_attempts:
            time.sleep(args.retry_delay)

    print(
        f"Failed to download {app_spec} from APKPure after {args.max_attempts} attempts.",
        file=sys.stderr,
    )
    return 1


def main() -> int:
    parser = argparse.ArgumentParser(description="HSBC HK Reward+ APK fetcher")
    sub = parser.add_subparsers(dest="command", required=True)

    p_ver = sub.add_parser("play-version", help="Check live version string on Google Play HK")
    p_ver.add_argument("--package", required=True)
    p_ver.add_argument("--gl", default="hk")
    p_ver.set_defaults(func=cmd_play_version)

    p_ap_ver = sub.add_parser("apkpure-version", help="Resolve latest version available on APKPure")
    p_ap_ver.add_argument("--apkeep", required=True)
    p_ap_ver.add_argument("--package", required=True)
    p_ap_ver.set_defaults(func=cmd_apkpure_version)

    p_dl = sub.add_parser("download", help="Download APK directly from Google Play via apkeep")
    p_dl.add_argument("--apkeep", required=True)
    p_dl.add_argument("--package", required=True)
    p_dl.add_argument("--out-dir", required=True)
    p_dl.add_argument("--device", default="px_9a")
    p_dl.add_argument("--locale", default="zh_HK")
    p_dl.add_argument("--timezone", default="Asia/Hong_Kong")
    p_dl.add_argument("--max-attempts", type=int, default=6)
    p_dl.add_argument("--retry-delay", type=int, default=5)
    p_dl.set_defaults(func=cmd_download)

    p_dl_ap = sub.add_parser("download-apkpure", help="Download APK from APKPure via apkeep")
    p_dl_ap.add_argument("--apkeep", required=True)
    p_dl_ap.add_argument("--package", required=True)
    p_dl_ap.add_argument("--version", default="")
    p_dl_ap.add_argument("--out-dir", required=True)
    p_dl_ap.add_argument("--max-attempts", type=int, default=3)
    p_dl_ap.add_argument("--retry-delay", type=int, default=5)
    p_dl_ap.set_defaults(func=cmd_download_apkpure)

    p_verify = sub.add_parser("verify", help="Verify APK signature, cert fingerprint, and metadata")
    p_verify.add_argument("--apk", required=True)
    p_verify.add_argument("--expected-package", required=True)
    p_verify.add_argument("--expected-cert-sha256", required=True)
    p_verify.set_defaults(func=cmd_verify)

    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
