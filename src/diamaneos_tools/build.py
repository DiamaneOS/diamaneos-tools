"""Fail-closed verification of the declared Android build environment."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import platform
import re
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET
from . import process


ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG = ROOT / "config" / "build-environment-fp6.json"
SHA1_RE = re.compile(r"^[0-9a-f]{40}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
SAFE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,127}$")
# A manifest branch, or a tag as refs/tags/NAME.
MANIFEST_REF_RE = re.compile(r"^(?:refs/tags/)?[A-Za-z0-9][A-Za-z0-9._/-]{0,127}$")
# A release number as GrapheneOS's: the release date and a two-digit serial. Each
# release has a signed tag with that name in the manifest.
RELEASE_RE = re.compile(r"^20[0-9]{2}(0[1-9]|1[0-2])(0[1-9]|[12][0-9]|3[01])[0-9]{2}$")
MAX_CONFIG_BYTES = 262_144
MAX_MANIFEST_BYTES = 16 * 1024 * 1024
MAX_COMMAND_OUTPUT_BYTES = 16 * 1024 * 1024


class BuildError(RuntimeError):
    """A bounded build-input verification failure."""


def sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    try:
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
    except OSError:
        raise BuildError(f"unable to read required file: {path}") from None
    return digest.hexdigest()


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise BuildError("configuration contains a duplicate JSON key")
        result[key] = value
    return result


def load_config(path: Path) -> tuple[dict, bytes]:
    try:
        with path.open("rb") as stream:
            raw = stream.read(MAX_CONFIG_BYTES + 1)
    except OSError:
        raise BuildError("unable to read build-environment configuration") from None
    if len(raw) > MAX_CONFIG_BYTES:
        raise BuildError("build-environment configuration exceeds its byte limit")
    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object,
                           parse_constant=lambda _value: (_ for _ in ()).throw(
                               BuildError("configuration contains a non-finite number")))
    except BuildError:
        raise
    except (UnicodeError, ValueError, RecursionError):
        raise BuildError("build-environment configuration is invalid") from None
    if not isinstance(value, dict):
        raise BuildError("build-environment configuration must be an object")
    return value, raw


def _require_keys(value, expected, label):
    if not isinstance(value, dict) or set(value) != set(expected):
        raise BuildError(f"{label} fields do not match the supported schema")


def _require_sha(value, label, expression=SHA256_RE):
    if not isinstance(value, str) or expression.fullmatch(value) is None:
        raise BuildError(f"{label} is not an immutable digest")


def validate_config(config: dict) -> None:
    expected_root = {
        "schema_version", "environment_id", "scope", "upstream", "host",
        "workspace", "project_inputs", "device_inputs", "build",
    }
    if "manifest" in config:
        # Manifest mode: the source is the DiamaneOS manifest at a branch (or
        # tag), optionally pinned to one manifest commit. "upstream" then
        # records the GrapheneOS release the manifest is based on and pins
        # the repo tool.
        expected_root.add("manifest")
        manifest = config["manifest"]
        if (not isinstance(manifest, dict) or not {"url", "branch"} <= set(manifest)
                or not set(manifest) <= {"url", "branch", "revision"}):
            raise BuildError("manifest fields do not match the supported schema")
        url = manifest["url"]
        if (not isinstance(url, str) or not url.startswith("https://") or len(url) > 512
                or any(c.isspace() for c in url)):
            raise BuildError("manifest URL must use HTTPS")
        branch = manifest["branch"]
        if (not isinstance(branch, str) or not MANIFEST_REF_RE.fullmatch(branch) or ".." in branch
                or "//" in branch or branch.endswith(("/", ".lock"))):
            raise BuildError("manifest branch is invalid")
        if "revision" in manifest:
            _require_sha(manifest["revision"], "manifest revision", SHA1_RE)
    _require_keys(config, expected_root, "configuration")
    if config["schema_version"] != 1:
        raise BuildError("unsupported build-environment schema version")
    if not isinstance(config["environment_id"], str) or not SAFE_ID_RE.fullmatch(
            config["environment_id"]):
        raise BuildError("invalid environment id")
    if not isinstance(config["scope"], str) or not config["scope"]:
        raise BuildError("environment scope is missing")

    common_upstream_keys = {
        "manifest_url", "default_manifest_sha256", "project_count",
        "project_map_format", "allowed_signers_url",
        "allowed_signers_sha256", "signer_identity", "signer_key_fingerprint",
        "repo_tool", "release_scope", "verified_on",
    }
    tagged_upstream_keys = common_upstream_keys | {
        "release_tag", "release_ref", "tag_object", "peeled_commit",
        "project_map_sha256",
    }
    branch_upstream_keys = common_upstream_keys | {
        "branch", "branch_ref", "commit",
    }
    upstream = config["upstream"]
    if isinstance(upstream, dict) and "branch" in upstream and "release_tag" not in upstream:
        _require_keys(upstream, branch_upstream_keys, "upstream")
        if not isinstance(upstream["branch"], str) or not SAFE_ID_RE.fullmatch(upstream["branch"]):
            raise BuildError("upstream branch is invalid")
        if upstream["branch_ref"] != "refs/heads/" + upstream["branch"]:
            raise BuildError("branch ref is not bound to the declared branch")
        _require_sha(upstream["commit"], "upstream commit", SHA1_RE)
        for field in ("default_manifest_sha256", "allowed_signers_sha256"):
            _require_sha(upstream[field], f"upstream {field}")
    else:
        _require_keys(upstream, tagged_upstream_keys, "upstream")
        if upstream["release_ref"] != "refs/tags/" + upstream["release_tag"]:
            raise BuildError("release ref is not bound to the declared tag")
        for field in ("tag_object", "peeled_commit"):
            _require_sha(upstream[field], f"upstream {field}", SHA1_RE)
        for field in ("default_manifest_sha256", "project_map_sha256",
                      "allowed_signers_sha256"):
            _require_sha(upstream[field], f"upstream {field}")
    if (not isinstance(upstream["project_count"], int)
            or upstream["project_count"] < 1):
        raise BuildError("upstream project count is invalid")
    if not upstream["manifest_url"].startswith("https://"):
        raise BuildError("manifest URL must use HTTPS")
    if not upstream["allowed_signers_url"].startswith("https://"):
        raise BuildError("allowed-signers URL must use HTTPS")
    repo_tool = upstream["repo_tool"]
    _require_keys(repo_tool, {
        "url", "release_tag", "tag_object", "peeled_commit", "verification",
    }, "repo tool")
    if not repo_tool["url"].startswith("https://"):
        raise BuildError("repo tool URL must use HTTPS")
    if not isinstance(repo_tool["release_tag"], str) or not SAFE_ID_RE.fullmatch(
            repo_tool["release_tag"]):
        raise BuildError("repo tool release tag is invalid")
    for field in ("tag_object", "peeled_commit"):
        _require_sha(repo_tool[field], f"repo tool {field}", SHA1_RE)
    if repo_tool["verification"] != "repo-launcher-gpg-required":
        raise BuildError("repo tool verification policy is invalid")

    host_keys = {
        "architecture", "os_id", "os_version_id", "upstream_support_status",
        "minimum_memory_bytes", "minimum_source_free_bytes",
        "minimum_build_free_bytes", "required_packages", "external_tools",
    }
    host = config["host"]
    _require_keys(host, host_keys, "host")
    for field in ("minimum_memory_bytes", "minimum_source_free_bytes",
                  "minimum_build_free_bytes"):
        if not isinstance(host[field], int) or host[field] <= 0:
            raise BuildError(f"host {field} is invalid")
    packages = host["required_packages"]
    if (not isinstance(packages, dict) or not packages
            or any(not isinstance(key, str) or not isinstance(value, str)
                   or not key or not value for key, value in packages.items())):
        raise BuildError("required package pins are invalid")
    tools = host["external_tools"]
    if not isinstance(tools, dict) or set(tools) != {"node", "npm", "corepack", "yarn"}:
        raise BuildError("external tool pins are invalid")
    _require_keys(tools["node"], {"version", "archive_sha256"}, "Node.js pin")
    _require_keys(tools["npm"], {"version"}, "npm pin")
    _require_keys(tools["corepack"], {"version"}, "Corepack pin")
    _require_keys(tools["yarn"], {
        "version", "npm_integrity", "source_lockfile_sha256",
    }, "Yarn pin")
    for name in ("node", "npm", "corepack", "yarn"):
        if not isinstance(tools[name]["version"], str) or not tools[name]["version"]:
            raise BuildError(f"external tool version is invalid: {name}")
    _require_sha(tools["node"].get("archive_sha256"), "Node.js archive")
    _require_sha(tools["yarn"].get("source_lockfile_sha256"), "Yarn lockfile")
    if not isinstance(tools["yarn"]["npm_integrity"], str) or not tools["yarn"][
            "npm_integrity"].startswith("sha512-"):
        raise BuildError("Yarn registry integrity is invalid")

    workspace_keys = {
        "source_subdirectory", "cache_subdirectory", "output_subdirectory",
        "roots_must_be_distinct", "source_and_output_must_not_be_nested",
        "cache_policy", "clean_build_policy",
    }
    workspace = config["workspace"]
    _require_keys(workspace, workspace_keys, "workspace")
    for field in ("source_subdirectory", "cache_subdirectory", "output_subdirectory"):
        part = Path(workspace[field])
        if part.is_absolute() or ".." in part.parts or not part.parts:
            raise BuildError(f"workspace {field} must be a safe relative path")
    if workspace["roots_must_be_distinct"] is not True:
        raise BuildError("workspace roots must be distinct")
    nesting_prohibited = workspace["source_and_output_must_not_be_nested"]
    if not isinstance(nesting_prohibited, bool):
        raise BuildError("source/output nesting policy must be boolean")
    source_part = Path(workspace["source_subdirectory"])
    output_part = Path(workspace["output_subdirectory"])
    output_nested = _is_within(output_part, source_part)
    if nesting_prohibited and output_nested:
        raise BuildError("declared output contradicts the nesting policy")
    if not nesting_prohibited and not output_nested:
        raise BuildError("declared output must be nested below the source root")

    inputs = config["project_inputs"]
    if not isinstance(inputs, list) or not inputs:
        raise BuildError("project inputs must be a non-empty list")
    ids = set()
    for item in inputs:
        # A pin is optional: the tools commit already fixes these files, so
        # the public environment names them and build.json records their hashes.
        pinned = isinstance(item, dict) and "sha256" in item
        _require_keys(item, {"id", "repository_path"} | ({"sha256"} if pinned else set()), "project input")
        if not isinstance(item["id"], str) or not SAFE_ID_RE.fullmatch(item["id"]):
            raise BuildError("project input id is invalid")
        if item["id"] in ids:
            raise BuildError("project input ids are not unique")
        ids.add(item["id"])
        path = Path(item["repository_path"])
        if path.is_absolute() or ".." in path.parts or not path.parts:
            raise BuildError("project input path is unsafe")
        if pinned:
            _require_sha(item["sha256"], "project input hash")

    device = config["device_inputs"]
    _require_keys(device, {
        "selected_stock_build", "selected_stock_factory_sha256",
        "generated_input_manifest_required", "generated_input_manifest_status",
        "device_unique_material_allowed",
    }, "device inputs")
    _require_sha(device["selected_stock_factory_sha256"], "stock factory input")
    if device["generated_input_manifest_required"] is not True:
        raise BuildError("generated device-input manifest must be required")
    if device["device_unique_material_allowed"] is not False:
        raise BuildError("device-unique input material must be prohibited")

    build = config["build"]
    _require_keys(build, {
        "shell", "generic_qualification_target", "generic_qualification_command",
        "fp6_release_target", "production_signing_material_allowed",
    }, "build")
    if build["production_signing_material_allowed"] is not False:
        raise BuildError("production signing material must be prohibited")


def declared_identity(config: dict, raw: bytes, project_root: Path) -> dict:
    input_hashes = {}
    for item in config["project_inputs"]:
        path = project_root / item["repository_path"]
        observed = sha256_file(path)
        if "sha256" in item and observed != item["sha256"]:
            raise BuildError(f"project input hash mismatch: {item['id']}")
        input_hashes[item["id"]] = observed
    upstream = config["upstream"]
    identity = {
        "environment_config_sha256": sha256_bytes(raw),
        "environment_id": config["environment_id"],
        "repo_tool_tag_object": upstream["repo_tool"]["tag_object"],
        "repo_tool_commit": upstream["repo_tool"]["peeled_commit"],
        "project_inputs": input_hashes,
        "selected_stock_factory_sha256": config["device_inputs"][
            "selected_stock_factory_sha256"],
    }
    if "branch" in upstream and "release_tag" not in upstream:
        identity["manifest_branch"] = upstream["branch"]
        identity["manifest_commit"] = upstream["commit"]
        identity["default_manifest_sha256"] = upstream["default_manifest_sha256"]
    else:
        identity["manifest_tag_object"] = upstream["tag_object"]
        identity["manifest_commit"] = upstream["peeled_commit"]
        identity["project_map_sha256"] = upstream["project_map_sha256"]
    if "manifest" in config:
        identity["source_manifest"] = dict(config["manifest"])
    encoded = json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()
    identity["declared_build_identity_sha256"] = sha256_bytes(encoded)
    return identity


def _run(command, cwd=None, env=None, timeout=120) -> subprocess.CompletedProcess:
    result = process.run(command, timeout, MAX_COMMAND_OUTPUT_BYTES, cwd=cwd, env=env)
    if result["transport"] != "ok":
        raise BuildError(f"command failed closed: {command[0]}")
    return subprocess.CompletedProcess(command, result["returncode"],
                                       result["stdout"], result["stderr"])


def _read_os_release(path=Path("/etc/os-release")) -> dict:
    result = {}
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        raise BuildError("unable to read host OS identity") from None
    for line in lines:
        if "=" not in line or line.startswith("#"):
            continue
        key, value = line.split("=", 1)
        result[key] = value.strip().strip('"')
    return result


def verify_host(config: dict, thermal_check: Path) -> dict:
    host = config["host"]
    os_release = _read_os_release()
    if platform.machine() != host["architecture"]:
        raise BuildError("host architecture does not match the pin")
    if os_release.get("ID") != host["os_id"] or os_release.get("VERSION_ID") != host["os_version_id"]:
        raise BuildError("host operating system does not match the pin")

    package_names = sorted(host["required_packages"])
    query = _run(["dpkg-query", "-W", "-f=${binary:Package}\t${Version}\t${db:Status-Abbrev}\n",
                  *package_names])
    observed_packages = {}
    for raw_line in query.stdout.decode("utf-8", "strict").splitlines():
        package, version, status = raw_line.split("\t")
        if not status.startswith("ii"):
            raise BuildError(f"required package is not installed: {package}")
        observed_packages[package] = version
    if observed_packages != host["required_packages"]:
        raise BuildError("installed package versions do not match the environment pin")

    commands = {
        "node": ["node", "--version"],
        "npm": ["npm", "--version"],
        "corepack": ["corepack", "--version"],
        "yarn": ["yarn", "--version"],
    }
    observed_tools = {}
    for name, command in commands.items():
        expected = host["external_tools"][name]["version"]
        result = _run(command)
        observed = result.stdout.decode("utf-8", "strict").strip()
        if observed != expected:
            raise BuildError(f"external tool version mismatch: {name}")
        observed_tools[name] = observed

    memory_line = _run(["awk", "/^MemTotal:/ {print $2}", "/proc/meminfo"])
    try:
        memory_bytes = int(memory_line.stdout.decode().strip()) * 1024
    except ValueError:
        raise BuildError("unable to parse host memory") from None
    if memory_bytes < host["minimum_memory_bytes"]:
        raise BuildError("host memory is below the declared minimum")

    if (not thermal_check.is_absolute() or not thermal_check.is_file() or
            not os.access(thermal_check, os.X_OK)):
        raise BuildError("builder thermal-safety preflight is unavailable")
    resolved_thermal_check = thermal_check.resolve()
    for controlled_path in (resolved_thermal_check,
                            *resolved_thermal_check.parents):
        mode = controlled_path.stat().st_mode
        if controlled_path.stat().st_uid != 0 or mode & 0o022:
            raise BuildError(
                "builder thermal-safety path is not root-controlled")
    _run([str(resolved_thermal_check)], timeout=30)

    package_set = _run(["dpkg-query", "-W", "-f=${binary:Package}\t${Version}\n"])
    package_lines = sorted(package_set.stdout.decode("utf-8", "strict").splitlines())
    package_set_bytes = ("\n".join(package_lines) + "\n").encode()
    return {
        "architecture": platform.machine(),
        "os_id": os_release.get("ID"),
        "os_version_id": os_release.get("VERSION_ID"),
        "kernel": platform.release(),
        "memory_bytes": memory_bytes,
        "required_packages": observed_packages,
        "external_tools": observed_tools,
        "installed_package_set_sha256": sha256_bytes(package_set_bytes),
        "thermal_safety_preflight": "PASS",
    }


def _is_within(child: Path, parent: Path) -> bool:
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


def verify_workspace(config: dict, source: Path, cache: Path, output: Path,
                     require_empty_output: bool = False) -> dict:
    roots = [path.resolve() for path in (source, cache, output)]
    if len(set(roots)) != 3:
        raise BuildError("source, cache and output roots must be distinct")
    if _is_within(roots[0], roots[2]):
        raise BuildError("source root must not be nested below output")
    output_nested = _is_within(roots[2], roots[0])
    nesting_prohibited = config["workspace"][
        "source_and_output_must_not_be_nested"]
    if nesting_prohibited and output_nested:
        raise BuildError("source and output roots must not be nested")
    if not nesting_prohibited:
        source_part = Path(config["workspace"]["source_subdirectory"])
        output_part = Path(config["workspace"]["output_subdirectory"])
        nested_relative = output_part.relative_to(source_part)
        if roots[2] != (roots[0] / nested_relative).resolve():
            raise BuildError(
                "output root does not match its declared source-local path")
    for path in roots:
        if not path.is_dir() or path.is_symlink():
            raise BuildError(f"workspace root is absent or unsafe: {path}")
    if require_empty_output and next(roots[2].iterdir(), None) is not None:
        raise BuildError("clean-build output root is not empty")
    source_usage = shutil.disk_usage(roots[0])
    output_usage = shutil.disk_usage(roots[2])
    host = config["host"]
    if source_usage.free < host["minimum_source_free_bytes"]:
        raise BuildError("source filesystem free space is below the declared minimum")
    if output_usage.free < host["minimum_build_free_bytes"]:
        raise BuildError("output filesystem free space is below the declared minimum")
    if os.stat(roots[0]).st_dev == os.stat(roots[2]).st_dev:
        combined = host["minimum_source_free_bytes"] + host["minimum_build_free_bytes"]
        if source_usage.free < combined:
            raise BuildError("shared source/output filesystem lacks combined free space")
    return {
        "source_root": str(roots[0]),
        "cache_root": str(roots[1]),
        "output_root": str(roots[2]),
        "source_free_bytes": source_usage.free,
        "output_free_bytes": output_usage.free,
        "source_output_same_filesystem": os.stat(roots[0]).st_dev == os.stat(roots[2]).st_dev,
    }


def parse_project_map(xml_bytes: bytes) -> tuple[list[tuple[str, str, str, str]], str]:
    if len(xml_bytes) > MAX_MANIFEST_BYTES:
        raise BuildError("resolved manifest exceeds its byte limit")
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError:
        raise BuildError("resolved manifest is not valid XML") from None
    default = root.find("default")
    default_remote = default.get("remote") if default is not None else None
    rows = []
    paths = set()
    for project in root.findall("project"):
        name = project.get("name")
        path = project.get("path", name)
        remote = project.get("remote", default_remote)
        revision = project.get("revision")
        if not all(isinstance(value, str) and value for value in
                   (name, path, remote, revision)):
            raise BuildError("resolved manifest project is incomplete")
        if SHA1_RE.fullmatch(revision) is None:
            raise BuildError("resolved manifest contains a moving or non-commit revision")
        # The project map separates fields with tabs and rows with line breaks.
        if any(character in value for value in (name, path, remote) for character in "\t\n\r"):
            raise BuildError("resolved manifest project has a tab or line break")
        if (path.startswith("/") or ".." in Path(path).parts or str(PurePosixPath(path)) != path
                or path in paths):
            raise BuildError("resolved manifest contains an unsafe or duplicate path")
        paths.add(path)
        rows.append((path, name, remote, revision))
    if not rows:
        raise BuildError("resolved manifest contains no projects")
    rows.sort()
    encoded = "".join("\t".join(row) + "\n" for row in rows).encode()
    return rows, sha256_bytes(encoded)


def _manifest_exports(xml_bytes: bytes) -> list[tuple[str, str, str, str]]:
    """Bind repo-created files as well as project commits for the flat manifest."""
    if len(xml_bytes) > MAX_MANIFEST_BYTES:
        raise BuildError("manifest exceeds its byte limit")
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError:
        raise BuildError("manifest is not valid XML") from None
    if any(root.find(tag) is not None for tag in
           ("include", "extend-project", "remove-project")):
        raise BuildError("manifest composition needs an explicit export binding")
    exports, destinations = [], set()
    for project in root.findall("project"):
        project_path = project.get("path", project.get("name"))
        for entry in project:
            if entry.tag not in ("copyfile", "linkfile"):
                continue
            origin, destination = entry.get("src"), entry.get("dest")
            for value in (project_path, destination):
                if not _source_relative_path(value):
                    raise BuildError("manifest export has an unsafe path")
            if not (origin == "." and entry.tag == "linkfile") and not _source_relative_path(origin):
                raise BuildError("manifest export has an unsafe source")
            if destination in destinations:
                raise BuildError("manifest export destination is duplicated")
            destinations.add(destination)
            exports.append((entry.tag, project_path, origin, destination))
    return sorted(exports)


def _source_relative_path(value) -> bool:
    return (isinstance(value, str) and len(value) <= 4096
            and re.fullmatch(r"[A-Za-z0-9._+@/-]+", value) is not None
            and all(part not in ("", ".", "..") for part in value.split("/")))


# Where GrapheneOS's build guide keeps the signing keys, in the source root. Signing reads them, the
# build does not, so a build that is not official takes them as no source input while the directory
# holds only key files.
SIGNING_KEYS = "keys"
KEY_FILE = re.compile(r"[A-Za-z0-9_.-]+\.(?:pk8|pem|bin|pub)|id_ed25519|id_ecdsa")


def _holds_only_keys(directory: Path) -> bool:
    if directory.is_symlink() or not directory.is_dir():
        return False
    for root, directories, files in os.walk(directory):
        if any((Path(root) / name).is_symlink() for name in directories + files):
            return False
        if not all(KEY_FILE.fullmatch(name) for name in files):
            return False
    return True


def verify_source_layout(config: dict, source: Path, rows, declared_xml: bytes,
                         resolved_xml: bytes, generated=frozenset(), strict: bool = True) -> list:
    """Reject undeclared inputs outside projects without traversing build output.

    Returns the undeclared paths. They, and local manifests, are errors when
    ``strict``. Otherwise local manifests are repo's business (their projects
    are in the resolved manifest) and the caller reports the paths.

    Git status covers each project's files. This covers the gaps between those
    projects and authenticates the manifest's copy/link files, which the project
    commit map alone does not describe: ``declared_xml`` is the manifest whose
    exports are expected (the signed release manifest, or in manifest mode the
    resolved manifest itself). ``generated`` names generated-input trees whose
    complete contents the caller has already verified against the bound
    generated-input descriptor. Nothing else outside projects is accepted.
    """
    source = source.resolve(strict=True)
    directory = source / ".repo/local_manifests"
    if directory.is_symlink() or (directory.exists() and not directory.is_dir()):
        raise BuildError("local manifest directory is invalid")
    if strict and directory.exists() and any(directory.iterdir()):
        raise BuildError("local manifests are not declared by this environment")
    exports = _manifest_exports(declared_xml)
    if exports != _manifest_exports(resolved_xml):
        raise BuildError("resolved manifest exports differ from the declared manifest")

    projects = {row[0] for row in rows}
    if any(not _source_relative_path(path) for path in projects):
        raise BuildError("source project path is unsafe")
    # All output generations in the declared top-level output container are
    # build artifacts. In particular a VTS subdirectory does not turn sibling
    # generic-build output into source input.
    excluded = {".repo"}
    workspace = config["workspace"]
    declared_source = Path(workspace["source_subdirectory"])
    declared_output = Path(workspace["output_subdirectory"])
    if _is_within(declared_output, declared_source):
        relative_output = declared_output.relative_to(declared_source)
        if not relative_output.parts:
            raise BuildError("source and output roots must be distinct")
        excluded.add(relative_output.parts[0])
    exported = {entry[3] for entry in exports}
    generated = set(generated)
    if any(not _source_relative_path(path) for path in generated):
        raise BuildError("generated input path is unsafe")
    if any(path == project or path.startswith(project + "/") or project.startswith(path + "/")
           for path in generated for project in projects | exported):
        raise BuildError("generated input overlaps a source project")
    if any(Path(path).parts[0] in excluded for path in projects | exported | generated):
        raise BuildError("declared source overlaps metadata or build output")
    containers = {parent.as_posix() for path in projects | exported | generated
                  for parent in Path(path).parents if parent != Path(".")}

    for project in projects:
        current = source / project
        while current != source:
            if current.is_symlink() or not current.is_dir():
                raise BuildError("source project has a missing or redirected directory")
            current = current.parent
    undeclared = []
    pending = [source]
    while pending:
        directory = pending.pop()
        for entry in directory.iterdir():
            relative = entry.relative_to(source).as_posix()
            if relative in excluded or relative in projects or relative in generated:
                if entry.is_symlink() or not entry.is_dir():
                    raise BuildError("source directory is redirected or not a directory")
            elif relative in exported:
                continue  # Contents and exact targets checked below.
            elif relative in containers and entry.is_dir() and not entry.is_symlink():
                pending.append(entry)
            elif relative == SIGNING_KEYS and not strict and _holds_only_keys(entry):
                continue
            else:
                undeclared.append(relative)
    undeclared.sort()
    if undeclared and strict:
        raise BuildError("source tree contains undeclared inputs outside its projects: " + _listed(undeclared))

    for kind, project, origin, destination in exports:
        expected = source / project / origin
        target = source / destination
        if not expected.exists() or not target.exists():
            raise BuildError("manifest export source or destination is missing")
        if not _is_within(expected.resolve(strict=True), source):
            raise BuildError("manifest export source escapes the checkout")
        if not _is_within(target.resolve(strict=True), source):
            raise BuildError("manifest export destination escapes the checkout")
        if kind == "linkfile":
            if not target.is_symlink() or target.resolve(strict=True) != expected.resolve(strict=True):
                raise BuildError("manifest linkfile target mismatch")
        elif (target.is_symlink() or not target.is_file() or not expected.is_file()
              or sha256_file(target) != sha256_file(expected)):
            raise BuildError("manifest copyfile content mismatch")
    return undeclared


def _listed(names, limit: int = 20) -> str:
    return ", ".join(names[:limit]) + (f" and {len(names) - limit} more" if len(names) > limit else "")


# Above this size, and inside an undeclared directory, a file counts by its
# size and time: reading everything a stray output tree holds is not worth it.
UNDECLARED_HASH_LIMIT = 64 * 1024 * 1024
UNDECLARED_DIRECTORY_ENTRIES = 20000


def undeclared_fingerprint(source: Path, paths) -> list:
    """What is at each undeclared path, so that a change there is a change of the source."""
    def stamp(path):
        status = path.lstat()
        return [status.st_size, status.st_mtime_ns]

    result = []
    for relative in paths:
        target = source / relative
        if target.is_symlink():
            result.append([relative, "link", os.readlink(target)])
        elif target.is_file():
            large = target.stat().st_size > UNDECLARED_HASH_LIMIT
            result.append([relative, "file", stamp(target) if large else sha256_file(target)])
        elif target.is_dir():
            entries = []
            for root, directories, files in os.walk(target):
                directories.sort()
                entries += [[(Path(root) / name).relative_to(target).as_posix(), *stamp(Path(root) / name)]
                            for name in sorted(files)]
                if len(entries) >= UNDECLARED_DIRECTORY_ENTRIES:
                    break
            result.append([relative, "directory", sha256_bytes(json.dumps(entries).encode())])
        else:
            result.append([relative, "other"])
    return result


def verify_manifest_checkout(config: dict, source: Path, allowed_signers: Path,
                             environment_sha256: str | None = None) -> dict:
    upstream = config["upstream"]
    signed_xml = verify_release_manifest(config, source, allowed_signers)
    repo_pin = upstream["repo_tool"]
    repo_tag = repo_pin["release_tag"]
    tag = upstream["release_tag"]
    manifests = source / ".repo" / "manifests"
    resolved = _run(["repo", "manifest", "-r"], cwd=source, timeout=300).stdout
    rows, project_map_sha256 = parse_project_map(resolved)
    base_rows, base_digest = parse_project_map(signed_xml)
    if len(base_rows) != upstream["project_count"] or base_digest != upstream["project_map_sha256"]:
        raise BuildError("signed upstream project map mismatch")
    if len(rows) != upstream["project_count"]:
        raise BuildError("resolved manifest project count mismatch")
    if project_map_sha256 != upstream["project_map_sha256"]:
        raise BuildError("resolved manifest project map mismatch")
    # Remote URLs affect where repo obtains source, even when commit pins match.
    remote_attributes = lambda data: sorted(tuple(sorted(e.attrib.items()))
                                           for e in ET.fromstring(data).findall("remote"))
    if remote_attributes(signed_xml) != remote_attributes(resolved):
        raise BuildError("resolved manifest remotes differ from declared sources")
    generated, descriptor_sha256 = verify_generated_inputs(source, environment_sha256)
    verify_source_layout(config, source, rows, signed_xml, resolved, generated)

    series, patched = patch_series(source, rows)
    verify_projects(source, rows, patched=patched)
    return {
        "patches": series,
        "patches_sha256": series["sha256"] if series else None,
        "repo_tool_release_tag": repo_tag,
        "repo_tool_tag_object": repo_pin["tag_object"],
        "repo_tool_commit": repo_pin["peeled_commit"],
        "repo_tool_signature_verification": "PASS",
        "release_tag": tag,
        "tag_object": upstream["tag_object"],
        "peeled_commit": upstream["peeled_commit"],
        "signature_verification": "PASS",
        "default_manifest_sha256": upstream["default_manifest_sha256"],
        "resolved_project_count": len(rows),
        "resolved_project_map_sha256": project_map_sha256,
        "source_clean": True,
        "source_layout_verified": True,
        "generated_inputs": sorted(generated),
        "generated_input_descriptor_sha256": descriptor_sha256,
    }


def repo_manifest(source: Path, resolved: bool = True) -> bytes:
    """``repo manifest`` of a checkout. ``resolved`` adds -r (each project at its checked-out commit)."""
    return _run(["repo", "manifest", *(["-r"] if resolved else [])], cwd=source, timeout=300).stdout


def _repo_keyring_env() -> dict:
    """The environment that checks signatures against the keyring of the repo launcher."""
    return os.environ | {"GNUPGHOME": str(Path.home() / ".repoconfig" / "gnupg")}


def fetch_repo_tool_pin(config: dict, source: Path) -> bool:
    """Fetch the pinned repo tool tag into a checkout whose repo tool lacks it.

    "repo init --repo-rev" resolves the pin only from what .repo/repo already
    has. The tag comes from the pinned origin and is stored only when it is
    the pinned tag object and commit with a good signature from the repo
    keyring. Returns whether it fetched.
    """
    repo_tool = source / ".repo" / "repo"
    if not repo_tool.is_dir():
        return False  # repo init clones the pinned origin.
    pin = config["upstream"]["repo_tool"]
    tag, tag_object, commit = pin["release_tag"], pin["tag_object"], pin["peeled_commit"]
    git = ["git", "-C", str(repo_tool)]

    def resolve(name):
        result = process.run(git + ["rev-parse", "--verify", "--quiet", name], 60, MAX_COMMAND_OUTPUT_BYTES)
        return result["stdout"].decode().strip() if result["transport"] == "ok" else None

    local = resolve(f"refs/tags/{tag}")
    if local not in (None, tag_object):
        raise BuildError(f"the repo tool checkout has a tag {tag} that is not the pinned tag object")
    if local and resolve(f"{commit}^{{commit}}") == commit:
        return False
    _run(git + ["-c", "http.version=HTTP/1.1", "fetch", "--quiet", "--no-tags", pin["url"], f"refs/tags/{tag}"],
         timeout=600)
    if resolve("FETCH_HEAD") != tag_object:
        raise BuildError(f"the repo tool tag {tag} at {pin['url']} is not the pinned tag object")
    if resolve(f"{tag_object}^{{tag}}") != tag_object or resolve(f"{tag_object}^{{commit}}") != commit:
        raise BuildError(f"the fetched repo tool tag {tag} does not point to the pinned commit")
    try:
        _run(git + ["verify-tag", tag_object], env=_repo_keyring_env())
    except BuildError:
        raise BuildError(f"the fetched repo tool tag {tag} has no good signature from the repo keyring") from None
    if not local:
        # Created only, never moved: an empty old value fails if the tag appeared meanwhile.
        _run(git + ["update-ref", f"refs/tags/{tag}", tag_object, ""])
    return True


def verify_repo_tool(config: dict, source: Path) -> dict:
    """Authenticate the pinned repo implementation of a checkout."""
    upstream = config["upstream"]
    repo_tool = source / ".repo" / "repo"
    repo_pin = upstream["repo_tool"]
    if not repo_tool.is_dir():
        raise BuildError("source checkout lacks the pinned repo implementation")
    repo_origin = _run(["git", "-C", str(repo_tool), "remote", "get-url", "origin"])
    if repo_origin.stdout.decode("utf-8", "strict").strip() != repo_pin["url"]:
        raise BuildError("repo implementation origin does not match the authoritative URL")
    repo_head = _run(["git", "-C", str(repo_tool), "rev-parse", "HEAD"])
    if repo_head.stdout.decode().strip() != repo_pin["peeled_commit"]:
        raise BuildError("repo implementation commit does not match the pin")
    repo_tag = repo_pin["release_tag"]
    repo_tag_object = _run([
        "git", "-C", str(repo_tool), "rev-parse", f"{repo_tag}^{{tag}}",
    ])
    if repo_tag_object.stdout.decode().strip() != repo_pin["tag_object"]:
        raise BuildError("repo implementation tag object does not match the pin")
    repo_peeled = _run([
        "git", "-C", str(repo_tool), "rev-parse", f"{repo_tag}^{{}}",
    ])
    if repo_peeled.stdout.decode().strip() != repo_pin["peeled_commit"]:
        raise BuildError("repo implementation tag commit does not match the pin")
    repo_status = _run(["git", "-C", str(repo_tool), "status", "--porcelain=v1",
                        "--untracked-files=all"]).stdout
    if repo_status:
        raise BuildError("repo implementation contains dirty or untracked content")
    _run(["git", "-C", str(repo_tool), "verify-tag", repo_tag], env=_repo_keyring_env())
    return {
        "repo_tool_release_tag": repo_tag,
        "repo_tool_tag_object": repo_pin["tag_object"],
        "repo_tool_commit": repo_pin["peeled_commit"],
        "repo_tool_signature_verification": "PASS",
    }


def check_repo_tool(config: dict, source: Path, strict: bool = True) -> tuple[dict, str | None]:
    """verify_repo_tool, or for a build that is not ``strict`` a note when the
    checkout uses another repo than the pinned one. A directory without a
    repo checkout is an error either way."""
    try:
        return verify_repo_tool(config, source), None
    except BuildError as error:
        if strict or not (source / ".repo" / "repo").is_dir():
            raise
        tag = config["upstream"]["repo_tool"]["release_tag"]
        unchecked = {"repo_tool_release_tag": None, "repo_tool_tag_object": None, "repo_tool_commit": None,
                     "repo_tool_signature_verification": "NOT CHECKED"}
        return unchecked, f"the checkout's repo tool is not the pinned {tag} ({error})"


def verify_pinned_revisions(declared_xml: bytes, rows, strict: bool = True) -> list:
    """Projects the manifest pins to a commit are checked out at that commit.

    Returns the projects that are not, or raises an error when ``strict``.

    ``repo manifest -r`` records each project's checked-out commit, so it
    cannot show a project moved off its pin. The declared manifest
    (``repo manifest``) names the pins. Projects that follow a branch or tag
    are not pinned here.
    """
    if len(declared_xml) > MAX_MANIFEST_BYTES:
        raise BuildError("manifest exceeds its byte limit")
    try:
        root = ET.fromstring(declared_xml)
    except ET.ParseError:
        raise BuildError("manifest is not valid XML") from None
    remotes = {remote.get("name"): remote.get("revision") for remote in root.findall("remote")}
    default = root.find("default")
    default = default.attrib if default is not None else {}
    resolved = {path: revision for path, _name, _remote, revision in rows}
    moved = []
    for project in root.findall("project"):
        path = project.get("path", project.get("name"))
        revision = (project.get("revision") or remotes.get(project.get("remote", default.get("remote")))
                    or default.get("revision"))
        if revision and SHA1_RE.fullmatch(revision) and resolved.get(path) != revision:
            moved.append(path)
    if moved and strict:
        raise BuildError("source projects are not at the commits the manifest pins: "
                         + ", ".join(moved[:20]))
    return moved


# The one line the DiamaneOS manifest adds to GrapheneOS's default.xml.
INCLUDE_LINE = re.compile(rb'^[ \t]*<include name="([A-Za-z0-9][A-Za-z0-9._-]{0,127}\.xml)" ?/>[ \t]*\n', re.M)


def _manifest_file(manifests: Path, name: str) -> bytes:
    path = manifests / name
    if path.is_symlink() or not path.is_file():
        raise BuildError(f"the manifest checkout has no plain {name}")
    data = path.read_bytes()
    if len(data) > MAX_MANIFEST_BYTES:
        raise BuildError(f"{name} exceeds its byte limit")
    return data


def _projects(root) -> tuple[dict, dict]:
    """path -> (name, remote, revision) and remote name -> fetch URL of a flat manifest."""
    remotes = {remote.get("name"): remote for remote in root.findall("remote")}
    default = root.find("default")
    default = default.attrib if default is not None else {}
    projects = {}
    for project in root.findall("project"):
        remote = project.get("remote", default.get("remote"))
        revision = (project.get("revision") or (remotes[remote].get("revision") if remote in remotes else None)
                    or default.get("revision"))
        path = project.get("path", project.get("name"))
        if path in projects:
            raise BuildError(f"the manifest has two projects at {path}")
        projects[path] = (project.get("name"), remote, revision)
    return projects, {name: remote.get("fetch") for name, remote in remotes.items()}


def verify_upstream_base(config: dict, source: Path, declared_xml: bytes) -> None:
    """The manifest is GrapheneOS's pinned release with the DiamaneOS changes in one included file.

    ``default.xml`` must be the release's signed file plus one include line.
    The included file may only add remotes and projects and remove projects.
    ``repo manifest`` (``declared_xml``) must read exactly that composition.
    """
    upstream = config["upstream"]
    tag = upstream.get("release_tag") or upstream["branch"]
    kind = "signed default.xml" if "release_tag" in upstream else "default.xml"
    manifests = source / ".repo" / "manifests"
    default_xml = _manifest_file(manifests, "default.xml")
    lines = list(INCLUDE_LINE.finditer(default_xml))
    base = default_xml[:lines[0].start()] + default_xml[lines[0].end():] if len(lines) == 1 else b""
    if len(lines) != 1 or sha256_bytes(base) != upstream["default_manifest_sha256"]:
        raise BuildError(f"default.xml is not GrapheneOS {tag}'s {kind} with one include line")
    name = lines[0].group(1).decode()
    try:
        root, included = ET.fromstring(base), ET.fromstring(_manifest_file(manifests, name))
    except ET.ParseError:
        raise BuildError(f"{name} is not valid XML") from None
    if included.tag != "manifest" or any(e.tag not in ("remote", "remove-project", "project") for e in included):
        raise BuildError(f"{name} may only add remotes and projects and remove projects")
    for element in included:
        if element.tag == "remote":
            if any(remote.get("name") == element.get("name") for remote in root.findall("remote")):
                raise BuildError(f"{name} redefines the remote {element.get('name')}")
            root.append(element)
        elif element.tag == "project":
            root.append(element)
        else:
            if not set(element.attrib) <= {"name", "path"}:
                raise BuildError(f"{name}: a remove-project line names more than a project and its path")
            removed = [p for p in root.findall("project") if p.get("name") == element.get("name")
                       and element.get("path", p.get("path", p.get("name"))) == p.get("path", p.get("name"))]
            if not removed:
                raise BuildError(f"{name} removes {element.get('name')}, which GrapheneOS {tag} does not have")
            for project in removed:
                root.remove(project)
    (expected, remotes), (read, read_remotes) = _projects(root), _projects(ET.fromstring(declared_xml))
    differ = sorted(path for path in expected.keys() | read.keys() if expected.get(path) != read.get(path))
    if differ or remotes != read_remotes or _manifest_exports(ET.tostring(root)) != _manifest_exports(declared_xml):
        raise BuildError(f"repo reads another manifest than GrapheneOS {tag} with {name}"
                         + (": " + _listed(differ) if differ else ""))


def _status_entries(checkout: Path, status: bytes):
    """(entry, path) for each entry of ``git status --porcelain=v1 -z``."""
    entries = iter(status.split(b"\0"))
    for entry in entries:
        if not entry:
            continue
        if any(code in entry[:2] for code in (b"R", b"C")):
            next(entries, None)  # The old path of a rename or copy.
        yield entry, checkout / os.fsdecode(entry[3:])


def changed_files(checkout: Path) -> list:
    """The files of a project's local changes that exist (not deleted ones)."""
    status = _run(["git", "-C", str(checkout), "status", "--porcelain=v1", "-z",
                   "--untracked-files=all"]).stdout
    return [path for _entry, path in _status_entries(checkout, status)
            if path.is_file() or path.is_symlink()]


def changes_digest(checkout: Path, status: bytes) -> str:
    """SHA-256 of a project's local changes as the build sees them.

    ``status`` is ``git status --porcelain=v1 -z``. Each changed path counts
    with its status and its current content: a file's SHA-256, a link's
    target, or a marker for a directory or a deleted path.
    """
    digest = hashlib.sha256()
    for entry, target in _status_entries(checkout, status):
        if target.is_symlink():
            content = b"link " + os.fsencode(os.readlink(target))
        elif target.is_file():
            content = b"file " + sha256_file(target).encode()
        else:
            content = b"directory" if target.is_dir() else b"absent"
        digest.update(entry + b"\0" + content + b"\0")
    return digest.hexdigest()


def patch_series(source: Path, rows, allow_modified: bool = False) -> tuple:
    """(record, patches by project) of the applied patch series, (None, {}) when the manifest has none.

    Fails unless every project the series names holds exactly the series'
    pinned changes, staged on its resolved commit (see patches.py).
    """
    from . import patches
    try:
        return patches.inspect(source, rows, allow_modified)
    except patches.PatchError as error:
        raise BuildError(str(error)) from None


def verify_projects(source: Path, rows, allow_modified: bool = False, patched: dict | None = None) -> dict:
    """Every project is checked out at its resolved commit.

    A project with local changes (changed, added or deleted files) fails,
    unless ``allow_modified``: then the result maps each such project to the
    digest of its changes. A revision mismatch and a changed manifest
    checkout always fail. For a project of the applied patch series
    (``patched``, from patch_series) the series' own staged changes are not
    local changes. Everything else in it is.
    """
    from . import patches
    patched = patched or {}
    dirty, modified = [], {}
    for path, _name, _remote, revision in rows:
        checkout = source / path
        if not checkout.is_dir():
            raise BuildError(f"source project is missing: {path}")
        head = _run(["git", "-C", str(checkout), "rev-parse", "HEAD"]).stdout.decode().strip()
        if head != revision:
            raise BuildError(f"source project revision mismatch: {path}")
        if path in patched:
            try:
                status = patches.local_status(checkout, patched[path])
            except patches.PatchError as error:
                raise BuildError(str(error)) from None
        else:
            status = _run(["git", "-C", str(checkout), "status", "--porcelain=v1", "-z",
                           "--untracked-files=all"]).stdout
        if not status:
            continue
        if allow_modified:
            modified[path] = changes_digest(checkout, status)
        else:
            dirty.append(path)
            if len(dirty) >= 20:
                break
    manifest_status = _run(["git", "-C", str(source / ".repo" / "manifests"), "status",
                            "--porcelain=v1", "--untracked-files=all"]).stdout
    if manifest_status:
        dirty.append(".repo/manifests")
    if dirty:
        raise BuildError("source checkout contains dirty or untracked content: "
                         + ", ".join(dirty))
    return modified


def with_release(config: dict, release: str) -> dict:
    """The environment with its manifest at the release tag refs/tags/RELEASE instead of its branch."""
    if not isinstance(release, str) or RELEASE_RE.fullmatch(release) is None:
        raise BuildError(f"{release} is not a release number, such as 2026102300")
    if "manifest" not in config:
        raise BuildError("the build environment does not declare a manifest")
    config = json.loads(json.dumps(config))
    config["manifest"]["branch"] = "refs/tags/" + release
    return config


def followed_release(source: Path) -> str | None:
    """The release a checkout follows after "repo init -b refs/tags/RELEASE", or None."""
    manifests = source / ".repo" / "manifests"
    if not manifests.is_dir():
        return None
    try:
        ref = _run(["git", "-C", str(manifests), "config", "--get", "branch.default.merge"]).stdout.decode().strip()
    except BuildError:
        return None
    release = ref.removeprefix("refs/tags/")
    return release if ref.startswith("refs/tags/") and RELEASE_RE.fullmatch(release) else None


def manifest_tag_object(source: Path, ref: str) -> str:
    """The tag object of the manifest's ``ref`` (refs/tags/NAME). A lightweight tag carries no signature."""
    manifests = str(source / ".repo" / "manifests")
    try:
        kind = _run(["git", "-C", manifests, "cat-file", "-t", ref]).stdout.decode().strip()
        tag_object = _run(["git", "-C", manifests, "rev-parse", "--verify", "-q", ref]).stdout.decode().strip()
    except BuildError:
        raise BuildError(f"the manifest checkout lacks {ref}") from None
    if kind != "tag" or SHA1_RE.fullmatch(tag_object) is None:
        raise BuildError(f"{ref} in the manifest checkout is not an annotated tag")
    return tag_object


def verify_manifest_repository(config: dict, source: Path, manifest_commit: str | None = None,
                               notes: list | None = None) -> str:
    """The manifest checkout follows the declared manifest. Returns its commit.

    With ``notes`` (a build that is not official) another origin URL, such as
    an SSH clone or a fork of the manifest, is appended there, not an error.

    The checkout must be at the head of the declared branch. A sync that
    reproduces a recorded resolved manifest passes the manifest commit that
    build recorded as ``manifest_commit``. The checkout must then be at that
    commit instead, because the branch may have moved since, and the commit
    must be in the branch's history.
    """
    manifest = config["manifest"]
    manifests = source / ".repo" / "manifests"
    if not manifests.is_dir():
        raise BuildError("source checkout lacks .repo/manifests")
    origin = _run(["git", "-C", str(manifests), "remote", "get-url", "origin"])
    if origin.stdout.decode("utf-8", "strict").strip() != manifest["url"]:
        if notes is None:
            raise BuildError("manifest origin does not match the declared manifest URL")
        notes.append("the manifest checkout's origin is not " + manifest["url"])
    head = _run(["git", "-C", str(manifests), "rev-parse", "HEAD"]).stdout.decode().strip()
    branch = manifest["branch"]
    reference = branch if branch.startswith("refs/tags/") else "refs/remotes/origin/" + branch
    try:
        expected = _run(["git", "-C", str(manifests), "rev-parse", "--verify", "-q",
                         reference + "^{commit}"]).stdout.decode().strip()
    except BuildError:
        expected = None
    if manifest_commit is None:
        if expected != head:
            release = followed_release(source)
            if release and branch != "refs/tags/" + release:
                raise BuildError(f"manifest checkout follows the release tag {release}, not {branch}. "
                                 f"Use --release {release}, or run repo init with -b {branch}")
            raise BuildError(f"manifest checkout is not at {branch}. Run repo init with -b {branch}")
    else:
        if not isinstance(manifest_commit, str) or SHA1_RE.fullmatch(manifest_commit) is None:
            raise BuildError("the recorded manifest commit is not a full commit id")
        if head != manifest_commit:
            raise BuildError(f"manifest checkout is not at the recorded manifest commit {manifest_commit}")
        try:
            if expected is None:
                raise BuildError("no branch reference")
            _run(["git", "-C", str(manifests), "merge-base", "--is-ancestor", manifest_commit, expected])
        except BuildError:
            raise BuildError(f"the recorded manifest commit {manifest_commit} is not in the history of "
                             f"{branch}") from None
    if "revision" in manifest and head != manifest["revision"]:
        raise BuildError("manifest checkout does not match the pinned manifest revision")
    return head


def verify_branch_checkout(config: dict, source: Path, environment_sha256: str | None = None,
                           resolved_path: Path | None = None, manifest_commit: str | None = None,
                           allow_modified: bool = False) -> dict:
    """Verify a checkout of the DiamaneOS manifest (manifest mode).

    The builder trusts the declared manifest branch: the resolved manifest
    (``repo manifest -r``) is the record of what was built. Every project
    must be clean at its resolved commit, a project the manifest pins to a
    commit must be at that commit, and nothing outside the projects,
    their copy/link files and the bound generated inputs may exist.
    ``resolved_path`` receives the resolved manifest. ``manifest_commit``
    replaces the branch-head check when the checkout reproduces a recorded
    resolved manifest (see verify_manifest_repository). With
    ``allow_modified``, projects with local changes pass and are listed in
    ``modified``, with ``modified_sha256`` binding their changes. A project
    the patch series names must carry exactly the series (``patches``).

    ``allow_modified`` is every build that is not official. For it, what an
    official build refuses beyond local changes passes and is listed in
    ``deviations``: another repo tool, another manifest origin, a remote
    without HTTPS, local manifests, pinned projects at another commit, and
    files between the projects.
    """
    if "manifest" not in config:
        raise BuildError("the build environment does not declare a manifest")
    strict = not allow_modified
    notes = []
    result, note = check_repo_tool(config, source, strict)
    if note:
        notes.append(note)
    manifest_commit = verify_manifest_repository(config, source, manifest_commit, None if strict else notes)
    resolved = _run(["repo", "manifest", "-r"], cwd=source, timeout=300).stdout
    rows, project_map_sha256 = parse_project_map(resolved)
    if any(not remote.get("fetch", "").startswith("https://")
           for remote in ET.fromstring(resolved).findall("remote")):
        if strict:
            raise BuildError("resolved manifest fetches from a remote without HTTPS")
        notes.append("the manifest fetches from a remote without HTTPS")
    declared = repo_manifest(source, resolved=False)
    moved = verify_pinned_revisions(declared, rows, strict)
    if moved:
        notes.append("projects are not at the commits the manifest pins: " + _listed(moved))
    try:
        verify_upstream_base(config, source, declared)
    except BuildError as error:
        if strict:
            raise
        notes.append(str(error))
    generated, descriptor_sha256 = verify_generated_inputs(source, environment_sha256)
    local_manifests = source / ".repo/local_manifests"
    if not strict and local_manifests.is_dir() and any(local_manifests.iterdir()):
        notes.append("local manifests are in use (.repo/local_manifests)")
    undeclared = verify_source_layout(config, source, rows, resolved, resolved, generated, strict)
    if undeclared:
        notes.append("files outside the manifest's projects: " + _listed(undeclared))
    # Binds the deviations like local changes: another set, or another content
    # of the undeclared files, is another source.
    deviations_sha256 = sha256_bytes(json.dumps(
        {"notes": notes, "undeclared": undeclared_fingerprint(source, undeclared)}, sort_keys=True).encode()) \
        if notes else None
    series, patched = patch_series(source, rows, allow_modified)
    modified = verify_projects(source, rows, allow_modified, patched)
    if resolved_path is not None:
        resolved_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = resolved_path.with_name(resolved_path.name + ".tmp")
        temporary.write_bytes(resolved)
        os.replace(temporary, resolved_path)
    branch = config["manifest"]["branch"]
    if branch.startswith("refs/tags/"):
        # Records which signed tag object the source came from.
        result["manifest_tag_object"] = manifest_tag_object(source, branch)
    result.update({
        "manifest_url": config["manifest"]["url"],
        "manifest_branch": branch,
        "manifest_commit": manifest_commit,
        "resolved_manifest_sha256": sha256_bytes(resolved),
        "resolved_project_count": len(rows),
        "resolved_project_map_sha256": project_map_sha256,
        "source_clean": not modified,
        "modified": sorted(modified),
        "modified_sha256": sha256_bytes(json.dumps(modified, sort_keys=True).encode()) if modified else None,
        "deviations": notes,
        "deviations_sha256": deviations_sha256,
        "patches": series,
        "patches_sha256": series["sha256"] if series else None,
        "source_layout_verified": True,
        "generated_inputs": sorted(generated),
        "generated_input_descriptor_sha256": descriptor_sha256,
    })
    return result


def verify_release_manifest(config: dict, source: Path, allowed_signers: Path) -> bytes:
    """Authenticate the repo tool and the signed release manifest in a checkout.

    Returns the signed tag's ``default.xml``.
    """
    upstream = config["upstream"]
    if "release_tag" not in upstream:
        raise BuildError("pre-release branch upstream has no signed release tag")

    if sha256_file(allowed_signers) != upstream["allowed_signers_sha256"]:
        raise BuildError("allowed-signers file hash mismatch")
    manifests = source / ".repo" / "manifests"
    if not manifests.is_dir():
        raise BuildError("source checkout lacks .repo/manifests")
    verify_repo_tool(config, source)
    origin = _run(["git", "-C", str(manifests), "remote", "get-url", "origin"])
    if origin.stdout.decode("utf-8", "strict").strip() != upstream["manifest_url"]:
        raise BuildError("manifest origin does not match the authoritative URL")
    tag = upstream["release_tag"]
    tag_object = _run(["git", "-C", str(manifests), "rev-parse", f"{tag}^{{tag}}"])
    if tag_object.stdout.decode().strip() != upstream["tag_object"]:
        raise BuildError("manifest tag object does not match the pin")
    peeled = _run(["git", "-C", str(manifests), "rev-parse", f"{tag}^{{}}"])
    if peeled.stdout.decode().strip() != upstream["peeled_commit"]:
        raise BuildError("manifest tag commit does not match the pin")
    manifest_head = _run(["git", "-C", str(manifests), "rev-parse", "HEAD"])
    if manifest_head.stdout.decode().strip() != upstream["peeled_commit"]:
        raise BuildError("manifest checkout HEAD does not match the signed release")
    signature = _run(["git", "-C", str(manifests), "-c",
                      f"gpg.ssh.allowedSignersFile={allowed_signers}",
                      "verify-tag", tag])
    signature_text = (signature.stdout + signature.stderr).decode("utf-8", "replace")
    if (upstream["signer_identity"] not in signature_text
            or upstream["signer_key_fingerprint"] not in signature_text):
        raise BuildError("manifest signature did not report the pinned signer")
    default_xml = _run(["git", "-C", str(manifests), "show", f"{tag}:default.xml"])
    if sha256_bytes(default_xml.stdout) != upstream["default_manifest_sha256"]:
        raise BuildError("signed tag default manifest hash mismatch")

    return default_xml.stdout


def verify_generated_inputs(source: Path, environment_sha256: str | None) -> tuple[set, str | None]:
    """Return the generated-input trees the bound descriptor accepts.

    Without a descriptor no generated tree is accepted, so the layout check
    rejects them as undeclared inputs. A descriptor must match the selected
    environment and the current recipes, and every tree its inventory.
    """
    descriptor = source / ".repo" / "diamaneos-generated-inputs.json"
    if not descriptor.exists() and not descriptor.is_symlink():
        return set(), None
    from . import product_inputs
    try:
        paths = product_inputs.verify_descriptor(source, environment_sha256)
    except (product_inputs.KernelError, OSError, ValueError, KeyError, TypeError) as error:
        raise BuildError("generated inputs do not match their descriptor: " + str(error)) from None
    return paths, sha256_file(descriptor)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="verify pinned build inputs and a clean source checkout")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument("--project-root", type=Path, default=ROOT)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--inputs-only", action="store_true",
                      help="validate declared cold-environment inputs without a host or checkout")
    mode.add_argument("--host-only", action="store_true",
                      help="validate the host and workspace before a source sync")
    parser.add_argument("--purpose", choices=("generic-qualification", "fp6"), default="fp6")
    parser.add_argument("--release", metavar="RELEASE",
                        help="check a checkout of the release tag refs/tags/RELEASE instead of the manifest branch")
    parser.add_argument("--source-root", type=Path)
    parser.add_argument("--cache-root", type=Path)
    parser.add_argument("--output-root", type=Path)
    parser.add_argument("--require-empty-output", action="store_true",
                        help="reject any existing build intermediate or result")
    parser.add_argument("--allowed-signers", type=Path)
    parser.add_argument(
        "--thermal-check", "--fan-check", dest="thermal_check", type=Path,
        default=None,
        help=("absolute executable which exits zero only when the build host's "
              "current thermal and cooling state is safe. Required for host "
              "and full preflight. --fan-check is a backwards-compatible alias"),
    )
    return parser


def main(argv=None) -> int:
    args = _parser().parse_args(argv)
    try:
        config, raw = load_config(args.config)
        validate_config(config)
        if args.release:
            config = with_release(config, args.release)
        identity = declared_identity(config, raw, args.project_root)
        status = ("INPUTS_IDENTIFIED" if args.inputs_only else
                  "HOST_READY" if args.host_only else "PASS")
        result = {
            "schema_version": 1,
            "status": status,
            "purpose": args.purpose,
            "identity": identity,
            "release_signing_material_present": None,
            "release_signing_material_policy": "prohibited-not-inspected",
        }
        if args.inputs_only:
            result["required_runtime_inputs"] = {
                "source_checkout": "required-for-full-preflight",
                "generated_device_input_manifest": config["device_inputs"][
                    "generated_input_manifest_status"],
            }
            if "manifest" in config:
                result["required_runtime_inputs"]["source_manifest"] = config["manifest"]
            else:
                result["required_runtime_inputs"]["allowed_signers_file"] = config[
                    "upstream"]["allowed_signers_sha256"]
            print(json.dumps(result, indent=2, sort_keys=True))
            return 0
        workspace_paths = (args.source_root, args.cache_root, args.output_root)
        if any(value is None for value in workspace_paths):
            raise BuildError("host/full preflight requires source, cache and output paths")
        if args.thermal_check is None:
            raise BuildError(
                "host/full preflight requires an explicit thermal-check path")
        result["host"] = verify_host(config, args.thermal_check)
        result["workspace"] = verify_workspace(
            config, args.source_root, args.cache_root, args.output_root,
            require_empty_output=args.require_empty_output)
        if args.host_only:
            print(json.dumps(result, indent=2, sort_keys=True))
            return 0
        if args.allowed_signers is None and "manifest" not in config:
            raise BuildError("full preflight requires an allowed-signers path")
        if args.purpose == "fp6" and config["device_inputs"][
                "generated_input_manifest_status"] != "verified":
            raise BuildError("FP6 generated device-input manifest is not verified")
        if "manifest" in config:
            result["source"] = verify_branch_checkout(config, args.source_root, sha256_bytes(raw))
        else:
            result["source"] = verify_manifest_checkout(
                config, args.source_root, args.allowed_signers, sha256_bytes(raw))
        runtime_identity = {
            "declared": identity["declared_build_identity_sha256"],
            "host_packages": result["host"]["installed_package_set_sha256"],
            "source_projects": result["source"]["resolved_project_map_sha256"],
            "purpose": args.purpose,
        }
        result["runtime_build_identity_sha256"] = sha256_bytes(
            json.dumps(runtime_identity, sort_keys=True, separators=(",", ":")).encode())
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0
    except BuildError as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 2
    except (OSError, RuntimeError):
        print("ERROR: unable to inspect build inputs safely", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
