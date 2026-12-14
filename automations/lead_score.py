"""Scored lead pull: find the HVAC shops most likely to be losing calls and
able to pay, so the first cold emails go to the best leads.

For one metro at a time, Google Places text search runs across the metro's
towns (each page of 20 results is one billed search; see PLACES_FREE_PER_MONTH).
Each shop is then scored on:

- size: 20 to 300 Google reviews (outside that range it's dropped): big enough
  to pay, small enough to have no front desk.
- pain: Google reviews (Places returns up to 5) that say a customer never got
  a call back, got voicemail, or couldn't get through. 5-star reviews are
  ignored (they're usually praise for calling back fast) and 4-star ones
  count half.
- no fix yet: the shop's website has no live chat, no online booking and no
  answering service.
- owner-run: franchises, national brands and supply houses are dropped.

Then the owner's name (website about/contact pages, or a review that names
the owner) and a business email (the same pages, own-domain addresses first)
are looked up, and each lead gets a first line for the email built from its
own strongest signal.

Nothing here sends anything. Results land in the scored_leads table; the
admin page lets Krish download the CSV or copy the top leads into the normal
outreach list (which only sends when OUTREACH_SEND_ENABLED is on).

Command line (needs GOOGLE_PLACES_API_KEY in the environment, saves nothing):
    python -m automations.lead_score "Atlanta, GA" atlanta.csv [max_searches]
"""

import concurrent.futures
import csv
import datetime
import html
import io
import re
import sys
import threading
import time
import urllib.parse
import urllib.request

from . import base

PLACES_URL = "https://places.googleapis.com/v1/places:searchText"
# reviews make this the "Text Search Enterprise + Atmosphere" SKU: 1,000 free
# per month, then $40 per 1,000 (Google's price list, checked Dec 2026).
PLACES_FREE_PER_MONTH = 1000
FIELD_MASK = ("places.id,places.displayName,places.nationalPhoneNumber,places.websiteUri,places.formattedAddress,"
              "places.rating,places.userRatingCount,places.businessStatus,places.primaryType,places.reviews,"
              "nextPageToken")
MIN_REVIEWS, MAX_REVIEWS = 20, 300
ADMIN_LINK = " · <a href='/admin/leads/scored'>Scored leads</a>"

# Towns searched for each metro (the metro name itself goes first).
METRO_TOWNS = {
    "Atlanta, GA": ["Marietta", "Roswell", "Alpharetta", "Sandy Springs", "Smyrna", "Kennesaw", "Lawrenceville",
                    "Duluth", "Norcross", "Decatur", "Stone Mountain", "Lilburn", "Snellville", "Buford", "Cumming",
                    "Canton", "Woodstock", "Acworth", "Douglasville", "Powder Springs", "Austell", "Fayetteville",
                    "Peachtree City", "Newnan", "McDonough", "Stockbridge", "Conyers", "Covington", "Loganville",
                    "Dallas", "Cartersville", "Johns Creek", "Peachtree Corners", "Tucker", "College Park",
                    "Jonesboro", "Suwanee", "Dacula", "Hiram", "Villa Rica"],
    "Jacksonville, FL": ["Orange Park", "Fleming Island", "Middleburg", "St. Augustine", "Ponte Vedra Beach",
                         "Jacksonville Beach", "Fernandina Beach", "Yulee", "Green Cove Springs", "St. Johns",
                         "Atlantic Beach", "Neptune Beach", "Macclenny", "Callahan"],
    "Tampa, FL": ["St. Petersburg", "Clearwater", "Brandon", "Riverview", "Wesley Chapel", "Lutz", "Largo",
                  "Palm Harbor", "Seffner", "Valrico", "Plant City", "New Port Richey", "Land O' Lakes",
                  "Oldsmar", "Ruskin", "Apollo Beach", "Zephyrhills", "Pinellas Park", "Spring Hill"],
    "Orlando, FL": ["Kissimmee", "Sanford", "Winter Park", "Apopka", "Oviedo", "Clermont", "Winter Garden",
                    "Altamonte Springs", "Longwood", "Ocoee", "Lake Mary", "St. Cloud", "Casselberry",
                    "Winter Springs", "Davenport", "Leesburg", "Mount Dora", "DeLand"],
    "Charlotte, NC": ["Concord", "Gastonia", "Huntersville", "Matthews", "Mint Hill", "Mooresville", "Cornelius",
                      "Indian Trail", "Monroe", "Kannapolis", "Harrisburg", "Belmont", "Fort Mill", "Rock Hill",
                      "Lake Wylie", "Pineville", "Statesville", "Salisbury", "Denver", "Waxhaw"],
    "Nashville, TN": ["Franklin", "Brentwood", "Murfreesboro", "Hendersonville", "Gallatin", "Mount Juliet",
                      "Lebanon", "Smyrna", "La Vergne", "Spring Hill", "Goodlettsville", "Clarksville", "Dickson",
                      "Nolensville", "White House", "Springfield", "Columbia", "Antioch"],
    "Birmingham, AL": ["Hoover", "Vestavia Hills", "Homewood", "Mountain Brook", "Trussville", "Pelham",
                       "Alabaster", "Helena", "Bessemer", "Gardendale", "Leeds", "Moody", "Chelsea", "Calera",
                       "Irondale", "Center Point", "Hueytown", "Fultondale"],
    "Raleigh, NC": ["Durham", "Cary", "Apex", "Wake Forest", "Garner", "Holly Springs", "Fuquay-Varina",
                    "Knightdale", "Wendell", "Clayton", "Morrisville", "Chapel Hill", "Smithfield", "Youngsville",
                    "Rolesville", "Angier", "Louisburg", "Zebulon"],
    "Columbia, SC": ["Lexington", "Irmo", "West Columbia", "Cayce", "Chapin", "Blythewood", "Elgin", "Camden",
                     "Batesburg-Leesville", "Gilbert", "Hopkins", "Forest Acres", "Lugoff", "Swansea",
                     "Orangeburg"],
    "Savannah, GA": ["Pooler", "Richmond Hill", "Rincon", "Port Wentworth", "Garden City", "Tybee Island",
                     "Guyton", "Springfield", "Hinesville", "Bloomingdale", "Wilmington Island", "Midway",
                     "Thunderbolt"],
    "Charleston, SC": ["North Charleston", "Mount Pleasant", "Summerville", "Goose Creek", "Hanahan",
                       "Ladson", "Moncks Corner", "James Island", "Johns Island", "West Ashley", "Isle of Palms",
                       "Folly Beach", "Ravenel", "Walterboro"],
    "Greenville, SC": ["Spartanburg", "Greer", "Simpsonville", "Mauldin", "Easley", "Anderson", "Taylors",
                       "Fountain Inn", "Travelers Rest", "Piedmont", "Duncan", "Boiling Springs", "Clemson",
                       "Seneca", "Pickens"],
    "Knoxville, TN": ["Maryville", "Alcoa", "Oak Ridge", "Farragut", "Lenoir City", "Powell", "Sevierville",
                      "Seymour", "Clinton", "Loudon", "Morristown", "Jefferson City", "Halls Crossroads"],
    "Chattanooga, TN": ["Hixson", "Ooltewah", "East Ridge", "Red Bank", "Signal Mountain", "Soddy-Daisy",
                        "Collegedale", "Cleveland", "Harrison", "Lookout Mountain", "Apison"],
    "Huntsville, AL": ["Madison", "Decatur", "Athens", "Hazel Green", "Meridianville", "Harvest", "Owens Cross Roads",
                       "New Market", "Scottsboro", "Hartselle", "Arab", "Guntersville"],
    "Greensboro, NC": ["Winston-Salem", "High Point", "Burlington", "Kernersville", "Asheboro", "Thomasville",
                       "Lexington", "Clemmons", "Summerfield", "Oak Ridge", "Jamestown", "Graham", "Mebane",
                       "Reidsville"],
    "Augusta, GA": ["Evans", "Martinez", "Grovetown", "Appling", "Hephzibah", "Thomson", "Waynesboro", "Harlem",
                    "Blythe", "Wrens", "Louisville", "Lincolnton"],
    "Macon, GA": ["Warner Robins", "Perry", "Milledgeville", "Forsyth", "Byron", "Centerville", "Gray",
                  "Fort Valley", "Kathleen", "Bonaire", "Dublin", "Cochran"],
    "Montgomery, AL": ["Prattville", "Millbrook", "Wetumpka", "Pike Road", "Tallassee", "Auburn", "Opelika", "Troy",
                       "Selma", "Clanton", "Greenville", "Eclectic"],
    "Wilmington, NC": ["Leland", "Hampstead", "Carolina Beach", "Southport", "Shallotte", "Burgaw", "Jacksonville",
                       "Sneads Ferry", "Wallace", "Ocean Isle Beach", "Whiteville", "Surf City"],
    "Asheville, NC": ["Hendersonville", "Weaverville", "Arden", "Fletcher", "Black Mountain", "Waynesville", "Canton",
                      "Brevard", "Candler", "Marshall", "Mills River", "Marion"],
    "Myrtle Beach, SC": ["Conway", "North Myrtle Beach", "Surfside Beach", "Murrells Inlet", "Little River", "Loris",
                         "Georgetown", "Pawleys Island", "Carolina Forest", "Socastee", "Aynor", "Garden City"],
    "Columbus, GA": ["Fortson", "Midland", "Cataula", "Hamilton", "Pine Mountain", "Ellerslie", "Upatoi", "Cusseta",
                     "Buena Vista", "Manchester", "LaGrange", "West Point"],
    "Mobile, AL": ["Daphne", "Fairhope", "Spanish Fort", "Saraland", "Semmes", "Theodore", "Foley", "Gulf Shores",
                   "Bay Minette", "Satsuma", "Grand Bay", "Robertsdale"],
    "Fayetteville, NC": ["Hope Mills", "Spring Lake", "Raeford", "Lumberton", "Sanford", "Dunn", "Lillington",
                         "Clinton", "Southern Pines", "Pinehurst", "Aberdeen", "Laurinburg"],
    "Athens, GA": ["Watkinsville", "Winterville", "Bogart", "Commerce", "Jefferson", "Madison", "Monroe", "Winder",
                   "Danielsville", "Comer", "Royston", "Elberton"],
    "Florence, SC": ["Darlington", "Hartsville", "Lake City", "Marion", "Mullins", "Dillon", "Timmonsville",
                     "Bennettsville", "Kingstree", "Lamar", "Johnsonville", "Cheraw"],
}

# National brands, franchises and big chains: corporate decides, so skip them.
FRANCHISES = re.compile(r"\b(?:one hour (?:heating|air)|ars(?:\b|/)|rescue rooter|service experts|aire serv|"
                        r"mister sparky|benjamin franklin|roto-rooter|mr\. rooter|ace hardware|sears|home depot|"
                        r"lowe'?s|horizon services|goettl|frontdoor|american home shield|trane supply|lennox stores?|"
                        r"carrier enterprise|comfort systems usa|len the plumber|parker & sons|authority brands|"
                        r"neighborly|service champions|tempo air|wm\. ?ward|1-800|express services)\b")
# Distributors and supply houses show up in "HVAC contractor" searches.
NOT_CONTRACTOR = ("supply", "supplies", "distribut", "wholesale", "parts", "ferguson", "johnstone", "watsco",
                  "gemaire", "baker distributing", "shearer", "united refrigeration", "insulation", "mingledorff",
                  "price industries", "carrier enterprise", "russell sigler", "behler-young", "lennox pros")
# Other trades turn up in HVAC searches. Skip them unless the name also says HVAC.
OTHER_TRADE = re.compile(r"\b(?:roof\w*|electric\w*|plumb\w*|appliance\w*|paint\w*|drywall|remodel\w*|"
                         r"pest|landscap\w*|garage doors?|pools?|solar|restoration|water damage|septic|"
                         r"locksmith\w*|construction|builders?)\b")
HVAC_WORDS = re.compile(r"\b(?:heat\w*|air|a/?c|hvac\w*|cool\w*|mechanical|comfort|climate|temp\w*|"
                        r"refrigerat\w*|furnace\w*|ducts?|conditioning|aire?)\b")
# Never an HVAC lead, whatever else the name says.
NEVER_HVAC = re.compile(r"\b(?:handyman|handymen|disaster|inspections?|inspector)\b")
OTHER_TRADE_TYPES = {"roofing_contractor", "electrician", "plumber", "painter", "general_contractor",
                     "locksmith", "moving_company"}
NOT_CONTRACTOR_TYPES = {"hardware_store", "home_improvement_store", "store", "wholesaler"}

PAIN = [
    ("never_called_back", re.compile(
        r"never (?:called|got a call|got back|returned|heard back|received a call)|"
        r"(?:didn'?t|did not|won'?t|wouldn'?t|never|doesn'?t|don'?t) (?:call|ring) (?:me |us )?back|"
        r"(?:didn'?t|did not|won'?t|wouldn'?t|never|doesn'?t|don'?t) get back (?:to|with) (?:me|us)|"
        r"no (?:call ?back|return call)|still waiting (?:for|on) (?:a|their) (?:call|response)|"
        r"(?:no one|nobody) (?:ever )?(?:called|got back)|never heard (?:back|from them)")),
    ("no_answer", re.compile(
        r"(?:no ?one|nobody) (?:ever )?(?:answer|pick)(?:s|ed)? (?:up|the phone)|"
        r"(?:didn'?t|did not|never|won'?t|wouldn'?t|don'?t|doesn'?t) (?:answer|pick up)(?: the| my| their)? "
        r"(?:phone|calls?)|phone (?:just )?(?:rang|rings) (?:and rang|forever|off the hook)|no answer")),
    ("voicemail", re.compile(r"voice ?mail|left (?:a |several |multiple |many |\d+ |two |three )?(?:voice )?messages?")),
    ("unreachable", re.compile(
        r"(?:couldn'?t|could not|can'?t|cannot|unable to|impossible to|hard to|difficult to|tried to) "
        r"(?:reach|get (?:a ?hold|ahold|through|in touch)|contact)")),
]
PAIN_PHRASE = {
    "never_called_back": "said they never got a call back",
    "no_answer": "said nobody picked up the phone",
    "voicemail": "said they kept getting voicemail",
    "unreachable": "said they couldn't get through by phone",
}

CHAT_MARKERS = ("podium", "birdeye", "intercom", "drift.com", "tawk.to", "livechat", "zendesk", "usemessages.com",
                "crisp.chat", "olark", "smartsupp", "freshchat", "leadconnectorhq", "chat-widget", "webchat",
                "web-chat", "apexchat", "ngage", "kenect", "signpost", "hatchapp", "chatwidget", "live chat",
                "tidio", "gorgias", "manychat", "botsonic", "chatbot")
BOOKING_MARKERS = ("scheduler.servicetitan", "servicetitan.com/scheduler", "st-scheduler", "book.housecallpro",
                   "housecallpro.com/book", "clienthub.getjobber", "getjobber.com/request", "workiz", "calendly",
                   "fieldedge", "schedule online", "book online", "online booking", "book now", "schedule now",
                   "book an appointment online", "book service online", "schedule service online")
ANSWERING_MARKERS = ("answering service", "ai receptionist", "virtual receptionist", "smith.ai", "ruby.com",
                     "live answer", "we answer 24", "always answer", "never miss a call", "live operator")
OWNER_RUN_MARKERS = ("family owned", "family-owned", "locally owned", "locally-owned", "owner operated",
                     "owner-operated", "family business", "veteran owned", "veteran-owned")

# Bounded lengths keep the scan linear: an unbounded local part made a long
# base64 image in a page take hours to scan, which froze a whole run.
EMAIL_RE = re.compile(r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9.-]{1,253}\.[A-Za-z]{2,24}\b")
DATA_URI = re.compile(r"data:[a-z/+.-]+;base64,[A-Za-z0-9+/=]+", re.I)
JUNK_EMAIL = ("example.", "sentry", "wixpress", "domain.com", "email.com", "yourdomain", "godaddy", "@2x", ".png",
              ".jpg", ".jpeg", ".webp", ".gif", ".svg", "noreply", "no-reply", "squarespace", "wordpress",
              "yoursite", "test@", "name@", "user@", "jane", "john.doe", "@sentry", "privacy@", "abuse@",
              "webmaster@", "scorpion", "servicetitan", "hibu", "yodle", "thryv")
GENERIC_LOCAL = ("info", "office", "service", "services", "contact", "sales", "hello", "admin", "support",
                 "dispatch", "customerservice", "help", "schedule", "scheduling", "appointments", "team", "mail")
FREE_MAIL = ("gmail.com", "yahoo.com", "aol.com", "hotmail.com", "outlook.com", "icloud.com", "bellsouth.net",
             "comcast.net", "att.net", "live.com", "msn.com")

NAME = r"((?:Mc|Mac|O')?[A-Z][a-z]+(?:\s+[A-Z]\.)?\s+(?:Mc|Mac|O')?[A-Z][a-z]+(?:-[A-Z][a-z]+)?)"
OWNER_PATTERNS = [
    re.compile(NAME + r",?\s+(?:is\s+)?(?:the\s+|our\s+)?(?i:owner|co-owner|founder|co-founder|president)\b"),
    re.compile(r"\b(?:Owner|Founder|Co-Owner|President|CEO|Owner/Operator|Owner & Operator)\s*[:,\-–|]\s*" + NAME),
    re.compile(r"\b(?:owned|founded|started|operated)\s+(?:in\s+\d{4}\s+)?by\s+" + NAME),
    re.compile(r"\b(?:Owner|Founder|President)\s+" + NAME),
]
REVIEW_OWNER_PATTERNS = [
    re.compile(r"\b(?:owner|Owner)[,\s]+(?:named\s+|himself,?\s+|herself,?\s+)?([A-Z][a-z]{2,})\b"),
    re.compile(r"\b([A-Z][a-z]{2,}),?\s+(?:the|who is the|is the|who owns the)\s+owner\b"),
]
NOT_NAMES = {"heating", "air", "cooling", "conditioning", "plumbing", "services", "service", "company", "our", "the",
             "team", "contact", "about", "home", "call", "free", "llc", "inc", "georgia", "atlanta", "family", "owned",
             "operated", "locally", "hvac", "mechanical", "comfort", "climate", "energy", "heat", "pump", "repair",
             "installation", "customer", "office", "business", "veteran", "local", "owner", "president", "founder",
             "and", "of", "we", "us", "you", "your", "they", "he", "she", "it", "this", "that", "very", "great",
             "best", "highly", "thank", "thanks", "they're", "google", "facebook", "review", "reviews", "north",
             "south", "east", "west", "florida", "carolina", "charlotte", "tampa", "orlando", "jacksonville",
             "read", "more", "learn", "meet", "click", "here", "today", "now", "unit", "system", "a/c", "ac",
             "senior", "vice", "director", "manager", "general", "chief", "executive", "officer", "operations",
             "sales", "marketing", "technician", "tech", "electrician", "plumber", "contractor", "direct",
             "county", "city", "residential", "commercial", "emergency", "licensed", "certified", "insured",
             "electric", "electrical", "roofing", "appliance", "solutions", "systems", "group", "partner",
             "partners", "staff", "crew", "leadership", "management", "vp", "ceo", "coo", "cfo", "co"}


# ---------------------------------------------------------------- Places

def places_search(query: str, key: str, page_token: str = "", http=None) -> dict:
    http = http or base.http_json
    body = {"textQuery": query, "pageSize": 20}
    if page_token:
        body["pageToken"] = page_token
    return http("POST", PLACES_URL, body, {"X-Goog-Api-Key": key, "X-Goog-FieldMask": FIELD_MASK})


def state_of(metro: str) -> str:
    return metro.rsplit(",", 1)[-1].strip().upper() if "," in metro else ""


def collect_places(metro: str, key: str, max_searches: int = 120, trade: str = "HVAC contractor",
                   http=None, progress=None) -> tuple[list[dict], int]:
    """Every distinct place found for the metro, and how many searches it took.
    A town's next page is only fetched while pages keep turning up new shops."""
    state = state_of(metro)
    towns = [metro] + [f"{t}, {state}" for t in METRO_TOWNS.get(metro, [])]
    seen: dict[str, dict] = {}
    used = 0
    for town in towns:
        token = ""
        for _ in range(3):
            if used >= max_searches:
                return list(seen.values()), used
            data = places_search(f"{trade} in {town}", key, token, http)
            used += 1
            new = 0
            for p in data.get("places") or []:
                if p.get("id") and p["id"] not in seen:
                    seen[p["id"]] = p
                    new += 1
            if progress:
                progress(used, len(seen))
            token = data.get("nextPageToken") or ""
            if not token or new < 5:
                break
    return list(seen.values()), used


def skip_reason(place: dict, state: str = "") -> str:
    """Why a place isn't a lead, or '' if it is one."""
    name = ((place.get("displayName") or {}).get("text") or "").lower()
    if place.get("businessStatus", "OPERATIONAL") != "OPERATIONAL":
        return "not operating"
    if not place.get("nationalPhoneNumber"):
        return "no phone"
    n = place.get("userRatingCount") or 0
    if n < MIN_REVIEWS:
        return "under 20 reviews"
    if n > MAX_REVIEWS:
        return "over 300 reviews"
    if FRANCHISES.search(name):
        return "franchise or chain"
    site = (place.get("websiteUri") or "").lower()
    if (any(w in name or w.replace(" ", "") in site for w in NOT_CONTRACTOR)
            or place.get("primaryType") in NOT_CONTRACTOR_TYPES):
        return "supply house, not a contractor"
    if NEVER_HVAC.search(name) or (not HVAC_WORDS.search(name) and (
            OTHER_TRADE.search(name) or place.get("primaryType") in OTHER_TRADE_TYPES)):
        return "other trade, not HVAC"
    addr = place.get("formattedAddress") or ""
    if state and f", {state} " not in addr and not addr.endswith(f", {state}"):
        return "outside the state"
    return ""


# ---------------------------------------------------------------- reviews

def review_text(r: dict) -> str:
    return ((r.get("text") or {}).get("text") or (r.get("originalText") or {}).get("text") or "").strip()


def review_pain(reviews: list[dict]) -> list[dict]:
    """Reviews that complain about not reaching the shop by phone."""
    hits = []
    for r in reviews or []:
        stars = r.get("rating") or 0
        if stars >= 5:
            continue  # "left a voicemail and they called right back" is praise
        text = review_text(r)
        low = text.lower().replace("’", "'")
        for label, rx in PAIN:
            m = rx.search(low)
            if m:
                start = max(0, m.start() - 70)
                snippet = text[start:m.end() + 70].replace("\n", " ").strip()
                hits.append({"label": label, "stars": stars, "weight": 1.0 if stars <= 3 else 0.5,
                             "snippet": ("…" if start else "") + snippet + "…",
                             "when": r.get("relativePublishTimeDescription") or ""})
                break
    return hits


def owner_from_reviews(reviews: list[dict]) -> str:
    counts: dict[str, int] = {}
    for r in reviews or []:
        text = review_text(r)
        for rx in REVIEW_OWNER_PATTERNS:
            for m in rx.finditer(text):
                name = m.group(1)
                if name.lower() not in NOT_NAMES:
                    counts[name] = counts.get(name, 0) + 1
    return max(counts, key=counts.get) if counts else ""


# ---------------------------------------------------------------- website

PAGE_SECONDS = 20         # most a single page fetch may take
SITES_SECONDS = 600       # most the website checks for one run may take
STALE_MINUTES = 20        # a run still going after this has died (app restart) and stops blocking new runs
PAGE_BYTES = 300_000      # most of one page kept; owner names and emails sit near the top or in the footer
SITE_WORKERS = 3          # websites checked at once; 8 pushed the Render instance past its memory limit


def _get(url: str, timeout: int = 10) -> str:
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) "
                      "Chrome/124.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml"})
    deadline = time.monotonic() + PAGE_SECONDS
    with urllib.request.urlopen(req, timeout=timeout) as r:
        if "html" not in (r.headers.get("Content-Type") or "html"):
            return ""
        chunks, size = [], 0
        while size < PAGE_BYTES and time.monotonic() < deadline:  # a slow site can't hold a worker forever
            chunk = r.read(min(65_536, PAGE_BYTES - size))
            if not chunk:
                break
            chunks.append(chunk)
            size += len(chunk)
        return b"".join(chunks).decode("utf-8", "ignore")


LINK_RE = re.compile(r"""href=["']([^"'#]+)["']""", re.I)


def fetch_site(website: str, fetch=None, max_pages: int = 5) -> dict[str, str]:
    """Home page plus up to four about/contact/team pages, raw HTML by URL."""
    fetch = fetch or _get
    if not website or not website.startswith(("http://", "https://")):
        return {}
    root = website.split("#")[0].split("?")[0].rstrip("/")
    host = (urllib.parse.urlparse(root).hostname or "").removeprefix("www.")
    pages: dict[str, str] = {}
    try:
        pages[root] = fetch(root)
    except Exception:  # noqa: BLE001 - any dead or odd site just counts as unchecked
        return {}
    wanted = []
    for href in LINK_RE.findall(pages[root]):
        url = urllib.parse.urljoin(root + "/", href.strip())
        uhost = (urllib.parse.urlparse(url).hostname or "").removeprefix("www.")
        low = url.lower()
        if uhost == host and any(k in low for k in ("about", "contact", "team", "owner", "staff", "who-we-are")) \
                and url.rstrip("/") not in wanted and url.rstrip("/") != root:
            wanted.append(url.rstrip("/"))
    for guess in ("/about-us", "/about", "/contact-us", "/contact"):
        if len(wanted) >= max_pages - 1:
            break
        if not any(w.endswith(guess) for w in wanted):
            wanted.append(root + guess)
    for url in wanted[:max_pages - 1]:
        try:
            pages[url] = fetch(url)
        except Exception:  # noqa: BLE001
            continue
    return pages


def visible_text(raw: str) -> str:
    raw = re.sub(r"(?is)<(script|style|noscript|svg)[^>]*>.*?</\1>", " ", raw)
    raw = re.sub(r"(?s)<[^>]+>", " ", raw)
    return re.sub(r"\s+", " ", html.unescape(raw)).strip()


def site_signals(pages: dict[str, str]) -> dict:
    blob = " ".join(pages.values()).lower()
    return {
        "checked": bool(pages),
        "chat": next((m for m in CHAT_MARKERS if m in blob), ""),
        "booking": next((m for m in BOOKING_MARKERS if m in blob), ""),
        "answering": next((m for m in ANSWERING_MARKERS if m in blob), ""),
        "owner_run": next((m for m in OWNER_RUN_MARKERS if m in blob), ""),
    }


def _ok_name(name: str, business: str) -> bool:
    parts = [p.strip(".").lower() for p in name.split()]
    biz = business.lower()
    return (len(parts) >= 2 and not any(p in NOT_NAMES for p in parts)
            and not all(p in biz for p in parts if len(p) > 1))


def owner_from_site(pages: dict[str, str], business: str) -> tuple[str, str]:
    for url, raw in pages.items():
        text = visible_text(raw)
        for rx in OWNER_PATTERNS:
            for m in rx.finditer(text):
                name = re.sub(r"\s+", " ", m.group(1)).strip()
                if _ok_name(name, business):
                    return name, url
    return "", ""


def decode_cfemail(hexstr: str) -> str:
    try:
        key = int(hexstr[:2], 16)
        return "".join(chr(int(hexstr[i:i + 2], 16) ^ key) for i in range(2, len(hexstr), 2))
    except ValueError:
        return ""


def emails_on(pages: dict[str, str]) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    for url, raw in pages.items():
        text = html.unescape(DATA_URI.sub(" ", raw)).replace("%40", "@").replace("[at]", "@").replace("(at)", "@")
        candidates = EMAIL_RE.findall(text) + [decode_cfemail(h) for h in re.findall(r'data-cfemail="([0-9a-fA-F]+)"', raw)]
        for e in candidates:
            e = e.lower().strip(".")
            if e and EMAIL_RE.fullmatch(e) and not any(j in e for j in JUNK_EMAIL) \
                    and e not in [f[0] for f in found]:
                found.append((e, url))
    return found


VENDOR_MAIL = re.compile(r"market|sites?\b|sites\.|web|seo|digital|media|agency|design|wix|godaddy|squarespace|"
                         r"weebly|hibu|yodle|scorpion|thryv|yext|birdeye|podium|jobber|housecall")


def pick_email(pages: dict[str, str], website: str, owner: str) -> tuple[str, str, str]:
    """(email, kind, page found on). kind: owner, business, personal or other."""
    host = (urllib.parse.urlparse(website or "").hostname or "").removeprefix("www.")
    first = owner.split()[0].lower() if owner else ""
    last = owner.split()[-1].lower() if owner and len(owner.split()) > 1 else ""
    best, best_rank = ("", "", ""), 99
    for email, url in emails_on(pages):
        local, _, domain = email.partition("@")
        own = bool(host) and (domain == host or domain.endswith("." + host))
        if own and first and (local.startswith(first) or local == first[0] + last or (last and last in local)):
            rank, kind = 0, "owner"
        elif own and local not in GENERIC_LOCAL:
            rank, kind = 1, "person at the shop"
        elif own:
            rank, kind = 2, "business"
        elif domain in FREE_MAIL:
            rank, kind = 3, "personal"
        elif domain.startswith("www.") or VENDOR_MAIL.search(domain):
            continue  # web designer's or marketing agency's address, not the shop's
        else:
            rank, kind = 4, "other"
        if rank < best_rank:
            best, best_rank = (email, kind, url), rank
    return best


# ---------------------------------------------------------------- score + hook

def score_lead(lead: dict) -> tuple[int, list[str]]:
    pts, why = 0, []
    pain = lead["pain"]
    if pain:
        p = sum((30 if i == 0 else 10) * h["weight"] for i, h in enumerate(pain))
        pts += min(45, int(p))
        labels = sorted({h["label"].replace("_", " ") for h in pain})
        why.append(f"{len(pain)} review(s) about phone trouble ({', '.join(labels)})")
    n = lead["review_count"]
    if 30 <= n <= 150:
        pts += 15
        why.append(f"{n} reviews: busy but small")
    else:
        pts += 8
        why.append(f"{n} reviews")
    s = lead["site"]
    if s["checked"]:
        if not s["chat"]:
            pts += 10
            why.append("no live chat")
        if not s["booking"]:
            pts += 10
            why.append("no online booking")
        if not s["answering"]:
            pts += 5
        else:
            why.append(f"site mentions '{s['answering']}'")
    else:
        why.append("website not checked" if lead["website"] else "no website")
    if s["owner_run"] or lead["owner"]:
        pts += 5
        why.append(s["owner_run"] or "owner named")
    if lead["email"]:
        pts += 15 if lead["email_kind"] in ("owner", "person at the shop") else 10
    else:
        why.append("no email found")
    if (lead["rating"] or 0) >= 4.0:
        pts += 5
    return min(100, pts), why


def short_name(business: str) -> str:
    name = re.split(r"\s+(?:-|\||–|,)\s+|,", business)[0].strip()
    name = re.sub(r"\b(LLC|Inc\.?|Co\.?|Corp\.?)$", "", name).strip(" ,.")
    return name or business


def first_line(lead: dict) -> str:
    """Opening line for the email, from the lead's own strongest signal."""
    name = short_name(lead["business"])
    if lead["pain"]:
        h = max(lead["pain"], key=lambda x: x["weight"])
        return (f"Saw a Google review for {name} where a customer {PAIN_PHRASE[h['label']]}. "
                "That's usually a call that came in while the crew was on a job.")
    s = lead["site"]
    if s["checked"] and not s["chat"] and not s["booking"]:
        return (f"Was on {name}'s website and the only way to reach you is the phone, so a call that rings out "
                "while you're on a job probably goes to the next shop.")
    city = lead.get("city") or "town"
    return (f"With {lead['review_count']} Google reviews you're clearly busy in {city}, and busy shops are the "
            "ones that miss calls while everyone's on a job.")


def city_of(address: str) -> str:
    parts = [p.strip() for p in (address or "").split(",")]
    return parts[-3] if len(parts) >= 3 else ""


def enrich(place: dict, metro: str, fetch=None) -> dict:
    business = (place.get("displayName") or {}).get("text") or ""
    website = place.get("websiteUri") or ""
    reviews = place.get("reviews") or []
    pages = fetch_site(website, fetch)
    owner, owner_src = owner_from_site(pages, business)
    if not owner:
        rev_owner = owner_from_reviews(reviews)
        if rev_owner:
            owner, owner_src = rev_owner, "Google review (first name only)"
    email, kind, email_src = pick_email(pages, website, owner)
    lead = {
        "place_id": place.get("id"), "business": business, "phone": place.get("nationalPhoneNumber") or "",
        "website": website, "address": place.get("formattedAddress") or "",
        "city": city_of(place.get("formattedAddress") or ""), "metro": metro,
        "rating": place.get("rating"), "review_count": place.get("userRatingCount") or 0,
        "pain": review_pain(reviews), "site": site_signals(pages),
        "owner": owner, "owner_source": owner_src, "email": email, "email_kind": kind, "email_source": email_src,
    }
    lead["score"], lead["reasons"] = score_lead(lead)
    lead["first_line"] = first_line(lead)
    return lead


def _safe_enrich(place: dict, metro: str, fetch=None) -> dict:
    try:
        return enrich(place, metro, fetch)
    except Exception:  # noqa: BLE001 - score it without the website rather than lose it
        return enrich(place, metro, lambda url: (_ for _ in ()).throw(OSError("skipped")))


def score_places(places: list[dict], metro: str, fetch=None, workers: int = SITE_WORKERS) -> tuple[list[dict], dict]:
    """Ranked leads, best first, and a count of why the rest were skipped."""
    state = state_of(metro)
    skipped: dict[str, int] = {}
    keep = []
    for p in places:
        why = skip_reason(p, state)
        if why:
            skipped[why] = skipped.get(why, 0) + 1
        else:
            keep.append(p)
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=workers)
    futures = [pool.submit(_safe_enrich, p, metro, fetch) for p in keep]
    concurrent.futures.wait(futures, timeout=SITES_SECONDS)
    no_site = lambda url: (_ for _ in ()).throw(OSError("timed out"))  # noqa: E731
    leads = [f.result() if f.done() else enrich(p, metro, no_site) for f, p in zip(futures, keep)]
    pool.shutdown(wait=False, cancel_futures=True)
    leads.sort(key=lambda x: (-x["score"], -x["review_count"]))
    seen, unique = set(), []
    for l in leads:
        digits = re.sub(r"\D", "", l.get("phone") or "")[-10:]
        if digits and digits in seen:
            skipped["same shop listed twice"] = skipped.get("same shop listed twice", 0) + 1
            continue
        seen.add(digits)
        unique.append(l)
    return unique, skipped


CSV_COLUMNS = ["rank", "score", "business", "owner", "owner_source", "email", "email_kind", "phone", "website",
               "city", "rating", "reviews", "why", "first_line", "review_quote", "place_id"]


def csv_rows(leads: list[dict]) -> list[list]:
    rows = []
    for i, l in enumerate(leads, 1):
        quote = max(l["pain"], key=lambda x: x["weight"])["snippet"] if l["pain"] else ""
        rows.append([i, l["score"], l["business"], l["owner"], l["owner_source"], l["email"], l["email_kind"],
                     l["phone"], l["website"], l["city"], l["rating"], l["review_count"], "; ".join(l["reasons"]),
                     l["first_line"], quote, l["place_id"]])
    return rows


def to_csv(leads: list[dict]) -> str:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(CSV_COLUMNS)
    w.writerows(csv_rows(leads))
    return buf.getvalue()


# ---------------------------------------------------------------- storage + background runs

def init_db():
    with base.db() as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS lead_score_runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT, metro TEXT NOT NULL, status TEXT NOT NULL,
            searches INTEGER NOT NULL DEFAULT 0, found INTEGER NOT NULL DEFAULT 0, kept INTEGER NOT NULL DEFAULT 0,
            skipped TEXT, error TEXT, started_at TEXT NOT NULL, finished_at TEXT)""")
        conn.execute("""CREATE TABLE IF NOT EXISTS scored_leads (
            id INTEGER PRIMARY KEY AUTOINCREMENT, run_id INTEGER NOT NULL, rank INTEGER, score INTEGER,
            business TEXT, owner TEXT, owner_source TEXT, email TEXT, email_kind TEXT, phone TEXT, website TEXT,
            city TEXT, rating REAL, reviews INTEGER, why TEXT, first_line TEXT, review_quote TEXT, place_id TEXT,
            metro TEXT, imported_at TEXT)""")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_scored_run ON scored_leads (run_id, rank)")
        conn.commit()


def searches_this_month(now: datetime.datetime | None = None) -> int:
    month = (now or base.utcnow()).strftime("%Y-%m")
    with base.db() as conn:
        row = conn.execute("SELECT COALESCE(SUM(searches), 0) AS n FROM lead_score_runs WHERE started_at LIKE ?",
                           (month + "%",)).fetchone()
    return int(row["n"])


def monthly_cap() -> int:
    return int(base.env("LEAD_SCORE_MONTHLY_SEARCHES", str(PLACES_FREE_PER_MONTH - 100)) or 900)


def _update_run(run_id: int, **fields):
    cols = ", ".join(f"{k} = ?" for k in fields)
    with base.db() as conn:
        conn.execute(f"UPDATE lead_score_runs SET {cols} WHERE id = ?", (*fields.values(), run_id))
        conn.commit()


def execute_run(run_id: int, metro: str, max_searches: int, http=None, fetch=None):
    key = base.core.GOOGLE_PLACES_API_KEY
    try:
        if not key:
            raise RuntimeError("GOOGLE_PLACES_API_KEY not set")
        places, used = collect_places(metro, key, max_searches, http=http,
                                      progress=lambda u, f: _update_run(run_id, searches=u, found=f))
        _update_run(run_id, searches=used, found=len(places), status="checking websites")
        leads, skipped = score_places(places, metro, fetch)
        rows = csv_rows(leads)
        with base.db() as conn:
            conn.executemany(
                "INSERT INTO scored_leads (run_id, rank, score, business, owner, owner_source, email, email_kind, "
                "phone, website, city, rating, reviews, why, first_line, review_quote, place_id, metro) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [(run_id, *r, metro) for r in rows])
            conn.commit()
        _update_run(run_id, status="done", kept=len(leads), finished_at=base.iso(base.utcnow()),
                    skipped="; ".join(f"{k}: {v}" for k, v in sorted(skipped.items(), key=lambda kv: -kv[1])))
    except Exception as exc:  # noqa: BLE001
        _update_run(run_id, status="failed", error=str(exc)[:300], finished_at=base.iso(base.utcnow()))


def start_run(metro: str, max_searches: int, background: bool = True, http=None, fetch=None) -> tuple[int, str]:
    """(run id, '') or (0, reason it can't start)."""
    if metro not in METRO_TOWNS:
        return 0, "Unknown metro."
    used = searches_this_month()
    if used + max_searches > monthly_cap():
        return 0, (f"That could go past Google's free searches: {used} used this month, cap "
                   f"{monthly_cap()}. Lower the searches or wait for next month.")
    with base.db() as conn:
        cutoff = base.iso(base.utcnow() - datetime.timedelta(minutes=STALE_MINUTES))
        conn.execute("UPDATE lead_score_runs SET status = 'failed', error = 'stopped before it finished', "
                     "finished_at = ? WHERE status IN ('searching', 'checking websites') AND started_at < ?",
                     (base.iso(base.utcnow()), cutoff))
        conn.commit()
        if conn.execute("SELECT 1 FROM lead_score_runs WHERE status IN ('searching', 'checking websites')").fetchone():
            return 0, "A run is already going."
        cur = conn.execute("INSERT INTO lead_score_runs (metro, status, searches, started_at) VALUES (?, ?, ?, ?)",
                           (metro, "searching", 0, base.iso(base.utcnow())))
        conn.commit()
        run_id = cur.lastrowid
    if background:
        threading.Thread(target=execute_run, args=(run_id, metro, max_searches, http, fetch),
                         name=f"lead-score-{run_id}", daemon=True).start()
    else:
        execute_run(run_id, metro, max_searches, http, fetch)
    return run_id, ""


def run_leads(run_id: int) -> list[dict]:
    with base.db() as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM scored_leads WHERE run_id = ? ORDER BY rank", (run_id,))]


def import_top(run_id: int, count: int, min_score: int = 0) -> int:
    """Copy the best leads with an email into the outreach list, best first.
    Nothing is sent: the daily send only runs when OUTREACH_SEND_ENABLED is on."""
    from . import outreach
    added = 0
    stamp = base.iso(base.utcnow())
    with base.db() as conn:
        rows = [dict(r) for r in conn.execute(
            "SELECT * FROM scored_leads WHERE run_id = ? AND email != '' AND imported_at IS NULL AND score >= ? "
            "ORDER BY rank LIMIT ?", (run_id, min_score, count))]
    for r in rows:
        if outreach.add_lead(r["business"], r["phone"], r["email"], r["website"], r["city"], r["metro"],
                             r["place_id"], r["rating"], r["reviews"], source="scored"):
            added += 1
        with base.db() as conn:
            conn.execute("UPDATE scored_leads SET imported_at = ? WHERE id = ?", (stamp, r["id"]))
            conn.commit()
    return added


# ---------------------------------------------------------------- admin pages

def admin_scored():
    from flask import request
    message = ""
    if request.method == "POST":
        if request.form.get("action") == "import":
            n = import_top(int(request.form.get("run") or 0), int(request.form.get("count") or 0),
                           int(request.form.get("min_score") or 0))
            message = f"Added {n} leads to the outreach list (nothing sent)."
        else:
            run_id, why = start_run(request.form.get("metro", ""), max(1, min(300, int(request.form.get("max") or 120))))
            message = why or f"Run {run_id} started. Refresh this page to watch it."
    with base.db() as conn:
        runs = [dict(r) for r in conn.execute("SELECT * FROM lead_score_runs ORDER BY id DESC LIMIT 20")]
    options = "".join(f"<option>{base.esc(m)}</option>" for m in METRO_TOWNS)
    form = (f"<form method='post'><select name='metro'>{options}</select> "
            "searches <input name='max' value='120' size='4'> <button>Run scored pull</button></form>"
            f"<p class='muted'>Google searches used this month: {searches_this_month()} of {monthly_cap()} "
            f"(Google's free tier is {PLACES_FREE_PER_MONTH}/month for this search type).</p>")
    rows = [[str(r["id"]), base.esc(r["metro"]), base.esc(r["status"]), str(r["searches"]), str(r["found"]),
             str(r["kept"]), base.esc(r.get("skipped") or r.get("error") or ""),
             (f"<a href='/admin/leads/scored.csv?run={r['id']}'>CSV</a> · "
              f"<a href='/admin/leads/scored/{r['id']}'>view</a>") if r["status"] == "done" else ""]
            for r in runs]
    msg = f"<p><b>{base.esc(message)}</b></p>" if message else ""
    return base.page("Scored leads", msg + form + base.table(
        ["Run", "Metro", "Status", "Searches", "Shops found", "Leads kept", "Skipped", ""], rows))


def admin_scored_run(run_id: int):
    leads = run_leads(run_id)
    rows = [[str(l["rank"]), str(l["score"]), base.esc(l["business"]), base.esc(l["owner"] or ""),
             base.esc(l["email"] or ""), base.esc(l["why"]), base.esc(l["first_line"]),
             "added" if l["imported_at"] else ""] for l in leads]
    imp = (f"<form method='post' action='/admin/leads/scored'><input type='hidden' name='action' value='import'>"
           f"<input type='hidden' name='run' value='{run_id}'>Add the top <input name='count' value='50' size='4'> "
           "with an email and score at least <input name='min_score' value='40' size='3'> to the outreach list "
           "<button>Add</button></form><p class='muted'>Adding sends nothing. Emails only go out when "
           "OUTREACH_SEND_ENABLED is on.</p>")
    return base.page(f"Scored leads, run {run_id}", imp + base.table(
        ["#", "Score", "Business", "Owner", "Email", "Why", "First line", ""], rows), back="/admin/leads/scored")


def admin_scored_csv():
    from flask import Response, request
    leads = run_leads(int(request.args.get("run") or 0))
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(CSV_COLUMNS)
    for l in leads:
        w.writerow([l["rank"], l["score"], l["business"], l["owner"], l["owner_source"], l["email"], l["email_kind"],
                    l["phone"], l["website"], l["city"], l["rating"], l["reviews"], l["why"], l["first_line"],
                    l["review_quote"], l["place_id"]])
    return Response(buf.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": "attachment; filename=scored-leads.csv"})


def register_routes(app):
    admin = base.core.require_admin_auth
    app.add_url_rule("/admin/leads/scored", "admin_scored", admin(admin_scored), methods=["GET", "POST"])
    app.add_url_rule("/admin/leads/scored/<int:run_id>", "admin_scored_run", admin(admin_scored_run))
    app.add_url_rule("/admin/leads/scored.csv", "admin_scored_csv", admin(admin_scored_csv))


# ---------------------------------------------------------------- command line

def main(argv: list[str]) -> int:
    import os
    if len(argv) < 3:
        print(__doc__.split("Command line")[1])
        return 2
    metro, out = argv[1], argv[2]
    max_searches = int(argv[3]) if len(argv) > 3 else 120
    key = os.environ.get("GOOGLE_PLACES_API_KEY", "")
    if not key:
        print("GOOGLE_PLACES_API_KEY not set")
        return 2
    places, used = collect_places(metro, key, max_searches,
                                  progress=lambda u, f: print(f"\rsearches {u}, shops {f}", end="", flush=True))
    print(f"\n{len(places)} shops from {used} searches; checking websites…")
    leads, skipped = score_places(places, metro)
    with open(out, "w", newline="") as f:
        f.write(to_csv(leads))
    print(f"{len(leads)} leads written to {out}. Skipped: {skipped}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
