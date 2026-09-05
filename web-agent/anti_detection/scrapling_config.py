"""
Scrapling Fallback Configuration — per-adapter URL templates and CSS selectors.

Each entry maps a tool_id to its Scrapling fallback parameters.
Adapters that do NOT appear here cannot use Scrapling fallback.

Maintained separately from adapter code so selectors can be updated
when sites redesign without touching adapter logic.

Adapters that MUST NOT get fallback (API-based or ToS-blocked):
    google_maps, yelp, craigslist, facebook, proxycurl, captain_data,
    scrapingdog, theirstack, fantastic_jobs, jobspy, revelio_labs,
    weather, slow_scraper (already IS a generic browser scraper)
"""

SCRAPLING_FALLBACK_CONFIGS: dict[str, dict] = {
    "yellow_pages": {
        "enabled": True,
        "fetcher_type": "stealthy",  # Cloudflare-protected
        "url_template": (
            "https://www.yellowpages.com/search"
            "?search_terms={query}&geo_location_terms={city}+{state}"
        ),
        "timeout": 30,
        "selectors": {
            "listing_container": ".search-results .result",
            "name": ".business-name a span",
            "phone": ".phones.phone.primary",
            "address": ".street-address",
            "website": "a.track-visit-website",
        },
    },
    "bbb": {
        "enabled": True,
        "fetcher_type": "stealthy",  # Cloudflare-protected
        "url_template": (
            "https://www.bbb.org/search"
            "?find_country=US&find_entity=10019-000"
            "&find_text={query}&find_loc={city}%2C+{state}&find_type=Category"
        ),
        "timeout": 30,
        "selectors": {
            "listing_container": "[data-testid='search-result']",
            "name": "a.text-blue-medium",
            "phone": ".dtm-phone",
            "address": ".dtm-address",
            "website": "a.dtm-url",
        },
    },
    "state_license": {
        "enabled": True,
        "fetcher_type": "basic",
        "url_template": "",  # Set dynamically per state portal
        "timeout": 20,
        "selectors": {
            "listing_container": ".license-result, .search-result",
            "name": ".licensee-name, .business-name",
            "phone": ".phone",
            "address": ".address",
        },
    },
    "tdlr": {
        "enabled": True,
        "fetcher_type": "stealthy",  # Government site, may have bot detection
        "url_template": "https://www.tdlr.texas.gov/LicenseSearch/",
        "timeout": 20,
        "selectors": {
            "listing_container": "table tr.data-row, .license-result, .result-item",
            "name": ".licensee-name, td:nth-child(2)",
            "license_number": ".license-number, td:nth-child(1)",
            "status": ".license-status, td:nth-child(4)",
        },
    },
    "equipment_supplier": {
        "enabled": False,  # Enable after validating selectors
        "fetcher_type": "basic",
        "url_template": "",
        "timeout": 20,
        "selectors": {
            "listing_container": ".supplier-listing, .result",
            "name": "h3, .company-name",
            "phone": ".phone, .tel",
            "address": ".address",
            "website": "a[href*='http']",
        },
    },
}


def get_scrapling_config(tool_id: str) -> dict:
    """Return Scrapling fallback config for a tool, or empty dict if not configured."""
    return SCRAPLING_FALLBACK_CONFIGS.get(tool_id, {})
