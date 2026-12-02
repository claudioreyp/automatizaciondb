"""Additive printing JSON fields shared by settings and document snapshots."""

from copy import deepcopy


FONT_SIZES = ("small", "normal", "large")
BRANCH_RASTER = "_branch_print_raster"
PRINTING_JSON_DEFAULTS = {
    "printer_config": {"automatic_printing": True},
    "customer_ticket_template": {
        "font_size": "normal", "header_enabled": False, "header_text": "",
        "footer_enabled": False, "footer_text": "",
    },
    "kitchen_ticket_template": {"font_size": "normal"},
}


def printing_json(field: str, value: dict | None) -> dict:
    result = deepcopy(value) if isinstance(value, dict) else {}
    if field == "customer_ticket_template":
        result.pop(BRANCH_RASTER, None)
    for key, default in PRINTING_JSON_DEFAULTS[field].items():
        supplied = result.get(key, default)
        if key == "font_size":
            valid = supplied in FONT_SIZES
        elif isinstance(default, bool):
            valid = type(supplied) is bool
        else:
            valid = isinstance(supplied, str) and len(supplied) <= 500
        result[key] = supplied if valid else default
    return result


def thermal_device_options(config: dict) -> dict:
    copies = config.get("copies", 1)
    return {
        "print_language": "escpos" if config.get("print_language") == "escpos" else "pixel",
        "paper_width_mm": 58 if config.get("paper_width_mm") == 58 else 80,
        "copies": max(1, min(5, copies)) if type(copies) is int else 1,
    }


def preserve_printing_extensions(field: str, supplied: dict, stored: dict | None) -> dict:
    # Legacy clients replace their known JSON, but cannot erase fields they predate.
    known = set(PRINTING_JSON_DEFAULTS[field])
    if field == "customer_ticket_template":
        known.update({"branding", BRANCH_RASTER})
    preserved = {key: value for key, value in (stored or {}).items()
                 if key in known and key not in supplied}
    return {**deepcopy(preserved), **supplied}
