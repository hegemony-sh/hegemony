# SPDX-FileCopyrightText: 2025-2026 Rexonix s.r.o.
# SPDX-FileContributor: Jakub Trávník <jakub.travnik@gmail.com>
#
# SPDX-License-Identifier: AGPL-3.0-or-later

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
UI_NGINX_PATH = REPO_ROOT / "apps" / "ui" / "nginx.conf"


def test_ui_nginx_resolves_api_service_at_request_time() -> None:
    config = UI_NGINX_PATH.read_text(encoding="utf-8")

    assert "resolver 127.0.0.11 valid=10s ipv6=off;" in config
    assert "set $api_upstream api:8000;" in config
    assert "rewrite ^/api/(.*)$ /$1 break;" in config
    assert "proxy_pass http://$api_upstream;" in config
    assert "proxy_pass http://api:8000/;" not in config


#: The location block for the managed-state routes (a regex; see the test below).
STATE_LOCATION = "~ ^/api/tf-states(/|$)"


def _location_body_limit_bytes(config: str, location: str) -> int:
    block = config.split(f"location {location} {{", 1)[1].split("\n    }", 1)[0]
    for line in block.splitlines():
        words = line.split("#", 1)[0].split()
        if words[:1] == ["client_max_body_size"]:
            value = words[1].rstrip(";")
            units = {"k": 1024, "m": 1024**2, "g": 1024**3}
            if value[-1].lower() in units:
                return int(value[:-1]) * units[value[-1].lower()]
            return int(value)
    return 1024**2  # nginx's default


def test_ui_nginx_accepts_a_state_of_the_largest_allowed_size() -> None:
    """A state pushed through the UI address must not hit an nginx limit below
    the largest HEGEMONY_TF_STATE_MAX_BYTES the platform accepts."""
    from packages.core.settings import Settings

    config = UI_NGINX_PATH.read_text(encoding="utf-8")
    field = Settings.model_fields["tf_state_max_bytes"]
    largest = next(item.le for item in field.metadata if getattr(item, "le", None) is not None)

    assert _location_body_limit_bytes(config, STATE_LOCATION) >= largest


def test_ui_nginx_state_location_does_not_redirect_the_state_list() -> None:
    """For a prefix location ending in "/", nginx answers the bare path with a
    301 to an absolute URL that drops the published port: the UI's list of
    states (GET /api/tf-states) then went to port 80 and was refused. The state
    routes are matched by a regex, which nginx never redirects."""
    config = UI_NGINX_PATH.read_text(encoding="utf-8")

    assert f"location {STATE_LOCATION} {{" in config
    assert re.match(STATE_LOCATION.removeprefix("~ "), "/api/tf-states")
    assert re.match(STATE_LOCATION.removeprefix("~ "), "/api/tf-states/core/state")
    assert not re.match(STATE_LOCATION.removeprefix("~ "), "/api/tf-statesx")
    assert "location /api/tf-states/ {" not in config


def test_ui_nginx_keeps_the_default_body_limit_for_other_api_routes() -> None:
    """Only the state routes take large bodies; the rest keep nginx's 1 MiB."""
    config = UI_NGINX_PATH.read_text(encoding="utf-8")

    assert _location_body_limit_bytes(config, "/api/") == 1024**2


#: The location block for file download links.
FILE_LINK_LOCATION = "^~ /api/dl/"


def test_ui_nginx_keeps_file_download_links_out_of_its_access_log() -> None:
    """The token in a download link's path is its only credential.

    The block is a "^~" prefix so that no regex location takes the request: the
    static-assets one would otherwise answer a link whose file name ends in
    .js or .png from the UI's own files.
    """
    config = UI_NGINX_PATH.read_text(encoding="utf-8")
    assert f"location {FILE_LINK_LOCATION} {{" in config
    block = config.split(f"location {FILE_LINK_LOCATION} {{", 1)[1].split("\n    }", 1)[0]
    assert "access_log off;" in block
    # An upstream failure is logged with the request line, token included.
    assert "error_log /dev/null;" in block
    assert "proxy_buffering off;" in block
    assert "rewrite ^/api/(.*)$ /$1 break;" in block


#: The location block for image archive uploads (a regex for both namespaces).
IMAGE_UPLOAD_LOCATION = "~ ^/api/(platform/)?images/transfers/upload$"


def test_ui_nginx_streams_image_archive_uploads_up_to_the_api_limit() -> None:
    """An image archive uploaded through the UI address must reach the API's own
    limit (HEGEMONY_REGISTRY_TRANSFER_MAX_UPLOAD_BYTES by default) before nginx's,
    and stream through instead of being copied to nginx's disk first."""
    from hegemony_registry.settings import RegistrySettings

    config = UI_NGINX_PATH.read_text(encoding="utf-8")
    assert f"location {IMAGE_UPLOAD_LOCATION} {{" in config
    pattern = IMAGE_UPLOAD_LOCATION.removeprefix("~ ")
    assert re.match(pattern, "/api/images/transfers/upload")
    assert re.match(pattern, "/api/platform/images/transfers/upload")
    assert not re.match(pattern, "/api/images/transfers")
    default = RegistrySettings.model_fields["transfer_max_upload_bytes"].default
    assert _location_body_limit_bytes(config, IMAGE_UPLOAD_LOCATION) > default
    block = config.split(f"location {IMAGE_UPLOAD_LOCATION} {{", 1)[1].split("\n    }", 1)[0]
    assert "proxy_request_buffering off;" in block


#: The location block for file repository uploads (a regex over the repository id).
FILE_UPLOAD_LOCATION = "~ ^/api/file-repositories/[^/]+/files/upload$"


def test_ui_nginx_streams_file_repository_uploads_up_to_the_api_limit() -> None:
    """A file uploaded to a file repository through the UI address (a software
    image of hundreds of megabytes) must reach the API's own limit
    (HEGEMONY_IMAGE_REPO_MAX_IMAGE_SIZE_BYTES by default) before nginx's, and
    stream through instead of being copied to nginx's disk first. Under
    location /api/ it hit nginx's 1 MiB default and failed with 413."""
    from packages.core.settings import Settings

    config = UI_NGINX_PATH.read_text(encoding="utf-8")
    assert f"location {FILE_UPLOAD_LOCATION} {{" in config
    pattern = FILE_UPLOAD_LOCATION.removeprefix("~ ")
    repo_id = "3f2b9c1e-7a4d-4e8b-9c0f-1a2b3c4d5e6f"
    assert re.match(pattern, f"/api/file-repositories/{repo_id}/files/upload")
    assert not re.match(pattern, f"/api/file-repositories/{repo_id}/files/import")
    assert not re.match(pattern, f"/api/file-repositories/{repo_id}/files/upload/x")
    assert not re.match(pattern, f"/api/file-repositories/{repo_id}/x/files/upload")
    default = Settings.model_fields["image_repo_max_image_size_bytes"].default
    assert _location_body_limit_bytes(config, FILE_UPLOAD_LOCATION) > default
    block = config.split(f"location {FILE_UPLOAD_LOCATION} {{", 1)[1].split("\n    }", 1)[0]
    assert "proxy_request_buffering off;" in block
    assert "rewrite ^/api/(.*)$ /$1 break;" in block


#: The location block for resumable (tus) uploads and their chunks.
RESUMABLE_UPLOAD_LOCATION = "~ ^/api/file-repositories/[^/]+/uploads(/[^/]+)?$"


def test_ui_nginx_streams_resumable_upload_chunks() -> None:
    """Each chunk of a resumable upload is a PATCH of 16 MiB from the UI: under
    location /api/ it would hit nginx's 1 MiB default with 413. The answer to
    the last chunk comes only once the API stored the whole file."""
    config = UI_NGINX_PATH.read_text(encoding="utf-8")
    assert f"location {RESUMABLE_UPLOAD_LOCATION} {{" in config
    pattern = RESUMABLE_UPLOAD_LOCATION.removeprefix("~ ")
    repo_id = "3f2b9c1e-7a4d-4e8b-9c0f-1a2b3c4d5e6f"
    upload_id = "9a8b7c6d-5e4f-4a3b-8c2d-1e0f9a8b7c6d"
    assert re.match(pattern, f"/api/file-repositories/{repo_id}/uploads")
    assert re.match(pattern, f"/api/file-repositories/{repo_id}/uploads/{upload_id}")
    assert not re.match(pattern, f"/api/file-repositories/{repo_id}/uploads/{upload_id}/x")
    assert not re.match(pattern, f"/api/file-repositories/{repo_id}/files/upload")
    assert _location_body_limit_bytes(config, RESUMABLE_UPLOAD_LOCATION) >= 64 * 1024**2
    block = config.split(f"location {RESUMABLE_UPLOAD_LOCATION} {{", 1)[1].split("\n    }", 1)[0]
    assert "proxy_request_buffering off;" in block
    assert "rewrite ^/api/(.*)$ /$1 break;" in block
    assert "proxy_read_timeout 3600s;" in block


def _access_log_format(config: str) -> str:
    """The text of the ``hegemony_json`` log format, its quoted parts joined."""
    body = config.split("log_format hegemony_json escape=json", 1)[1].split(";\n", 1)[0]
    return "".join(re.findall(r"'([^']*)'", body))


def test_ui_nginx_access_log_is_one_json_object_per_line() -> None:
    """The access log has the shape of the rest of the stack's logs, so the log
    shipper reads its level (deploy/compose/otel-collector/logs.yaml): JSON,
    with ts, level, logger and msg as packages/core/logging_setup.py writes."""
    import json

    config = UI_NGINX_PATH.read_text(encoding="utf-8")
    fmt = _access_log_format(config)
    assert "access_log /dev/stdout hegemony_json;" in config
    # The format must yield valid JSON once nginx fills in the variables;
    # escape=json makes every value safe inside a JSON string, so the numeric
    # ones stand in for numbers here and the rest for a plain word.
    numeric = {"$status", "$body_bytes_sent", "$request_time"}
    sample = re.sub(
        r"\$\w+",
        lambda m: "1" if m.group(0) in numeric else "x",
        fmt.replace('\\\\\\"', '\\"'),
    )
    line = json.loads(sample)
    assert {"ts", "level", "logger", "msg", "method", "path", "status_code"} <= set(line)
    assert line["logger"] == "hegemony.ui.access"
    assert '"level":"$hegemony_log_level"' in fmt


def test_ui_nginx_access_log_level_follows_the_status() -> None:
    config = UI_NGINX_PATH.read_text(encoding="utf-8")
    block = config.split("map $status $hegemony_log_level {", 1)[1].split("}", 1)[0]
    assert "~^5     ERROR;" in block
    assert "~^4     WARNING;" in block
    assert "default INFO;" in block


def test_ui_nginx_access_log_names_no_query_string() -> None:
    """The SSE streams take their session ticket in the query string, and
    nginx cannot mask one parameter the way the API does: the access log names
    the path only, never $request_uri, $args or $request."""
    fmt = _access_log_format(UI_NGINX_PATH.read_text(encoding="utf-8"))
    for variable in ("$request_uri", "$args", "$query_string", "$request ", "$request\\"):
        assert variable not in fmt, variable
    assert re.search(r"\$request\b(?!_)", fmt) is None
    assert '"path":"$hegemony_log_path"' in fmt


def _nginx_regex(pattern: str) -> re.Pattern[str]:
    """An nginx (PCRE) map regex as a Python one."""
    flags = re.IGNORECASE if pattern.startswith("~*") else 0
    return re.compile(re.sub(r"\(\?<(\w+)>", r"(?P<\1>", pattern.lstrip("~*")), flags)


def test_ui_nginx_access_log_masks_webhook_tokens_in_the_path() -> None:
    """A webhook's trigger URL carries its token in the path; the logged path
    masks it as apps/api/path_redaction.py does, and keeps the path as the
    client asked for it, before a location rewrites $uri."""
    from apps.api.path_redaction import REDACTED

    config = UI_NGINX_PATH.read_text(encoding="utf-8")
    block = config.split("map $hegemony_request_path $hegemony_log_path {", 1)[1].split("\n}", 1)[0]
    pattern, replacement = re.findall(r'"([^"]+)"', block)[:2]
    regex = _nginx_regex(pattern)

    def logged(path: str) -> str:
        match = regex.match(path)
        if match is None:
            return path
        return re.sub(r"\$\{(\w+)\}", lambda m: match.group(m.group(1)), replacement)

    assert logged("/api/hooks/s3cr3t-token") == f"/api/hooks/{REDACTED}"
    assert logged("/api/HOOKS/s3cr3t-token/x") == f"/api/HOOKS/{REDACTED}"
    # A map cannot mask every occurrence, so nothing after the first is kept.
    assert logged("/api/hooks/first/hooks/second") == f"/api/hooks/{REDACTED}"
    assert logged("/api/runs/1/events") == "/api/runs/1/events"
    fmt = _access_log_format(config)
    assert '"path":"$hegemony_log_path"' in fmt
    assert "$request_method $hegemony_log_path $server_protocol" in fmt
    assert "$uri" not in fmt
    # Taken once, before the rewrites in the /api/ locations and before the SPA
    # fallback's internal redirect to /index.html.
    assert 'if ($hegemony_request_path = "") {' in config
    assert "set $hegemony_request_path $uri;" in config


def test_ui_nginx_keeps_health_checks_out_of_the_access_log() -> None:
    config = UI_NGINX_PATH.read_text(encoding="utf-8")
    block = config.split("location /nginx-health {", 1)[1].split("\n    }", 1)[0]
    assert "access_log off;" in block
