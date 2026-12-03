"""Unit normalization and conversion for recipe and inventory quantities.

Volumes convert to volumes and weights to weights. Anything else is a "count"
unit (each, can, clove, bottle...) that only matches itself. Weight and volume
never convert into each other (that would need a density per ingredient), and
"oz" is always weight; write "fl oz" for volume.
"""
import re

VOLUME_ML = {
    "tsp": 4.92892, "tbsp": 14.7868, "fl oz": 29.5735, "cup": 236.588,
    "pint": 473.176, "quart": 946.353, "gallon": 3785.41, "ml": 1.0, "l": 1000.0,
}
WEIGHT_G = {"g": 1.0, "kg": 1000.0, "oz": 28.3495, "lb": 453.592}

_ALIASES = {
    "teaspoon": "tsp", "teaspoons": "tsp", "tsps": "tsp",
    "tablespoon": "tbsp", "tablespoons": "tbsp", "tbsps": "tbsp", "tbs": "tbsp", "tbl": "tbsp",
    "cups": "cup", "c": "cup",
    "fluid ounce": "fl oz", "fluid ounces": "fl oz", "fl. oz": "fl oz", "floz": "fl oz",
    "pints": "pint", "pt": "pint", "quarts": "quart", "qt": "quart",
    "gallons": "gallon", "gal": "gallon",
    "milliliter": "ml", "milliliters": "ml", "millilitre": "ml", "millilitres": "ml", "mls": "ml",
    "liter": "l", "liters": "l", "litre": "l", "litres": "l",
    "gram": "g", "grams": "g", "gr": "g", "kilogram": "kg", "kilograms": "kg", "kgs": "kg",
    "ounce": "oz", "ounces": "oz", "ozs": "oz",
    "pound": "lb", "pounds": "lb", "lbs": "lb",
    "": "each", "ea": "each", "count": "each", "ct": "each", "whole": "each",
    "piece": "each", "pieces": "each", "pc": "each", "pcs": "each",
    "pkg": "package", "pkgs": "package", "packages": "package", "packet": "package", "packets": "package",
}


def canon(unit) -> str:
    """'Tablespoons' -> 'tbsp', 'lbs.' -> 'lb', '' -> 'each', 'cans' -> 'can'."""
    u = re.sub(r"\s+", " ", str(unit or "").strip().lower().rstrip("."))
    if u in _ALIASES:
        return _ALIASES[u]
    if u in VOLUME_ML or u in WEIGHT_G:
        return u
    # generic plural folding for count units: cloves, cans, bunches, boxes
    if u.endswith(("ches", "shes", "xes")):
        return u[:-2]
    if len(u) > 2 and u.endswith("s") and not u.endswith("ss"):
        return u[:-1]
    return u


def family(unit) -> str:
    c = canon(unit)
    if c in VOLUME_ML:
        return "volume"
    if c in WEIGHT_G:
        return "weight"
    return "count:" + c


def convert(qty: float, from_unit, to_unit):
    """qty expressed in to_unit, or None when the units are not comparable."""
    a, b = canon(from_unit), canon(to_unit)
    if a == b:
        return qty
    if a in VOLUME_ML and b in VOLUME_ML:
        return qty * VOLUME_ML[a] / VOLUME_ML[b]
    if a in WEIGHT_G and b in WEIGHT_G:
        return qty * WEIGHT_G[a] / WEIGHT_G[b]
    return None


def compatible(a, b) -> bool:
    return family(a) == family(b)
