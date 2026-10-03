"""MOSWIN structural inference: talkgroup/radio-ID blocks are allocated by county.
platform-managed — terraform re-apply rewrites it.

Source: RadioReference wiki, "MOSWIN Talkgroup Blocks"
  https://wiki.radioreference.com/index.php/MOSWIN_Talkgroup_Blocks
(fetched 2026-10-03). Verified against RR table ground truth. St. Louis City has
no talkgroup prefix but has RID blocks; these are stored with prefix=None.
The literal "2200xxx" RID block is kept as-is from the page. Edit BLOCKS freely.

Inference is LOW confidence by design: counties don't all follow the suffix
template, and statewide/regional talkgroups have no county prefix.
"""

# (prefix, county, zone, region, rid_blocks). prefix = tgid // 100.
# 2-digit prefixes = 4-digit TGs (Zone 3); 3-digit = 5-digit TGs (Zones 1/5).
BLOCKS = [
    (40, "Bollinger", 3, "E", ["85xxx"]),
    (41, "Butler", 3, "E", ["86xxx"]),
    (42, "Cape Girardeau", 3, "E", ["87xxx", "88xxx", "919xxx"]),
    (43, "Carter", 3, "G", ["107xxx"]),
    (44, "Crawford", 3, "I", ["121xxx"]),
    (45, "Dent", 3, "I", ["122xxx"]),
    (46, "Douglas", 3, "G", []),
    (47, "Dunklin", 3, "E", ["92xxx"]),
    (48, "Franklin", 3, "C", ["51xxx", "81xxx"]),
    (49, "Howell", 3, "G", ["109xxx"]),
    (50, "Iron", 3, "E", ["93xxx"]),
    (51, "Jefferson", 3, "C", ["57xxx", "58xxx"]),
    (52, "Laclede", 3, "I", ["123xxx"]),
    (53, "Lincoln", 3, "C", ["62xxx"]),
    (54, "Madison", 3, "E", ["94xxx"]),
    (55, "Maries", 3, "I", ["124xxx"]),
    (56, "Mississippi", 3, "E", ["95xxx"]),
    (57, "New Madrid", 3, "E", ["96xxx"]),
    (58, "Oregon", 3, "G", ["110xxx"]),
    (59, "Ozark", 3, "G", ["111xxx"]),
    (60, "Pemiscot", 3, "E", ["97xxx"]),
    (61, "Perry", 3, "C", ["1xx", "31xxx"]),
    (62, "Phelps", 3, "I", ["125xxx"]),
    (63, "Pike", 3, "C", ["64xxx"]),
    (64, "Pulaski", 3, "I", ["130xxx"]),
    (65, "Reynolds", 3, "G", ["112xxx"]),
    (66, "Ripley", 3, "E", ["98xxx"]),
    (67, "Scott", 3, "E", ["99xxx"]),
    (68, "Shannon", 3, "G", ["113xxx"]),
    (69, "St. Charles", 3, "C", ["65xxx", "226xxx"]),
    (70, "St. Francois", 3, "C", ["70xxx"]),
    (71, "St. Louis", 3, "C", ["71xxx", "72xxx", "73xxx", "74xxx", "75xxx", "76xxx",
                               "77xxx", "78xxx", "79xxx", "80xxx"]),
    (72, "Ste. Genevieve", 3, "C", ["82xxx"]),
    (73, "Stoddard", 3, "E", ["100xxx"]),
    (74, "Texas", 3, "G", ["114xxx"]),
    (75, "Warren", 3, "C", ["83xxx"]),
    (76, "Washington", 3, "C", ["1xx", "9xx", "6800", "69xxx", "84xxx"]),
    (77, "Wayne", 3, "E", ["101xxx"]),
    (78, "Wright", 3, "G", ["115xxx", "1036xxx"]),
    (240, "Adair", 1, "B", []),
    (241, "Andrew", 5, "H", []),
    (242, "Atchison", 5, "H", ["1165xxx"]),
    (243, "Audrain", 1, "F", []),
    (244, "Barry", 1, "D", ["1102xxx"]),
    (245, "Barton", 1, "D", ["1103xxx"]),
    (246, "Bates", 5, "A", ["1051xxx"]),
    (247, "Benton", 5, "A", []),
    (248, "Boone", 1, "F", ["1143xxx"]),
    (249, "Buchanan", 5, "H", ["1166xxx"]),
    (250, "Caldwell", 5, "H", ["1171xxx"]),
    (251, "Callaway", 1, "F", ["1148xxx", "1036"]),
    (252, "Camden", 1, "F", ["1049xxx"]),
    (253, "Carroll", 5, "A", ["1053xxx"]),
    (254, "Cass", 5, "A", []),
    (255, "Cedar", 1, "D", []),
    (256, "Chariton", 1, "B", []),
    (257, "Christian", 1, "D", []),
    (258, "Clark", 1, "B", ["1083xxx"]),
    (259, "Clay", 5, "A", ["1055xxx"]),
    (260, "Clinton", 5, "H", ["1172xxx"]),
    (261, "Cole", 1, "F", ["1150xxx"]),
    (262, "Cooper", 1, "F", ["1151xxx"]),
    (263, "Dade", 1, "D", []),
    (264, "Dallas", 1, "D", []),
    (265, "Daviess", 5, "H", ["1173xxx"]),
    (266, "DeKalb", 5, "H", ["1174xxx"]),
    (267, "Gasconade", 1, "F", ["1152xxx"]),
    (268, "Gentry", 5, "H", []),
    (269, "Greene", 1, "D", ["1108xxx"]),
    (270, "Grundy", 5, "H", ["1176xxx"]),
    (271, "Harrison", 5, "H", ["1177xxx"]),
    (272, "Henry", 5, "A", ["1060xxx"]),
    (273, "Hickory", 1, "D", ["1118xxx"]),
    (274, "Holt", 5, "H", []),
    (275, "Howard", 1, "F", []),
    (276, "Jackson", 5, "A", []),
    (277, "Jasper", 1, "D", []),
    (278, "Johnson", 5, "A", ["1066xxx"]),
    (279, "Knox", 1, "B", ["1084xxx"]),
    (280, "Lafayette", 5, "A", ["1067xxx"]),
    (281, "Lawrence", 1, "D", []),
    (282, "Lewis", 1, "B", ["1085xxx"]),
    (283, "Linn", 1, "B", ["1086xxx"]),
    (284, "Livingston", 5, "H", ["1179xxx"]),
    (285, "Macon", 1, "B", []),
    (286, "Marion", 1, "B", ["1088xxx"]),
    (287, "McDonald", 1, "D", []),
    (288, "Mercer", 5, "H", ["1180xxx"]),
    (289, "Miller", 1, "F", ["1154xxx"]),
    (290, "Moniteau", 1, "F", []),
    (291, "Monroe", 1, "B", []),
    (292, "Montgomery", 1, "F", []),
    (293, "Morgan", 1, "F", ["1154xxx"]),
    (294, "Newton", 1, "D", ["1126xxx"]),
    (295, "Nodaway", 5, "H", ["1181xxx"]),
    (296, "Osage", 1, "F", ["1158xxx"]),
    (297, "Pettis", 5, "A", ["1068xxx"]),
    (298, "Platte", 5, "A", []),
    (299, "Polk", 1, "D", []),
    (300, "Putnam", 1, "B", ["1090xxx"]),
    (301, "Ralls", 1, "B", []),
    (302, "Randolph", 1, "B", ["1092xxx"]),
    (303, "Ray", 5, "A", ["1074xxx"]),
    (304, "Saline", 5, "A", ["1075xxx"]),
    (305, "Scotland", 1, "B", []),
    (306, "Schuyler", 1, "B", ["1093xxx"]),
    (307, "Shelby", 1, "B", ["1095xxx"]),
    (308, "St. Clair", 1, "D", ["1132xxx"]),
    (309, "Stone", 1, "D", []),
    (310, "Sullivan", 1, "B", []),
    (311, "Taney", 1, "D", ["1134xxx"]),
    (312, "Vernon", 1, "D", []),
    (313, "Webster", 1, "D", ["1136xxx"]),
    (314, "Worth", 5, "H", []),
    (None, "St. Louis City", 3, "C", ["200xxx", "201xxx", "202xxx", "204xxx", "205xxx",
                                      "206xxx", "207xxx", "208xxx", "209xxx", "210xxx",
                                      "212xxx", "215xxx", "216xxx", "217xxx", "218xxx",
                                      "2200xxx", "221xxx", "222xxx", "223xxx"]),
]

# Short forms so "<abbr> <role>?" fits RR's 16-char alpha tag.
ABBR = {
    "Cape Girardeau": "Cape", "New Madrid": "NewMad", "St. Francois": "StFran",
    "Ste. Genevieve": "SteGen", "St. Louis": "StL Co", "St. Louis City": "StL City",
    "St. Charles": "StChas", "St. Clair": "StClair", "Mississippi": "Miss",
    "Pemiscot": "Pemi", "Bollinger": "Boll", "Stoddard": "Stod",
}

# Loose per-county suffix template (tgid % 100): (alpha role, long role, RR tag)
SUFFIX = {
    1: ("Law All", "Law - All", "Law Talk"),
    2: ("Law Trvl", "Law Travel", "Law Talk"),
    3: ("Sher Disp", "Sheriff Dispatch", "Law Dispatch"),
    4: ("Sher Ops", "Sheriff Special Operations", "Law Tac"),
    5: ("Sher C2C", "Sheriff Car-to-Car", "Law Talk"),
    6: ("Law Event", "Law Special Events", "Law Tac"),
    7: ("Law Muni", "Law / Municipal Departments", "Law Dispatch"),
}

STATEWIDE_ALPHA = "Statewide/Reg ?"


def _parse_block(b):
    """'88xxx' -> (88000, 88999); '1xx' -> (100, 199); '6800' -> (6800, 6800)."""
    n = b.count("x")
    head = int(b.rstrip("x"))
    lo = head * 10 ** n
    return lo, lo + 10 ** n - 1


_TG = {}
_RID = []          # (width, lo, hi, county)
for _prefix, _county, _zone, _region, _rids in BLOCKS:
    if _prefix is not None:  # Skip entries with None prefix (e.g., St. Louis City)
        _TG.setdefault(_prefix, []).append(_county)
    for _b in _rids:
        _lo, _hi = _parse_block(_b)
        _RID.append((_hi - _lo, _lo, _hi, _county))
_RID.sort()


def abbr(county):
    if county in ABBR:
        return ABBR[county]
    return county.replace(".", "").replace(" ", "")[:8]


def tg_counties(tgid):
    tgid = int(tgid)
    if tgid < 4000:
        return []
    return list(_TG.get(tgid // 100, []))


def _alpha(head, role):
    base = f"{head} {role}" if role else f"{head} TG"
    return base[:15].rstrip() + "?"


def infer_tg(tgid):
    tgid = int(tgid)
    if tgid <= 0:
        return None
    counties = tg_counties(tgid)
    if not counties:
        return {"alpha_tag": STATEWIDE_ALPHA, "description": "Statewide/regional (inferred)",
                "category": "Statewide/Regional", "county": None, "tag": "Interop",
                "confidence": 30, "statewide": True}
    county = "/".join(counties)
    head = "/".join(abbr(c) for c in counties)
    role = SUFFIX.get(tgid % 100)
    if len(counties) > 1:
        conf = 25
    else:
        conf = 40 if role else 35
    long_role = role[1] if role else "talkgroup"
    return {"alpha_tag": _alpha(head, role[0] if role else None),
            "description": f"{county} County {long_role} (inferred)",
            "category": f"{county} County", "county": county,
            "tag": role[2] if role else "", "confidence": conf, "statewide": False}


def county_for_rid(rid):
    try:
        rid = int(rid)
    except (TypeError, ValueError):
        return None
    hits = [(w, c) for w, lo, hi, c in _RID if lo <= rid <= hi]
    if not hits:
        return None
    width = hits[0][0]
    names = sorted({c for w, c in hits if w == width})
    return "/".join(names)


def mismatch(tgid, rid_hits, min_hits=5):
    expected = tg_counties(tgid)
    if not expected:
        return None
    tally, known = {}, 0
    for rid, n in rid_hits.items():
        c = county_for_rid(rid)
        if not c:
            continue
        known += n
        tally[c] = tally.get(c, 0) + n
    if known < min_hits:
        return None
    others = {c: n for c, n in tally.items() if not set(c.split("/")) & set(expected)}
    if not others:
        return None
    top, n = max(others.items(), key=lambda kv: kv[1])
    share = n / known
    if share <= 0.5:
        return None
    return {"expected": "/".join(expected), "observed": top, "share": round(share, 3)}
