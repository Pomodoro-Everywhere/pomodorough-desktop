"""Sentry error monitoring for the desktop client.

Scope is error monitoring, breadcrumbs, and release health. sentry-python
has no Session Replay for Qt, so replay is intentionally not wired here.

Packaged releases bake in a default DSN so crashes and sync failures are
reported without configuration. Reporting is strictly opt-out: see the
"Error-reporting telemetry" section in README.md.
"""

from __future__ import annotations

import collections.abc
import itertools
import json
import logging
import os
import re
import sys
import time
import traceback
from pathlib import Path
from typing import Any, Mapping

from platformdirs import user_config_path

from . import __version__

_LOGGER = logging.getLogger(__name__)

SENTRY_DSN_ENV_VAR = "SENTRY_DSN"
POMODOROUGH_SENTRY_DSN_ENV_VAR = "POMODOROUGH_SENTRY_DSN"
POMODOROUGH_SENTRY_DISABLE_ENV_VAR = "POMODOROUGH_SENTRY_DISABLE"
POMODOROUGH_SENTRY_ALLOW_IN_TESTS_ENV_VAR = "POMODOROUGH_SENTRY_ALLOW_IN_TESTS"
POMODOROUGH_SENTRY_PACKAGED_DEFAULT_FILE_ENV_VAR = (
    "POMODOROUGH_SENTRY_PACKAGED_DEFAULT_FILE"
)
SENTRY_CONFIG_FILENAME = "sentry.json"
SENTRY_PACKAGED_DEFAULT_RESOURCE = "sentry_dsn_default"
SENTRY_ENVIRONMENT = "production"
SENTRY_DSN_FORMAT = re.compile(r"^https://[^@\s]+@[^/\s]+/\d+/?$")
_CONFIG_SIZE_LIMIT = 8_192
_DISABLE_TRUTHY = frozenset({"1", "true", "yes", "on"})
_FILTERED = "[Filtered]"
_SCRUB_DEPTH_LIMIT = 20
_SENSITIVE_KEY_PARTS = frozenset(
    {
        "token",
        "secret",
        "passwd",
        "password",
        "authorization",
        "auth",
        "bearer",
        "api_key",
        "apikey",
        "private_key",
        "invite",
        "ticket",
        "cookie",
        # Email-named keys fail closed even when values are not address-shaped.
        "email",
        "dsn",
        "credential",
        "code",
        "device",
        "peer",
        "endpoint",
        "room",
        "state",
        "nonce",
        "verifier",
        "challenge",
        "session",
        "ssid",
        "sid",
    }
)
# `code` matches only as an exact or suffix hit: substring matching
# over-filters codec operations ("encode", "codec") and hides numeric
# diagnostics. The allowlist covers diagnostic codes that are safe to keep.
# D26: `auth`/`dsn`/`credential` are substring hits on purpose. `auth`
# also matches `author`/`oauth` and stays filtered fail-closed: those
# contexts can carry PII or credential-adjacent values, and hiding a
# display name is safer than leaking a token. `credential` covers both
# `credential` and `credentials`.
# D30: `device`/`peer`/`endpoint`/`room` are substring hits on purpose.
# Device IDs, peer IDs, endpoint tickets, and room IDs are identifying or
# grant room access; over-filtering a display string is safer than leaking
# a route. `room` also covers `roomId`/`roomName`/`roomSecret`.
# D31: `state`/`nonce`/`verifier`/`challenge` are substring hits on purpose.
# OAuth state, nonce, PKCE verifier, and challenge grant account access;
# over-filtering (`statement`, `announce`) is safer than leaking a secret.
# `verifier` covers `code_verifier`; `challenge` covers `code_challenge`.
# D35: `session`/`ssid`/`sid` are substring hits on purpose. Session IDs
# grant account access; over-filtering (`obsession`, `consider`, `reside`)
# is safer than leaking a session. `session` covers `session_id` and
# `sessionId`; `sid` covers `sid` and `ssid` (`ssid` listed explicitly).
_CAPTURE_FALLBACK_COUNT = 0
_ORIGINAL_SYS_EXCEPTHOOK: Any = None
_EXCEPTION_HANDLERS_INSTALLED = False
_QT_MESSAGE_HANDLER_INSTALLED = False
_ORIGINAL_QT_MESSAGE_HANDLER: Any = None
_CODE_SUFFIX_ALLOWLIST = frozenset({"errorcode", "statuscode", "exitcode"})
# D39: `monkey`-class words share the `key` suffix but carry no secret
# (`monkey`/`donkey`/`turkey`/`jockey`/`whiskey`/`hockey` + plurals).
# `keyboard` never matches exact-or-suffix `key` (ends with `board`) but
# stays pinned as a pass case. `publicKey` stays filtered fail-closed:
# public material is still identifying and a misnamed private value must
# not slip through.
_KEY_SUFFIX_ALLOWLIST = frozenset(
    {
        "monkey",
        "monkeys",
        "donkey",
        "donkeys",
        "turkey",
        "turkeys",
        "jockey",
        "jockeys",
        "whiskey",
        "whiskeys",
        "hockey",
        "hockeys",
        "keyboard",
    }
)
_BARE_SECRET_KEYS = frozenset({"key", "value"})
# R56-D01: Sentry's exception interface stores the exception message at
# `exception.values[i]["value"]` (and legacy list form `exception[i]["value"]`).
# Text-scrub those structural message fields instead of letting D38's bare
# `"value"` rule wipe every exception message to `[Filtered]`. Frame `vars`,
# `extra`, `contexts`, and arbitrary nested dicts still filter `"key"`/`"value"`.
_STRUCTURAL_TEXT_PATHS = frozenset(
    {
        ("exception", "values", None, "value"),
        ("exception", None, "value"),
    }
)
_STRUCTURAL_TAG_LIST_PATH = ("tags",)
_STRUCTURAL_PATH_PREFIXES = frozenset(
    path[:length]
    for path in (*_STRUCTURAL_TEXT_PATHS, _STRUCTURAL_TAG_LIST_PATH)
    for length in range(len(path) + 1)
)
_SIGNATURE_KEY_SUFFIXES = ("signature", "signatures")
# R54-L03: a mapping key keeps its exact text only when it reads as a static
# diagnostic name. Any other key can carry private text (an email, an invite,
# a task title, an ID, or a secret split by encoding or a control character),
# so it becomes a numbered placeholder and its whole value is filtered. The
# numbering keeps colliding keys apart, and no diagnostic name contains `[`.
# Empty and all-digit names are kept for SDK `_meta` paths (`""`, list
# indexes) and status counters. Android's SentryScrubber applies the same
# rule with its own marker text.
_DIAGNOSTIC_KEY_LENGTH_LIMIT = 64
_DIAGNOSTIC_KEY_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]*|[0-9]*")
# Opaque identifiers: six or more digits in total (UUIDs, timestamps, numeric
# IDs), or a 16+ letter-and-digit run holding at least two digits (hex and
# base32 IDs, tokens). Invite prefixes and dotted quads are private as well.
_OPAQUE_KEY_DIGIT_LIMIT = 6
_OPAQUE_KEY_RUN_RE = re.compile(r"[A-Za-z0-9]{16,}")
_PRIVATE_KEY_TEXT_RE = re.compile(r"(?i)pomodorough(?:[13]|\d+\.)|\d+\.\d+\.\d+\.\d+")
_FILTERED_KEY = "[Filtered key {}]"
# R54-L03: Sentry's serializer trims these databags (`_is_databag`, and frame
# vars serialized early with `is_vars=True`) at `MAX_DATABAG_DEPTH` levels and
# writes the repr of anything deeper as a string at that level. The repr spells
# raw keys. `_meta` marks it with a `!limit` removal, but frame vars carry no
# `_meta` and a trimmed `_meta` loses the mark, so each node at that level is
# filtered by position as well. `None` stands for every item of a list or
# mapping: the SDK trims `breadcrumbs.values.<any key>` either way.
_SDK_DATABAG_DEPTH = 5
_SDK_DATABAG_ROOTS = (
    ("extra",),
    ("request", "data"),
    ("breadcrumbs", "values", None),
    ("exception", "values", None, "stacktrace", "frames", None, "vars"),
    ("threads", "values", None, "stacktrace", "frames", None, "vars"),
    ("stacktrace", "frames", None, "vars"),
)
# R54-L02: every URL pattern below scans each character a bounded number of
# times. Quantifiers are possessive or bounded, and a pattern whose secret part
# is absent still consumes its head, so a failed start never rescans the text.
#
# Userinfo before the last `@` of an authority is a credential in any encoding.
# The authority runs to the next `/`, `?`, or `#`; WHATWG keeps spaces there and
# drops tabs and newlines. JSON escapes the slashes as `:\/\/`. Connection
# string parsers such as SQLAlchemy also accept a raw `/` in a password
# (`user:ab/cd@host`); that run stops before the next scheme separator.
_URL_USERINFO_RE = re.compile(
    r"(:(?:\\*/){2})"
    r"(?:[^/?#]*@|[^:/?#\s@]*+:(?:[^:@\s]|:(?!\\*/))*+@)"
)
# Only a literal `&` separates parameters for every query parser. Quotes,
# whitespace, controls, `;`, `?`, and `#` can belong to a malformed value or
# key, so an ambiguous URL part stays filtered through the next `&`.
# Encoding in a scheme or head can hide every separator, so only the literal
# head before the first `%` survives. An encoded scheme separator (`https%3A`,
# `https:%2F`) keeps only the scheme. Group 2 is empty for a head without `%`.
_ENCODED_URL_HEAD_RE = re.compile(
    r"(?i)(?<![a-z0-9+.-])"
    r"([a-z0-9+.-]++(?:://[^?&#; %]*+|:/*+(?=%)|(?=%(?:25)*+3a)))(%[^&]*+)?"
)
_URL_SEGMENT_SPLIT_RE = re.compile(r"(?=&)")
# Encoded separators at any nesting depth, escapes that decode into a new
# escape (`%%33%46` and `%3%46` decode twice to `?`), IIS `%u` escapes,
# escapes split by a tab or newline that WHATWG strips (`%3\tF`, also after
# JSON or repr escaped the control), and JSON or C escapes of a separator or
# `%` (`\u0026`, `\x3f`).
_URL_PREFIX_RE = re.compile(
    r"(?i)[?&#;]"
    r"|%(?:25)*+(?:3f|23|26|3b|[0-9a-f]?%|u"
    r"|[0-9a-f]{0,2}(?:[\t\n\r]|\\++(?:[tnr]|u000[9ad]|x0[9ad])))"
    r"|(?<!\\)\\++(?:u00|x)(?:26|3f|23|3b|25)"
)
_LITERAL_URL_SEPARATORS = frozenset("?&#;")
# Always matches; every group may be empty.
_URL_PARAMETER_RE = re.compile(r"([A-Za-z0-9_.~-]*)(=?)([A-Za-z0-9_.~-]*)")
_CANONICAL_QUERY_KEY_RE = re.compile(r"[A-Za-z0-9_.~-]+")
# Sentry's stdlib integration records the raw query and fragment without `?`
# or `#` in breadcrumb data; the request interface sends `query_string` as
# text, a mapping, or a list of pairs.
_URL_PART_SEPARATORS = {"http.query": "?", "http.fragment": "#", "query_string": "?"}
# Group 1 is empty for a local-part run that no domain follows. The local
# part takes RFC 5322 atext except URL delimiters (`/`, `?`, `#`, `&`, `=`).
_EMAIL_RE = re.compile(
    r"(?:(?!%(?:25)*+40)[A-Za-z0-9._%+!$'*^`{|}~-])++"
    r"((?:@|%(?:25)*+40)[A-Za-z0-9.-]+\.[A-Za-z]{2,})?"
)
_POSIX_HOME_RE = re.compile(r"(/(?:Users|home)/)[^/\s\"']+")
_WINDOWS_HOME_RE = re.compile(r"(?i)([A-Za-z]:[\\/]Users[\\/])[^\\/\s\"']+")
_BEARER_RE = re.compile(r"(?i)(bearer\s+)[A-Za-z0-9\-._~+/=]+")
_BASIC_AUTH_RE = re.compile(r"(?i)(basic\s+)[A-Za-z0-9\-._~+/=]+")
_TOKEN_AUTH_RE = re.compile(r"(?i)(token\s+)[A-Za-z0-9\-._~+/=]+")
# D25: free-text scrubbers beyond key-based filtering, per the privacy
# notice (direct peers learn IPs; invite codes grant full room access and
# can embed network addresses). Key filtering alone misses these inside
# messages, breadcrumbs, and exception values.
_IPV4_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
# D27: IPv6 peers are equally identifying; match full and compressed forms
# (including bracketed and IPv4-mapped) without matching single-colon times.
_IPV6_RE = re.compile(
    r"(?i)(?<![0-9a-z:.])(?:[0-9a-f]{0,4}:){2,7}"
    r"(?:[0-9a-f]{0,4}|(?:\d{1,3}\.){3}\d{1,3})(?![0-9a-z:.])"
)
_INVITE_RE = re.compile(r"pomodorough\d+\.[A-Za-z0-9_-]+")
# D27: also match fragment `#code=` (implicit-flow callbacks put secrets
# after `#`, never sent to servers but visible in Sentry breadcrumbs).
# D65: `;` joins params like `&` in legacy URLs/matrix params
# (`?a=1;roomSecret=x`), so it joins the prefix class everywhere `[?&#]`
# appears. Bare `k=v` prose without any prefix stays a known limitation:
# matching it would over-filter benign prose (`room=5`, `state=ok`).
_CODE_PARAM_RE = re.compile(r"(?i)([?&#;]code=)[^&\s\"';]+")
# D27: OAuth/token query and fragment params carry the same secret as
# `code=`; scrub them in free text where key filtering cannot see them.
# D31: `state`/`nonce`/`code_verifier`/`code_challenge` are OAuth secrets
# too (CSRF binding, replay binding, PKCE). Authorization URLs and
# redirect callbacks embed them as `?state=`/`&nonce=`/`#state=`; scrub
# them in free text the same way as tokens.
# D40: `client_secret`/`password`/`secret` (+ `passwd`/`api_key`/`apikey`
# /`private_key` and D39 `*key` compounds) arrive the same way in token
# URLs, OAuth bodies logged as text, and stringified JSON payloads. Same
# `[?&#]` prefix + terminators as the OAuth set so fragments match too.
# D51: `session`/`session_id`/`sid`/`ssid`/`room`/`endpoint`/`device`/
# `peer`/`ticket`/`invite` grant account or room access the same way and
# arrive as free-text `?session=`/`?sid=`/`#room=` params; scrub them here
# where key filtering cannot see them.
# D56: suffixed forms leak through the bare alternation (`?room_id=`,
# `?device_id=`, `?peer_id=`, `?endpoint_url=`, `?ticket_code=`,
# `?invite_code=` + camelCase `roomId`/`deviceId`/`peerId`/
# `endpointUrl`/`ticketCode`/`inviteCode`); match snake + flat (which
# covers camelCase case-insensitively) alongside the bare names.
# D58: invite fields `roomSecret`/`roomName`/`endpointTicket`/
# `endpointId` (+ snake `room_secret`/`room_name`/`endpoint_ticket`/
# `endpoint_id` + flat) leak the same way in free-text URLs and
# JSON strings; match them here where key filtering cannot see them.
# D65: prefix class gains `;` (`?a=1;roomSecret=x`); bare `k=v` prose
# without a prefix character stays a documented limitation (see above).
_TOKEN_PARAM_RE = re.compile(
    r"(?i)([?&#;](?:access_token|id_token|refresh_token|token|state|nonce|"
    r"code_verifier|code_challenge|client_secret|clientsecret|secret|"
    r"password|passwd|api_key|apikey|private_key|privatekey|access_key|"
    r"accesskey|client_key|clientkey|encryption_key|encryptionkey|"
    r"signing_key|signingkey|public_key|publickey|session|session_id|"
    r"sessionid|sid|ssid|room|room_id|roomid|room_secret|roomsecret|"
    r"room_name|roomname|endpoint|endpoint_url|endpointurl|"
    r"endpoint_ticket|endpointticket|endpoint_id|endpointid|device|"
    r"device_id|deviceid|peer|peer_id|peerid|"
    r"ticket|ticket_code|ticketcode|invite|invite_code|invitecode)=)"
    r"[^&\s\"';]+"
)
# Keep historical scalar aliases unchanged. New compound numeric diagnostics
# such as `cookie_count` stay readable; JSON string values use _sensitive_key.
_JSON_SCALAR_SECRET_RE = re.compile(
    r"(?i)([\"'](?:"
    r"access_token|id_token|refresh_token|token|state|nonce|code_verifier|"
    r"code_challenge|client_secret|clientsecret|secret|password|passwd|api_key|"
    r"apikey|private_key|privatekey|access_key|accesskey|client_key|clientkey|"
    r"encryption_key|encryptionkey|signing_key|signingkey|public_key|publickey|"
    r"session|session_id|sessionid|sid|ssid|room|room_id|roomid|room_secret|"
    r"roomsecret|room_name|roomname|endpoint|endpoint_url|endpointurl|"
    r"endpoint_ticket|endpointticket|endpoint_id|endpointid|device|device_id|"
    r"deviceid|peer|peer_id|peerid|ticket|ticket_code|ticketcode|invite|"
    r"invite_code|invitecode"
    r")[\"']"
    r"\s*:\s*(?![\"']))[^,\s\}]+"
)
# Lookaheads retain overlapping pairs inside safe values and malformed keys.
# Bound key scans; value ends are indexed once instead of repeatedly searched.
_JSON_SECRET_RE = re.compile(
    r"(?=(?P<prefix>(?P<quote>[\"'])(?P<key>"
    r"(?:\\[^\r\n]|(?!(?P=quote))[^\\\r\n]){1,128})"
    r"(?P=quote)\s*+:\s*+(?P<value_quote>[\"']?)))"
)
# Historical free-text rules also filtered keys with mismatched quote styles.
_JSON_MALFORMED_KEY_RE = re.compile(
    r"(?=(?P<prefix>[\"'](?P<key>[^\"'\\\r\n]{1,128})[\"']\s*+:\s*+"
    r"(?P<value_quote>[\"']?)))"
)
_JSON_QUOTE_RE = re.compile(r"\\[^\r\n]|[\"']|\\\Z")
_JSON_CONTAINER_RE = re.compile(r"[{}\[\]]")
_JSON_UNQUOTED_VALUE_RE = re.compile(r"[^,\s\}\]\"']*+")
_JSON_ESCAPED_PAIR_RE = re.compile(
    r"\\++(?=(?P<prefix>(?P<quote>[\"'])(?P<key>[^\"'\\\r\n]{1,128})"
    r"\\++(?P=quote)\s*+:\s*+\\++(?P<value_quote>[\"'])))?"
)
_JSON_ESCAPED_QUOTE_RE = re.compile(r"(\\++)([\"'])?")
_COOKIE_HEADER_RE = re.compile(
    r"(?im)^([ \t]*(?:cookie|set-cookie)[ \t]*:[ \t]*)[^\r\n]*+"
)


def _config_root() -> Path:
    return user_config_path("pomodorough", appauthor=False, roaming=True)


def _read_config_document(config_path: Path) -> dict[str, Any] | None:
    try:
        if config_path.stat().st_size > _CONFIG_SIZE_LIMIT:
            return None
        # utf-8-sig tolerates a BOM left by Windows editors writing the
        # config file by hand. Writes elsewhere stay plain utf-8 (no BOM).
        document = json.loads(config_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, UnicodeError):
        return None
    return document if isinstance(document, dict) else None


def _read_config_dsn(config_path: Path) -> str | None:
    document = _read_config_document(config_path)
    if document is None:
        return None
    dsn = document.get("dsn")
    if not isinstance(dsn, str) or not dsn.strip():
        return None
    return dsn.strip()


def _is_truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in _DISABLE_TRUTHY


def _read_config_disabled(config_path: Path) -> bool:
    document = _read_config_document(config_path)
    return document is not None and _is_truthy(document.get("disabled"))


def _disable_flag_set(environment: Mapping[str, str]) -> bool:
    return _is_truthy(environment.get(POMODOROUGH_SENTRY_DISABLE_ENV_VAR))


def _env_sentry_disabled(environment: Mapping[str, str]) -> bool:
    if _disable_flag_set(environment):
        return True
    for key in (SENTRY_DSN_ENV_VAR, POMODOROUGH_SENTRY_DSN_ENV_VAR):
        if key in environment and not str(environment.get(key) or "").strip():
            return True
    return False


def sentry_disabled(
    *,
    env: Mapping[str, str] | None = None,
    config_path: Path | None = None,
) -> bool:
    environment = env if env is not None else os.environ
    if _env_sentry_disabled(environment):
        return True
    return _read_config_disabled(config_path or (_config_root() / SENTRY_CONFIG_FILENAME))


def _valid_dsn_or_none(candidate: str | None) -> str | None:
    """Fail-closed DSN shape check shared by all DSN sources.

    D29: ``SENTRY_DSN_FORMAT`` is enforced inside ``resolve_dsn`` (and the
    packaged default) so a typoed DSN never reaches ``sentry_sdk.init``.
    Invalid is None, never a passthrough string.
    """
    if not candidate:
        return None
    text = candidate.strip()
    if not text:
        return None
    if SENTRY_DSN_FORMAT.match(text) is None:
        return None
    return text


def resolve_dsn(
    *,
    env: Mapping[str, str] | None = None,
    config_path: Path | None = None,
) -> str | None:
    environment = env if env is not None else os.environ
    if _disable_flag_set(environment):
        return None
    for key in (SENTRY_DSN_ENV_VAR, POMODOROUGH_SENTRY_DSN_ENV_VAR):
        if key in environment:
            # A present-but-empty DSN is an explicit opt-out: it shadows
            # the config file and the packaged default instead of falling
            # through to them. D29: present-but-malformed shadows too;
            # failing closed beats reporting to an unintended project.
            return _valid_dsn_or_none(str(environment.get(key) or ""))
    path = config_path or (_config_root() / SENTRY_CONFIG_FILENAME)
    if _read_config_disabled(path):
        return None
    dsn = _read_config_dsn(path)
    if dsn is not None:
        # Explicit config DSN shadows the packaged default even when
        # malformed (None): a typo must disable, not fall through to a
        # different project the operator did not choose here.
        return _valid_dsn_or_none(dsn)
    return _valid_dsn_or_none(_packaged_default_dsn(env=environment))


def _packaged_default_override_path(
    environment: Mapping[str, str] | None,
) -> Path | None:
    """Test seam for the baked DSN file location.

    Production reads the packaged ``sentry_dsn_default`` resource when this
    is unset. Tests point it at an isolated missing file so a release-baked
    DSN cannot leak into no-source assertions. The explicit ``env`` mapping
    wins; the process environment is a fallback so ``resolve_dsn(env={})``
    stays hermetic under a global test isolation.
    """
    candidates: list[Mapping[str, str] | None] = [environment, os.environ]
    for source in candidates:
        if source is None:
            continue
        raw = str(source.get(POMODOROUGH_SENTRY_PACKAGED_DEFAULT_FILE_ENV_VAR) or "")
        if raw.strip():
            return Path(raw.strip())
        if source is environment and environment is os.environ:
            break
    return None


def _read_packaged_override(path: Path) -> str | None:
    try:
        if path.stat().st_size > _CONFIG_SIZE_LIMIT:
            return None
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, ValueError, UnicodeError):
        return None
    dsn = text.strip()
    return dsn or None


def _packaged_default_dsn(env: Mapping[str, str] | None = None) -> str | None:
    override = _packaged_default_override_path(env)
    if override is not None:
        # D29: override files fail closed on malformed DSNs too.
        return _valid_dsn_or_none(_read_packaged_override(override))
    try:
        from importlib import resources

        resource = resources.files('pomodorough').joinpath(
            'resources', SENTRY_PACKAGED_DEFAULT_RESOURCE
        )
        # utf-8-sig tolerates a BOM written by the Windows release step
        # (PowerShell Out-File -Encoding utf8 emits one); the step itself
        # writes BOM-less UTF-8, this is belt and braces.
        with resource.open('r', encoding='utf-8-sig') as stream:
            text = stream.read()
    except (OSError, ValueError, TypeError, ImportError, UnicodeError):
        return None
    # D29: baked resource must match SENTRY_DSN_FORMAT; malformed → None.
    return _valid_dsn_or_none(text.strip() or None)


def _is_code_key(lowered: str) -> bool:
    if lowered == "code":
        return True
    if not lowered.endswith("code"):
        return False
    if lowered in _CODE_SUFFIX_ALLOWLIST:
        return False
    # Codec operations share the suffix but carry no secret.
    if lowered.endswith(("encode", "decode")) or "codec" in lowered:
        return False
    return True


def _is_bare_secret_key(lowered: str) -> bool:
    # D38: exact `key`/`value` frame vars hold 32B endpoint secrets
    # (Endpoint.bind, SecretStore.save). Substring `key` over-filters
    # `keyboard`/`monkey`, so match exact only, like `_is_code_key`.
    # R56-D01: structural Sentry paths (`exception.values[i]["value"]`,
    # `tags` list entries) are handled by path before this check so frame
    # vars and arbitrary dicts stay filtered.
    return lowered in _BARE_SECRET_KEYS


def _is_key_suffix(lowered: str) -> bool:
    # D39: compound `*Key` names (`privateKey`, `accessKey`, `clientKey`,
    # `encryptionKey`, `signingKey`) leak through substring parts (only
    # underscore `private_key`/`api_key` hit). Match exact-or-suffix `key`
    # like `_is_code_key`, covering snake+camel in one rule (`private_key`
    # and `privateKey` both lowercase to `*key`). `publicKey` stays True
    # here (fail-closed, see _KEY_SUFFIX_ALLOWLIST comment).
    if lowered in ("key", "keys"):
        return True
    if not (lowered.endswith("key") or lowered.endswith("keys")):
        return False
    if lowered in _KEY_SUFFIX_ALLOWLIST:
        return False
    for denied in _KEY_SUFFIX_ALLOWLIST:
        if denied != "keyboard" and lowered.endswith(denied):
            return False
    return True


def _is_signature_key(lowered: str) -> bool:
    # R54-L02: signed URLs carry their credential in `sig` (Azure SAS),
    # `Signature` (GCS, CloudFront), or `X-Amz-Signature` (S3 SigV4). Match
    # `sig` exactly so `signal` and `design` stay readable.
    return lowered == "sig" or lowered.endswith(_SIGNATURE_KEY_SUFFIXES)


def _sensitive_key(key: Any) -> bool:
    if not isinstance(key, str):
        return False
    lowered = key.lower()
    if _is_code_key(lowered):
        return True
    if _is_bare_secret_key(lowered):
        return True
    if _is_key_suffix(lowered):
        return True
    if _is_signature_key(lowered):
        return True
    return any(part in lowered for part in _SENSITIVE_KEY_PARTS if part != "code")


def _opaque_key(key: str) -> bool:
    if sum(char.isdigit() for char in key) >= _OPAQUE_KEY_DIGIT_LIMIT:
        return True
    return any(
        sum(char.isdigit() for char in run.group()) >= 2
        for run in _OPAQUE_KEY_RUN_RE.finditer(key)
    )


def _diagnostic_key_name(key: Any) -> bool:
    # A str subclass can override `__str__`, which serializers call on keys.
    if type(key) is not str or len(key) > _DIAGNOSTIC_KEY_LENGTH_LIMIT:
        return False
    if not _DIAGNOSTIC_KEY_RE.fullmatch(key):
        return False
    return not _opaque_key(key) and not _PRIVATE_KEY_TEXT_RE.search(key)


def _json_quote_ends(text: str) -> dict[int, int]:
    ends: dict[int, int] = {}
    next_end = {'"': len(text), "'": len(text)}
    for match in reversed(tuple(_JSON_QUOTE_RE.finditer(text))):
        token = match.group(0)
        if token in next_end:
            ends[match.start()] = next_end[token]
            next_end[token] = match.start()
        elif token == "\\":
            # An incomplete escape ends a truncated value before its backslash.
            next_end = {'"': match.start(), "'": match.start()}
    return ends


def _json_container_ends(text: str) -> dict[int, int]:
    ends: dict[int, int] = {}
    stack: list[tuple[str, int]] = []
    for match in _JSON_CONTAINER_RE.finditer(text):
        token, position = match.group(0), match.start()
        if token in "{[":
            stack.append((token, position))
            ends[position] = len(text)
        elif stack and stack[-1][0] == {"}": "{", "]": "["}[token]:
            _, opening = stack.pop()
            ends[opening] = position + 1
    return ends


def _replace_json_ranges(text: str, secrets: dict[int, int], pairs: dict[int, int]) -> str:
    if not secrets:
        return text
    chunks: list[str] = []
    containers = _json_container_ends(text)
    stack: list[int] = []
    container_depth, end, cursor = 0, -1, 0
    for position in range(len(text) + 1):
        while stack and containers[stack[-1]] <= position:
            stack.pop()
        if position in containers:
            stack.append(position)
        if end >= position:
            # Malformed nested quotes cannot make an enclosing secret public.
            end = max(end, pairs.get(position, end))
            if position in pairs and len(stack) > container_depth:
                end = max(end, containers[stack[container_depth]])
        if position in secrets:
            if end < position:
                chunks.extend((text[cursor:position], text[position] + _FILTERED))
                container_depth = len(stack)
            end = max(end, secrets[position], pairs.get(position, end))
        if end == position:
            cursor = position
    chunks.append(text[cursor:])
    return "".join(chunks)


def _scrub_json_strings(text: str) -> str:
    ends = _json_quote_ends(text)
    secrets: dict[int, int] = {}
    pairs: dict[int, int] = {}
    for pattern in (_JSON_SECRET_RE, _JSON_MALFORMED_KEY_RE):
        for match in pattern.finditer(text):
            start = match.end("prefix") - 1
            end = (
                ends[start] if match.group("value_quote")
                else _JSON_UNQUOTED_VALUE_RE.match(text, start + 1).end()
            )
            pairs[match.start()] = max(end, pairs.get(match.start(), end))
            if not match.group("value_quote") or not _sensitive_key(match.group("key")):
                continue
            secrets[start] = max(end, secrets.get(start, end))
    return _replace_json_ranges(text, secrets, pairs)


def _scrub_escaped_json_strings(text: str) -> str:
    # Index quote boundaries once, then inspect overlapping escaped key prefixes.
    ends = {}
    next_end = {}
    for quote in reversed(tuple(_JSON_ESCAPED_QUOTE_RE.finditer(text))):
        if quote.group(2) is None:
            continue
        boundary = (len(quote.group(1)), quote.group(2))
        ends[quote.end() - 1] = next_end.get(boundary, len(text))
        next_end[boundary] = quote.start()
    secrets = {}
    for match in _JSON_ESCAPED_PAIR_RE.finditer(text):
        if match.group("key") and _sensitive_key(match.group("key")):
            start = match.end("prefix") - 1
            secrets[start] = ends[start]
    return _replace_json_ranges(text, secrets, {})


def _email_replacement(match: re.Match[str]) -> str:
    return _FILTERED if match.group(1) else match.group(0)


def _encoded_url_head_replacement(match: re.Match[str]) -> str:
    if match.group(2) is None:
        return match.group(0)
    return match.group(1) + _FILTERED


def _url_component_ambiguous(
    segment: str, parameter: re.Match[str], last_equals: int
) -> bool:
    tail_start = parameter.end()
    if tail_start == len(segment):
        return False
    # Reject all encoding, including malformed and arbitrarily nested escapes.
    # Encoded values can themselves hide another URL or parameter separator.
    if segment[tail_start] == "%":
        return True
    # A complete non-sensitive key owns its continuation. Before `=`, a space,
    # quote, control, `+`, `;`, `?`, or `#` can extend a key that a parser
    # strips or rejoins (`to\tken=`, `xtoken;y=`).
    return not parameter.group(2) and last_equals >= tail_start


def _scrub_url_segment(segment: str) -> str:
    # Filtering runs to the segment end instead of a quote or whitespace.
    last_equals = segment.rfind("=")
    scrubbed: list[str] = []
    position = 0
    while (prefix := _URL_PREFIX_RE.search(segment, position)) is not None:
        parameter = _URL_PARAMETER_RE.match(segment, prefix.end())
        key, separator, _ = parameter.groups()
        scrubbed.append(segment[position:prefix.end()])
        encoded = prefix.group(0) not in _LITERAL_URL_SEPARATORS
        if encoded or _url_component_ambiguous(segment, parameter, last_equals):
            return "".join(scrubbed) + _FILTERED
        if separator and _sensitive_key(key):
            return "".join(scrubbed) + key + "=" + _FILTERED
        scrubbed.append(parameter.group(0))
        position = parameter.end()
    return "".join(scrubbed) + segment[position:]


def _scrub_urls(text: str) -> str:
    redacted = _ENCODED_URL_HEAD_RE.sub(_encoded_url_head_replacement, text)
    segments = _URL_SEGMENT_SPLIT_RE.split(redacted)
    return "".join(_scrub_url_segment(segment) for segment in segments)


def _scrub_string(text: str) -> str:
    # JSON and headers own their complete values before URL rules see separators.
    redacted = _scrub_escaped_json_strings(text)
    redacted = _scrub_json_strings(redacted)
    redacted = _JSON_SCALAR_SECRET_RE.sub(r"\1" + _FILTERED, redacted)
    redacted = _COOKIE_HEADER_RE.sub(r"\1" + _FILTERED, redacted)
    # R54-L02: userinfo and emails precede URL rules, which consume escapes.
    redacted = _URL_USERINFO_RE.sub(r"\1" + _FILTERED + "@", redacted)
    redacted = _EMAIL_RE.sub(_email_replacement, redacted)
    redacted = _scrub_urls(redacted)
    redacted = _POSIX_HOME_RE.sub(r"\1" + _FILTERED, redacted)
    redacted = _WINDOWS_HOME_RE.sub(r"\1" + _FILTERED, redacted)
    redacted = _BEARER_RE.sub(r"\1" + _FILTERED, redacted)
    # D27: Basic and Token schemes authenticate exactly like Bearer.
    redacted = _BASIC_AUTH_RE.sub(r"\1" + _FILTERED, redacted)
    redacted = _TOKEN_AUTH_RE.sub(r"\1" + _FILTERED, redacted)
    redacted = _INVITE_RE.sub(_FILTERED, redacted)
    redacted = _CODE_PARAM_RE.sub(r"\1" + _FILTERED, redacted)
    # D31: authorization URLs embed OAuth secrets as query params
    # (`?state=`/`&nonce=`/`&code_challenge=`); callbacks repeat them as
    # `?code=`/`?state=` or `#...`. _TOKEN_PARAM_RE covers all of these in
    # free text where key filtering cannot see them.
    # D40: same for `?client_secret=`/`?password=`/`?secret=` (+ passwd,
    # api_key, D39 compounds) and `"client_secret":"…"` JSON strings.
    redacted = _TOKEN_PARAM_RE.sub(r"\1" + _FILTERED, redacted)
    # D27: IPv6 before IPv4 so mapped `::ffff:1.2.3.4` drops as one unit.
    redacted = _IPV6_RE.sub(_FILTERED, redacted)
    return _IPV4_RE.sub(_FILTERED, redacted)


def _scrub_bytes(value: bytes | bytearray) -> str:
    try:
        text = bytes(value).decode("utf-8", errors="replace")
    except Exception:  # noqa: BLE001 - undecodable bytes stay opaque.
        return _FILTERED
    return _scrub_string(text)


def _scrub_unknown(value: Any) -> Any:
    """D30: unknown leaves never passthrough.

    JSON primitives (None/bool/int/float) cannot carry PII and stay as-is
    so numeric diagnostics survive. Every other unknown object is
    repr-scrubbed: ``repr`` may embed emails, IPs, or tickets, so it goes
    through the free-text scrubbers instead of leaking raw.
    """
    if value is None or isinstance(value, (bool, int, float)):
        return value
    try:
        return _scrub_string(repr(value))
    except Exception:  # noqa: BLE001 - repr must stay non-fatal.
        return _FILTERED


def _scrub_query_parameter_value(key: Any, value: Any, depth: int) -> Any:
    # R54-L02: only a canonical key names its value. Any other key can decode
    # to a secret name (`%74oken`, `to ken`), so its value stays filtered.
    canonical = isinstance(key, str) and _CANONICAL_QUERY_KEY_RE.fullmatch(key)
    if not canonical or _sensitive_key(key):
        return _FILTERED
    return _scrub_value(value, depth + 1)


def _filtered_key_names() -> collections.abc.Iterator[str]:
    # R54-L03: placeholders count from 1 within one mapping or query list.
    return (_FILTERED_KEY.format(position) for position in itertools.count(1))


def _scrub_query_entry(
    entry: Any, placeholders: collections.abc.Iterator[str], depth: int
) -> Any:
    # Sentry sends query lists as `[key, value]` pairs. Any other entry can be
    # one half of a flattened pair (`["token", secret]`), so it stays opaque.
    # R54-L03: a pair key follows the mapping key rule.
    if not isinstance(entry, (list, tuple)) or len(entry) != 2:
        return _FILTERED
    key, value = entry
    if _diagnostic_key_name(key):
        pair = [key, _scrub_query_parameter_value(key, value, depth)]
    else:
        pair = [next(placeholders), _FILTERED]
    return pair if isinstance(entry, list) else tuple(pair)


def _scrub_url_part(value: Any, separator: str, depth: int) -> Any:
    """R54-L02: scrub a query or fragment recorded without its separator."""
    if depth > _SCRUB_DEPTH_LIMIT:
        return _FILTERED
    if isinstance(value, (bytes, bytearray)):
        value = bytes(value).decode("utf-8", errors="replace")
    if isinstance(value, str):
        return _scrub_string(separator + value).removeprefix(separator)
    if isinstance(value, dict):
        return _scrub_mapping(value, depth, _scrub_query_parameter_value)
    if isinstance(value, (list, tuple)):
        placeholders = _filtered_key_names()
        entries = [_scrub_query_entry(entry, placeholders, depth) for entry in value]
        return entries if isinstance(value, list) else tuple(entries)
    return _scrub_value(value, depth)


def _child_structural_path(
    path: tuple[str | None, ...] | None, segment: str | None
) -> tuple[str | None, ...] | None:
    if path is None:
        return None
    candidate = (*path, segment)
    return candidate if candidate in _STRUCTURAL_PATH_PREFIXES else None


def _scrub_tag_entry(
    entry: Any, placeholders: collections.abc.Iterator[str], depth: int
) -> Any:
    # R56-D01: Sentry tag lists use `[key, value]` pairs or `{"key", "value"}`
    # objects. Validate the tag name with the mapping-key rule and apply
    # `_scrub_mapping_item` under that tag name; malformed entries stay opaque.
    if (
        isinstance(entry, dict)
        and set(entry) == {"key", "value"}
        and all(type(name) is str for name in entry)
    ):
        tag_key, tag_value = entry["key"], entry["value"]
        if _diagnostic_key_name(tag_key):
            return {
                "key": tag_key,
                "value": _scrub_mapping_item(tag_key, tag_value, depth + 1),
            }
        return {"key": next(placeholders), "value": _FILTERED}
    if isinstance(entry, (list, tuple)) and len(entry) == 2:
        tag_key, tag_value = entry
        if _diagnostic_key_name(tag_key):
            pair = [tag_key, _scrub_mapping_item(tag_key, tag_value, depth + 1)]
        else:
            pair = [next(placeholders), _FILTERED]
        return pair if isinstance(entry, list) else tuple(pair)
    return _FILTERED


def _scrub_tag_list(value: list[Any] | tuple[Any, ...], depth: int) -> Any:
    if depth > _SCRUB_DEPTH_LIMIT:
        return _FILTERED
    placeholders = _filtered_key_names()
    entries = [_scrub_tag_entry(entry, placeholders, depth) for entry in value]
    return entries if isinstance(value, list) else tuple(entries)


def _scrub_mapping_item(
    key: Any,
    item: Any,
    depth: int,
    path: tuple[str | None, ...] | None = None,
) -> Any:
    child_path = _child_structural_path(path, key)
    if child_path in _STRUCTURAL_TEXT_PATHS:
        return _scrub_value(item, depth)
    if child_path == _STRUCTURAL_TAG_LIST_PATH and isinstance(item, (list, tuple)):
        return _scrub_tag_list(item, depth)
    # Sensitive parents stay opaque: recurse would leak unknown
    # leaves (roomId under invite, ticket parts in lists).
    if _sensitive_key(key):
        return _FILTERED
    if key in _URL_PART_SEPARATORS:
        return _scrub_url_part(item, _URL_PART_SEPARATORS[key], depth)
    return _scrub_value(item, depth, child_path)


def _scrub_mapping(
    value: dict[Any, Any],
    depth: int,
    scrub_item: collections.abc.Callable[[Any, Any, int], Any] = _scrub_mapping_item,
) -> dict[str, Any]:
    cleaned: dict[str, Any] = {}
    placeholders = _filtered_key_names()
    for key, item in value.items():
        if _diagnostic_key_name(key):
            cleaned[key] = scrub_item(key, item, depth)
        else:
            cleaned[next(placeholders)] = _FILTERED
    return cleaned


def _scrub_value(
    value: Any,
    depth: int = 0,
    path: tuple[str | None, ...] | None = None,
) -> Any:
    if depth > _SCRUB_DEPTH_LIMIT:
        return _FILTERED
    if isinstance(value, dict):
        if path is None:
            return _scrub_mapping(value, depth + 1)
        return _scrub_mapping(
            value,
            depth + 1,
            lambda key, item, item_depth: _scrub_mapping_item(
                key, item, item_depth, path
            ),
        )
    if isinstance(value, collections.abc.Mapping):
        # Non-dict mappings (proxies, immutable views) stay opaque: their
        # iteration contract is unknown, so recursing could leak sensitive
        # leaves through a custom items() view.
        return _FILTERED
    if isinstance(value, list):
        item_path = _child_structural_path(path, None)
        return [_scrub_value(item, depth + 1, item_path) for item in value]
    if isinstance(value, tuple):
        item_path = _child_structural_path(path, None)
        return tuple(_scrub_value(item, depth + 1, item_path) for item in value)
    if isinstance(value, (set, frozenset)):
        # D28: sets are unordered and not JSON-serializable, so Sentry
        # cannot ingest them as-is; emit a scrubbed list. Ordering is
        # intentionally not preserved.
        return [_scrub_value(item, depth + 1) for item in value]
    if isinstance(value, (bytes, bytearray)):
        return _scrub_bytes(value)
    if isinstance(value, str):
        return _scrub_string(value)
    return _scrub_unknown(value)


def _depth_limited(meta: dict[Any, Any]) -> bool:
    annotation = meta.get("")
    removals = annotation.get("rem") if isinstance(annotation, dict) else None
    return isinstance(removals, list) and any(
        isinstance(rule, list) and rule[:1] == ["!limit"] for rule in removals
    )


def _without_depth_reprs(node: Any, meta: Any) -> Any:
    # R54-L03: the SDK serializes before `before_send`. It replaces a databag
    # deeper than its depth limit with the repr of the rest, which spells raw
    # keys inside a string, and marks that spot in `_meta` with a `!limit`
    # removal. No key rule can read a repr, so the whole repr is filtered.
    if not isinstance(meta, dict):
        return node
    if _depth_limited(meta):
        return _FILTERED
    if isinstance(node, dict):
        return {
            key: _without_depth_reprs(item, meta.get(key)) for key, item in node.items()
        }
    if isinstance(node, list):
        return [
            _without_depth_reprs(item, meta.get(str(index)))
            for index, item in enumerate(node)
        ]
    return node


def _truncated_databag(node: Any, remaining: int = _SDK_DATABAG_DEPTH) -> Any:
    # Serialized databags hold only dicts and lists above the trimmed level.
    if remaining <= 0:
        return _FILTERED
    if isinstance(node, dict):
        return {key: _truncated_databag(item, remaining - 1) for key, item in node.items()}
    if isinstance(node, list):
        return [_truncated_databag(item, remaining - 1) for item in node]
    return node


def _at_databag_root(node: Any, path: tuple[str | None, ...]) -> Any:
    if not path:
        return _truncated_databag(node)
    segment, rest = path[0], path[1:]
    if segment is None and isinstance(node, list):
        return [_at_databag_root(item, rest) for item in node]
    if segment is None and isinstance(node, dict):
        return {key: _at_databag_root(item, rest) for key, item in node.items()}
    if segment is None or not isinstance(node, dict) or segment not in node:
        return node
    return {**node, segment: _at_databag_root(node[segment], rest)}


def _without_databag_reprs(event: dict[Any, Any]) -> Any:
    cleaned = _without_depth_reprs(event, event.get("_meta"))
    for root in _SDK_DATABAG_ROOTS:
        cleaned = _at_databag_root(cleaned, root)
    return cleaned


def scrub_sentry_event(event: Any, hint: Any | None = None) -> Any:
    """Strip tokens, invites, emails, and user paths from a Sentry event.

    Fail-closed: never raises and never returns a partially scrubbed or
    original event on internal error. Returning None drops the event in
    Sentry's before_send contract, which is safer than leaking PII.
    R51-L03: validated cloud-credential taxonomy is re-attached after
    scrubbing so finite operation/cause survives `[Filtered]` tags/context.
    """
    del hint
    try:
        if not isinstance(event, dict):
            return event
        operation, cause = _extract_cloud_taxonomy(event)
        cleaned = _scrub_value(_without_databag_reprs(event), path=())
        # Privacy: drop hostname even if the SDK re-adds it; init also
        # sets server_name="" (separate hunk, same privacy fix).
        cleaned.pop("server_name", None)
        if operation is not None and cause is not None:
            _attach_cloud_taxonomy(cleaned, operation, cause)
        return cleaned
    except Exception:  # noqa: BLE001 - scrubber must stay non-fatal.
        return None


def scrub_sentry_breadcrumb(crumb: Any, hint: Any | None = None) -> Any:
    """Scrub a single Sentry breadcrumb with the same policy as events.

    Breadcrumbs carry messages, URLs, and data that can embed emails,
    IPs, invite codes, and OAuth codes. Fail-closed: on internal error
    return None so Sentry drops the breadcrumb instead of leaking it.
    """
    del hint
    try:
        if not isinstance(crumb, dict):
            return crumb
        return _scrub_value(crumb)
    except Exception:  # noqa: BLE001 - scrubber must stay non-fatal.
        return None


def capture_fallback_count() -> int:
    """D29: how many ``capture_exception`` reports failed non-fatally."""
    return _CAPTURE_FALLBACK_COUNT


def reset_capture_fallback_count() -> None:
    """Test seam: reset the D29 capture-failure counter."""
    global _CAPTURE_FALLBACK_COUNT
    _CAPTURE_FALLBACK_COUNT = 0


def _note_capture_fallback() -> None:
    global _CAPTURE_FALLBACK_COUNT
    _CAPTURE_FALLBACK_COUNT += 1
    # Debug, not stderr: capture runs on hot background paths where stderr
    # spam would drown real errors. Default logging stays silent (DEBUG
    # below the lastResort WARNING threshold); operators opting into DEBUG
    # get the traceback.
    _LOGGER.debug("Sentry capture failed", exc_info=True)


def capture_exception(error: BaseException | None = None) -> None:
    """Report to Sentry when initialized; otherwise a silent no-op.

    Reporting failure stays off stderr but is counted (D29): see
    ``capture_fallback_count``. This runs on hot background paths where
    stderr spam would drown real errors, unlike init_sentry which prints
    once at startup where a developer sees it. The event is dropped
    before touching the SDK for CI, smoke, and test
    launches unless tests explicitly opt in. Init gates alone cannot stop
    a client initialized by other means.
    """
    if _sentry_init_blocked(None):
        return
    try:
        import sentry_sdk

        sentry_sdk.capture_exception(error)
    except Exception:  # noqa: BLE001 - reporting must stay non-fatal.
        _note_capture_fallback()


SYNC_MODE_TAG = "sync.mode"
SYNC_MODES = frozenset({"local", "cloud", "iroh"})
_SYNC_MODE_ALIASES: dict[str, str] = {
    "local": "local",
    "offline": "local",
    "none": "local",
    "on_device": "local",
    "on-device": "local",
    "cloud": "cloud",
    "centralized": "cloud",
    "iroh": "iroh",
}
_BREADCRUMB_CATEGORY_RE = re.compile(r"[a-z][a-z0-9_.-]{0,63}")
_BREADCRUMB_LEVELS = frozenset({"debug", "info", "warning", "error"})
_BREADCRUMB_MESSAGE_LIMIT = 160
_BREADCRUMB_DATA_VALUE_LIMIT = 64
_BREADCRUMB_MAX_DATA_ITEMS = 8
_KEY_TOKEN_RE = re.compile(r"[A-Z]+(?=[A-Z][a-z]|\b)|[A-Z]?[a-z]+|[0-9]+")
_BREADCRUMB_FORBIDDEN_KEY_TOKENS = frozenset(
    {
        "id",
        "ids",
        "title",
        "name",
        "text",
        "body",
        "content",
        "message",
        "path",
        "file",
        "dir",
        "folder",
        "url",
        "uri",
        "host",
        "addr",
        "address",
        "ip",
        "user",
        "owner",
        "account",
        "task",
        "note",
        "desc",
        "description",
        "query",
        "payload",
        "raw",
        "input",
        "prompt",
    }
)
_BREADCRUMB_FORBIDDEN_SUBSTRINGS = frozenset(
    {
        "title",
        "filepath",
        "filename",
        "taskid",
        "userid",
        "ownerid",
        "payload",
    }
)
_BREADCRUMB_WHITESPACE_RE = re.compile(r"\s+")
_BREADCRUMB_WINDOWS_PATH_RE = re.compile(r"(?i)[A-Za-z]:[\\/][^\s\"']+")
_BREADCRUMB_POSIX_PATH_RE = re.compile(r"(?<![A-Za-z0-9:/])~?/(?:[^\s/\"']+/?)+")


def _active_sentry_sdk() -> Any | None:
    """Return the active ``sentry_sdk`` module, or None when disabled/inactive."""
    if _sentry_init_blocked(None) or _env_sentry_disabled(os.environ):
        return None
    sdk = sys.modules.get("sentry_sdk")
    if sdk is None:
        return None
    try:
        client = sdk.get_client()
        if not client.is_active():
            return None
    except Exception:  # noqa: BLE001 - SDK probe must stay non-fatal.
        return None
    return sdk


def normalize_sync_mode(mode: Any) -> str | None:
    """Map desktop replication modes onto the fixed ``sync.mode`` allowlist."""
    if not isinstance(mode, str):
        return None
    return _SYNC_MODE_ALIASES.get(mode.strip().lower())


def set_sync_mode(mode: str) -> bool:
    """Set the ``sync.mode`` scope tag when Sentry is active and mode is valid."""
    normalized = normalize_sync_mode(mode)
    if normalized is None:
        return False
    sdk = _active_sentry_sdk()
    if sdk is None:
        return False
    try:
        sdk.set_tag(SYNC_MODE_TAG, normalized)
    except Exception:  # noqa: BLE001 - tagging must stay non-fatal.
        _note_capture_fallback()
        return False
    return True


def _valid_breadcrumb_category(category: Any) -> str | None:
    if type(category) is not str:
        return None
    normalized = category.strip().lower()
    if not _BREADCRUMB_CATEGORY_RE.fullmatch(normalized):
        return None
    if _opaque_key(normalized) or _PRIVATE_KEY_TEXT_RE.search(normalized):
        return None
    return normalized


def _breadcrumb_key_allowed(key: Any) -> bool:
    if not _diagnostic_key_name(key) or _sensitive_key(key):
        return False
    tokens = {token.lower() for token in _KEY_TOKEN_RE.findall(key)}
    if tokens & _BREADCRUMB_FORBIDDEN_KEY_TOKENS:
        return False
    lowered = key.lower()
    return not any(part in lowered for part in _BREADCRUMB_FORBIDDEN_SUBSTRINGS)


def _scrub_breadcrumb_text(text: str, *, limit: int) -> str:
    collapsed = _BREADCRUMB_WHITESPACE_RE.sub(" ", text).strip()
    if not collapsed:
        return ""
    scrubbed = _scrub_string(collapsed)
    scrubbed = _BREADCRUMB_WINDOWS_PATH_RE.sub(_FILTERED, scrubbed)
    scrubbed = _BREADCRUMB_POSIX_PATH_RE.sub(_FILTERED, scrubbed)
    if len(scrubbed) > limit:
        return scrubbed[:limit].rstrip()
    return scrubbed


def _clean_breadcrumb_data(
    data: Mapping[str, object] | None,
) -> dict[str, bool | int | float | str] | None:
    if not isinstance(data, Mapping):
        return None
    cleaned: dict[str, bool | int | float | str] = {}
    for key, value in data.items():
        if len(cleaned) >= _BREADCRUMB_MAX_DATA_ITEMS:
            break
        if not _breadcrumb_key_allowed(key):
            continue
        if isinstance(value, (bool, int, float)):
            cleaned[key] = value
        elif isinstance(value, str):
            text = _scrub_breadcrumb_text(value, limit=_BREADCRUMB_DATA_VALUE_LIMIT)
            if text:
                cleaned[key] = text
    return cleaned or None


def add_domain_breadcrumb(
    category: str,
    message: str,
    *,
    data: dict[str, object] | None = None,
    level: str = "info",
) -> bool:
    """Record a static, payload-free domain breadcrumb when Sentry is active."""
    valid_category = _valid_breadcrumb_category(category)
    if valid_category is None or type(message) is not str:
        return False
    clean_message = _scrub_breadcrumb_text(message, limit=_BREADCRUMB_MESSAGE_LIMIT)
    if not clean_message:
        return False
    sdk = _active_sentry_sdk()
    if sdk is None:
        return False
    clean_level = (
        level if isinstance(level, str) and level in _BREADCRUMB_LEVELS else "info"
    )
    clean_data = _clean_breadcrumb_data(data)
    crumb: dict[str, Any] = {
        "category": valid_category,
        "message": clean_message,
        "level": clean_level,
    }
    if clean_data is not None:
        crumb["data"] = clean_data
    try:
        sdk.add_breadcrumb(crumb)
    except Exception:  # noqa: BLE001 - breadcrumbs must stay non-fatal.
        _note_capture_fallback()
        return False
    return True


CLOCK_FAILURE_REPORT_INTERVAL_SECONDS = 5.0
_CLOCK_INCIDENT_SIGNATURE: str | None = None
_CLOCK_NEXT_CAPTURE_AT = float("-inf")


def _clock_failure_signature(error: BaseException) -> str:
    """D48-07: category for the shared tick/render clock budget."""
    return f"{type(error).__module__}.{type(error).__qualname__}"


def should_capture_clock_failure(
    error: BaseException,
    *,
    now_monotonic: float | None = None,
) -> bool:
    """D48-07: shared bounded budget across tick and render.

    Same type with changing text stays one incident. Distinct type
    starts a new incident. Check runs before SDK use so suppressed
    repeats never consume quota. Validation stays silent.
    """
    if isinstance(error, ValueError):
        return False
    now = time.monotonic() if now_monotonic is None else now_monotonic
    signature = _clock_failure_signature(error)
    global _CLOCK_INCIDENT_SIGNATURE, _CLOCK_NEXT_CAPTURE_AT
    if signature != _CLOCK_INCIDENT_SIGNATURE:
        _CLOCK_INCIDENT_SIGNATURE = signature
        _CLOCK_NEXT_CAPTURE_AT = now + CLOCK_FAILURE_REPORT_INTERVAL_SECONDS
        return True
    if now >= _CLOCK_NEXT_CAPTURE_AT:
        _CLOCK_NEXT_CAPTURE_AT = now + CLOCK_FAILURE_REPORT_INTERVAL_SECONDS
        return True
    return False


def note_clock_recovery() -> None:
    """D48-07: clear incident so recurrence after success reports."""
    global _CLOCK_INCIDENT_SIGNATURE
    _CLOCK_INCIDENT_SIGNATURE = None


def reset_clock_incident_budget() -> None:
    """Test seam: reset the D48-07 shared clock incident budget."""
    global _CLOCK_INCIDENT_SIGNATURE, _CLOCK_NEXT_CAPTURE_AT
    _CLOCK_INCIDENT_SIGNATURE = None
    _CLOCK_NEXT_CAPTURE_AT = float("-inf")


def capture_clock_failure(error: BaseException) -> bool:
    """D48-07: gated capture; True when the incident budget allowed."""
    if not should_capture_clock_failure(error):
        return False
    capture_exception(error)
    return True


ROOM_READ_FAILURE_REPORT_INTERVAL_SECONDS = 5.0
_ROOM_READ_INCIDENT_SIGNATURE: str | None = None
_ROOM_READ_NEXT_CAPTURE_AT = float("-inf")


def _room_read_failure_signature(error: BaseException) -> str:
    """R49-D08: category for the room-read render budget."""
    return f"{type(error).__module__}.{type(error).__qualname__}"


def should_capture_room_read_failure(
    error: BaseException,
    *,
    now_monotonic: float | None = None,
) -> bool:
    """R49-D08: bounded room-read budget across renders.

    Same type with changing text stays one incident. Distinct type
    starts a new incident. Check runs before SDK use so suppressed
    repeats never consume quota. Validation stays silent.
    """
    if isinstance(error, (ValueError, KeyError)):
        return False
    now = time.monotonic() if now_monotonic is None else now_monotonic
    signature = _room_read_failure_signature(error)
    global _ROOM_READ_INCIDENT_SIGNATURE, _ROOM_READ_NEXT_CAPTURE_AT
    if signature != _ROOM_READ_INCIDENT_SIGNATURE:
        _ROOM_READ_INCIDENT_SIGNATURE = signature
        _ROOM_READ_NEXT_CAPTURE_AT = now + ROOM_READ_FAILURE_REPORT_INTERVAL_SECONDS
        return True
    if now >= _ROOM_READ_NEXT_CAPTURE_AT:
        _ROOM_READ_NEXT_CAPTURE_AT = now + ROOM_READ_FAILURE_REPORT_INTERVAL_SECONDS
        return True
    return False


def note_room_read_recovery() -> None:
    """R49-D08: clear incident so recurrence after success reports."""
    global _ROOM_READ_INCIDENT_SIGNATURE
    _ROOM_READ_INCIDENT_SIGNATURE = None


def reset_room_read_incident_budget() -> None:
    """Test seam: reset the R49-D08 room-read incident budget."""
    global _ROOM_READ_INCIDENT_SIGNATURE, _ROOM_READ_NEXT_CAPTURE_AT
    _ROOM_READ_INCIDENT_SIGNATURE = None
    _ROOM_READ_NEXT_CAPTURE_AT = float("-inf")


def capture_room_read_failure(error: BaseException) -> bool:
    """R49-D08: gated capture; True when the incident budget allowed."""
    if not should_capture_room_read_failure(error):
        return False
    capture_exception(error)
    return True


PENDING_BREAK_READ_FAILURE_REPORT_INTERVAL_SECONDS = 5.0
_PENDING_BREAK_READ_INCIDENT_SIGNATURE: str | None = None
_PENDING_BREAK_READ_NEXT_CAPTURE_AT = float("-inf")


def _pending_break_read_failure_signature(error: BaseException) -> str:
    """R50-D02: category for the pending-break read render budget."""
    return f"{type(error).__module__}.{type(error).__qualname__}"


def should_capture_pending_break_read_failure(
    error: BaseException,
    *,
    now_monotonic: float | None = None,
) -> bool:
    """R50-D02: bounded pending-break read budget across ticks.

    Same type with changing text stays one incident. Distinct type
    starts a new incident. Check runs before SDK use so suppressed
    repeats never consume quota. Validation stays silent. Independent
    of the clock and room-read budgets.
    """
    if isinstance(error, ValueError):
        return False
    now = time.monotonic() if now_monotonic is None else now_monotonic
    signature = _pending_break_read_failure_signature(error)
    global _PENDING_BREAK_READ_INCIDENT_SIGNATURE
    global _PENDING_BREAK_READ_NEXT_CAPTURE_AT
    if signature != _PENDING_BREAK_READ_INCIDENT_SIGNATURE:
        _PENDING_BREAK_READ_INCIDENT_SIGNATURE = signature
        _PENDING_BREAK_READ_NEXT_CAPTURE_AT = (
            now + PENDING_BREAK_READ_FAILURE_REPORT_INTERVAL_SECONDS
        )
        return True
    if now >= _PENDING_BREAK_READ_NEXT_CAPTURE_AT:
        _PENDING_BREAK_READ_NEXT_CAPTURE_AT = (
            now + PENDING_BREAK_READ_FAILURE_REPORT_INTERVAL_SECONDS
        )
        return True
    return False


def note_pending_break_read_recovery() -> None:
    """R50-D02: clear incident so recurrence after success reports."""
    global _PENDING_BREAK_READ_INCIDENT_SIGNATURE
    _PENDING_BREAK_READ_INCIDENT_SIGNATURE = None


def reset_pending_break_read_incident_budget() -> None:
    """Test seam: reset the R50-D02 pending-break read incident budget."""
    global _PENDING_BREAK_READ_INCIDENT_SIGNATURE
    global _PENDING_BREAK_READ_NEXT_CAPTURE_AT
    _PENDING_BREAK_READ_INCIDENT_SIGNATURE = None
    _PENDING_BREAK_READ_NEXT_CAPTURE_AT = float("-inf")


def capture_pending_break_read_failure(error: BaseException) -> bool:
    """R50-D02: gated capture; True when the incident budget allowed."""
    if not should_capture_pending_break_read_failure(error):
        return False
    capture_exception(error)
    return True


CLOUD_CREDENTIAL_REPORT_INTERVAL_SECONDS = 5.0
CLOUD_CREDENTIAL_SHARED_BUDGET = 4
_CLOUD_CREDENTIAL_OPERATIONS = frozenset(
    {
        "save",
        "login",
        "sync",
        "preview_bootstrap",
        "resolve_bootstrap",
        "revision_stream",
        "restore",
    }
)
_CLOUD_CREDENTIAL_CAUSES = frozenset(
    {"filesystem", "secure-store-infra", "unexpected"}
)
_CLOUD_CREDENTIAL_NEXT_AT: dict[str, float] = {}
_CLOUD_CREDENTIAL_SHARED_COUNT = 0
_CLOUD_CREDENTIAL_TAG_OPERATION = "cloud_credential.operation"
_CLOUD_CREDENTIAL_TAG_CAUSE = "cloud_credential.cause"
_CLOUD_CREDENTIAL_CONTEXT_KEY = "cloud_credential"
_CLOUD_CREDENTIAL_MESSAGE_RE = re.compile(r"^cloud credential (\S+) failed: (\S+)$")


def _validated_cloud_taxonomy(operation: Any, cause: Any) -> tuple[str | None, str | None]:
    """R51-L03: finite taxonomy only; anything else stays silent."""
    if isinstance(operation, str) and isinstance(cause, str):
        if operation in _CLOUD_CREDENTIAL_OPERATIONS and cause in _CLOUD_CREDENTIAL_CAUSES:
            return operation, cause
    return None, None


def _extract_cloud_taxonomy(event: dict[str, Any]) -> tuple[str | None, str | None]:
    """R51-L03: read taxonomy from tags, context, or fixed message."""
    try:
        tags = event.get("tags")
        if isinstance(tags, dict):
            operation, cause = _validated_cloud_taxonomy(
                tags.get(_CLOUD_CREDENTIAL_TAG_OPERATION),
                tags.get(_CLOUD_CREDENTIAL_TAG_CAUSE),
            )
            if operation is not None and cause is not None:
                return operation, cause
        contexts = event.get("contexts")
        if isinstance(contexts, dict):
            inner = contexts.get(_CLOUD_CREDENTIAL_CONTEXT_KEY)
            if isinstance(inner, dict):
                operation, cause = _validated_cloud_taxonomy(
                    inner.get("operation"), inner.get("cause")
                )
                if operation is not None and cause is not None:
                    return operation, cause
        exception = event.get("exception")
        values = exception.get("values") if isinstance(exception, dict) else None
        for item in values if isinstance(values, list) else []:
            value = item.get("value") if isinstance(item, dict) else None
            if not isinstance(value, str):
                continue
            match = _CLOUD_CREDENTIAL_MESSAGE_RE.match(value.strip())
            if match:
                operation, cause = _validated_cloud_taxonomy(*match.groups())
                if operation is not None and cause is not None:
                    return operation, cause
    except Exception:  # noqa: BLE001 - extraction stays non-fatal.
        return None, None
    return None, None


def _attach_cloud_taxonomy(cleaned: dict[str, Any], operation: str, cause: str) -> None:
    """R51-L03: write validated taxonomy into tags and context."""
    try:
        tags = cleaned.get("tags")
        if not isinstance(tags, dict):
            tags = {}
            cleaned["tags"] = tags
        tags[_CLOUD_CREDENTIAL_TAG_OPERATION] = operation
        tags[_CLOUD_CREDENTIAL_TAG_CAUSE] = cause
        contexts = cleaned.get("contexts")
        if not isinstance(contexts, dict):
            contexts = {}
            cleaned["contexts"] = contexts
        contexts[_CLOUD_CREDENTIAL_CONTEXT_KEY] = {"operation": operation, "cause": cause}
    except Exception:  # noqa: BLE001 - attach stays non-fatal.
        pass


def _cloud_credential_key_valid(operation: str, cause: str) -> bool:
    """R51-L01: fixed taxonomy only; unknown keys stay silent."""
    return operation in _CLOUD_CREDENTIAL_OPERATIONS and cause in _CLOUD_CREDENTIAL_CAUSES


def should_capture_cloud_credential(
    operation: str, cause: str, *, now_monotonic: float | None = None
) -> bool:
    """R51-L01: per-key throttle plus shared epoch cap.

    Each operation:cause key recurs no faster than the report
    interval. Alternating keys cannot rearm each other because
    every key keeps its own timestamp. The shared count bounds
    a many-key burst within one recovery epoch.
    """
    if not _cloud_credential_key_valid(operation, cause):
        return False
    now = time.monotonic() if now_monotonic is None else now_monotonic
    signature = f"{operation}:{cause}"
    global _CLOUD_CREDENTIAL_SHARED_COUNT
    if now < _CLOUD_CREDENTIAL_NEXT_AT.get(signature, float("-inf")):
        return False
    if _CLOUD_CREDENTIAL_SHARED_COUNT >= CLOUD_CREDENTIAL_SHARED_BUDGET:
        return False
    _CLOUD_CREDENTIAL_NEXT_AT[signature] = (
        now + CLOUD_CREDENTIAL_REPORT_INTERVAL_SECONDS
    )
    _CLOUD_CREDENTIAL_SHARED_COUNT += 1
    return True


def note_cloud_credential_recovery() -> None:
    """R51-L01: clear per-key and shared budget after success."""
    global _CLOUD_CREDENTIAL_SHARED_COUNT
    _CLOUD_CREDENTIAL_NEXT_AT.clear()
    _CLOUD_CREDENTIAL_SHARED_COUNT = 0


def reset_cloud_credential_budget() -> None:
    """Test seam: reset the R51-L01 cloud credential budget."""
    global _CLOUD_CREDENTIAL_SHARED_COUNT
    _CLOUD_CREDENTIAL_NEXT_AT.clear()
    _CLOUD_CREDENTIAL_SHARED_COUNT = 0


def capture_cloud_credential(operation: str, cause: str) -> bool:
    """R51-L01: gated payload-free capture; True when budget allowed.

    R51-L03: taxonomy also rides in tags/context; scrubber re-attaches
    validated operation/cause after `"credential"` key filtering.
    """
    if not should_capture_cloud_credential(operation, cause):
        return False
    try:
        import sentry_sdk

        error = RuntimeError(f"cloud credential {operation} failed: {cause}")
        try:
            with sentry_sdk.new_scope() as scope:
                scope.set_tag(_CLOUD_CREDENTIAL_TAG_OPERATION, operation)
                scope.set_tag(_CLOUD_CREDENTIAL_TAG_CAUSE, cause)
                scope.set_context(
                    _CLOUD_CREDENTIAL_CONTEXT_KEY,
                    {"operation": operation, "cause": cause},
                )
                capture_exception(error)
        except Exception:  # noqa: BLE001 - scope isolation stays best-effort.
            capture_exception(error)
    except Exception:  # noqa: BLE001 - reporting stays non-fatal.
        _note_capture_fallback()
    return True


REVOCATION_STORAGE_REPORT_INTERVAL_SECONDS = 5.0
REVOCATION_STORAGE_SHARED_BUDGET = 4
_REVOCATION_STORAGE_OPERATIONS = frozenset({"restore", "replay"})
_REVOCATION_STORAGE_CAUSES = frozenset(
    {"queue-read", "queue-update", "acknowledge"}
)
_REVOCATION_STORAGE_NEXT_AT: dict[str, float] = {}
_REVOCATION_STORAGE_SHARED_COUNT = 0
_REVOCATION_STORAGE_TAG_OPERATION = "revocation_storage.operation"
_REVOCATION_STORAGE_TAG_CAUSE = "revocation_storage.cause"
_REVOCATION_STORAGE_CONTEXT_KEY = "revocation_storage"


def _revocation_storage_key_valid(operation: str, cause: str) -> bool:
    """R51-L02: fixed taxonomy only; unknown keys stay silent."""
    return (
        operation in _REVOCATION_STORAGE_OPERATIONS
        and cause in _REVOCATION_STORAGE_CAUSES
    )


def should_capture_revocation_storage(
    operation: str, cause: str, *, now_monotonic: float | None = None
) -> bool:
    """R51-L02: per-key throttle plus shared epoch cap."""
    if not _revocation_storage_key_valid(operation, cause):
        return False
    now = time.monotonic() if now_monotonic is None else now_monotonic
    signature = f"{operation}:{cause}"
    global _REVOCATION_STORAGE_SHARED_COUNT
    if now < _REVOCATION_STORAGE_NEXT_AT.get(signature, float("-inf")):
        return False
    if _REVOCATION_STORAGE_SHARED_COUNT >= REVOCATION_STORAGE_SHARED_BUDGET:
        return False
    _REVOCATION_STORAGE_NEXT_AT[signature] = (
        now + REVOCATION_STORAGE_REPORT_INTERVAL_SECONDS
    )
    _REVOCATION_STORAGE_SHARED_COUNT += 1
    return True


def note_revocation_storage_recovery() -> None:
    """R51-L02: clear per-key and shared budget after success."""
    global _REVOCATION_STORAGE_SHARED_COUNT
    _REVOCATION_STORAGE_NEXT_AT.clear()
    _REVOCATION_STORAGE_SHARED_COUNT = 0


def reset_revocation_storage_budget() -> None:
    """Test seam: reset the R51-L02 revocation storage budget."""
    global _REVOCATION_STORAGE_SHARED_COUNT
    _REVOCATION_STORAGE_NEXT_AT.clear()
    _REVOCATION_STORAGE_SHARED_COUNT = 0


def capture_revocation_storage(operation: str, cause: str) -> bool:
    """R51-L02: gated payload-free capture; True when budget allowed."""
    if not should_capture_revocation_storage(operation, cause):
        return False
    try:
        import sentry_sdk

        error = RuntimeError(f"revocation {operation} failed: {cause}")
        try:
            with sentry_sdk.new_scope() as scope:
                scope.set_tag(_REVOCATION_STORAGE_TAG_OPERATION, operation)
                scope.set_tag(_REVOCATION_STORAGE_TAG_CAUSE, cause)
                scope.set_context(
                    _REVOCATION_STORAGE_CONTEXT_KEY,
                    {"operation": operation, "cause": cause},
                )
                capture_exception(error)
        except Exception:  # noqa: BLE001 - scope isolation stays best-effort.
            capture_exception(error)
    except Exception:  # noqa: BLE001 - reporting stays non-fatal.
        _note_capture_fallback()
    return True


def _sentry_sys_excepthook(exc_type: Any, exc_value: Any, exc_tb: Any) -> None:
    """D29: report uncaught exceptions, then chain to the prior hook."""
    if exc_value is not None:
        try:
            capture_exception(exc_value)
        except Exception:  # noqa: BLE001 - hook must stay non-fatal.
            pass
    try:
        previous = _ORIGINAL_SYS_EXCEPTHOOK
        if previous is not None:
            sdk = sys.modules.get("sentry_sdk")
            if sdk is None:
                previous(exc_type, exc_value, exc_tb)
            else:
                # Our capture owns this exception. An inherited SDK hook
                # must still print diagnostics, but must not report again.
                # A forked scope drops only events from this chained call.
                with sdk.new_scope() as scope:
                    scope.add_event_processor(lambda event, hint: None)
                    previous(exc_type, exc_value, exc_tb)
    except Exception:  # noqa: BLE001 - chaining must stay non-fatal.
        pass


def _sentry_qt_message_handler(mode: Any, context: Any, message: Any) -> None:
    """D29: report fatal/critical Qt messages, then chain to prior handler."""
    emit = not _sentry_init_blocked(None)
    try:
        from PySide6.QtCore import QtMsgType

        fatal = (QtMsgType.QtFatalMsg, QtMsgType.QtCriticalMsg)
        if emit and mode in fatal:
            try:
                import sentry_sdk

                sentry_sdk.capture_message(_scrub_string(str(message)))
            except Exception:  # noqa: BLE001 - reporting stays non-fatal.
                _note_capture_fallback()
    finally:
        try:
            previous = _ORIGINAL_QT_MESSAGE_HANDLER
            if previous is not None:
                previous(mode, context, message)
        except Exception:  # noqa: BLE001 - chaining stays non-fatal.
            pass


def install_qt_message_handler() -> bool:
    """D29: install the Qt message handler once; False when unavailable."""
    global _QT_MESSAGE_HANDLER_INSTALLED, _ORIGINAL_QT_MESSAGE_HANDLER
    if _QT_MESSAGE_HANDLER_INSTALLED:
        return True
    try:
        from PySide6.QtCore import qInstallMessageHandler
    except ImportError:
        return False
    try:
        _ORIGINAL_QT_MESSAGE_HANDLER = qInstallMessageHandler(
            _sentry_qt_message_handler
        )
    except Exception:  # noqa: BLE001 - install stays non-fatal.
        return False
    _QT_MESSAGE_HANDLER_INSTALLED = True
    return True


def install_exception_handlers() -> bool:
    """D29: install sys.excepthook + Qt handler once (idempotent).

    Safe to call repeatedly and safe to call after ``init_sentry``: the
    second call is a no-op so uncaught exceptions report exactly once.
    """
    global _EXCEPTION_HANDLERS_INSTALLED, _ORIGINAL_SYS_EXCEPTHOOK
    if _EXCEPTION_HANDLERS_INSTALLED:
        return True
    if _ORIGINAL_SYS_EXCEPTHOOK is None:
        _ORIGINAL_SYS_EXCEPTHOOK = sys.excepthook
    sys.excepthook = _sentry_sys_excepthook
    _EXCEPTION_HANDLERS_INSTALLED = True
    try:
        install_qt_message_handler()
    except Exception:  # noqa: BLE001 - Qt install stays best-effort.
        pass
    return True


def _running_under_test_runner() -> bool:
    return "pytest" in sys.modules or "unittest" in sys.modules


def _tests_opted_in(env: Mapping[str, str] | None) -> bool:
    if env is not None and _is_truthy(
        env.get(POMODOROUGH_SENTRY_ALLOW_IN_TESTS_ENV_VAR)
    ):
        return True
    return _is_truthy(os.environ.get(POMODOROUGH_SENTRY_ALLOW_IN_TESTS_ENV_VAR))


def _nonproduction_launch(environment: Mapping[str, str]) -> bool:
    flags = (
        "CI", "GITHUB_ACTIONS", "POMODOROUGH_SHARED_CORE_SMOKE",
        "POMODOROUGH_OAUTH_ARTIFACT_SELF_TEST", "POMODOROUGH_PLATFORM_STORE_SELF_TEST",
    )
    return any(_is_truthy(environment.get(key)) for key in flags) or bool(
        environment.get("POMODOROUGH_SCREENSHOT") or environment.get("PYTEST_CURRENT_TEST")
    )


def _sentry_init_blocked(env: Mapping[str, str] | None) -> bool:
    # Standalone children do not import their parent's test runner. Keep
    # process markers authoritative even when a caller supplies an env map.
    sources = (os.environ, env if env is not None else {})
    automated = _running_under_test_runner() or any(
        _nonproduction_launch(source) for source in sources
    )
    return automated and not _tests_opted_in(env)


def init_sentry(
    *,
    dsn: str | None,
    release: str | None = None,
    environment: str = SENTRY_ENVIRONMENT,
    force: bool = False,
) -> bool:
    if not force and _sentry_init_blocked(None):
        return False
    if _valid_dsn_or_none(dsn) is None:
        return False
    # D29: save the pre-SDK hook so our post-init hook replaces (not wraps)
    # sentry_sdk's own ExcepthookIntegration hook. Chaining to the pre-SDK
    # hook keeps exactly one Sentry report per uncaught exception.
    pre_init_hook = sys.excepthook
    try:
        import sentry_sdk
    except ImportError:
        return False
    try:
        sentry_sdk.init(
            dsn=dsn.strip() if isinstance(dsn, str) else dsn,
            release=release or __version__,
            environment=environment,
            send_default_pii=False,
            # Privacy: never send hostname (separate hunk from scrubber
            # pop above; both ride together as one hostname-privacy fix).
            server_name="",
            # D38: frame locals carry 32B endpoint secrets (`key`/`value`
            # frame vars through Endpoint.bind); never capture them.
            include_local_variables=False,
            before_send=scrub_sentry_event,
            before_breadcrumb=scrub_sentry_breadcrumb,
        )
    except Exception:  # noqa: BLE001 - init failure must stay non-fatal.
        traceback.print_exc()
        return False
    global _ORIGINAL_SYS_EXCEPTHOOK, _EXCEPTION_HANDLERS_INSTALLED
    if not _EXCEPTION_HANDLERS_INSTALLED:
        if _ORIGINAL_SYS_EXCEPTHOOK is None:
            _ORIGINAL_SYS_EXCEPTHOOK = pre_init_hook
        sys.excepthook = _sentry_sys_excepthook
        _EXCEPTION_HANDLERS_INSTALLED = True
    try:
        install_qt_message_handler()
    except Exception:  # noqa: BLE001 - Qt install stays best-effort.
        pass
    return True


def init_sentry_from_environment(
    *,
    env: Mapping[str, str] | None = None,
    config_path: Path | None = None,
    release: str | None = None,
    environment: str = SENTRY_ENVIRONMENT,
    force: bool = False,
) -> bool:
    environment_map = env if env is not None else os.environ
    if not force and _sentry_init_blocked(environment_map):
        return False
    if sentry_disabled(env=environment_map, config_path=config_path):
        return False
    return init_sentry(
        dsn=resolve_dsn(env=environment_map, config_path=config_path),
        release=release,
        environment=environment,
        force=force or _tests_opted_in(environment_map),
    )
