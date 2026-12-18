"""
Walkability score using Walk Score-style distance decay.

For each of 24 amenity categories, find the nearest POI within 1.5 km and
apply a linear distance decay. Categories are weighted and summed to produce
a 0-100 score where 100 = walker's paradise.

Uses straight-line distance as a baseline. Road-network distance (via Valhalla
or OSRM) can be substituted for higher accuracy.
"""

import re

from property_scores.common import model_version
from property_scores.common.overture import (AMENITIES_FILE, BUS_STOPS_FILE,
                                              PARKS_FILE, POIS_FILE,
                                              RAIL_STOPS_FILE, ROADS_FILE,
                                              SPORTS_FIELDS_FILE,
                                              artefact_deployed, get_db, osm_amenities_near,
                                              osm_parks_available, osm_parks_near,
                                              pois_near,
                                              pois_near_detailed, rail_stops_near,
                                              road_crossings, sports_fields_near,
                                              transit_stops_near, walking_trails_near,
                                              water_crossings)

# Exact Overture category → walkability scenario mapping.
# Keys are exact Overture category strings; values are (scenario, sub_type).
CATEGORY_MAP: dict[str, tuple[str, str]] = {
    # Supermarket (weekly shop)
    "supermarket": ("supermarket", "supermarket"),
    "superstore": ("supermarket", "supermarket"),
    "grocery_store": ("convenience", "grocery"),
    "specialty_grocery_store": ("convenience", "specialty"),
    "wholesale_club": ("supermarket", "wholesale"),
    # Convenience (quick buy)
    "convenience_store": ("convenience", "convenience"),
    # Childcare
    "child_care_and_day_care": ("childcare", "childcare"),
    "preschool": ("childcare", "preschool"),
    "kindergarten": ("childcare", "kindergarten"),
    "day_care_preschool": ("childcare", "childcare"),
    # Primary school
    "elementary_school": ("primary_school", "primary"),
    "primary_school": ("primary_school", "primary"),
    # Secondary school
    "high_school": ("secondary_school", "secondary"),
    "secondary_school": ("secondary_school", "secondary"),
    "middle_school": ("secondary_school", "middle"),
    # Train station
    "train_station": ("train", "train"),
    "railway_station": ("train", "train"),
    "subway_station": ("train", "metro"),
    # Tram / bus
    "tram_stop": ("tram_bus", "tram"),
    "bus_stop": ("tram_bus", "bus"),
    "bus_station": ("tram_bus", "bus"),
    "transit_station": ("tram_bus", "transit"),
    # GP / medical clinic
    "doctor": ("gp_clinic", "gp"),
    "general_practitioner": ("gp_clinic", "gp"),
    "medical_center": ("gp_clinic", "clinic"),
    "medical_clinic": ("gp_clinic", "clinic"),
    "urgent_care": ("gp_clinic", "urgent"),
    # Hospital
    "hospital": ("hospital", "hospital"),
    "emergency_room": ("hospital", "emergency"),
    # Pharmacy
    "pharmacy": ("pharmacy", "pharmacy"),
    "drugstore": ("pharmacy", "drugstore"),
    # Park / green space
    "park": ("park", "park"),
    "memorial_park": ("park", "memorial"),
    "garden": ("park", "garden"),
    "botanical_garden": ("park", "botanical"),
    "recreation_area": ("park", "recreation"),
    "nature_reserve": ("park", "nature"),
    "national_park": ("park", "national"),
    # Playground / kids
    "playground": ("playground", "playground"),
    "skate_park": ("playground", "skate"),
    "kids_recreation_and_party": ("playground", "kids"),
    # Dog park
    "dog_park": ("dog_park", "dog"),
    # Sports / oval
    "sports_and_recreation_venue": ("sports", "venue"),
    "soccer_field": ("sports", "soccer"),
    # Clubs and leagues only when the name says where they play: see
    # _SPORTS_CLUB_VENUE.
    "sports_club_and_league": ("sports", "club"),
    # Walking trails
    "hiking_trail": ("walking_trail", "hiking"),
    "mountain_bike_trails": ("walking_trail", "trail"),
    # Water / beach
    "beach": ("beach", "beach"),
    "lake": ("beach", "lake"),
    "swimming_pool": ("pool", "pool"),
    # Cafe
    "cafe": ("cafe", "cafe"),
    "coffee_shop": ("cafe", "coffee"),
    # Restaurant
    "restaurant": ("restaurant", "restaurant"),
    "fast_food_restaurant": ("restaurant", "fast_food"),
    # Gym / fitness
    "gym": ("fitness", "gym"),
    "fitness_center": ("fitness", "fitness"),
    "recreation_center": ("fitness", "recreation"),
    # Shopping
    "shopping_center": ("shopping", "mall"),
    "department_store": ("shopping", "department"),
    "clothing_store": ("shopping", "clothing"),
    "shopping_mall": ("shopping", "mall"),
    # Bank
    "bank": ("bank", "bank"),
    "atm": ("bank", "atm"),
    # Library
    "library": ("library", "library"),
    "public_library": ("library", "public"),
    # Post office
    "post_office": ("post_office", "post"),
}

# Scenarios ordered by importance for a home buyer
SCENARIO_CONFIG: dict[str, dict] = {
    "supermarket":     {"weight": 3.0, "icon": "supermarket",     "label": "Supermarket",          "group": "essential"},
    "train":           {"weight": 3.0, "icon": "train",          "label": "Train Station",        "group": "essential"},
    "primary_school":  {"weight": 2.5, "icon": "school",         "label": "Primary School",       "group": "essential"},
    "gp_clinic":       {"weight": 2.5, "icon": "medical",        "label": "GP / Medical Clinic",  "group": "essential"},
    "park":            {"weight": 2.0, "icon": "park",           "label": "Park / Green Space",   "group": "essential"},
    "playground":      {"weight": 1.5, "icon": "playground",     "label": "Playground",           "group": "essential"},
    "dog_park":        {"weight": 1.0, "icon": "dog",            "label": "Dog Park",             "group": "lifestyle"},
    "walking_trail":   {"weight": 1.0, "icon": "trail",          "label": "Walking / Hiking Trail","group": "lifestyle"},
    "beach":           {"weight": 1.0, "icon": "beach",          "label": "Beach / Lake",         "group": "lifestyle"},
    "sports":          {"weight": 1.0, "icon": "sports",         "label": "Sports Oval / Field",  "group": "lifestyle"},
    "pool":            {"weight": 0.5, "icon": "pool",           "label": "Swimming Pool",        "group": "extra"},
    "childcare":       {"weight": 2.0, "icon": "childcare",      "label": "Childcare / Preschool","group": "essential"},
    "pharmacy":        {"weight": 2.0, "icon": "pharmacy",       "label": "Pharmacy",             "group": "lifestyle"},
    "tram_bus":        {"weight": 2.0, "icon": "bus",            "label": "Tram / Bus Stop",      "group": "essential"},
    "cafe":            {"weight": 1.5, "icon": "cafe",           "label": "Cafe",                 "group": "lifestyle"},
    "restaurant":      {"weight": 1.5, "icon": "restaurant",     "label": "Restaurant",           "group": "lifestyle"},
    "convenience":     {"weight": 1.0, "icon": "convenience",    "label": "Convenience Store",    "group": "lifestyle"},
    "secondary_school":{"weight": 1.5, "icon": "school2",        "label": "Secondary School",     "group": "lifestyle"},
    "hospital":        {"weight": 1.5, "icon": "hospital",       "label": "Hospital",             "group": "lifestyle"},
    "fitness":         {"weight": 1.0, "icon": "fitness",        "label": "Gym / Fitness",        "group": "extra"},
    "shopping":        {"weight": 1.0, "icon": "shopping",       "label": "Shopping Centre",      "group": "extra"},
    "bank":            {"weight": 1.0, "icon": "bank",           "label": "Bank / ATM",           "group": "extra"},
    "library":         {"weight": 0.5, "icon": "library",        "label": "Library",              "group": "extra"},
    "post_office":     {"weight": 0.5, "icon": "post",           "label": "Post Office",          "group": "extra"},
}

# Overture categories to always skip (false positives)
_EXCLUDE_CATS = {
    "marketing_agency", "dance_school", "driving_school", "music_school",
    "language_school", "cooking_school", "art_school", "flight_school",
    "trade_school", "adult_education", "medical_supply", "medical_equipment",
}

# Name substrings that indicate a POI is miscategorized
_NAME_BLACKLIST = [
    "post office", "lpo", "visa", "immigration", "consulting",
    "massage", "holistic", "healing", "therapy", "beauty",
    "supply", "equipment", "wholesale", "federation", "association",
    "council", "institute", "foundation", "society", "union",
    "cosmetic", "plastic surgery", "aesthetic", "laser",
    "online", "virtual", "digital", "interactive", "software",
    "training", "academy", "coaching", "tutoring",
]
# v2 only (model_version.at_least("v2")): a company's head office is not the
# shop, clinic or gym it is filed as.
_NAME_BLACKLIST_V2 = ["head office"]

# "Headquarters" is a head office too ("Chemist Warehouse Head Office",
# "MindChamps Australia Headquarters"), except where it is a trading name:
# gyms and cafes use it ("Headquarters Fitness Centre", "Tribe Headquarters",
# "Headquarters on Henley"; 2026-12-09 national check).
_HQ_TRADING_NAME_SCENARIOS = ("fitness", "cafe", "restaurant")

# School scenarios (primary and secondary). Overture files study-abroad and
# migration agents as elementary_school ("The Way Education Services" at 303
# Collins St, named in Devanagari) and early-learning centres as schools
# ("Valley Creche & Kindergarten" as elementary_school). 2026-12-09 audit.
_SCHOOL_NAME_EXCLUDE = ["education services", "education service", "migration",
                        "tutoring", "tuition"]
# Early-learning words exclude only when the name does not also say school or
# college: "St Mary's Primary School and Kindergarten" is a school.
_SCHOOL_EARLY_LEARNING = ["creche", "crèche", "kindergarten", "childcare",
                          "child care", "early learning"]
_SCHOOL_SCENARIOS = ("primary_school", "secondary_school")
# "school" or "primary" that is not "pre-school" / "pre-primary" ("Hastings
# Pre-School Kindergarten" is filed as elementary_school; "Our Lady of Mercy
# Primary & Pre-Primary & Kindergarten" is a school), or "college".
_SCHOOL_WORD = re.compile(
    r"(?<!pre-)(?<!pre )\b(school|primary)\b|\bcollege\b")

# Hospital: Overture files GP practices as hospital ("Healthcare on Collins",
# a family practice). These words exclude unless the name says hospital.
_HOSPITAL_CLINIC_WORDS = ["healthcare on", "clinic", "medical center",
                          "medical practice", "family practice", "general practice"]

# Hotels filed as gyms ("SKYE Suites Parramatta"): a residents' gym is not one
# the public can walk into.
_FITNESS_HOTEL_WORDS = ["hotel", "suites", "motel", "serviced apartments"]

# sports_club_and_league is mostly teams and leagues (ArchiSoccer, a social
# league "at" 350 Bourke St; Sri Lanka Cricket Sydney at an office in
# Parramatta), but it also holds the places a club owns: bowling greens,
# tennis courts, golf courses, surf life saving clubhouses, named reserves.
# Keep a club only when its name names a place or a facility. Team-sport and
# discipline words (football, cricket, netball, swimming, rowing) name an
# organisation that plays on someone else's ground, so they are not enough
# on their own; "park" counts only as the last word ("Lambert Park", not
# "Queens Park Soccer Club", where it is the suburb). 2026-12-09 national
# check of all 8,738 sports_club_and_league records.
_SPORTS_CLUB_VENUE = re.compile(
    r"\b(courts?|ovals?|grounds?|reserve|stadium|arena|rink|pavilion|complex"
    r"|club ?rooms|club ?house|velodrome|pitch(es)?|pools?|aquatic|bowls|bowling"
    r"|croquet|golf|tennis|surf club|surf life ?saving|life ?saving|slsc|range"
    r"|fields)\b"
    r"|\b(park|field)\s*$"
    r"|\b(sports?|sporting|recreation|leisure|tennis|netball|hockey|athletics"
    r"|squash|basketball|badminton|equestrian)\s+(centre|center)\b")
# Or when its address line opens at a ground: "Doveton North Cricket Club,
# Power Reserve, 203-205 Power Rd", "Medowie Soccer Club, Yulong Oval" (832
# more clubs nationally). A venue word followed by a street type is a street
# ("Park St", "Reserve Rd"), not a ground.
_STREET_TYPE = (r"(st|street|rd|road|ave|avenue|dr|drive|pde|parade|cres|crescent"
                r"|ct|court|pl|place|tce|terrace|hwy|highway|lane|ln|way|blvd"
                r"|boulevard|cl|close|gr|grove|cct|circuit|esp|esplanade)")
_SPORTS_CLUB_VENUE_ADDR = re.compile(
    r"\b(reserve|oval|grounds?|park|stadium|showgrounds?|pavilions?"
    r"|sports? (centre|center|complex|ground)|leisure centre"
    r"|recreation (centre|reserve|ground))\b(?!\s+" + _STREET_TYPE + r"\b)")

# Alternate-category vetoes (Overture categories.alternate). Each set was read
# off the national alternate distribution for the scenario's categories
# (2026-12-09): an alternate goes in only when nearly every record carrying it
# is not the scenario. Alternates that also sit on many real places stay out:
# test_preparation (17 school records, 15 real schools), arts_and_entertainment
# (Kelso High School), language_school (Intensive English Centres are public
# schools), pool_cleaning (497 pools, nearly all public), hotel on a pool (Manly
# Aquatic Centre).
_SCHOOL_ALT_VETO = frozenset({
    # The School For Excellence (VCE tutoring, 477 Collins St) is the one
    # adult_education school record; OSHC programmes; tutoring colleges;
    # TEFL / microlight schools.
    "adult_education", "tutoring_center", "after_school_program",
    "vocational_and_technical_school"})
# Mr McClelland's Finishing School (an etiquette school filed as
# middle_school; its alternates are school + arts_and_entertainment).
_SCHOOL_NAME_NOT_A_SCHOOL = ["finishing school", "etiquette", "deportment",
                             "charm school"]

# GP: Overture's doctor / medical_center hold allied health, alternative
# medicine, diagnostics, cosmetic clinics, vets and offices (LH Chinese
# Medicine Clinic: acupuncture; Latitudes Group International: real_estate).
# These alternates drop the record unless something says general practice
# (a family_practice alternate, or a GP name: "Robina 7 Day Doctors and
# Acupuncture", "Port Kennedy General Practice" with chiropractor).
_GP_ALT_VETO = frozenset({
    "acupuncture", "chiropractor", "physical_therapy", "massage_therapy",
    "massage", "naturopathic_holistic", "alternative_medicine", "real_estate",
    "veterinarian", "pets", "laboratory_testing", "radiologist",
    "beauty_salon", "beauty_and_spa", "medical_spa", "spas",
    "laser_hair_removal", "plastic_surgeon", "speech_therapist", "audiologist",
    "podiatrist", "optometrist", "eye_care_clinic", "occupational_therapy",
    "nutritionist", "weight_loss_center", "psychologist", "hotel",
    "corporate_office"})
_GP_ALT_SIGNAL = frozenset({"family_practice", "general_practitioner"})
_GP_NAME_SIGNAL = re.compile(
    r"\b(medical (cent(re|er)|clinic|practice|group)|general practi|family"
    r" (practice|medical|doctors?|health)|gp|doctors|health cent(re|er)"
    r"|bulk ?bill)")
_GP_NAME_NOT_A_GP = ["chinese medicine", "acupuncture", "naturopath", "tcm "]

# Hospital: the category is mostly not hospitals once the name stops saying
# so (2026-12-09: of the 3,108 hospital-category records left after the name
# rules, about 1,200 had no hospital signal; in a 120-record sample they were
# GP clinics, naturopaths, aged care, pathology, a car park and "Assure
# Programs", an employee assistance provider at 451 Little Bourke St filed as
# hospital with a concert-venue alternate). A hospital needs positive
# evidence: a hospital word in the name, or a hospital-type alternate. Not the
# address line: the 80 records it would add are mostly units and practices
# inside a hospital ("Geelong Cardiology Practice", "Charles La Trobe
# Theatre"), shown under their own name, while the hospital has its own record.
# The emergency_room category needs the same evidence: 41 of its 105 records
# have none and are SES units, rescue squads, St John Ambulance, urgent care
# clinics and "First Financial Melbourne" (Level 9, 90 Collins St).
# No counselling veto: the records carrying counseling_and_mental_health are
# psychiatric hospitals (The Park Centre for Mental Health) and health
# services (Barwon Health), not counsellors.
_HOSPITAL_NAME_SIGNAL = re.compile(
    r"hospital|hopital|infirmary|health (services?|campus|care)\b"
    r"|cancer (care )?cent|day (surgery|procedure)|surgical|emergency"
    r"|\bprivate\b|rehabilitation|hospice|maternity|mental health|epworth|calvary"
    # NSW rural hospitals are Multi Purpose Services ("Trundle Multi Purpose
    # Service", "Merriwa Multi Purpose Service").
    r"|multi[- ]?purpose (service|health|centre)"
    r"|(?<!community )\bhealth\s*$")
# Not hospice: in AU data it sits on aged care ("Matilda Nepean").
_HOSPITAL_ALT_SIGNAL = frozenset({"emergency_room", "hospital", "surgical_center",
                                  "childrens_hospital"})

# Pools: hotel and apartment pools are residents' pools (Wet, the W Hotel's
# pool at 408 Flinders Lane: name "Wet", no alternate, address line "W Hotel,
# ..."), and pool builders and shops are filed as swimming_pool with a
# pool_and_hot_tub_services alternate (Narellan Pools, Poolwerx).
_POOL_ALT_VETO = frozenset({"pool_and_hot_tub_services"})
_POOL_PRIVATE_WORDS = re.compile(
    r"\b(hotel|motel|resort|apartments?|condos?|suites|residences)\b"
    r"|\b(hyatt|hilton|sheraton|marriott|novotel|pullman|sofitel|westin"
    r"|intercontinental|four seasons|rydges|mantra|meriton|ibis|mercure)\b")
# Pool trades without that alternate (54 nationally, every one a business):
# builders, inspectors, fencing, cleaning, shops, the big builder brands.
_POOL_TRADE_WORDS = re.compile(
    r"\b(builders?|construction|renovations?|inspections?|inspector|fencing"
    r"|pool (mart|shop|store|supplies|heating|fence|safety|covers?|cleaning"
    r"|services?|care|maintenance|enclosure|company)|poolsafe|enclosures?"
    r"|landscaping|landscapes|pty\.? ?ltd|display (centre|center|village|home)"
    r"|fibreglass|narellan pools|barrier reef pools|poolwerx|swimart"
    r"|compass pools|freedom pools|buccaneer|riverina pools)\b")


# Known supermarket chain names (AU)
_SUPERMARKET_NAMES = [
    "woolworths", "coles", "aldi", "iga", "supa iga", "costco",
    "foodworks", "drakes", "harris farm", "fresh market",
    "nqr", "save on", "supabarn", "ritchies", "romeo's",
]

# Names that are definitely NOT what the category says
_FALSE_POSITIVES = {
    "supermarket": ["safety", "rsea", "auto", "car wash", "pet", "hardware", "timber"],
    "primary_school": ["learning centre", "tutor", "coaching", "cpd", "tj7"],
    "gp_clinic": ["imaging", "radiology", "pathology", "veterinary", "dental",
                  "physiotherapy", "chiropractic", "osteopath", "podiatry"],
    "hospital": ["medical centre", "medical clinic", "health centre", "imaging"],
    "pharmacy": ["nursing", "midwifery", "association", "federation"],
    # No childcare entry. Until 2026-09-03 names containing berwick / doncaster
    # / ringwood / frankston were dropped wholesale to catch a few Overture rows
    # placed at the wrong coordinates. Checked against all 41 such rows: the one
    # mis-placed record (Busy Bees at Doncaster East, sitting in Southbank)
    # carries a correct address, so no name-versus-address rule can catch it,
    # while the rule cost Berwick two real centres and a name-versus-address
    # variant cost four more (Springwood contains "ringwood"). Bo 2026-09-03:
    # delete the rule; a real bad-coordinate check needs suburb boundaries.
    # 2026-12-09: that check now exists without boundaries: the record's own
    # address postcode against the median coordinate of every place claiming
    # that postcode (common/poi_location_filter.py, postcode_far). Busy Bees
    # at Doncaster East is 16 km from postcode 3109's median and is dropped
    # (v2 only).
}
# v2 only: screening services and foot clinics are not a GP (BreastScreen The
# Rose Clinic, Foot & Leg Centre).
_FALSE_POSITIVES_V2 = {
    "gp_clinic": ["breastscreen", "breast screen", "podiatrist"],
}

MAX_WALK_DISTANCE_M = 1500.0
# Summary "no X within ..." threshold. It is compared with the raw
# straight-line distance (not the barrier-adjusted one), so the sentence says
# exactly that instead of implying a walking-route check.
SUMMARY_FAR_STRAIGHT_LINE_M = 1000
# Summary "X within ..." threshold, also raw straight-line: no route time and
# no barrier check, so it must not be phrased as a walking time.
SUMMARY_CLOSE_STRAIGHT_LINE_M = 400
BARRIER_CLASSES = {"motorway", "trunk"}
BARRIER_PENALTY = 2.5

# Payload contract read by DA Leads (web/walkability_contract.py), which
# refuses to sell scores.walkability on its own without it. These strings
# describe what the code below counts: change them together with the code and
# with that module. Coverage values equal to "partial" or starting with
# "unavailable" mean a check did not answer (DA Leads then neither caches the
# result nor sells the component alone).
SCREENING_SCHEMA_VERSION = "amenity-walkability-screening-v1"
COUNT_BASIS_ROWS = "source_rows_before_general_deduplication"
COUNT_BASIS_TRAILS = "source_rows_including_named_trail_segments"
COUNT_BASIS_SCHOOLS = "distinct_school_names"
COUNT_CONTRACT = (
    "poi_count counts retained rows after source filters and before scenario "
    "matching. Category scores use matched row counts, including repeats. "
    "Displayed school counts use distinct lowercased, trimmed names for "
    "locatable options. Walking trails include Overture Places points and "
    "each matched segment of named paths, footways and cycleways from "
    "Overture Transportation. Options collapse repeated names. "
    "unique_facility_count estimates distinct matched names (category if "
    "unnamed) and coordinates rounded to five decimals, grouping transportation "
    "segments by normalized name alone.")
TRANSIT_MODE_BOUNDARY = (
    "Train uses the GTFS rail stop file (train or metro route_type). "
    "tram_bus combines GTFS bus/tram stops with matching Overture Places, "
    "including transit stations. A missing stop does not rule out service.")
SLOPE_UNAVAILABLE = "unavailable_neutral"
SLOPE_NO_COVERAGE = "unavailable_no_elevation_coverage_slope_not_assessed"
# These are data rows in a licensed property response, not a presentation
# carousel. Foundit caught the old contradiction directly: `count: 8` beside
# three `options`. Keep the compact three-option boundary for high-volume
# amenity categories (restaurants, cafes, stops, etc.), but return every
# distinct school the radius query found.
_UNCAPPED_OPTION_SCENARIOS = frozenset({"primary_school", "secondary_school"})
_DEFAULT_OPTIONS_LIMIT = 3


def _match_category(poi_category: str | None, poi_name: str | None = None,
                    alternates=None, address: str | None = None) -> str | None:
    """Map exact Overture category to our scenario. Returns scenario key.

    alternates: Overture categories.alternate; address: the first address's
    freeform line. Both optional (OSM / GTFS rows have neither).

    Every rule added on 2026-12-09 (head offices, the school / GP / hospital /
    pool / gym / sports-club tightening, the alternate and address vetoes) is
    v2 only: Foundit is pinned to v1 and its licence asks for notice before a
    methodology change (docs/score-model-versions.md). v1 reads exactly the
    rules it read before; tests/test_walkability_v1_frozen.py pins that.
    """
    if not poi_category:
        return None
    cat_lower = poi_category.lower().replace(" ", "_")
    if cat_lower in _EXCLUDE_CATS:
        return None
    entry = CATEGORY_MAP.get(cat_lower)
    if not entry:
        return None
    scenario = entry[0]
    name_lower = (poi_name or "").lower()
    if name_lower and any(bl in name_lower for bl in _NAME_BLACKLIST):
        return None
    v2 = model_version.at_least("v2")
    if v2:
        if name_lower and any(bl in name_lower for bl in _NAME_BLACKLIST_V2):
            return None
        if "headquarters" in name_lower and scenario not in _HQ_TRADING_NAME_SCENARIOS:
            return None
    if cat_lower in ("grocery_store", "specialty_grocery_store") and scenario == "convenience":
        if any(sn in name_lower for sn in _SUPERMARKET_NAMES):
            return "supermarket"
    # Exact elementary_school / primary_school taxonomy is stronger than a
    # display name.  Requiring the words "school" or "primary" in the name
    # discarded hundreds of valid campuses (the truth audit found 642), e.g.
    # a campus branded only with its institution name.
    if scenario == "gp_clinic" and name_lower:
        if any(w in name_lower for w in ["cosmetic", "plastic", "aesthetic", "laser", "online", "montu"]):
            return None
    if name_lower and scenario in _FALSE_POSITIVES:
        if any(fp in name_lower for fp in _FALSE_POSITIVES[scenario]):
            return None
    if not v2:
        return scenario
    if name_lower and any(fp in name_lower
                          for fp in _FALSE_POSITIVES_V2.get(scenario, ())):
        return None
    return _match_category_v2(cat_lower, scenario, name_lower, alternates, address)


def _match_category_v2(cat_lower: str, scenario: str, name_lower: str,
                       alternates, address: str | None) -> str | None:
    """The rest of the 2026-12-09 rules (v2 only), applied in the order the
    v1 rules leave off."""
    alts = set(alternates) if alternates is not None else set()
    # "foot" as a whole word only: Footscray has real GPs.
    if scenario == "gp_clinic" and re.search(r"\bfoot\b", name_lower):
        return None
    if scenario in _SCHOOL_SCENARIOS and name_lower:
        if any(w in name_lower for w in _SCHOOL_NAME_EXCLUDE):
            return None
        if (any(w in name_lower for w in _SCHOOL_EARLY_LEARNING)
                and not _SCHOOL_WORD.search(name_lower)):
            return None
        # An Australian school's name is in Latin script; a name with no
        # Latin letter at all is a community or agency page.
        if not re.search(r"[a-z]", name_lower):
            return None
    if (scenario == "hospital" and "hospital" not in name_lower
            and any(w in name_lower for w in _HOSPITAL_CLINIC_WORDS)):
        return None
    if scenario == "fitness" and any(w in name_lower for w in _FITNESS_HOTEL_WORDS):
        return None
    if (cat_lower == "sports_club_and_league"
            and not _SPORTS_CLUB_VENUE.search(name_lower)
            and not _SPORTS_CLUB_VENUE_ADDR.search((address or "").lower())):
        return None
    if scenario in _SCHOOL_SCENARIOS:
        if alts & _SCHOOL_ALT_VETO:
            return None
        if any(w in name_lower for w in _SCHOOL_NAME_NOT_A_SCHOOL):
            return None
    if scenario == "gp_clinic" and not _GP_NAME_SIGNAL.search(name_lower):
        if any(w in name_lower for w in _GP_NAME_NOT_A_GP):
            return None
        if alts & _GP_ALT_VETO and not alts & _GP_ALT_SIGNAL:
            return None
    if (scenario == "hospital" and not alts & _HOSPITAL_ALT_SIGNAL
            and not _HOSPITAL_NAME_SIGNAL.search(name_lower)):
        return None
    if scenario == "pool":
        if alts & _POOL_ALT_VETO or _POOL_TRADE_WORDS.search(name_lower):
            return None
        if _POOL_PRIVATE_WORDS.search(f"{name_lower} | {(address or '').lower()}"):
            return None
    return scenario


def _decay(distance_m: float) -> float:
    if distance_m >= MAX_WALK_DISTANCE_M:
        return 0.0
    return 1.0 - distance_m / MAX_WALK_DISTANCE_M


def _confirmed_elevation_gap(coords: list[tuple[float, float]]) -> bool:
    """Require explicit LiDAR nodata and no DEM tile for every sample.

    terrain.elevation hides I/O failures as None. Check the VRT inventory
    as well as the on-disk index so missing tiles cannot prove a gap.
    """
    from math import floor
    from xml.etree import ElementTree
    from property_scores.common import lidar_local, terrain
    from property_scores.noise import raster_sample

    lidar = raster_sample._src(lidar_local.LIDAR_VRT)
    if lidar is None or lidar.nodata is None or raster_sample._src(terrain.DEM_VRT) is None:
        return False
    tiles = {node.text.rsplit("/", 1)[-1] for node in
             ElementTree.parse(terrain.DEM_VRT).iter("SourceFilename")}
    if not any(name.startswith("DEMH_") for name in tiles):
        return False
    for lat, lng in coords:
        if terrain.covered(lat, lng) or f"DEMH_S{-floor(lat)}_E{floor(lng)}.tif" in tiles:
            return False
        xy = raster_sample._to_raster_xy(lidar, lat, lng)
        if next(lidar.sample([xy]))[0] != lidar.nodata:
            return False
    return True


def _elevations(coords: list[tuple[float, float]]) -> list | None:
    """Keep missing samples for coverage verification. None means the read failed."""
    try:
        from property_scores.common import terrain
        if terrain.available():
            return [terrain.elevation(la, ln) for la, ln in coords]
    except Exception:
        pass
    return None


def _slope_assessment(lat: float, lng: float) -> tuple[float, str, float | None]:
    """Estimate average walking slope from DEM.

    Returns (0-1 penalty multiplier, coverage status, grade in percent). The
    status says whether the DEM answered: without elevation the multiplier is
    a neutral 1.0, which must not read as "checked, flat".

    Samples elevation at 500m in 4 cardinal directions. Steep terrain
    makes walking harder — 10%+ grade roughly doubles effective distance.
    """
    offset = 0.0045  # ~500m
    coords = [(lat, lng), (lat + offset, lng), (lat - offset, lng),
              (lat, lng + offset), (lat, lng - offset)]
    unavailable = (1.0, SLOPE_UNAVAILABLE, None)
    elevs = _elevations(coords)
    if not elevs:
        return unavailable

    missing = [point for point, value in zip(coords, elevs) if value is None]
    confirmed = False
    if missing:
        try:
            confirmed = _confirmed_elevation_gap(missing)
        except Exception:
            # A broken raster or manifest is not evidence of no coverage.
            pass
    center = elevs[0]
    if center is None or all(e is None for e in elevs[1:]):
        return (1.0, SLOPE_NO_COVERAGE, None) if confirmed else unavailable
    diffs = [abs(e - center) for e in elevs[1:] if e is not None]
    avg_rise = sum(diffs) / len(diffs)
    grade_pct = avg_rise / 500 * 100
    # Fewer than four neighbours is normal on the coast (no elevation at sea).
    status = ("data_returned" if len(diffs) == len(coords) - 1
              else "data_returned_some_samples_missing")

    if missing and not confirmed:
        # Preserve the historical multiplier even on a partial read failure.
        status = "unavailable_partial_read"

    if grade_pct < 3:
        mult = 1.0
    elif grade_pct < 6:
        mult = 0.9
    elif grade_pct < 10:
        mult = 0.75
    else:
        mult = 0.6
    return mult, status, grade_pct


def _stream_status(rows: list, filename: str) -> str:
    """Coverage state of one amenity source for this request.

    The stream readers return [] both when the file was read and holds nothing
    nearby and when the file is not deployed; only the first is an answer.
    "no_rows_within_radius" is deliberately not "clear": a GTFS feed that does
    not cover the region also has no rows.
    """
    if rows:
        return "data_returned"
    if artefact_deployed(filename):
        return "no_rows_within_radius"
    return "unavailable"


def _poi_order_key(pois_full: list):
    """Total order for the merged (source id, row) stream.

    Distance is rounded to whole metres first, the precision `options` and
    `distance_m` are published at, then ties break on name, the source's place
    in the merge order, category, longitude and latitude. Without that the
    database's row order for equal distances decided which of two same-named
    sites came first, and two requests for one address disagreed. The key only
    orders rows: no distance or score is computed from it.
    """
    source_rank: dict[str, int] = {}
    for source_id, _row in pois_full:
        source_rank.setdefault(source_id, len(source_rank))

    def _num(v):
        return (v is None, v if v is not None else 0.0)

    def key(item):
        source_id, row = item
        poi_cat, dist_m, plng, plat, pname = row[:5]
        name = (pname or poi_cat or "")
        return (round(dist_m), name.lower().strip(), name,
                source_rank[source_id], poi_cat or "", _num(plng), _num(plat))
    return key


def walkability_score(lat: float, lng: float, radius_m: int = 1500,
                      *, source: str | None = None) -> dict:
    """Compute walkability score for a coordinate.

    Returns:
        dict with score (0-100), label, category_scores, poi_count.
    """
    db = get_db()
    # State of each amenity source in this request, from what its read returned.
    source_coverage: dict[str, str] = {}

    def _tagged(rows: list, source_id: str, filename: str,
                coverage_key: str | None = None) -> list[tuple[str, tuple]]:
        source_coverage[coverage_key or source_id] = _stream_status(rows, filename)
        return [(source_id, row) for row in rows]

    if source:
        pois = pois_near(db, lat, lng, radius_m, source=source)
        source_coverage["custom_overture_places"] = (
            "data_returned" if pois else "no_rows_within_radius")
        detailed = False
    else:
        # Parks come from OSM polygons when they are deployed: Overture's
        # park-class places are 94% Meta pages pinned to whatever address the
        # page owner typed ("Loftus, Royal National Park" beside Crows Nest
        # station, "Ayers Rock" in the CBD), so those are dropped and the
        # distance to the nearest real park boundary merges in instead.
        # Foursquare/Microsoft-backed park places stay.
        _osm_parks = osm_parks_available()
        # v2 only (docs/score-model-versions.md): drop_misplaced leaves out
        # Overture places whose coordinate contradicts their own address
        # (geocoder fallbacks stacked on the CBD point, branches pinned to the
        # wrong suburb; common/poi_location_filter.py), brand_names prefixes
        # AllThePlaces branch names with their brand, with_context feeds the
        # alternate / address vetoes in _match_category_v2.
        _v2 = model_version.at_least("v2")
        # (source id, row) pairs: the id says which dataset a delivered name
        # and coordinate came from. The ids are the ones DA Leads holds
        # licence terms for (_AMENITY_SOURCE_RIGHTS), so OSM parks go out as
        # osm_public; an id it does not know would lose its credit.
        pois_full = _tagged(
            pois_near_detailed(db, lat, lng, radius_m,
                               drop_meta_parks=_osm_parks,
                               drop_misplaced=_v2, brand_names=_v2,
                               with_context=_v2),
            "overture_places", POIS_FILE)
        _park_rows = osm_parks_near(db, lat, lng, radius_m) if _osm_parks else []
        pois_full += _tagged(_park_rows, "osm_public", PARKS_FILE, "osm_parks")
        # GTFS bus/tram stops: Overture places have essentially no AU bus
        # stops (zero within 1500 m of Turramurra's bus interchange), so the
        # tram_bus scenario reads official GTFS stops. Same 5-tuple shape,
        # categories bus_stop/tram_stop already map via CATEGORY_MAP.
        pois_full += _tagged(transit_stops_near(db, lat, lng, radius_m),
                             "gtfs_bus_tram", BUS_STOPS_FILE)
        # OSM leisure polygons: council ovals are polygons, not commercial
        # POIs, so Overture misses most of them ("no sports ovals near us").
        _sports_rows = sports_fields_near(db, lat, lng, radius_m)
        pois_full += _tagged(_sports_rows, "osm_sports", SPORTS_FIELDS_FILE)
        # Beaches/lakes come from OSM natural=beach EXCLUSIVELY: Overture's
        # beach/lake places are spam pages pinned to arbitrary coordinates
        # ("Bondi Beach" in Carlton, "Whitehaven Beach" in Brisbane CBD), so
        # both categories are dropped before the OSM beaches merge in below.
        # Must happen BEFORE the OSM merge — OSM rows share the 'beach' key.
        _ghost_beach = {"beach", "lake"}
        pois_full = [p for p in pois_full if p[1][0] not in _ghost_beach]
        # OSM public amenities (playground/dog park/public pool/beach):
        # commercial POI recall on public infrastructure is 26-44% holes.
        _osm_rows = osm_amenities_near(db, lat, lng, radius_m)
        pois_full += _tagged(_osm_rows, "osm_public", AMENITIES_FILE)
        # Overture Places stores a long trail as one representative point.
        # Transportation carries the line geometry, so query the nearest point
        # on named ODbL trail segments instead.  The rows share the POI tuple
        # contract and are credited through the OSM/ODbL category disclosure.
        _trail_rows = walking_trails_near(db, lat, lng, radius_m)
        pois_full += _tagged(_trail_rows, "osm_named_trails", ROADS_FILE)
        # Train stations come from GTFS EXCLUSIVELY: Overture both misses
        # whole new lines (Perth Morley-Ellenbrook 2024) and keeps stations
        # closed in 2014 (Newcastle) as "open", so its rail categories are
        # dropped before the GTFS stations are merged in.
        _ghost_train = {"train_station", "railway_station", "subway_station"}
        pois_full = [p for p in pois_full if p[1][0] not in _ghost_train]
        pois_full += _tagged(rail_stops_near(db, lat, lng, radius_m),
                             "gtfs_rail", RAIL_STOPS_FILE)
        pois = [(row[0], row[1]) for _src, row in pois_full]
        detailed = True

    nearest: dict[str, float] = {}
    nearest_detail: dict[str, dict] = {}
    top_pois: dict[str, list] = {}
    cat_counts: dict[str, int] = {}
    # The merged stream is several distance-sorted lists appended together
    # (Overture, GTFS, OSM ...). Options are filled in iteration order and
    # capped, so sort once or a far Overture park crowds out a 0 m OSM park.
    # The sort key is total, so two requests for one address list tied
    # facilities in the same order (see _poi_order_key).
    # v2 only: Foundit is pinned to v1, and re-ordering ties there changes
    # which of several equidistant places a capped `options` list shows
    # (tests/test_walkability_v1_frozen.py), so v1 keeps the distance-only sort.
    _stable_ties = model_version.at_least("v2")
    items = (sorted(pois_full, key=(_poi_order_key(pois_full) if _stable_ties
                                    else lambda p: p[1][1]))
             if detailed
             else [("custom_overture_places", (c, d, None, None, None))
                   for c, d in pois])
    seen_names: dict[str, set] = {}
    unique_facilities: set[tuple] = set()
    for source_id, row in items:
        # Overture rows carry (alternates, address) after the 5-tuple
        # (with_context); OSM / GTFS rows do not.
        poi_cat, dist_m, plng, plat, pname = row[:5]
        alts, addr = (row[5], row[6]) if len(row) > 6 else (None, None)
        matched = _match_category(poi_cat, pname, alts, addr)
        if matched:
            cat_counts[matched] = cat_counts.get(matched, 0) + 1
            if plng is not None:
                facility = (pname or poi_cat or "").lower().strip()
                unique_facilities.add(
                    (facility, "trail") if source_id == "osm_named_trails"
                    else (facility, round(plng, 5), round(plat, 5)))
            # v2: `nearest` stays the raw minimum, so scores and distance_m
            # do not move, while the named nearest facility is the first row
            # in sort order, which is also options[0] (the order key rounds
            # the distance). v1 keeps the strict raw-distance comparison.
            if _stable_ties:
                _new_nearest = matched not in nearest
                if not _new_nearest and dist_m < nearest[matched]:
                    nearest[matched] = dist_m
            else:
                _new_nearest = (matched not in nearest
                                or dist_m < nearest[matched])
            if _new_nearest:
                nearest[matched] = dist_m
                if plng is not None:
                    nearest_detail[matched] = {
                        "lng": round(plng, 6), "lat": round(plat, 6),
                        "name": pname or poi_cat,
                        "source": source_id,
                    }
            if plng is not None and matched not in seen_names:
                seen_names[matched] = set()
            if plng is not None:
                norm = (pname or "").lower().strip()
                if norm not in seen_names.get(matched, set()):
                    if matched not in top_pois:
                        top_pois[matched] = []
                    option_limit = (None if matched in _UNCAPPED_OPTION_SCENARIOS
                                    else _DEFAULT_OPTIONS_LIMIT)
                    if option_limit is None or len(top_pois[matched]) < option_limit:
                        top_pois[matched].append({
                            "lng": round(plng, 6), "lat": round(plat, 6),
                            "name": pname or poi_cat,
                            "distance_m": round(dist_m),
                            "source": source_id,
                        })
                        seen_names.setdefault(matched, set()).add(norm)

    def _effective_distance(poi_dist_m: float, scenario: str = "") -> float:
        """Apply the precomputed exact road-crossing result for this POI."""
        if scenario in ("train", "tram_bus"):
            return poi_dist_m
        if scenario in road_blocked:
            return poi_dist_m * BARRIER_PENALTY
        return poi_dist_m

    # Major-water crossing test for each scenario's nearest POI: a cafe
    # across the Hunter River is not a walkable cafe. One spatial query for
    # all scenario-nearests; crossed scenarios take the barrier penalty.
    water_blocked: set = set()
    targets = [(sc, d["lng"], d["lat"]) for sc, d in nearest_detail.items()]
    road_blocked: set = set()
    road_barrier_degraded = False
    # Nothing found nearby: there was no path to test, which is not a pass.
    road_status = water_status = "not_run_no_destinations"
    if targets:
        checked_road_blocked = road_crossings(db, lat, lng, targets, source=source)
        if checked_road_blocked is None:
            # A broken spatial query must not silently remove every motorway
            # barrier. Conservatively penalise non-transit destinations and
            # expose the degradation in the payload.
            road_barrier_degraded = True
            road_status = "unavailable_conservative"
            road_blocked = {sc for sc, _lng, _lat in targets
                            if sc not in ("train", "tram_bus")}
        else:
            road_blocked = checked_road_blocked
            road_status = "data_returned"
        checked_water_blocked = water_crossings(db, lat, lng, targets)
        if checked_water_blocked is None:
            # No penalty applied, as before, but the payload says the check
            # did not run.
            water_status = "unavailable_unadjusted"
        else:
            water_blocked = checked_water_blocked
            water_status = "data_returned"

    total_weight = sum(cfg["weight"] for cfg in SCENARIO_CONFIG.values())
    weighted_sum = 0.0
    category_scores = {}
    barriers_crossed = 0

    for scenario, cfg in SCENARIO_CONFIG.items():
        weight = cfg["weight"]
        count_basis = COUNT_BASIS_ROWS
        if detailed and scenario == "walking_trail":
            count_basis = COUNT_BASIS_TRAILS
        elif detailed and scenario in _UNCAPPED_OPTION_SCENARIOS and scenario not in nearest:
            count_basis = COUNT_BASIS_SCHOOLS
        if scenario in nearest:
            raw_dist = nearest[scenario]
            nd = nearest_detail.get(scenario) or {}
            eff_dist = _effective_distance(raw_dist, scenario)
            if scenario in water_blocked:
                eff_dist = max(eff_dist, raw_dist * BARRIER_PENALTY)
            if eff_dist > raw_dist:
                barriers_crossed += 1
            d = _decay(eff_dist)
            scoring_count = cat_counts.get(scenario, 0)
            if scoring_count <= 1:
                d *= 0.7
            elif scoring_count <= 2:
                d *= 0.85
            # On the detailed production path, school `options` are the
            # distinct, locatable schools we can actually deliver. Publish a
            # count that describes that list. Keep the pre-existing raw count
            # for score weighting above so this disclosure fix does not move
            # customers' walkability baselines.
            count = scoring_count
            if scenario in _UNCAPPED_OPTION_SCENARIOS and scenario in top_pois:
                count = len(top_pois[scenario])
                count_basis = COUNT_BASIS_SCHOOLS
            cs = {
                "distance_m": round(raw_dist),
                "decay": round(d, 2),
                "count": count,
                "count_basis": count_basis,
                "barrier": eff_dist > raw_dist,
                "water_barrier": scenario in water_blocked,
                "icon": cfg["icon"],
                "label": cfg["label"],
                "group": cfg["group"],
            }
            if scenario in nearest_detail:
                cs["nearest"] = nearest_detail[scenario]
            if scenario in top_pois:
                cs["options"] = top_pois[scenario]
            category_scores[scenario] = cs
        else:
            d = 0.0
            category_scores[scenario] = {
                "distance_m": None, "decay": 0.0, "count": 0,
                "count_basis": count_basis,
                "icon": cfg["icon"], "label": cfg["label"],
                "group": cfg["group"],
            }
        weighted_sum += weight * d

    raw_score = round(weighted_sum / total_weight * 100)

    # Slope penalty: hilly terrain reduces walkability
    slope_mult, slope_status, slope_grade_pct = _slope_assessment(lat, lng)
    score = max(0, min(100, round(raw_score * slope_mult)))

    if score >= 90:
        label = "Walker's Paradise"
    elif score >= 70:
        label = "Very Walkable"
    elif score >= 50:
        label = "Somewhat Walkable"
    elif score >= 25:
        label = "Car-Dependent"
    else:
        label = "Almost All Errands Require a Car"

    # Generate summary
    essentials = ["supermarket", "train", "primary_school", "gp_clinic", "park", "tram_bus"]
    close = [SCENARIO_CONFIG[s]["label"] for s in essentials
             if s in nearest and nearest[s] < SUMMARY_CLOSE_STRAIGHT_LINE_M]
    # A category missing from `nearest` was only searched out to radius_m, so
    # never claim absence beyond what the query covered.
    far_m = int(min(SUMMARY_FAR_STRAIGHT_LINE_M, radius_m))
    far = [SCENARIO_CONFIG[s]["label"] for s in essentials
           if s not in nearest or nearest[s] >= far_m]
    summary_parts = []
    if close:
        summary_parts.append(f"{', '.join(close[:3])} within {SUMMARY_CLOSE_STRAIGHT_LINE_M}m straight-line")
    if far:
        summary_parts.append(f"no {' or '.join(far[:2])} within {far_m}m straight-line")
    summary = '. '.join(summary_parts) + '.' if summary_parts else None

    result = {
        "score": score,
        "label": label,
        "disclaimer": "Based on straight-line distance to amenities with highway barrier detection.",
        "category_scores": category_scores,
        "poi_count": len(pois),
        "poi_count_basis": COUNT_BASIS_ROWS,
        "screening_contract": {
            "schema_version": SCREENING_SCHEMA_VERSION,
            "intended_use": "property, portfolio and neighbourhood amenity screening",
            "distance_basis": "straight_line_metres",
            "route_network_time": "not_computed",
            "search_radius_m": radius_m,
            "scenario_count": len(SCENARIO_CONFIG),
            "count_contract": (COUNT_CONTRACT if detailed else
                               "Custom source rows before scenario matching. "
                               "Each category counts all matched rows."),
            "transit_mode_boundary": (TRANSIT_MODE_BOUNDARY if detailed else
                                      "Custom place categories only, no GTFS lookup."),
            "barrier_distance_multiplier": BARRIER_PENALTY,
            "professional_or_statutory_reliance": "not_permitted",
        },
        "coverage": {
            "amenities": ("partial" if "unavailable" in source_coverage.values()
                          else "data_returned" if pois
                          else "no_rows_within_radius"),
            "amenity_sources": source_coverage,
            "road_barrier": road_status,
            "water_barrier": water_status,
            "slope": slope_status,
        },
    }
    if detailed:
        result["unique_facility_count"] = len(unique_facilities)
        # Which dataset each delivered name and coordinate came from.
        by_source: dict[str, set[str]] = {}
        for scenario, cs in category_scores.items():
            for item in [cs.get("nearest"), *(cs.get("options") or [])]:
                if item:
                    by_source.setdefault(item["source"], set()).add(scenario)
        result["amenity_source_categories"] = {
            src: sorted(cats) for src, cats in sorted(by_source.items())}
        # The raw OSM category of a sports ground or pool is not its scenario
        # name, so those credits only come from the delivered rows.
        _osm_cats = {c for src, cats in by_source.items()
                      if src.startswith("osm_") for c in cats}
        if _osm_cats:
            result["osm_amenity_categories"] = sorted(_osm_cats)
        _gtfs = sorted({c for src, cats in by_source.items()
                        if src.startswith("gtfs_") for c in cats})
        if _gtfs:
            result["gtfs_amenity_categories"] = _gtfs
    if slope_grade_pct is not None:
        result["slope_grade_proxy_pct"] = round(slope_grade_pct, 2)
    if summary:
        result["summary"] = summary
    if barriers_crossed > 0:
        result["barriers_crossed"] = barriers_crossed
    if road_barrier_degraded:
        result["road_barrier_check"] = "unavailable_conservative"
        result["disclaimer"] += (
            " The motorway crossing check was unavailable; non-transit "
            "destinations were conservatively treated as barrier-crossed.")
    if water_status == "unavailable_unadjusted":
        result["water_barrier_check"] = water_status
        result["disclaimer"] += (
            " The major-water crossing check was unavailable; no water "
            "penalty was applied.")
    if slope_status == "unavailable_partial_read":
        result["disclaimer"] += (
            " Some elevation readings failed. The slope estimate uses only the available points.")
    if slope_status == SLOPE_NO_COVERAGE:
        result["disclaimer"] += (
            " Slope was not assessed because elevation data does not cover this area."
            " The score does not account for hills.")
    if slope_status == SLOPE_UNAVAILABLE:
        result["disclaimer"] += (
            " Local elevation data was unavailable; no slope penalty was applied.")
    if slope_mult < 1.0:
        result["slope_penalty"] = round(slope_mult, 2)
    return result


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Compute walkability score")
    parser.add_argument("--lat", type=float, required=True)
    parser.add_argument("--lng", type=float, required=True)
    parser.add_argument("--radius", type=int, default=1500)
    parser.add_argument("--source", type=str, default=None)
    args = parser.parse_args()

    result = walkability_score(args.lat, args.lng, args.radius, source=args.source)
    print(f"Walkability: {result['score']}/100 ({result['label']})")
    print(f"POIs found: {result['poi_count']}")
    for cat, info in result["category_scores"].items():
        dist = f"{info['distance_m']}m" if info["distance_m"] else "not found"
        print(f"  {cat}: {dist} (decay: {info['decay']})")
