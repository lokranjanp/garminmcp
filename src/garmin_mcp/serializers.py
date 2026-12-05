"""Serialize Garmin responses to JSON with PII redaction."""

import dataclasses
import json
from datetime import date, datetime
from typing import Any

# Lowercased field names stripped by default to prevent accidental exposure of
# home GPS coordinates, account PII, device identifiers, or auth tokens.
SENSITIVE_FIELDS: frozenset[str] = frozenset({
    # GPS & location
    "startlatitude",
    "startlongitude",
    "endlatitude",
    "endlongitude",
    "start_latitude",
    "start_longitude",
    "end_latitude",
    "end_longitude",
    "locationname",
    "location_name",
    "geopolylinedto",
    "polyline",
    # Personal identity & account details
    "email",
    "emailaddress",
    "primaryemailaddress",
    "useremail",
    "fullname",
    "full_name",
    "birthdate",
    "birth_date",
    "profileimageurllarge",
    "profileimageurlmedium",
    "profileimageurlsmall",
    # Device identifiers
    "deviceid",
    "device_id",
    "serialnumber",
    "serial_number",
    "unitid",
    "unit_id",
    # Credentials / tokens
    "password",
    "oauth1_token",
    "oauth2_token",
    "oauth_token",
    "oauth_token_secret",
    "access_token",
    "refresh_token",
    "authorization",
    "di_token",
    "di_refresh_token",
    "profile_image_url_large",
    "profile_image_url_medium",
    "profile_image_url_small",
})

_MAX_SERIALIZATION_DEPTH = 32


def to_jsonable(obj: Any, *, _depth: int = 0) -> Any:
    """Recursively convert objects to JSON-serializable form with recursion depth protection."""
    if _depth > _MAX_SERIALIZATION_DEPTH:
        return "<max-depth-exceeded>"
    if obj is None or isinstance(obj, (bool, int, float, str)):
        return obj
    if isinstance(obj, (date, datetime)):
        return obj.isoformat()
    if isinstance(obj, (list, tuple)):
        return [to_jsonable(x, _depth=_depth + 1) for x in obj]
    if isinstance(obj, dict):
        return {str(k): to_jsonable(v, _depth=_depth + 1) for k, v in obj.items()}
    # Pydantic v2 dataclass / BaseModel
    if hasattr(obj, "model_dump"):
        return to_jsonable(obj.model_dump(), _depth=_depth + 1)
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return {
            f.name: to_jsonable(getattr(obj, f.name), _depth=_depth + 1)
            for f in dataclasses.fields(obj)
        }
    return str(obj)


def redact_sensitive_fields(
    obj: Any,
    *,
    enabled: bool = True,
    extra_fields: frozenset[str] | None = None,
    _depth: int = 0,
) -> Any:
    """Recursively strip sensitive PII, GPS, device, and token fields from serialized structures."""
    if not enabled or _depth > _MAX_SERIALIZATION_DEPTH:
        return obj
    blocked = SENSITIVE_FIELDS if not extra_fields else (SENSITIVE_FIELDS | extra_fields)
    if isinstance(obj, list):
        return [
            redact_sensitive_fields(item, enabled=enabled, extra_fields=extra_fields, _depth=_depth + 1)
            for item in obj
        ]
    if isinstance(obj, dict):
        cleaned: dict[str, Any] = {}
        for key, value in obj.items():
            if str(key).lower() in blocked:
                continue
            cleaned[key] = redact_sensitive_fields(
                value, enabled=enabled, extra_fields=extra_fields, _depth=_depth + 1
            )
        return cleaned
    return obj


def serialize_payload(obj: Any, *, redact_pii: bool = True) -> str:
    """Convert an arbitrary Garmin payload to JSON, redacting sensitive fields by default."""
    jsonable = to_jsonable(obj)
    if redact_pii:
        jsonable = redact_sensitive_fields(jsonable, enabled=True)
    return json.dumps(jsonable, indent=2)
