"""Safety validation for explicit thermostat/DHW setpoint changes.

No automatic changes, and no schedule/plant/DHW mode writes.
"""

from __future__ import annotations

from datetime import datetime, timedelta
import math
from typing import Any

from .model import as_temperature, parse_heating_override
from .states import enum_code


class CommandRejected(ValueError):
    """Cannot safely construct a command using the available cloud snapshot."""


def parse_override_expiration(value: str, now: datetime) -> datetime:
    """Validate the local quarter-hour expiry supported by the Ariston app."""
    try:
        expiry = datetime.fromisoformat(value)
    except ValueError as exc:
        raise CommandRejected("Data oppure ora di fine non valida") from exc
    local_now = now.replace(tzinfo=None)
    if (
        "T" not in value or expiry.tzinfo is not None
        or expiry.minute % 15 or expiry.second or expiry.microsecond
    ):
        raise CommandRejected("Scegli una scadenza con intervalli di 15 minuti")
    if not local_now < expiry <= local_now + timedelta(days=1):
        raise CommandRejected("La deroga deve terminare nelle prossime 24 ore")
    return expiry


def build_override_request(
    snapshot: dict[str, dict[str, Any]],
    temperature: float | None,
    expires_on: datetime | None,
    *, replace_active: bool = False,
) -> dict[str, Any] | None:
    """Build the dedicated mobile API request from confirmed zone state."""
    record = snapshot.get("ZoneDeroga") or {}
    current = parse_heating_override(record)
    if current["status"] == "unavailable" or record.get("readOnly") is True:
        raise CommandRejected("Deroga non disponibile per questa zona")
    if enum_code(snapshot.get("ZoneMode")) != 3:
        raise CommandRejected("Attiva il programma automatico per usare la deroga")

    inactive = {"exp": "1970-01-01T00:00"}
    if temperature is None:
        if current["status"] == "inactive":
            return None
        if current["expires_on"] is None:
            raise CommandRejected("Ariston non ha indicato la scadenza della deroga attiva")
        previous = datetime.fromisoformat(current["expires_on"])
        previous_values = {
            "temp": current["temperature_c"],
            "exp": previous.isoformat(timespec="auto" if previous.second else "minutes"),
        }
        return {
            "new": previous_values,
            "old": {**previous_values, "enab": True},
        }

    if replace_active:
        if current["status"] != "active" or current["expires_on"] is None:
            raise CommandRejected("La deroga da modificare non è più disponibile")
        previous = datetime.fromisoformat(current["expires_on"])
        old = {
            "enab": True,
            "temp": current["temperature_c"],
            "exp": previous.isoformat(timespec="auto" if previous.second else "minutes"),
        }
    else:
        if current["status"] != "inactive":
            raise CommandRejected("È già attiva una deroga")
        old = inactive
    if enum_code(snapshot.get("PlantMode")) not in (1, 2):
        raise CommandRejected("Attiva il riscaldamento per usare la deroga")
    if expires_on is None or expires_on.tzinfo is not None:
        raise CommandRejected("Indica la data e l’ora locale di fine")

    lower = as_temperature({"value": record.get("min")})
    upper = as_temperature({"value": record.get("max")})
    step = as_temperature({"value": record.get("step")})
    if lower is None or upper is None or lower >= upper or step is None or step <= 0:
        raise CommandRejected("Ariston non ha indicato i limiti di temperatura della deroga")
    if isinstance(temperature, bool) or not max(10, lower) <= temperature <= min(30, upper):
        raise CommandRejected("La temperatura è fuori dai limiti della zona")
    steps = (temperature - lower) / step
    if not math.isclose(steps, round(steps), abs_tol=1e-5):
        raise CommandRejected("La temperatura non rispetta l’incremento della zona")
    new = {"enab": True, "temp": temperature, "exp": expires_on.isoformat(timespec="minutes")}
    if new == old:
        return None
    return {"new": new, "old": old}


# Zone must be explicitly pinned, rather than inferred from a parsed string.
_ALLOWED_SETPOINTS: dict[str, tuple[int, float, float]] = {
    "ZoneDesiredTemp": (1, 10.0, 30.0),
    "ZoneComfortTemp": (1, 10.0, 30.0),
    "ZoneEconomyTemp": (1, 10.0, 30.0),
    "DhwTemp": (0, 36.0, 60.0),
    "DhwTimeProgComfortTemp": (0, 35.0, 65.0),
    "DhwTimeProgEconomyTemp": (0, 35.0, 65.0),
}


def build_setpoint_request(
    snapshot: dict[str, dict[str, Any]],
    features: dict[str, Any],
    item_id: str,
    new_value: float,
    *,
    require_manual: bool = False,
) -> dict[str, Any] | None:
    """Build the /dataItems/<plant>/set JSON body with strict safety guards.

    The server's min/max are mandatory; local hard caps are a second guard.
    The old value comes exclusively from a fresh authenticated read.
    Unchanged requests return None instead of generating a duplicate POST.
    """
    if item_id not in _ALLOWED_SETPOINTS:
        raise CommandRejected("This cloud property cannot be modified")
    zone, hard_min, hard_max = _ALLOWED_SETPOINTS[item_id]
    if not isinstance(features, dict) or not features:
        raise CommandRejected("Cloud device features have not been read")
    record = snapshot.get(item_id)
    if not isinstance(record, dict):
        raise CommandRejected("The target property is not present")
    old_value = as_temperature(record)
    if old_value is None:
        raise CommandRejected("No valid previous value for cloud compare-and-set")
    if isinstance(new_value, bool):
        raise CommandRejected("Boolean is not a temperature")
    try:
        new = float(new_value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise CommandRejected("Invalid temperature") from exc
    if not math.isfinite(new):
        raise CommandRejected("Temperature must be finite")

    # Never invent device-specific limits: reject absent or invalid metadata.
    lower = record.get("min")
    upper = record.get("max")
    if lower is None or upper is None or isinstance(lower, bool) or isinstance(upper, bool):
        raise CommandRejected("Device temperature limits are unavailable")
    try:
        lower, upper = float(lower), float(upper)
    except (TypeError, ValueError, OverflowError) as exc:
        raise CommandRejected("Invalid device temperature limits") from exc
    if not all(math.isfinite(value) for value in (lower, upper)) or lower >= upper:
        raise CommandRejected("Invalid device temperature limits")
    if not max(hard_min, lower) <= new <= min(hard_max, upper):
        raise CommandRejected("Temperature outside validated device limits")
    # Device-specific UI and cloud contract both enforce increments.
    resolution_cap = 1.0 if item_id == "DhwTemp" else 0.5
    if abs(new / resolution_cap - round(new / resolution_cap)) > 1e-5:
        raise CommandRejected("Temperature does not match the configured increment")
    if old_value == new:
        return None

    step = record.get("step")
    if step is not None:
        if isinstance(step, bool):
            raise CommandRejected("Invalid device step")
        try:
            resolution = float(step)
        except (ValueError, TypeError, OverflowError) as exc:
            raise CommandRejected("Invalid device step") from exc
        if not math.isfinite(resolution) or resolution <= 0:
            raise CommandRejected("Invalid device step")
        multiple = (new - lower) / resolution
        if abs(multiple - round(multiple)) > 1e-5:
            raise CommandRejected("Requested temperature is not on a supported step")

    # The Climate dial controls the active room temperature and requires manual
    # mode. A separate Comfort number edits the stored Comfort preset even
    # while AUTO is active, without overriding the Cube S's weekly schedule.
    if item_id == "ZoneDesiredTemp" or (item_id == "ZoneComfortTemp" and require_manual):
        if enum_code(snapshot.get("ZoneMode")) != 2:
            raise CommandRejected("Manual heating mode is required")
        if enum_code(snapshot.get("PlantMode")) not in (1, 2):
            raise CommandRejected("The plant is not in a heating mode")

    return {
        "items": [{
            "id": item_id, "zone": zone,
            "prevValue": old_value, "value": new,
        }],
        "features": features,
    }


def build_zone_mode_request(
    snapshot: dict[str, dict[str, Any]],
    features: dict[str, Any],
    new_mode: int,
) -> dict[str, Any] | None:
    """Allow only explicit zone mode changes, retaining the plant mode.

    0=off, 2=manual heating, 3=use Cube S's own weekly schedule. Server
    mode-option lists are mandatory: an absent list must never be guessed.
    """
    if type(new_mode) is not int or new_mode not in (0, 2, 3):
        raise CommandRejected("Unsupported Cube S heating mode")
    if enum_code(snapshot.get("PlantMode")) not in (1, 2):
        raise CommandRejected("Heating can be changed only with plant in winter/heating mode")
    current = snapshot.get("ZoneMode")
    if not isinstance(current, dict):
        raise CommandRejected("Missing Cube S zone mode")
    old = enum_code(current)
    if old not in (0, 1, 2, 3):
        raise CommandRejected("Unsupported current Cube S mode")
    options = current.get("options")
    if not isinstance(options, list) or not options:
        raise CommandRejected("Available heating modes have not been reported by Ariston")
    allowed = set()
    for option in options:
        parsed = enum_code({"value": option})
        if parsed is not None:
            allowed.add(parsed)
    if new_mode not in allowed:
        raise CommandRejected("Selected mode not available on this Cube S")
    if not isinstance(features, dict) or not features:
        raise CommandRejected("Cloud device features not available")
    if new_mode == old:
        return None
    return {
        "items": [{
            "id": "ZoneMode", "zone": 1, "prevValue": old, "value": new_mode,
        }],
        "features": features,
    }



def build_plant_control_request(snapshot, features, item_id: str, value: int):
    """Use only declared boiler modes or a documented 0/1 thermoregulation."""
    if not isinstance(features, dict) or not features:
        raise CommandRejected("Device capabilities unavailable")
    if type(value) is not int:
        raise CommandRejected("Unsupported control value")
    if item_id == "PlantMode":
        allowed = (0, 1, 5)
    elif item_id == "AutomaticThermoregulation":
        allowed = (0, 1)
    else:
        raise CommandRejected("Unsupported plant control")
    if value not in allowed:
        raise CommandRejected("Unsupported plant mode")
    record = snapshot.get(item_id)
    if not isinstance(record, dict):
        raise CommandRejected("Property not available on this boiler")
    old = enum_code(record)
    if old is None:
        raise CommandRejected("Unknown previous state")
    if item_id == "PlantMode" and old not in range(7):
        raise CommandRejected("Unknown prior boiler mode")
    if item_id == "AutomaticThermoregulation" and old not in (0, 1):
        raise CommandRejected("Unknown prior automatic thermoregulation")
    options = record.get("options")
    if item_id == "PlantMode" and not isinstance(options, list):
        raise CommandRejected("Supported boiler modes missing")
    if options is not None:
        if not isinstance(options, list) or not options:
            raise CommandRejected("Invalid cloud control options")
        options_valid = {enum_code({"value": v}) for v in options if not isinstance(v, bool)}
        if value not in options_valid:
            raise CommandRejected("Selected mode not supported by the boiler")
    if value == old:
        return None
    return {"items": [{"id": item_id, "zone": 0, "prevValue": old, "value": value}],
            "features": features}
