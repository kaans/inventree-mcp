"""Heuristics for finding similar electronic parts.

Text is tokenized with awareness of component values, so '100nF', '0.1 uF' and '100n'
all normalize to the same token, as do '10k', '10 kOhm' and '10kΩ'.
"""

from __future__ import annotations

import re

_SI = {"p": 1e-12, "n": 1e-9, "u": 1e-6, "m": 1e-3, "": 1.0, "k": 1e3, "meg": 1e6, "g": 1e9}
_UNITS = {"f": "F", "h": "H", "v": "V", "a": "A", "w": "W", "hz": "Hz", "r": "Ohm", "ohm": "Ohm", "ohms": "Ohm"}

_VALUE_RE = re.compile(r"^(\d+(?:\.\d+)?)(p|n|u|m|k|meg|g)?(f|h|v|a|w|hz|r|ohm|ohms)?$")
_RKM_RE = re.compile(r"^(\d+)([rkm])(\d+)$")  # 4k7, 2r2, 1m5

STOPWORDS = {
    "the", "and", "for", "with", "of", "a", "an", "to", "in", "on", "smd", "smt", "tht", "pcs",
    "rohs", "series", "type", "part", "new", "x", "mm",
}

SYNONYMS = {
    "cap": "capacitor", "caps": "capacitor", "res": "resistor", "ind": "inductor", "conn": "connector",
    "cer": "ceramic", "mlcc": "ceramic", "elko": "electrolytic", "xtal": "crystal", "osc": "oscillator",
    "ic": "integrated", "led": "led", "trans": "transistor", "fet": "mosfet", "reg": "regulator",
    "ldo": "regulator", "resistors": "resistor", "capacitors": "capacitor", "inductors": "inductor",
    "connectors": "connector", "diodes": "diode", "transistors": "transistor", "mosfets": "mosfet",
}

_IMPORTANT_PARAMS = (
    "package", "case", "footprint", "capacitance", "resistance", "inductance", "voltage",
    "tolerance", "dielectric", "temperature coefficient", "power", "current", "frequency", "mounting",
)


def _normalize_text(text: str) -> str:
    t = text.lower()
    t = t.replace("µ", "u").replace("μ", "u").replace("Ω", "r").replace("ω", "r")
    t = re.sub(r"(\d)\s*(?=(p|n|u|m|k|meg|g)?(f|h|v|a|w|hz|r|ohm|ohms)\b)", r"\1", t)
    t = re.sub(r"(\d)\s+(?=(p|n|u|k|meg)\b)", r"\1", t)
    return t


def _value_token(tok: str) -> str | None:
    m = _RKM_RE.match(tok)
    if m:
        mult = {"r": "", "k": "k", "m": "meg"}[m.group(2)]
        tok = f"{m.group(1)}.{m.group(3)}{mult}r"
    m = _VALUE_RE.match(tok)
    if not m or (m.group(2) is None and m.group(3) is None):
        return None
    number, prefix, unit = float(m.group(1)), m.group(2) or "", m.group(3)
    if prefix == "m" and unit is None:  # bare '1m' is ambiguous; treat as mega-ohm-ish only with r
        return None
    value = number * _SI[prefix]
    unit_name = _UNITS.get(unit or "", "")
    if not unit_name and prefix in ("k", "meg"):
        unit_name = "Ohm"  # '10k' on its own almost always means a resistor value
    if not unit_name:
        return None
    return f"{value:.6g}{unit_name}"


def tokenize(text: str | None) -> set[str]:
    if not text:
        return set()
    tokens: set[str] = set()
    for raw in re.split(r"[^a-z0-9.+\-/]+", _normalize_text(text)):
        raw = raw.strip(".-/+")
        if len(raw) < 2 or raw in STOPWORDS:
            continue
        tokens.add(raw)
        if raw in SYNONYMS:
            tokens.add(SYNONYMS[raw])
        value = _value_token(raw)
        if value:
            tokens.add(value)
        for piece in re.split(r"[\-/]", raw):  # 'sot-23' -> also 'sot', '23'
            if len(piece) >= 2 and piece not in STOPWORDS and piece != raw:
                tokens.add(piece)
    return tokens


def token_weight(tok: str) -> float:
    """Values, packages and part numbers matter more than generic words."""
    if any(u in tok for u in ("Ohm", "F", "H", "V", "Hz")) and tok[0].isdigit():
        return 3.0
    if re.match(r"^(0201|0402|0603|0805|1206|1210|2512|sot|soic|qfn|tqfp|dip|to-?\d+|sod)", tok):
        return 2.5
    if re.search(r"\d", tok) and re.search(r"[a-z]", tok) and len(tok) >= 4:
        return 2.0  # looks like a part number / series
    return 1.0


def search_terms(tokens: set[str], n: int = 5) -> list[str]:
    """Pick the most distinctive tokens to use as server-side search terms."""
    plain = [t for t in tokens if not t[0].isdigit() or not any(c.isupper() for c in t)]
    return sorted(plain, key=lambda t: (-token_weight(t), -len(t)))[:n]


_CANON_RE = re.compile(r"^[\d.e+\-]+(F|H|V|A|W|Hz|Ohm)$")


def _values_by_unit(tokens: set[str]) -> dict[str, set[str]]:
    out: dict[str, set[str]] = {}
    for t in tokens:
        m = _CANON_RE.match(t)
        if m:
            out.setdefault(m.group(1), set()).add(t)
    return out


def score(ref_tokens: set[str], cand_tokens: set[str]) -> tuple[float, list[str]]:
    if not ref_tokens or not cand_tokens:
        return 0.0, []
    common = ref_tokens & cand_tokens
    num = sum(token_weight(t) for t in common)
    den = sum(token_weight(t) for t in ref_tokens | cand_tokens)
    result = num / den if den else 0.0
    # Conflicting electrical values (10k vs 4k7, or a resistance vs a capacitance) mean
    # the parts are not interchangeable even if package and wording match.
    ref_v, cand_v = _values_by_unit(ref_tokens), _values_by_unit(cand_tokens)
    primary = {"F", "H", "Ohm"}
    ref_kind, cand_kind = primary & set(ref_v), primary & set(cand_v)
    if ref_kind and cand_kind and not (ref_kind & cand_kind):
        result *= 0.3  # different component type
    else:
        for unit in ref_kind & cand_kind:
            if not (ref_v[unit] & cand_v[unit]):
                result *= 0.5  # same type, different value
    return result, sorted(common, key=lambda t: -token_weight(t))


def parameter_score(ref: dict[str, str], cand: dict[str, str]) -> tuple[float, list[str]]:
    """Compare parametric data (name -> value). Returns (score in 0..1, matching parameter names)."""
    if not ref or not cand:
        return 0.0, []
    ref_n = {k.lower(): _normalize_text(str(v)) for k, v in ref.items()}
    cand_n = {k.lower(): _normalize_text(str(v)) for k, v in cand.items()}
    shared = set(ref_n) & set(cand_n)
    if not shared:
        return 0.0, []
    matches, total = [], 0.0
    got = 0.0
    for k in shared:
        w = 2.0 if any(p in k for p in _IMPORTANT_PARAMS) else 1.0
        total += w
        if ref_n[k] == cand_n[k] or (tokenize(ref_n[k]) & tokenize(cand_n[k]) - {""}):
            got += w
            matches.append(k)
    return (got / total if total else 0.0), matches


# --------------------------------------------------------------------------- filter matching

_QTY_RE = re.compile(r"(\d+(?:\.\d+)?)(?:/(\d+))?\s*(p|n|u|m|k|meg|g)?(f|h|v|a|w|hz|r|ohm|ohms|%|ppm)(?![a-z])")


def parse_quantity(text: str | None) -> tuple[float, str] | None:
    """First physical quantity in a text: '10 kOhms' -> (10000, 'Ohm'), '±1%' -> (1, '%'),
    '1/10W' -> (0.1, 'W'), '50VDC' -> (50, 'V'). Returns None if there is none."""
    if not text:
        return None
    raw = str(text)
    # Upper-case M before Ohm/Ω means mega (lower-casing below would turn it into milli)
    mega_ohm = bool(re.search(r"\d\s*M\s*(?:[Oo]hm|Ω|R\b)", raw) or re.search(r"\d\s*meg", raw, re.I))
    t = _normalize_text(raw)
    # German thousands separator: '220.000' / '1.000' (but not '0.125'); only if no decimal comma
    if "," not in t:
        t = re.sub(r"\b([1-9]\d{0,2})\.(\d{3})(?![\d.])", r"\1\2", t)
    t = t.replace(",", ".")
    t = re.sub(r"(\d)\s*(vdc|vac)\b", r"\1v", t)
    rkm = re.search(r"\b(\d+)([rkm])(\d+)\b", t)  # 4k7, 2r2, 1m5
    if rkm:
        mult = {"r": 1.0, "k": 1e3, "m": 1e6}[rkm.group(2)]
        return float(f"{rkm.group(1)}.{rkm.group(3)}") * mult, "Ohm"
    m = _QTY_RE.search(t)
    if not m:
        bare = re.search(r"(\d+(?:\.\d+)?)\s*(k|meg|m)(?![a-z])", t)  # '10k' / '1M' alone mean ohms
        if not bare:
            return None
        prefix = "meg" if bare.group(2) in ("m", "meg") else "k"
        return float(bare.group(1)) * _SI[prefix], "Ohm"
    number = float(m.group(1)) / (float(m.group(2)) if m.group(2) else 1.0)
    prefix, unit = m.group(3) or "", m.group(4)
    if unit in ("%", "ppm"):
        return number, unit
    if prefix == "m" and _UNITS[unit] == "Ohm" and mega_ohm:
        prefix = "meg"
    return number * _SI[prefix], _UNITS[unit]


def _plain(text: str) -> str:
    t = re.sub(r"(\d),(\d)", r"\1.\2", _normalize_text(str(text)))  # German decimal comma
    return re.sub(r"[\s±]|\+/-", "", t)


def value_matches(spec: str, value: str) -> bool:
    """Does a parameter value satisfy a filter spec?

    spec forms: exact ('0603', 'X7R', '10k'), comparison ('>=25V', '<1%'),
    range ('1k..10k'), alternatives ('0603|0805')."""
    spec = str(spec).strip()
    if "|" in spec:
        return any(value_matches(s, value) for s in spec.split("|") if s.strip())
    m = re.match(r"^(>=|<=|>|<)\s*(.+)$", spec)
    if m or ".." in spec:
        # Every quantity in the value must satisfy the condition: an asymmetric tolerance
        # '0%, -30%' is not '<=1%', and '0.1W, 1/10W' is still 0.1 W.
        if m:
            b = parse_quantity(m.group(2))
            if not b:
                return False
            unit = b[1]

            def ok(x: float) -> bool:
                return {">=": x >= b[0] * (1 - 1e-9), "<=": x <= b[0] * (1 + 1e-9),
                        ">": x > b[0], "<": x < b[0]}[m.group(1)]
        else:
            lo_s, hi_s = spec.split("..", 1)
            lo, hi = parse_quantity(lo_s), parse_quantity(hi_s)
            if not (lo or hi) or (lo and hi and lo[1] != hi[1]):
                return False
            unit = (lo or hi)[1]

            def ok(x: float) -> bool:
                return (not lo or x >= lo[0] * (1 - 1e-9)) and (not hi or x <= hi[0] * (1 + 1e-9))
        values = [q[0] for q in map(parse_quantity, re.split(r"[,;~]|\bto\b", str(value))) if q and q[1] == unit]
        return bool(values) and all(ok(x) for x in values)
    if _plain(spec) == _plain(value):
        return True
    a, b = parse_quantity(spec), parse_quantity(value)
    if a and b and a[1] == b[1] and abs(a[0] - b[0]) <= 1e-9 * max(abs(a[0]), abs(b[0]), 1e-30):
        # only if the spec is just the quantity (avoid '10k' matching '10k 5% 0603' partially)
        return len(_plain(value)) <= len(_plain(spec)) + 6 or _plain(value).startswith(_plain(spec))
    return False


def value_contains(spec: str, value: str) -> bool:
    """Looser fallback: the spec appears as a whole token in the value (e.g. 'X7R' in 'X7R, 125°C')."""
    spec_p = _plain(spec)
    if not spec_p or any(op in spec for op in (">", "<", "..")):
        return False
    tokens = {_plain(t) for t in re.split(r"[,;/()\s]+", _normalize_text(str(value))) if t}
    return spec_p in tokens


def name_matches(wanted: str, name: str) -> int:
    """Score how well a parameter name matches a requested filter name (0 = no match)."""
    w, n = _plain(wanted), _plain(name)
    if not w or not n:
        return 0
    if w == n:
        return 3
    if n.startswith(w) or w.startswith(n):
        return 2
    if w in n:
        return 1
    # word order may differ: 'output voltage' ~ 'Voltage - Output (Min/Fixed)'
    w_words = {x for x in re.split(r"[^a-z0-9äöü]+", wanted.lower()) if len(x) > 1}
    n_words = {x for x in re.split(r"[^a-z0-9äöü]+", name.lower()) if len(x) > 1}
    return 1 if w_words and w_words <= n_words else 0


PARAM_ALIASES = {
    "package": ["Supplier Device Package", "Package / Case", "Package", "Case", "Gehäuse", "Bauform"],
    "case": ["Package / Case", "Supplier Device Package", "Gehäuse"],
    "value": ["Resistance", "Capacitance", "Inductance", "Widerstand", "Kapazität"],
    "resistance": ["Resistance", "Widerstand", "Widerstandswert", "Widerstandsbereich"],
    "capacitance": ["Capacitance", "Kapazität"],
    "inductance": ["Inductance", "Induktivität"],
    "voltage": ["Voltage - Rated", "Voltage Rating", "Voltage", "Spannung", "Nennspannung"],
    "current": ["Current Rating (Amps)", "Current - Output", "Current", "Strom", "Nennstrom"],
    "power": ["Power (Watts)", "Power", "Leistung", "Nennbelastbarkeit"],
    "tolerance": ["Tolerance", "Toleranz"],
    "dielectric": ["Temperature Coefficient", "Dielectric"],
    "mounting": ["Mounting Type", "Montage", "Montageart"],
    "pitch": ["Pitch", "Rastermaß"],
    "positions": ["Number of Positions", "Polzahl", "Anzahl Pole"],
}


def candidate_param_names(wanted: str, available: list[str]) -> list[str]:
    """Parameter names from `available` that a requested filter name may refer to, best first."""
    names = [wanted] + PARAM_ALIASES.get(_plain(wanted), [])
    scored: dict[str, int] = {}
    for i, w in enumerate(names):
        for a in available:
            s = name_matches(w, a)
            if s:
                scored[a] = max(scored.get(a, 0), s * 10 - i)
    return sorted(scored, key=lambda a: -scored[a])
