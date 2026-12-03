"""
DealerCenter inventory import.

Ported from the DealerPilot importer in `hbayatne/rank-pilot`, which was written
against real DealerCenter "Active Inventory" exports and is tested against their
actual quirks: year/make/model packed into one `VehicleInfo` string, leading
spaces in headers, multi-word makes, body-style suffixes on the model, and
pricing spread across four possible columns.

Two changes from the original, both deliberate:

* **Money is cents.** A DMS export gives dollars as text; converting once, here,
  means no rule downstream ever does float arithmetic on someone's gross.
* **Cost is first-class.** `VehicleCost` and the flooring columns are what turn
  this from an inventory list into a financial picture — they are the difference
  between "you have 14 aged units" and "you have $214,000 of cash sitting on the
  lot past 90 days". Nothing here invents a number: when a column is absent the
  field stays None and every downstream finding says so.
"""
import csv
import datetime
import io
import re
import xml.etree.ElementTree as ET

# Known makes, longest-first so multi-word makes match before their first token.
_MAKES = [
    "ALFA ROMEO", "ASTON MARTIN", "LAND ROVER", "MERCEDES-BENZ", "ROLLS-ROYCE",
    "MINI", "RAM", "GMC", "BMW", "KIA", "ACURA", "AUDI", "BUICK", "CADILLAC",
    "CHEVROLET", "CHRYSLER", "DODGE", "FIAT", "FORD", "GENESIS", "HONDA", "HYUNDAI",
    "INFINITI", "JAGUAR", "JEEP", "LEXUS", "LINCOLN", "MASERATI", "MAZDA",
    "MITSUBISHI", "NISSAN", "PORSCHE", "SUBARU", "TESLA", "TOYOTA", "VOLKSWAGEN",
    "VOLVO", "SCION", "SATURN", "PONTIAC", "HUMMER", "SUZUKI", "BENTLEY",
    "FERRARI", "LAMBORGHINI", "MCLAREN", "SMART", "ISUZU", "MERCURY",
]
_MAKES_SORTED = sorted(_MAKES, key=len, reverse=True)

_BODY = re.compile(
    r"\s+(SPORT UTILITY|SUPER CAB|CREW CAB|EXTENDED CAB|QUAD CAB|KING CAB|"
    r"REGULAR CAB|SEDAN|COUPE|CONVERTIBLE|HATCHBACK|WAGON|PICKUP|MINIVAN|VAN|"
    r"CARGO|SUV|TRUCK)(\s+\dD)?\s*\d?D?\s*$", re.IGNORECASE)

_STATUS = {
    "IN INVENTORY": "frontline",
    "IN RECON": "recon",
    "INBOUND": "recon",
    "SOLD": "sold",
}

_PHOTO_COLS = ("Photos", "PhotoURLs", "PhotoUrls", "Pictures", "PictureURLs",
               "Images", "ImageURLs", "ImageUrls", "VehicleImageURLs", "ImageURL",
               "PhotoURL")
_PHOTO_SPLIT = re.compile(r"[|;,\s]+")

_DETAIL_COLS = {
    "ext_color": ("Color", "ExteriorColor", "Exterior Color"),
    "int_color": ("InteriorColor", "Interior Color", "InteriorColour"),
    "body_style": ("BodyStyle", "Body Style", "Body"),
    "engine": ("Engine", "EngineDescription"),
    "transmission": ("Transmission", "Trans"),
    "drivetrain": ("DriveTrain", "Drivetrain", "Drive"),
    "fuel": ("FuelType", "Fuel", "Fuel Type"),
    "certified": ("Certified", "CPO"),
    "description": ("Description", "Comments", "SellerComments", "VehicleComments"),
}

# Columns we read for money. Listed explicitly so the feed inspector can tell an
# operator exactly which of their cost columns we found — and which we didn't.
_COST_COLS = ("VehicleCost", "Cost", "UnitCost", "TotalCost", "ACV")
_RECON_COST_COLS = ("ReconCost", "ReconditioningCost", "RepairCost", "TotalReconCost")
# Cost columns that already have recon folded in, by the meaning of their name.
# Everything else in _COST_COLS is an acquisition figure with recon beside it.
_TOTAL_COST_COLS = ("TotalCost",)
_PRICE_COLS = ("SpecialPrice", "AdvertisingPrice", "AskingPrice", "VehiclePrice",
               "InternetPrice", "ListPrice", "RetailPrice", "SellingPrice", "Price")
_FLOORING_COLS = ("ActualFlooringCost", "EstimatedFlooringCost", "FlooringCost")
# A count, when the export doesn't include the URLs themselves.
_PHOTO_COUNT_COLS = ("PhotoCount", "NumPhotos", "NumberOfPhotos", "ImageCount")


def _title(s):
    """Title-case words, keeping short all-caps tokens (BMW, GMC, XLT, CR).

    A naive capitalize turns the make on the finding into "Bmw" and the trim
    into "Xlt". Those read as bugs to a dealer who knows the badge.
    """
    if not s:
        return s

    def piece(m):
        w = m.group(0)
        if w.isupper() and len(w) <= 3:
            return w
        return w.capitalize()

    titled = re.sub(r"[A-Za-z]+", piece, s)
    # CAB and VAN are words. The short-token rule above keeps them as CAB/VAN
    # because they are three letters, which reads wrong in "Super Cab".
    titled = re.sub(r"\bCAB\b", "Cab", titled)
    titled = re.sub(r"\bVAN\b", "Van", titled)
    # Short brands that are words, not initialisms. MINI is styled as MINI.
    if titled.upper() == "KIA":
        return "Kia"
    if titled.upper() == "RAM":
        return "Ram"
    if titled.upper() == "MINI":
        return "MINI"
    return titled


def _canon(name):
    """'Vehicle Cost' and 'vehicle_cost' are the same column."""
    return re.sub(r"[^a-z0-9]", "", (name or "").lower())


def _match_header(columns, candidates):
    """The file's own header for the first candidate that is present."""
    want = {_canon(c) for c in candidates}
    found = {}
    for col in columns:
        ck = _canon(col)
        if ck in want and ck not in found:
            found[ck] = col
    for c in candidates:
        hit = found.get(_canon(c))
        if hit:
            return hit
    return None


def _index(row):
    """Canonical header → (original header, stripped value). First non-empty wins."""
    found = {}
    for key, val in (row or {}).items():
        ck = _canon(key)
        if not ck:
            continue
        text = str(val).strip() if val is not None else ""
        prev = found.get(ck)
        if prev is None or (not prev[1] and text):
            found[ck] = (str(key).strip(), text)
    return found


def _lookup(idx, names):
    for name in names:
        hit = idx.get(_canon(name))
        if hit and hit[1] != "":
            return hit
    return None


def _text(idx, *names):
    hit = _lookup(idx, names)
    return hit[1] if hit else ""


def parse_vehicle_info(s):
    """'2018 PORSCHE MACAN SPORT UTILITY 4D' → (2018, 'Porsche', 'Macan', 'Sport Utility 4D')."""
    s = (s or "").strip()
    year = None
    m = re.match(r"((?:19|20)\d{2})\b\s*", s)
    if m:
        year = int(m.group(1))
        s = s[m.end():]
    up = s.upper()
    make = None
    for mk in _MAKES_SORTED:
        if up.startswith(mk + " ") or up == mk:
            make = mk
            s = s[len(mk):].strip()
            break
    if not make:
        parts = s.split()
        make = parts[0] if parts else ""
        s = " ".join(parts[1:])
    trim = ""
    bm = _BODY.search(s)
    if bm:
        trim = s[bm.start():].strip()
        s = s[:bm.start()].strip()
    return year, _title(make) or None, _title(s.strip()) or None, _title(trim) or None


def _valid_date(year, month, day):
    try:
        return datetime.date(int(year), int(month), int(day)).isoformat()
    except (TypeError, ValueError):
        return None


def _date(v):
    """'06/30/2026 00:00:00', '2026-06-30', or '2026-06-30T00:00:00Z' → ISO date.

    A clock time is still a date. XML feeds and API exports write
    ``2026-06-30T00:00:00``; dropping that made the unit look undated, so it
    quietly fell out of every age rule. Two-digit years are the other form
    Excel emits — 00–69 are 2000–2069 and 70–99 are 1970–1999, which is the
    reading that does not turn a 2026 stock date into 1926 and age the car by
    a century. Impossible dates (February 31, month 13) are dropped rather
    than stored.
    """
    s = (v or "").strip()
    if not s:
        return None
    m = re.match(r"(\d{4})-(\d{1,2})-(\d{1,2})(?:[T\s].*)?$", s)
    if m:
        yr, mo, da = m.groups()
        return _valid_date(yr, mo, da)
    head = s.split()[0]
    m = re.match(r"(\d{1,2})[/-](\d{1,2})[/-](\d{4}|\d{2})$", head)
    if not m:
        return None
    mo, da, yr = m.groups()
    year = int(yr)
    if len(yr) == 2:
        year += 2000 if year < 70 else 1900
    return _valid_date(year, mo, da)


def _num(v):
    """First number in `v`, or None.

    Parentheses and a trailing minus are accounting negatives. So is a minus
    sitting in front of a currency symbol, with or without a space
    (`-$1,200`, `- $1,200`) — reading that as a positive cost invents margin
    on a unit that is underwater.
    """
    if v is None:
        return None
    s = str(v).strip()
    if not s:
        return None
    neg = False
    if len(s) >= 2 and s[0] == "(" and s[-1] == ")":
        neg = True
        s = s[1:-1].strip()
    s = s.replace("\u2212", "-").replace("$", "").replace(",", "").strip()
    # "- $1,200" becomes "- 1200" once the dollar sign is gone. Leaving the
    # space drops the minus, and the cost flips from a loss to a profit.
    s = re.sub(r"^-\s+", "-", s)
    if s.endswith("-") and not s.startswith("-"):
        neg = True
        s = s[:-1].strip()
    m = re.search(r"-?\d+(?:\.\d+)?", s)
    if not m:
        return None
    n = float(m.group(0))
    if neg and n > 0:
        n = -n
    return n


def _year(v):
    n = _num(v)
    if n is None:
        return None
    y = int(n)
    return y if 1900 <= y <= 2100 else None


def _status(raw):
    key = (raw or "").strip().upper()
    if key in _STATUS:
        return _STATUS[key]
    # "SOLD/FUNDED" and "SOLD PENDING" are not frontline. "UNSOLD" is not sold.
    if re.search(r"\bSOLD\b", key):
        return "sold"
    if "RECON" in key:
        return "recon"
    return "frontline"


def _cents(v):
    """Dollars as exported → integer cents, or None when the column is absent.

    None and 0 mean different things here and must not be conflated: a missing
    cost means we cannot compute margin and the finding has to say so, while a
    zero cost is a real (and alarming) data point.
    """
    n = _num(v)
    return None if n is None else int(round(n * 100))


def _first_cents(idx, cols):
    for col in cols:
        hit = idx.get(_canon(col))
        if not hit:
            continue
        c = _cents(hit[1])
        if c is not None:
            return c, hit[0]
    return None, None


def _price_cents(idx):
    """Advertised price: Special, then Advertising, then Asking, then Vehicle.

    Zero and negative are not a price. The next column is tried so a blank
    special doesn't hide the asking price, and a credit in one column doesn't
    become the advertised number.
    """
    for col in _PRICE_COLS:
        hit = idx.get(_canon(col))
        if not hit:
            continue
        c = _cents(hit[1])
        if c and c > 0:
            return c
    return None


def _is_photo_url(token):
    low = token.lower()
    return low.startswith("http://") or low.startswith("https://") or token.startswith("//")


def _photo_count(idx):
    bare = None
    for col in _PHOTO_COLS:
        hit = idx.get(_canon(col))
        if not hit or not hit[1]:
            continue
        raw = hit[1].strip()
        urls = [u for u in _PHOTO_SPLIT.split(raw) if _is_photo_url(u)]
        if urls:
            return len(urls)
        if bare is None and re.fullmatch(r"\d+", raw):
            bare = int(raw)
    for col in _PHOTO_COUNT_COLS:
        hit = idx.get(_canon(col))
        if not hit or str(hit[1]).strip() == "":
            continue
        raw = str(hit[1]).strip()
        if re.fullmatch(r"\d+", raw):
            return int(raw)
    return 0 if bare is None else bare


def _details(idx):
    out = {}
    for key, cols in _DETAIL_COLS.items():
        hit = _lookup(idx, cols)
        if hit:
            out[key] = hit[1]
    return out


def _should_add_recon(cost_col, add_recon=None):
    """Is recon separate from the cost column we found, or already inside it?

    A dealer's "cost" means what is tied up in the unit: what it was bought for
    plus what it took to make it frontline. Exports say that two ways —
    `VehicleCost` is acquisition with `ReconCost` in its own column, while
    `TotalCost` already contains recon. Adding recon to a total overstates every
    unit and manufactures negative-margin findings, which is the expensive kind
    of wrong, so the column name decides and the import says out loud what it
    did. `add_recon` lets an operator whose export disagrees overrule that.
    """
    if add_recon is not None:
        return bool(add_recon)
    # "Total Cost" and "TotalCost" are the same claim. Comparing the raw header
    # missed the spaced form and added recon on top of a number that already
    # contained it.
    if not cost_col:
        return True
    return _canon(cost_col) not in {_canon(c) for c in _TOTAL_COST_COLS}


def cost_basis(columns, add_recon=None, used_cost=None, used_recon=None):
    """Which columns the money comes from, and whether recon was added.

    Returned by `describe` so the operator sees the arithmetic before importing
    rather than reverse-engineering it from a dashboard. `used_cost` is the
    column a parsed row actually took its number from, which wins over a header
    that is present but blank.
    """
    cost_col = used_cost or _match_header(columns, _COST_COLS)
    recon_col = used_recon or _match_header(columns, _RECON_COST_COLS)
    added = bool(recon_col) and _should_add_recon(cost_col, add_recon)
    if not cost_col:
        sentence = "No cost column found, so cost is unknown for every unit."
    elif not recon_col:
        sentence = f"Cost is {cost_col}. No recon column in this export."
    elif added:
        sentence = (f"Cost is {cost_col} + {recon_col} — we are treating {cost_col} "
                    f"as what you paid, with recon on top.")
    else:
        sentence = (f"Cost is {cost_col} alone — we are treating it as a total that "
                    f"already includes {recon_col}.")
    return {"cost_column": cost_col, "recon_column": recon_col,
            "recon_added": added, "explicit": add_recon is not None,
            "sentence": sentence}


def _money_fields(idx, add_recon):
    """Cost, recon and the column names, shared by CSV rows and XML elements."""
    cost_cents, cost_col = _first_cents(idx, _COST_COLS)
    recon_cents, recon_col = _first_cents(idx, _RECON_COST_COLS)
    add_here = _should_add_recon(cost_col, add_recon)
    flooring_cents, _ = _first_cents(idx, _FLOORING_COLS)
    total = None if cost_cents is None else cost_cents + ((recon_cents or 0) if add_here else 0)
    return total, flooring_cents, cost_col, recon_col, recon_cents, add_here


def _apply_cost_details(details, cost_col, recon_col, recon_cents, add_here):
    if recon_cents is not None:
        details["recon_cost_cents"] = recon_cents
    if recon_col:
        details["recon_column"] = recon_col
    if cost_col:
        details["cost_column"] = cost_col
        details["recon_added"] = bool(recon_cents is not None and add_here)
    return details


def map_row(row, add_recon=None):
    """One header-keyed CSV row → a vehicle dict, or None when unusable."""
    idx = _index(row)
    vin = _text(idx, "Vin", "VIN").upper()
    info = _text(idx, "VehicleInfo")
    stock = _text(idx, "StockNumber", "Stock")
    if not vin and not info and not stock:
        return None
    year, make, model, trim = parse_vehicle_info(info)
    if year is None:
        year = _year(_text(idx, "Year"))
    if not make:
        make = _title(_text(idx, "Make")) or None
    if not model:
        model = _title(_text(idx, "Model")) or None

    cost_cents, flooring_cents, cost_col, recon_col, recon_cents, add_here = \
        _money_fields(idx, add_recon)
    mileage = _num(_text(idx, "Mileage", "Odometer") or None)
    if mileage is not None and mileage < 0:
        mileage = None

    details = _apply_cost_details(_details(idx), cost_col, recon_col, recon_cents, add_here)

    return {
        "source": "dealercenter",
        "vin": vin or None,
        "stock_no": stock or None,
        "year": year, "make": make, "model": model, "trim": trim,
        "mileage": int(round(mileage)) if mileage is not None else None,
        "price_cents": _price_cents(idx),
        # What is actually tied up in the unit. Recon is added only when the
        # cost column is an acquisition figure — see `_should_add_recon`.
        "cost_cents": cost_cents,
        "flooring_cents": flooring_cents,
        "status": _status(_text(idx, "InventoryStatus")),
        "date_in_stock": _date(_text(idx, "DateInStock", "StockDate") or None),
        "photo_count": _photo_count(idx),
        "details": details,
    }


def _sniff(text):
    head = text[:4000]
    counts = {d: head.count(d) for d in (",", "\t", "|", ";")}
    return max(counts, key=counts.get) if any(counts.values()) else ","


def parse_csv(text, add_recon=None):
    """Parse a DealerCenter CSV/TSV export. Delimiter is auto-detected and
    headers are stripped, because real exports arrive with leading spaces."""
    text = _strip_bom(text)
    if not text or not text.strip():
        return []
    delim = _sniff(text)
    # skipinitialspace so a quoted accounting value after ", " is one field.
    # Without it, "($15,993.50)" splits on the thousands separator and the
    # minus is parsed as two positive numbers that get added together.
    reader = csv.reader(io.StringIO(text), delimiter=delim, skipinitialspace=True)
    rows = list(reader)
    if not rows:
        return []
    header = [h.strip().lstrip("\ufeff") for h in rows[0]]
    out = []
    for raw in rows[1:]:
        if not any((c or "").strip() for c in raw):
            continue
        row = {header[i]: (raw[i].strip() if i < len(raw) else "")
               for i in range(len(header))}
        v = map_row(row, add_recon=add_recon)
        if v:
            out.append(v)
    return out


def _strip_bom(text):
    text = text or ""
    if text.startswith("\ufeff"):
        text = text[1:]
    return text


def _xfields(el):
    """Direct children, canonical tag → (tag, text). First occurrence wins."""
    out = {}
    for child in el:
        tag = child.tag.split("}")[-1]
        ck = _canon(tag)
        if not ck or ck in out:
            continue
        out[ck] = (tag, (child.text or "").strip())
    return out


def parse_xml(text, add_recon=None):
    """Best-effort extraction from an XML inventory feed — any element carrying
    a VIN child. Some DealerCenter exports and syndication feeds are XML.

    Money follows the same rules as the CSV path: recon is added only when the
    cost element is an acquisition figure, and a mileage of 0 stays 0.
    """
    try:
        root = ET.fromstring(text)
    except Exception:
        return []
    out, seen = [], set()
    for el in root.iter():
        fields = _xfields(el)
        vin_hit = fields.get("vin") or fields.get("vehicleidentificationnumber")
        vin = (vin_hit[1] if vin_hit else "").upper()
        if not vin or len(vin) < 11 or vin in seen:
            continue
        seen.add(vin)
        cost_cents, flooring_cents, cost_col, recon_col, recon_cents, add_here = \
            _money_fields(fields, add_recon)
        miles_hit = fields.get("mileage") or fields.get("odometer") or fields.get("miles")
        mileage = _num(miles_hit[1] if miles_hit else None)
        if mileage is not None and mileage < 0:
            mileage = None
        year_hit = fields.get("year")
        stock_hit = fields.get("stocknumber") or fields.get("stock")
        make_hit = fields.get("make")
        model_hit = fields.get("model")
        trim_hit = fields.get("trim")
        date_hit = fields.get("dateinstock") or fields.get("stockdate")
        status_hit = fields.get("inventorystatus")
        photos = _photo_count(fields)
        if not photos:
            photos = len([c for c in el
                          if _canon(c.tag.split("}")[-1]) in
                          ("image", "photo", "imageurl", "photourl")])
        out.append({
            "source": "dealercenter",
            "vin": vin,
            "stock_no": stock_hit[1] if stock_hit and stock_hit[1] else None,
            "year": _year(year_hit[1] if year_hit else None),
            "make": _title(make_hit[1]) if make_hit and make_hit[1] else None,
            "model": _title(model_hit[1]) if model_hit and model_hit[1] else None,
            "trim": _title(trim_hit[1]) if trim_hit and trim_hit[1] else None,
            "mileage": int(round(mileage)) if mileage is not None else None,
            "price_cents": _price_cents(fields),
            "cost_cents": cost_cents,
            "flooring_cents": flooring_cents,
            "status": _status(status_hit[1] if status_hit else ""),
            "date_in_stock": _date(date_hit[1] if date_hit else None),
            "photo_count": photos,
            "details": _apply_cost_details({}, cost_col, recon_col, recon_cents, add_here),
        })
    return out


def parse(text, add_recon=None):
    """Parse whichever format the export arrived in."""
    text = _strip_bom(text)
    if text.lstrip().startswith("<"):
        return parse_xml(text, add_recon=add_recon)
    return parse_csv(text, add_recon=add_recon)


def describe(text, sample=3, add_recon=None):
    """What is in this file, before importing anything.

    An operator handing us their export should see which of their columns we
    understood — especially the cost ones — rather than discovering after the
    fact that the money column was named something we didn't look for.
    """
    text = _strip_bom(text)
    t = text.lstrip()
    if not t:
        return {"ok": False, "error": "That file was empty."}
    is_xml = t.startswith("<")
    vehicles = parse(text, add_recon=add_recon)
    columns = []
    if not is_xml:
        delim = _sniff(text)
        first = (text.splitlines() or [""])[0]
        columns = [h.strip().lstrip("\ufeff") for h in
                   next(csv.reader(io.StringIO(first), delimiter=delim,
                                   skipinitialspace=True), [])]

    cost_canons = {_canon(c) for c in _COST_COLS}
    recon_canons = {_canon(c) for c in _RECON_COST_COLS}
    price_canons = {_canon(c) for c in _PRICE_COLS}
    floor_canons = {_canon(c) for c in _FLOORING_COLS}
    photo_canons = {_canon(c) for c in _PHOTO_COLS + _PHOTO_COUNT_COLS}
    plain = {"vehicleinfo", "year", "make", "model", "mileage", "odometer",
             "inventorystatus", "dateinstock", "stockdate", "stocknumber", "stock"}
    known = {}
    for col in columns:
        ck = _canon(col)
        if ck == "vin":
            known[col] = "VIN"
        elif ck in cost_canons:
            known[col] = "cost"
        elif ck in recon_canons:
            known[col] = "recon cost"
        elif ck in price_canons:
            known[col] = "price"
        elif ck in floor_canons:
            known[col] = "flooring cost"
        elif ck in photo_canons:
            known[col] = "photos"
        elif ck in plain:
            known[col] = ck
        else:
            for key, cols in _DETAIL_COLS.items():
                if ck in {_canon(c) for c in cols}:
                    known[col] = f"details · {key}"
                    break

    def _sole(key):
        vals = {(v.get("details") or {}).get(key) for v in vehicles}
        vals.discard(None)
        return next(iter(vals)) if len(vals) == 1 else None

    basis = cost_basis(columns, add_recon,
                       used_cost=_sole("cost_column"), used_recon=_sole("recon_column"))
    priced = [v for v in vehicles if v.get("price_cents")]
    costed = [v for v in vehicles if v.get("cost_cents") is not None]
    dated = [v for v in vehicles if v.get("date_in_stock")]
    date_col = None if is_xml else _match_header(columns, ("DateInStock", "StockDate"))
    if not basis["cost_column"] and not costed:
        cost_warning = ("No cost column found — we cannot show margin or capital tied up. "
                        f"Looked for: {', '.join(_COST_COLS)}.")
    elif not costed:
        cost_warning = (f"{basis['cost_column']} is present but blank for every unit, "
                        "so cost is unknown.")
    else:
        cost_warning = None
    if dated:
        date_warning = None
    elif date_col:
        date_warning = (f"{date_col} is present but no date in it could be read, "
                        "so we cannot age the inventory.")
    else:
        date_warning = ("No date-in-stock column found — we cannot age the inventory. "
                        "Looked for: DateInStock, StockDate.")
    return {
        "ok": True,
        "format": "xml" if is_xml else "csv",
        "cost_basis": basis,
        "vehicles": len(vehicles),
        "columns": columns,
        "understood": known,
        "ignored": [c for c in columns if c not in known],
        "coverage": {
            "with_cost": len(costed),
            "with_price": len(priced),
            "with_date_in_stock": len(dated),
            "with_vin": len([v for v in vehicles if v.get("vin")]),
        },
        # Said plainly, because these two gaps are the difference between a
        # financial picture and a list of cars.
        "warnings": [w for w in [cost_warning, date_warning] if w],
        "sample": vehicles[:sample],
    }
