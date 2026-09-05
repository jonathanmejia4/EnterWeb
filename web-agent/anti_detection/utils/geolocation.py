"""
Geolocation utilities — UULE generation, city coordinates, timezone mapping.

UULE is Google's encoded location parameter for search geo-targeting.
Format: w+CAIQICI{length_char}{canonical_name}

Used to make Google searches appear to come from a specific city,
matching the Mysterium exit node's IP geolocation.
"""

import logging
from typing import Dict, Optional, Tuple

logger = logging.getLogger(__name__)

# UULE length character encoding
# Index 0 = length 1, index 1 = length 2, etc.
_UULE_CHARS = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"

# Major US city coordinates (lat, lng) and canonical names
# Canonical names from Google's geographic target list
US_CITIES: Dict[str, Dict] = {
    "houston_tx": {"canonical": "Houston,Texas,United States", "lat": 29.7604, "lng": -95.3698, "tz": "America/Chicago"},
    "dallas_tx": {"canonical": "Dallas,Texas,United States", "lat": 32.7767, "lng": -96.7970, "tz": "America/Chicago"},
    "austin_tx": {"canonical": "Austin,Texas,United States", "lat": 30.2672, "lng": -97.7431, "tz": "America/Chicago"},
    "san_antonio_tx": {"canonical": "San Antonio,Texas,United States", "lat": 29.4241, "lng": -98.4936, "tz": "America/Chicago"},
    "phoenix_az": {"canonical": "Phoenix,Arizona,United States", "lat": 33.4484, "lng": -112.0740, "tz": "America/Phoenix"},
    "los_angeles_ca": {"canonical": "Los Angeles,California,United States", "lat": 34.0522, "lng": -118.2437, "tz": "America/Los_Angeles"},
    "new_york_ny": {"canonical": "New York,New York,United States", "lat": 40.7128, "lng": -74.0060, "tz": "America/New_York"},
    "chicago_il": {"canonical": "Chicago,Illinois,United States", "lat": 41.8781, "lng": -87.6298, "tz": "America/Chicago"},
    "miami_fl": {"canonical": "Miami,Florida,United States", "lat": 25.7617, "lng": -80.1918, "tz": "America/New_York"},
    "atlanta_ga": {"canonical": "Atlanta,Georgia,United States", "lat": 33.7490, "lng": -84.3880, "tz": "America/New_York"},
    "denver_co": {"canonical": "Denver,Colorado,United States", "lat": 39.7392, "lng": -104.9903, "tz": "America/Denver"},
    "seattle_wa": {"canonical": "Seattle,Washington,United States", "lat": 47.6062, "lng": -122.3321, "tz": "America/Los_Angeles"},
    "boston_ma": {"canonical": "Boston,Massachusetts,United States", "lat": 42.3601, "lng": -71.0589, "tz": "America/New_York"},
    "las_vegas_nv": {"canonical": "Las Vegas,Nevada,United States", "lat": 36.1699, "lng": -115.1398, "tz": "America/Los_Angeles"},
    "orlando_fl": {"canonical": "Orlando,Florida,United States", "lat": 28.5383, "lng": -81.3792, "tz": "America/New_York"},
    "portland_or": {"canonical": "Portland,Oregon,United States", "lat": 45.5152, "lng": -122.6784, "tz": "America/Los_Angeles"},
    "nashville_tn": {"canonical": "Nashville,Tennessee,United States", "lat": 36.1627, "lng": -86.7816, "tz": "America/Chicago"},
    "charlotte_nc": {"canonical": "Charlotte,North Carolina,United States", "lat": 35.2271, "lng": -80.8431, "tz": "America/New_York"},
    "detroit_mi": {"canonical": "Detroit,Michigan,United States", "lat": 42.3314, "lng": -83.0458, "tz": "America/New_York"},
    "minneapolis_mn": {"canonical": "Minneapolis,Minnesota,United States", "lat": 44.9778, "lng": -93.2650, "tz": "America/Chicago"},
}

# State abbreviation to timezone (default for states not in US_CITIES)
STATE_TIMEZONES: Dict[str, str] = {
    "HI": "Pacific/Honolulu", "AK": "America/Anchorage",
    "WA": "America/Los_Angeles", "OR": "America/Los_Angeles", "CA": "America/Los_Angeles", "NV": "America/Los_Angeles",
    "MT": "America/Denver", "ID": "America/Denver", "WY": "America/Denver", "UT": "America/Denver",
    "CO": "America/Denver", "AZ": "America/Phoenix", "NM": "America/Denver",
    "ND": "America/Chicago", "SD": "America/Chicago", "NE": "America/Chicago", "KS": "America/Chicago",
    "MN": "America/Chicago", "IA": "America/Chicago", "MO": "America/Chicago", "WI": "America/Chicago",
    "IL": "America/Chicago", "TX": "America/Chicago", "OK": "America/Chicago", "AR": "America/Chicago",
    "LA": "America/Chicago", "MS": "America/Chicago", "AL": "America/Chicago", "TN": "America/Chicago",
    "MI": "America/New_York", "IN": "America/New_York", "OH": "America/New_York", "KY": "America/New_York",
    "WV": "America/New_York", "VA": "America/New_York", "NC": "America/New_York", "SC": "America/New_York",
    "GA": "America/New_York", "FL": "America/New_York", "PA": "America/New_York", "NY": "America/New_York",
    "NJ": "America/New_York", "CT": "America/New_York", "RI": "America/New_York", "MA": "America/New_York",
    "VT": "America/New_York", "NH": "America/New_York", "ME": "America/New_York", "MD": "America/New_York",
    "DE": "America/New_York", "DC": "America/New_York",
}


def generate_uule(city: str, state: str, country: str = "United States") -> str:
    """
    Generate a UULE parameter for Google search geo-targeting.

    Args:
        city: City name (e.g., "Houston")
        state: State name or abbreviation (e.g., "Texas" or "TX")
        country: Country name (default "United States")

    Returns:
        UULE string (e.g., "w+CAIQICIaHouston,Texas,United States")
    """
    # Try to find canonical name from our lookup
    key = f"{city.lower().replace(' ', '_')}_{state.lower()[:2]}"
    city_data = US_CITIES.get(key)

    if city_data:
        canonical = city_data["canonical"]
    else:
        # Build canonical name from inputs
        # Convert state abbreviation to full name if needed
        state_full = state if len(state) > 2 else _state_abbrev_to_full(state)
        canonical = f"{city},{state_full},{country}"

    # UULE encoding: w+CAIQICI + length char + canonical name
    length = len(canonical)
    if length < len(_UULE_CHARS):
        length_char = _UULE_CHARS[length - 1]
    else:
        length_char = _UULE_CHARS[-1]  # Max out at 64+

    return f"w+CAIQICI{length_char}{canonical}"


def get_city_coordinates(city: str, state: str) -> Optional[Tuple[float, float]]:
    """
    Get lat/lng for a US city from our lookup table.

    Returns (lat, lng) tuple or None if city not found.
    For cities not in the lookup, use GeocodingService instead.
    """
    key = f"{city.lower().replace(' ', '_')}_{state.lower()[:2]}"
    city_data = US_CITIES.get(key)
    if city_data:
        return (city_data["lat"], city_data["lng"])
    return None


def get_city_timezone(city: str = None, state: str = None) -> str:
    """
    Get timezone for a city/state.

    Tries city lookup first, falls back to state default.
    Returns "America/Chicago" as ultimate fallback (Central Time).
    """
    if city and state:
        key = f"{city.lower().replace(' ', '_')}_{state.lower()[:2]}"
        city_data = US_CITIES.get(key)
        if city_data:
            return city_data["tz"]

    if state:
        abbrev = state.upper()[:2] if len(state) <= 2 else _state_full_to_abbrev(state)
        return STATE_TIMEZONES.get(abbrev, "America/Chicago")

    return "America/Chicago"


def _state_abbrev_to_full(abbrev: str) -> str:
    """Convert state abbreviation to full name."""
    states = {
        "AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas",
        "CA": "California", "CO": "Colorado", "CT": "Connecticut", "DE": "Delaware",
        "FL": "Florida", "GA": "Georgia", "HI": "Hawaii", "ID": "Idaho",
        "IL": "Illinois", "IN": "Indiana", "IA": "Iowa", "KS": "Kansas",
        "KY": "Kentucky", "LA": "Louisiana", "ME": "Maine", "MD": "Maryland",
        "MA": "Massachusetts", "MI": "Michigan", "MN": "Minnesota", "MS": "Mississippi",
        "MO": "Missouri", "MT": "Montana", "NE": "Nebraska", "NV": "Nevada",
        "NH": "New Hampshire", "NJ": "New Jersey", "NM": "New Mexico", "NY": "New York",
        "NC": "North Carolina", "ND": "North Dakota", "OH": "Ohio", "OK": "Oklahoma",
        "OR": "Oregon", "PA": "Pennsylvania", "RI": "Rhode Island", "SC": "South Carolina",
        "SD": "South Dakota", "TN": "Tennessee", "TX": "Texas", "UT": "Utah",
        "VT": "Vermont", "VA": "Virginia", "WA": "Washington", "WV": "West Virginia",
        "WI": "Wisconsin", "WY": "Wyoming", "DC": "District of Columbia",
    }
    return states.get(abbrev.upper(), abbrev)


def _state_full_to_abbrev(full_name: str) -> str:
    """Convert full state name to abbreviation."""
    states = {v.lower(): k for k, v in {
        "AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas",
        "CA": "California", "CO": "Colorado", "CT": "Connecticut", "DE": "Delaware",
        "FL": "Florida", "GA": "Georgia", "HI": "Hawaii", "ID": "Idaho",
        "IL": "Illinois", "IN": "Indiana", "IA": "Iowa", "KS": "Kansas",
        "KY": "Kentucky", "LA": "Louisiana", "ME": "Maine", "MD": "Maryland",
        "MA": "Massachusetts", "MI": "Michigan", "MN": "Minnesota", "MS": "Mississippi",
        "MO": "Missouri", "MT": "Montana", "NE": "Nebraska", "NV": "Nevada",
        "NH": "New Hampshire", "NJ": "New Jersey", "NM": "New Mexico", "NY": "New York",
        "NC": "North Carolina", "ND": "North Dakota", "OH": "Ohio", "OK": "Oklahoma",
        "OR": "Oregon", "PA": "Pennsylvania", "RI": "Rhode Island", "SC": "South Carolina",
        "SD": "South Dakota", "TN": "Tennessee", "TX": "Texas", "UT": "Utah",
        "VT": "Vermont", "VA": "Virginia", "WA": "Washington", "WV": "West Virginia",
        "WI": "Wisconsin", "WY": "Wyoming", "DC": "District of Columbia",
    }.items()}
    return states.get(full_name.lower(), full_name[:2].upper())
