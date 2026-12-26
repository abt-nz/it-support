#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
# Build support.wxs with wixl and assert the MSI tables
# (ServiceInstall / ServiceControl / Registry / Upgrade / File / Component / Property / MsiFileHash /
# InstallExecuteSequence / CustomAction) against the PROTOCOL.md §F contract and the major-upgrade rules in support.wxs's
# header. Two modes: `docker` (default on a workstation without wixl/msitools: a throwaway container of the
# relay's base image) and `direct` (wixl and msiinfo from PATH: CI runners, where wixl/msitools are installed
# by the workflow). Nothing Windows is run:
# it proves the MSI is well-formed and carries the right rows, NOT that Windows installs it (the CI job
# msi-windows does that; acceptance on a real Windows 10/11 VM stays the operator checklist).
#
# Usage: build-msi-check.sh [--out <file.msi>] [--direct | --docker]
#          --out     keep the first built MSI at that path
#          --direct  run wixl/msiinfo from PATH (needs wixl >= 0.103 with the File/@DefaultVersion fix; no docker)
#          --docker  force the container mode
#        Without a flag: direct when CI=true or docker is absent, else docker.
# Env:   SUPPORT_MSI_CHECK_MODE    direct | docker    (same as the flags; the flag wins)
#        SUPPORT_MSI_CHECK_IMAGE   base image          (default python:3.12-slim@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76 = the relay's FROM, Debian 13,
#                                                      wixl 0.106; bookworm's wixl 0.101 ignores File/@DefaultVersion
#                                                      and misplaces RemoveExistingProducts, and fails here)
#        SUPPORT_MSI_CHECK_RMI=1   remove the image afterwards when THIS run pulled it
#        TMPDIR                    scratch parent      (default /tmp)
# Exit 0 = every assertion passed; non-zero = the first failing assertion is printed.
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
IMAGE="${SUPPORT_MSI_CHECK_IMAGE:-python:3.12-slim@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76}"  # keep = server/Dockerfile FROM
OUT=""
MODE="${SUPPORT_MSI_CHECK_MODE:-}"
while [[ $# -gt 0 ]]; do
	case "$1" in
	--out) OUT="${2:?--out needs a path}"; shift 2 ;;
	--direct) MODE=direct; shift ;;
	--docker) MODE=docker; shift ;;
	-h | --help) sed -n '2,25p' "$0"; exit 0 ;;
	*) echo "unknown arg: $1" >&2; exit 2 ;;
	esac
done

# The it-support brand: the same defaults as daemon/brand and the relay's brand_* settings (config.py). A second
# build with another brand proves the -D variables reach every row; the UpgradeCode defaults are mirrored here
# (support.wxs header, PROTOCOL.md §F).
UPGRADE_CODE="{5B30DBBC-A144-4A0E-9DF8-D0A90CA2698C}"
OTHER_UPGRADE_CODE="{3F2B7C1E-8D4A-4E65-9B0F-6A1C2D3E4F50}"
# Component GUIDs are fixed per brand: the late RemoveExistingProducts relies on old and new sharing them. Every
# brand, the default one included, gets its own pair derived from its UpgradeCode by the relay (Brand.component_guids), so two brands never share a GUID with different key paths.
COMPONENT_GUIDS="SupportService={BDBB3E62-89CE-58B1-92EA-106EF96CFF93},SupportEnroll={82FBFA08-9A6A-5C93-9CBF-03B5CECF374A}"
OTHER_COMPONENT_GUIDS="SupportService={3688A13E-B063-5E6A-A361-3129621F8826},SupportEnroll={658B7AE7-5153-5D68-861F-2A260BC4059E}"

if [[ -z "$MODE" ]]; then
	if [[ "${CI:-}" == true ]] || ! command -v docker >/dev/null; then MODE=direct; else MODE=docker; fi
fi
case "$MODE" in
direct) for t in wixl msiinfo python3; do command -v "$t" >/dev/null || { echo "!! $t not found (direct mode: apt install wixl msitools)" >&2; exit 1; }; done ;;
docker) command -v docker >/dev/null || { echo "!! docker not found" >&2; exit 1; } ;;
*) echo "!! SUPPORT_MSI_CHECK_MODE must be direct or docker, not '$MODE'" >&2; exit 2 ;;
esac
WORK="$(mktemp -d "${TMPDIR:-/tmp}/support-msi-check.XXXXXX")"
CNAME="support-msi-check-$$"
PULLED=0
if [[ "$MODE" == docker ]]; then docker image inspect "$IMAGE" >/dev/null 2>&1 || PULLED=1; fi
cleanup() {
	if [[ "$MODE" == docker ]]; then docker rm -f "$CNAME" >/dev/null 2>&1 || true; fi
	rm -rf "$WORK"
	if [[ "$PULLED" == 1 && "${SUPPORT_MSI_CHECK_RMI:-0}" == 1 ]]; then
		docker rmi "$IMAGE" >/dev/null 2>&1 || true
	fi
}
trap cleanup EXIT

mkdir -p "$WORK/bin" "$WORK/out"
printf 'MZ-not-a-real-exe' >"$WORK/bin/it-support.exe"
printf 'MZ-not-a-real-exe' >"$WORK/bin/acme-help.exe"
cp "$HERE/support.wxs" "$WORK/support.wxs"

# Three builds: same wxs; a and b differ in key/url/version (the key is per build), c is another brand
# (product, manufacturer, service, exe, UpgradeCode) — proves the preprocessor variables reach every row.
# The same script runs in both modes, in the work directory (relative paths).
read -r -d '' BUILD <<'BUILD_EOF' || true
	wixl --version
	# wixl 0.101 resolves File Source relative to cwd (absolute paths are rejected): BinDir is relative.
	BRAND=(-D "ProductName=IT Support" -D Manufacturer=it-support -D ServiceName=ItSupport -D ExeName=it-support.exe
		-D UpgradeCode=5B30DBBC-A144-4A0E-9DF8-D0A90CA2698C -D "RegistryProduct=IT Support"
		-D ServiceComponentGuid=BDBB3E62-89CE-58B1-92EA-106EF96CFF93 -D EnrollComponentGuid=82FBFA08-9A6A-5C93-9CBF-03B5CECF374A)
	# UploadsFolder has no default: a caller that does not pass it gets a build error, not another folder.
	if wixl -a x64 -D InstallKey=k -D EnrollUrl=https://1001.example.test/support -D ProductVersion=1.11.99 \
		-D FileVersion=26.11.10.1718 -D BinDir=bin "${BRAND[@]}" -o out/none.msi support.wxs >out/none.log 2>&1; then
		echo "!! support.wxs builds without UploadsFolder" >&2; exit 1
	fi
	grep -q UploadsFolder out/none.log || { echo "!! the build without UploadsFolder failed for another reason" >&2; cat out/none.log >&2; exit 1; }
	wixl -a x64 -D InstallKey=Key_A-1 -D EnrollUrl=https://1001.example.test:8443/support \
		-D ProductVersion=1.11.100 -D FileVersion=26.11.10.1718 -D BinDir=bin "${BRAND[@]}" -D "UploadsFolder=IT Support Uploads" -o out/a.msi support.wxs
	wixl -a x64 -D InstallKey=Key_B-2 -D EnrollUrl=https://1002.example.test:8443/support \
		-D ProductVersion=1.11.101 -D FileVersion=26.11.11.501 -D BinDir=bin "${BRAND[@]}" -D "UploadsFolder=IT Support Uploads" -o out/b.msi support.wxs
	wixl -a x64 -D InstallKey=Key_C-3 -D EnrollUrl=https://1003.example.test:8443/support \
		-D ProductVersion=1.11.102 -D FileVersion=26.11.12.7 -D BinDir=bin \
		-D "ProductName=Acme Help" -D Manufacturer=Acme -D ServiceName=AcmeHelp -D ExeName=acme-help.exe \
		-D UpgradeCode=3F2B7C1E-8D4A-4E65-9B0F-6A1C2D3E4F50 \
		-D ServiceComponentGuid=3688A13E-B063-5E6A-A361-3129621F8826 -D EnrollComponentGuid=658B7AE7-5153-5D68-861F-2A260BC4059E \
		-D RegistryProduct=Help -D "UploadsFolder=Acme Help Uploads" -o out/c.msi support.wxs
	for m in a b c; do
		mkdir -p out/$m
		for t in ServiceInstall ServiceControl Registry Upgrade File Component Directory Property \
			LaunchCondition InstallExecuteSequence InstallUISequence MsiFileHash AppSearch RegLocator CustomAction; do
			msiinfo export out/$m.msi $t >out/$m/$t.idt
		done
	done
BUILD_EOF

echo ">> wixl build, mode $MODE"
if [[ "$MODE" == docker ]]; then
	echo ">> image $IMAGE (container $CNAME)"
	docker run --rm --name "$CNAME" -v "$WORK:/w" -w /w "$IMAGE" bash -euc '
		export DEBIAN_FRONTEND=noninteractive
		apt-get update -qq >/dev/null
		apt-get install -y -qq wixl msitools >/dev/null
		'"$BUILD"'
		chmod -R a+rwX /w
	'
else
	(cd "$WORK" && bash -euc "$BUILD")
fi

[[ -s "$WORK/out/a.msi" && -s "$WORK/out/b.msi" && -s "$WORK/out/c.msi" ]] || { echo "!! wixl produced no MSI" >&2; exit 1; }

python3 - "$WORK/out" "$UPGRADE_CODE" "$COMPONENT_GUIDS" "$OTHER_UPGRADE_CODE" "$OTHER_COMPONENT_GUIDS" <<'PY'
import sys, pathlib

out = pathlib.Path(sys.argv[1])
upgrade_code = sys.argv[2]
component_guids = dict(kv.split("=", 1) for kv in sys.argv[3].split(","))
other_upgrade_code = sys.argv[4]
other_component_guids = dict(kv.split("=", 1) for kv in sys.argv[5].split(","))
fails = []
# the uninstall of the folder for uploaded programs, as the MSI must carry it (support.wxs writes `$$` for this `$`)
CONDITION = 'Installed AND REMOVE="ALL" AND NOT UPGRADINGPRODUCTCODE AND ALLUSERS=1 AND $SupportService=2'
# the refusal of a repair that could put the packaged exe over a newer one, and its message ({} is the product)
REPAIR_CONDITION = ('NOT Installed OR (REMOVE="ALL" AND NOT (REINSTALL OR ADDSOURCE OR ADDDEFAULT OR ADVERTISE '
                    'OR COMPADDLOCAL OR COMPADDSOURCE OR COMPADDDEFAULT OR FILEADDLOCAL OR FILEADDSOURCE OR FILEADDDEFAULT)) '
                    'OR NOT (REINSTALLMODE ~>< "a" OR REINSTALLMODE ~>< "d")')
REPAIR_MESSAGE = "This repair mode can replace a newer {} with an older one. Run an ordinary repair instead (msiexec /fomus)."


def check(cond, msg):
    print(("ok   " if cond else "FAIL ") + msg)
    if not cond:
        fails.append(msg)


def table(which, name):
    """idt -> list of dicts keyed by the column names (rows after the 3 header lines)."""
    lines = (out / which / f"{name}.idt").read_text().splitlines()
    cols = lines[0].split("\t")
    return [dict(zip(cols, ln.split("\t"))) for ln in lines[3:] if ln.strip()]


for which, key, url, ver, fver, product, maker, service, exe, ucode, regkey, guids, uploads in (
    ("a", "Key_A-1", "https://1001.example.test:8443/support", "1.11.100", "26.11.10.1718",
     "IT Support", "it-support", "ItSupport", "it-support.exe", upgrade_code, "IT Support", component_guids, "IT Support Uploads"),
    ("b", "Key_B-2", "https://1002.example.test:8443/support", "1.11.101", "26.11.11.501",
     "IT Support", "it-support", "ItSupport", "it-support.exe", upgrade_code, "IT Support", component_guids, "IT Support Uploads"),
    ("c", "Key_C-3", "https://1003.example.test:8443/support", "1.11.102", "26.11.12.7",
     "Acme Help", "Acme", "AcmeHelp", "acme-help.exe", other_upgrade_code, "Help", other_component_guids,  # subkey differs from the product name
     "Acme Help Uploads"),
):
    p = f"[{which}] "
    si = table(which, "ServiceInstall")
    check(len(si) == 1, p + "exactly one ServiceInstall row")
    s = si[0]
    check(s["Name"] == service, p + f"service name {service}")
    check(s["DisplayName"] == product, p + f"display name {product!r}")
    check(s["StartName"] == "LocalSystem", p + "account LocalSystem")
    check(s["StartType"] == "2", p + "start type auto (2)")
    check(s["ServiceType"] == "16", p + "service type own process (16)")
    check(s["Component_"] == "SupportService", p + "service owned by the exe component")

    sc = table(which, "ServiceControl")
    check(len(sc) == 1 and sc[0]["Name"] == service, p + f"one ServiceControl row for {service}")
    ev = int(sc[0]["Event"])
    # msidbServiceControlEvent: StartInstall 1, StopInstall 2, StopUninstall 32, DeleteUninstall 128
    check(ev & 1, p + "service started on install")
    check(ev & 2, p + "service stopped on install (upgrade over a running exe)")
    check(ev & 32, p + "service stopped on uninstall")
    check(ev & 128, p + "service deleted on uninstall")
    check(sc[0]["Wait"] == "1", p + "ServiceControl waits")

    reg = {r["Name"]: r for r in table(which, "Registry")}
    check(set(reg) == {"EnrollUrl", "EnrollKey"}, p + "Registry rows are exactly EnrollUrl + EnrollKey")
    for n, v in (("EnrollUrl", url), ("EnrollKey", key)):
        check(reg[n]["Root"] == "2" and reg[n]["Key"] == f"SOFTWARE\\{maker}\\{regkey}",
              p + f"{n} lives in HKLM\\SOFTWARE\\{maker}\\{regkey}")
        check(reg[n]["Value"] == v, p + f"{n} value from the preprocessor variable")

    comps = {c["Component"]: c for c in table(which, "Component")}
    check(all(int(c["Attributes"]) & 256 for c in comps.values()), p + "all components are 64-bit")
    check({n: c["ComponentId"] for n, c in comps.items()} == guids, p + "component GUIDs are the brand's fixed ones")

    files = table(which, "File")
    check(len(files) == 1 and files[0]["FileName"] == exe, p + f"one File: {exe}")
    # An unversioned File row never replaces the versioned exe on disk: the component is skipped on upgrade.
    check(files[0]["Version"] == fver, p + f"File.Version is the FileVersion variable ({files[0]['Version']!r})")
    check(not table(which, "MsiFileHash"), p + "no MsiFileHash row (the exe is versioned)")
    dirs = {d["Directory"]: d for d in table(which, "Directory")}
    check(comps["SupportService"]["Directory_"] == "INSTALLDIR"
          and dirs["INSTALLDIR"]["DefaultDir"] == product
          and dirs["INSTALLDIR"]["Directory_Parent"] == "ProgramFiles64Folder",
          p + f"installs to ProgramFiles64Folder\\{product}")

    props = {r["Property"]: r["Value"] for r in table(which, "Property")}
    check(props.get("UpgradeCode") == ucode, p + "UpgradeCode is the brand's GUID")
    check(props.get("Manufacturer") == maker and props.get("ProductName") == product, p + "Manufacturer and ProductName from the variables")
    check(props.get("ProductVersion") == ver, p + "ProductVersion from the variable")
    check(props.get("ALLUSERS") == "1", p + "per-machine install (ALLUSERS=1)")

    up = table(which, "Upgrade")
    check(any(u["UpgradeCode"] == ucode and u["ActionProperty"] == "WIX_UPGRADE_DETECTED" for u in up),
          p + "MajorUpgrade detect row on the fixed UpgradeCode")
    seqn = {r["Action"]: int(r["Sequence"]) for r in table(which, "InstallExecuteSequence")}
    seq = list(seqn)
    check("RemoveExistingProducts" in seq, p + "RemoveExistingProducts scheduled (major upgrade)")
    check({"InstallServices", "StartServices", "StopServices", "DeleteServices"} <= set(seq),
          p + "service actions scheduled")
    # Late removal (support.wxs header): the new product installs, THEN the old one is removed in the same
    # transaction, so the shared components (exe, service, registry) keep a client and survive.
    rep_ = seqn.get("RemoveExistingProducts", -1)
    check(all(seqn.get(a, 10**6) < rep_ for a in ("InstallValidate", "InstallInitialize", "InstallFiles",
                                                   "InstallServices", "StartServices", "PublishProduct", "InstallExecute")),
          p + "RemoveExistingProducts after InstallExecute (old product removed after the new one is installed)")
    check(rep_ < seqn.get("InstallFinalize", -1)
          and not any(seqn.get("InstallExecute", 10**6) < n < seqn.get("InstallFinalize", -1)
                      for a, n in seqn.items() if a != "RemoveExistingProducts"),
          p + "InstallExecute -> RemoveExistingProducts -> InstallFinalize, nothing in between")
    lc = [r["Description"] for r in table(which, "LaunchCondition")]
    check(any("64-bit" in d for d in lc), p + "64-bit Windows launch condition")
    cond = [r["Condition"] for r in table(which, "LaunchCondition")]
    check("Installed OR NOT WINDOWSBUILD OR WINDOWSBUILD >= 10240" in cond, p + "Windows 10 / Server 2016 launch condition")
    refusals = [(r["Condition"], r["Description"]) for r in table(which, "LaunchCondition") if "REINSTALLMODE" in r["Condition"]]
    check(refusals == [(REPAIR_CONDITION, REPAIR_MESSAGE.format(product))],
          p + f"the launch condition of the repair modes and its message ({refusals})")
    found = {r["Property"]: r["Signature_"] for r in table(which, "AppSearch")}
    loc = {r["Signature_"]: r for r in table(which, "RegLocator")}.get(found.get("WINDOWSBUILD"), {})
    check(loc.get("Root") == "2" and loc.get("Key") == "SOFTWARE\\Microsoft\\Windows NT\\CurrentVersion"
          and loc.get("Name") == "CurrentBuildNumber", p + "WINDOWSBUILD is read from the registry")
    check(0 < seqn.get("AppSearch", -1) < seqn.get("LaunchConditions", -1), p + "AppSearch before LaunchConditions")
    uin = {r["Action"]: int(r["Sequence"]) for r in table(which, "InstallUISequence")}
    check(0 < uin.get("AppSearch", -1) < uin.get("LaunchConditions", -1), p + "AppSearch before LaunchConditions (UI sequence)")

    ca = {r["Action"]: (r["Type"], r["Source"], r["Target"]) for r in table(which, "CustomAction")}
    check(ca == {"SetUploadsCmd": ("51", "UploadsCmdExe", "[System64Folder]cmd.exe"),
                 "RemoveUploadsFolder": ("3186", "UploadsCmdExe", f'/d /c rd /s /q "[ProgramFiles64Folder]{uploads}"')},
          p + f"exactly the two custom actions of the uninstall, for {uploads!r}")
    conds = {r["Action"]: r["Condition"] for r in table(which, "InstallExecuteSequence")}
    check(conds.get("RemoveUploadsFolder") == CONDITION and conds.get("SetUploadsCmd") == "", p + "condition of the folder's removal")
    check((seqn.get("SetUploadsCmd"), seqn.get("RemoveUploadsFolder")) == (3540, 3550), p + "sequence numbers of the folder's removal")
    check(0 < seqn.get("InstallInitialize", -1) < seqn.get("StopServices", -1) < seqn.get("DeleteServices", -1)
          < seqn.get("RemoveFiles", -1) < 3540 and 3550 < seqn.get("InstallFiles", -1) and seqn.get("RemoveFolders", 3600) > 3550,
          p + "the folder goes after the service and the files")
    check(not {"SetUploadsCmd", "RemoveUploadsFolder"} & set(uin), p + "the folder's removal is not in the UI sequence")
    check("UploadsCmdExe" not in props and "UploadsCmdExe" not in props.get("SecureCustomProperties", ""),
          p + "the property of cmd.exe stays private")

pa = {r["Property"]: r["Value"] for r in table("a", "Property")}
pb = {r["Property"]: r["Value"] for r in table("b", "Property")}
check(pa["ProductCode"] != pb["ProductCode"], "ProductCode differs per build (Id=*)")
check(pa["UpgradeCode"] == pb["UpgradeCode"], "UpgradeCode identical across builds of one brand")
pc = {r["Property"]: r["Value"] for r in table("c", "Property")}
check(pc["UpgradeCode"] != pa["UpgradeCode"], "another brand has its own UpgradeCode")
check(not set(component_guids.values()) & set(other_component_guids.values()), "another brand shares no component GUID")

# Known wixl 0.101 limit, asserted so a wixl upgrade that changes it is noticed: equal versions are
# NOT matched by the generated MajorUpgrade row (VersionMax exclusive). The relay makes
# ProductVersion strictly increase per build, so equal versions do not occur; this asserts the wixl limit.
ua = [u for u in table("a", "Upgrade") if u["ActionProperty"] == "WIX_UPGRADE_DETECTED"][0]
check(int(ua["Attributes"]) & 256 == 0, "equal-version upgrade is NOT detected (documented: bump ProductVersion)")

if fails:
    print(f"\n{len(fails)} assertion(s) failed", file=sys.stderr)
    sys.exit(1)
print("\nall MSI assertions passed")
PY

if [[ -n "$OUT" ]]; then
	cp "$WORK/out/a.msi" "$OUT"
	echo ">> kept $OUT"
fi
