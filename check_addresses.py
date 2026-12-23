#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Проверка адресов: находятся ли они в Московском районе Санкт-Петербурга.

Что делает программа:
1. Читает список адресов из uploads/addresses.txt
   (формат: "САНКТ-ПЕТЕРБУРГ, <УЛИЦА>, <ДОМ>[, корп. <КОРПУС>]").
2. Проверяет корректность номера дома, корпуса и литеры. Адреса, где вместо
   номера/корпуса/литеры написано что-то непонятное ("корп. -", "корп. ДР",
   "13Ъ", "98161", "БН", "41/", "149-" и т.п.), отбрасываются и пишутся
   в файл addresses_invalid.txt — их нужно проверить вручную.
3. Остальные адреса геокодируются через Nominatim (OpenStreetMap):
   - запрашивается несколько вариантов написания улицы и формата запроса;
   - из нескольких кандидатов выбирается тот, у которого номер дома совпадает
     с запрошенным, с приоритетом точек внутри Московского района
     (это защищает от улиц-одноимёнников в других районах);
   - координаты сравниваются с официальной границей Московского района
     (полигон берётся из OSM, проверяется попадание точки в полигон).
4. Адреса вне Московского района пишутся в addresses_outside_moskovsky.txt
   (с указанием фактического района), считается количество и доля "выбросов".
   Адреса, которые геокодер не смог найти вовсе (и для улицы нет
   однозначного вердикта по другим домам), тоже попадают в этот файл
   с пометкой "не определён — проверить вручную".
5. Адреса внутри района пишутся в addresses_inside_moskovsky.txt (справочно).

Геокодинг выполняется с ограничением ~1 запрос/сек и кэшированием в
geocode_cache.json (повторный запуск не делает повторных запросов).
"""

import difflib
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request

# ---------------------------------------------------------------- настройки

INPUT_FILE = "uploads/addresses.txt"
OUT_INVALID = "addresses_invalid.txt"
OUT_OUTSIDE = "addresses_outside_moskovsky.txt"
OUT_INSIDE = "addresses_inside_moskovsky.txt"

CACHE_FILE = "geocode_cache.json"
BOUNDARY_FILE = "moskovsky_boundary.geojson"
DISTRICTS_FILE = "spb_districts.geojson"

NOMINATIM = "https://nominatim.openstreetmap.org/search"
USER_AGENT = "spb-address-checker/1.0 (one-off data quality analysis)"
REQUEST_DELAY = 1.1          # пауза между запросами к Nominatim (сек)
MAX_HOUSE_NUMBER = 300       # правдоподобный максимум номера дома в СПб
MAX_CORP_NUMBER = 999        # правдоподобный максимум номера корпуса

SPB_DISTRICTS = [
    "Адмиралтейский", "Василеостровский", "Выборгский", "Калининский",
    "Кировский", "Колпинский", "Красногвардейский", "Красносельский",
    "Кронштадтский", "Курортный", "Московский", "Невский",
    "Петроградский", "Петродворцовый", "Приморский", "Пушкинский",
    "Фрунзенский", "Центральный",
]

BAD_LETTERS = set("ЪЫЬ")     # не используются как литеры

# ---------------------------------------------------------------- кэш/сеть

_cache = {}


def _load_cache():
    global _cache
    if os.path.exists(CACHE_FILE):
        try:
            with open(CACHE_FILE, encoding="utf-8") as f:
                _cache = json.load(f)
        except Exception as e:
            # повреждённый кэш не должен ронять программу: переименовываем
            # его и начинаем заново
            print(f"!! кэш {CACHE_FILE} повреждён ({e}); начинаю с пустого",
                  file=sys.stderr)
            os.replace(CACHE_FILE, CACHE_FILE + ".broken")
            _cache = {}


def _save_cache():
    # атомарная запись: файл не должен «наполовину» перезаписаться
    tmp = CACHE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(_cache, f, ensure_ascii=False, indent=1)
    os.replace(tmp, CACHE_FILE)


def nominatim(params):
    """Запрос к Nominatim с кэшированием и ограничением частоты."""
    url = NOMINATIM + "?" + urllib.parse.urlencode(params)
    if url in _cache:
        return _cache[url]
    time.sleep(REQUEST_DELAY)
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=40) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            break
        except Exception as e:
            if "429" in str(e) and attempt < 2:
                time.sleep(30)
                continue
            if attempt < 2:
                time.sleep(5)
                continue
            print(f"  !! ошибка запроса: {e}", file=sys.stderr)
            data = None
            break
    _cache[url] = data
    _save_cache()
    return data


def search(query, limit=1):
    """Список кандидатов: (lat, lon, display_name, house_number, road)."""
    data = nominatim({
        "q": query, "format": "jsonv2", "limit": limit,
        "countrycodes": "ru", "accept-language": "ru", "addressdetails": 1,
    })
    out = []
    for d in data or []:
        a = d.get("address") or {}
        hn = a.get("house_number")
        road = a.get("road") or a.get("pedestrian") or a.get("footway") \
            or a.get("cycleway")
        out.append((float(d["lat"]), float(d["lon"]),
                    d.get("display_name", ""), hn, road))
    return out


def geocode_polygon(query):
    """Полигон (граница) объекта по названию."""
    data = nominatim({
        "q": query, "format": "jsonv2", "limit": 1,
        "polygon_geojson": 1, "countrycodes": "ru", "accept-language": "ru",
    })
    if data:
        return data[0].get("geojson"), data[0].get("display_name", "")
    return None, None


OVERPASS_CACHE_FILE = "overpass_cache.json"


def _load_overpass_cache():
    if os.path.exists(OVERPASS_CACHE_FILE):
        with open(OVERPASS_CACHE_FILE, encoding="utf-8") as f:
            return json.load(f)
    return {}


_overpass_fails = 0   # подряд идущие полные сбои Overpass (предохранитель)


def street_osm_segments(street_name):
    """Ищет улицу по имени в OSM (Overpass API). Возвращает список
    сегментов (лат, лон, внутри ли Московского района) либо []."""
    global _overpass_fails
    cache = _load_overpass_cache()
    if street_name in cache:
        return cache[street_name]
    if _overpass_fails >= 3:
        return []   # сервис лёг — не тратим время на повторные попытки
    esc = re.escape(street_name).replace(r"\ ", " ")
    q = ('[out:json][timeout:60];'
         f'way["name"~"^{esc}$",i](59.6,29.6,60.3,30.9);'
         'out center;')
    mirrors = ["https://overpass-api.de/api/interpreter",
               "https://overpass.kumi.systems/api/interpreter"]
    for attempt, url in enumerate(mirrors):
        try:
            if attempt:
                time.sleep(20)
            req = urllib.request.Request(
                url, data=("data=" + urllib.parse.quote(q)).encode(),
                headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=45) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            segs = []
            for e in data.get("elements", []):
                c = e.get("center") or {}
                if "lat" in c:
                    segs.append((c["lat"], c["lon"],
                                 in_moskovsky(c["lon"], c["lat"])))
            cache[street_name] = segs
            with open(OVERPASS_CACHE_FILE, "w", encoding="utf-8") as f:
                json.dump(cache, f, ensure_ascii=False)
            _overpass_fails = 0
            return segs
        except Exception as e:
            print(f"  !! overpass ({url}): {e}", file=sys.stderr)
    _overpass_fails += 1
    return []


def _haversine_km(lat1, lon1, lat2, lon2):
    from math import radians, sin, cos, asin, sqrt
    la1, lo1, la2, lo2 = map(radians, (lat1, lon1, lat2, lon2))
    h = sin((la2 - la1) / 2) ** 2 + cos(la1) * cos(la2) * sin((lo2 - lo1) / 2) ** 2
    return 2 * 6371 * asin(sqrt(h))


def nearest_inside_km(lat, lon, segs):
    """Расстояние (км) до ближайшего сегмента улицы внутри района."""
    dists = [_haversine_km(lat, lon, la, lo) for la, lo, ins in segs if ins]
    return min(dists) if dists else None

# ------------------------------------------------- геометрия: точка в полигоне


def _ray_cast(lon, lat, ring):
    inside = False
    j = len(ring) - 1
    for i in range(len(ring)):
        xi, yi = ring[i]
        xj, yj = ring[j]
        if ((yi > lat) != (yj > lat)) and \
                (lon < (xj - xi) * (lat - yi) / (yj - yi) + xi):
            inside = not inside
        j = i
    return inside


def _in_poly(lon, lat, poly):
    """poly — geojson Polygon или MultiPolygon."""
    if poly["type"] == "Polygon":
        polys = [poly["coordinates"]]
    elif poly["type"] == "MultiPolygon":
        polys = poly["coordinates"]
    else:
        return False
    for rings in polys:
        if _ray_cast(lon, lat, rings[0]) and \
                all(not _ray_cast(lon, lat, h) for h in rings[1:]):
            return True
    return False

# ------------------------------------------------------------- разбор адресов


def parse_line(line):
    """Возвращает (улица, дом_как_есть, корпус_как_есть или None)."""
    parts = [p.strip() for p in line.split(",")]
    street = parts[1] if len(parts) > 1 else ""
    house = parts[2] if len(parts) > 2 else ""
    corp = None
    if len(parts) > 3:
        m = re.match(r"^корп\.?\s*(.*)$", parts[3], re.IGNORECASE)
        corp = m.group(1).strip() if m else parts[3].strip()
    return street, house, corp


def normalize_house(raw):
    """Нормализует запись дома: '145 А'->'145А', '216-А'->'216А',
    '151/А'->'151А', '11|1'->'11/1', '09'->'9'."""
    s = raw.strip().upper().replace("|", "/")
    m = re.match(r"^(\d{1,3})\s*[-/]?\s*([А-ЯЁ])$", s)
    if m:
        return f"{int(m.group(1))}{m.group(2)}"
    m = re.match(r"^0*(\d+)$", s)
    if m:
        return str(int(m.group(1)))
    return s


HOUSE_PATTERNS = [
    r"^\d{1,3}$",                          # 11
    r"^\d{1,3}[А-ЯЁ]$",                    # 25А, 14А
    r"^\d{1,3}/\d{1,3}$",                  # 7/42 (дом на углу)
    r"^\d{1,3}-\d{1,3}$",                  # 192-194 (диапазон)
    r"^\d{1,3}/\d{1,3}[А-ЯЁ]$",            # 118/6А
]


def validate_house(raw):
    """(ok, нормализованный дом, причина)."""
    if not raw:
        return False, "", "нет номера дома"
    s = normalize_house(raw)
    if not any(re.match(p, s) for p in HOUSE_PATTERNS):
        return False, s, f"некорректный номер дома «{raw}»"
    if any(ch in BAD_LETTERS for ch in s):
        return False, s, f"некорректный номер дома «{raw}»"
    nums = [int(n) for n in re.findall(r"\d+", s)]
    if not all(1 <= n <= MAX_HOUSE_NUMBER for n in nums):
        return False, s, f"некорректный номер дома «{raw}»"
    return True, s, ""


def validate_corp(raw):
    """(ok, причина). Допустим корпус: число, число+литера или одна литера."""
    if raw is None:
        return True, ""
    s = raw.strip().upper().replace("|", "/")
    if re.match(r"^\d{1,3}$", s) and 1 <= int(s) <= MAX_CORP_NUMBER:
        return True, ""
    if re.match(r"^\d{1,3}[А-ЯЁ]$", s) and not any(c in BAD_LETTERS for c in s):
        return True, ""
    if re.match(r"^[А-ЯЁ]$", s) and s not in BAD_LETTERS:
        return True, ""
    return False, f"некорректный корпус/литера «{raw}»"

# ------------------------------------- варианты написания улиц (для СНТ и т.п.)

_STREET_WORD = re.compile(
    r"\b\d+-[ЯИЙ] ЛИНИ[ЯИ]|\bЛИНИ[ЯИ]|АЛЛЕЯ|УЛИЦА|УЛ\.|ПРОЕЗД|ПЕРЕУЛОК|ПЕР\.|"
    r"ШОССЕ|ПРОСПЕКТ|ПР\.|БУЛЬВАР|НАБЕРЕЖНАЯ|НАБ\.|ПЛОЩАДЬ|ПЛ\.")


def expand_street(street):
    """Раскрывает сокращения: 'ВИТЕБСКИЙ ПР.' -> 'Витебский проспект',
    'НАБ. ОБВОДНОГО КАНАЛА' -> 'набережная Обводного канала' и т.п."""
    s = street.strip()
    for pat, sub in [
        (r"\bНАБ\.\s*", "набережная "),
        (r"\bУЛ\.\s*", "улица "),
        (r"\sУЛ\.$", " улица"),
        (r"\bПР\.\s*", "проспект "),
        (r"\sПР\.$", " проспект"),
        (r"\bПЛ\.\s*", "площадь "),
        (r"\bПЕР\.\s*", "переулок "),
    ]:
        s = re.sub(pat, sub, s, flags=re.IGNORECASE)
    return s.strip()


def _split_snt(street):
    """Разбирает улицу вида '…САДОВОДСТВО <имя>…'.
    Возвращает (уличная часть, название СНТ) либо (улица, None)."""
    m = re.search(r"ДАЧНОЕ САДОВОДСТВО|САДОВОДСТВО|ДАЧНОЕ САД-ВО|САД-ВО", street)
    if not m:
        return street, None
    before = street[:m.start()].strip(" ,")
    after = street[m.end():].strip(" ,")
    if before and after:
        if _STREET_WORD.search(before):
            return before, after
        if _STREET_WORD.search(after):
            return after, before
        return before, after
    part = before or after
    m2 = _STREET_WORD.search(part)
    if m2:
        left = part[:m2.start()].strip(" ,")
        right = part[m2.start():].strip(" ,")
        if before:
            return before, part
        return right, left
    if before:
        return before, None
    return None, part


def street_variants(street):
    """Возможные варианты запроса улицы в геокодере.

    Особый случай — улицы внутри садоводств:
    '2-Я АЛЛЕЯ САДОВОДСТВО ЭЛЕКТРОАППАРАТ',
    'АЭРОДРОМНАЯ УЛ. ДАЧНОЕ САД-ВО ЛЕНИНГРАДСКИЙ АЭРОПОРТ',
    'ДАЧНОЕ САДОВОДСТВО ЗЕЛЕНЫЙ САД 28-Я ЛИНИЯ' и т.п.
    Для них пробуем запросы вида 'СНТ <название>, <аллея/линия>'.
    """
    street = street.strip()
    variants = [street, expand_street(street)]

    street_part, snt = _split_snt(street)
    if snt:
        names = [snt]
        if "Е" in snt:
            names.append(snt.replace("Е", "Ё"))
        for name in names:
            if street_part:
                variants.append(f"СНТ {name}, {expand_street(street_part)}")
                variants.append(f"СНТ {name}, {street_part}")
                variants.append(f"{name}, {expand_street(street_part)}")
        for name in names:
            variants.append(f"СНТ {name}")
            variants.append(name)

    seen, out = set(), []
    for v in variants:
        v = v.strip(" ,")
        if v and v not in seen:
            seen.add(v)
            out.append(v)
    return out


def first_number(house):
    """Первое число из записи дома: '7/42'->'7', '192-194'->'192'."""
    m = re.match(r"(\d+)", house)
    return m.group(1) if m else house

# --------------------------------------------------- сравнение номеров домов


def _house_matches(candidate_hn, house):
    """Совпадает ли номер дома в ответе геокодера с запрошенным."""
    if not candidate_hn:
        return False
    cand = candidate_hn.upper().replace(" ", "")
    if cand == house:
        return True
    # числовые части должны начинаться одинаково:
    # "3 литА"~"3", "183-185"~"185" не считаем, "138И"~"138И"/"138" — да
    m_cand = re.match(r"(\d+)", cand)
    m_house = re.match(r"(\d+)", house)
    if not (m_cand and m_house):
        return False
    if m_cand.group(1) != m_house.group(1).lstrip("0") and \
            int(m_cand.group(1)) != int(m_house.group(1)):
        return False
    # если в запрошенном номере есть литера — она должна быть и в ответе
    letter = re.sub(r"^[\d/\-]+", "", house)
    if letter and letter[0] not in cand:
        return False
    return True


def _norm(s):
    s = re.sub(r"[^а-яё0-9]+", " ", s.lower()).strip()
    for abbr, full in [("ул", "улица"), ("пр", "проспект"),
                       ("пер", "переулок"), ("наб", "набережная"),
                       ("пл", "площадь")]:
        s = re.sub(rf"\b{abbr}\b", full, s)
    return s


def _road_matches(road, variant):
    """Похоже ли название улицы в ответе на запрошенную."""
    if not road:
        return False
    rn, vn = _norm(road), _norm(expand_street(variant))
    if not rn or not vn:
        return False
    if rn in vn or vn in rn:
        return True
    return difflib.SequenceMatcher(None, rn, vn).ratio() > 0.8

# ------------------------------------------------------------- геокодирование

_BOUNDARY = None


def in_moskovsky(lon, lat):
    global _BOUNDARY
    if _BOUNDARY is None:
        _BOUNDARY = load_boundary()
    return _in_poly(lon, lat, _BOUNDARY)


def locate_house(street, house):
    """Ищет координаты дома. Возвращает (lat, lon, точность):
    'дом'    — найден конкретный дом с совпадающим номером;
    'улица'  — приблизительная точка (улица/СНТ, без номера дома);
    'нет'    — адрес не найден вовсе."""
    variants = street_variants(street)
    is_snt = bool(re.search(r"САДОВОДСТВО|САД-ВО|СНТ", street))
    for v in variants[:5]:
        # форматы запроса: обычный и "номер в начале" (лучше работает
        # с однозначными номерами домов)
        queries = [f"Санкт-Петербург, {v}, {house}"]
        if re.match(r"^\d$", first_number(house)):
            queries.append(f"{house}, {v}, Санкт-Петербург")
        if house != first_number(house):
            queries.append(f"Санкт-Петербург, {v}, {first_number(house)}")
        for q in queries:
            matches, any_near = [], []
            for lat, lon, disp, hn, road in search(q, limit=8):
                # защита от одноимённых улиц: название улицы в ответе
                # должно совпадать с запрошенной
                if road and not _road_matches(road, v):
                    continue
                if _house_matches(hn, house):
                    matches.append((lat, lon))
                elif _house_matches(hn, first_number(house)):
                    any_near.append((lat, lon))
            pool = matches or any_near
            if pool:
                # среди совпавших домов предпочитаем находящиеся
                # в Московском районе (защита от улиц-одноимёнников)
                for lat, lon in pool:
                    if in_moskovsky(lon, lat):
                        return lat, lon, "дом"
                lat, lon = pool[0]
                # дом найден, но вне района. Если такая улица есть и в
                # районе, а найденная точка далеко от её «районных»
                # сегментов — вероятно, геокодер вернул улицу-одноимённик
                if not is_snt:
                    segs = street_osm_segments(expand_street(street))
                    d = nearest_inside_km(lat, lon, segs)
                    if d is not None and d > 5.0:
                        ins = [(la, lo) for la, lo, i in segs if i]
                        la, lo = ins[len(ins) // 2]
                        return la, lo, "улица"
                return lat, lon, "дом"
    # запасной вариант: уровень улицы (центр улицы или центр СНТ)
    def street_level(lat, lon, road, v):
        # если найденная точка далеко от «районной» части этой же улицы —
        # это улица-одноимённик, берём сегмент внутри района
        if not is_snt:
            segs = street_osm_segments(expand_street(street))
            d = nearest_inside_km(lat, lon, segs)
            if d is not None and d > 5.0:
                ins = [(la, lo) for la, lo, i in segs if i]
                la, lo = ins[len(ins) // 2]
                return la, lo
        return lat, lon
    for v in variants:
        for lat, lon, disp, hn, road in search(f"Санкт-Петербург, {v}", limit=3):
            if road and not _road_matches(road, v):
                continue
            la, lo = street_level(lat, lon, road, v)
            return la, lo, "СНТ" if is_snt else "улица"
    # последний резерв: поиск улицы напрямую в OSM (Overpass)
    if not is_snt:
        segs = street_osm_segments(expand_street(street))
        if segs:
            ins = [(la, lo) for la, lo, i in segs if i]
            pool = ins or [(la, lo) for la, lo, i in segs]
            la, lo = pool[len(pool) // 2]
            return la, lo, "улица"
    return None, None, "нет"


def load_boundary():
    """Граница Московского района (кэш или запрос к OSM)."""
    if os.path.exists(BOUNDARY_FILE):
        with open(BOUNDARY_FILE, encoding="utf-8") as f:
            return json.load(f)
    poly, name = geocode_polygon("Московский район, Санкт-Петербург")
    if poly is None:
        raise RuntimeError("Не удалось получить границу Московского района")
    with open(BOUNDARY_FILE, "w", encoding="utf-8") as f:
        json.dump(poly, f)
    print(f"Получена граница: {name}")
    return poly


def load_districts():
    """Границы всех районов СПб (чтобы подписать, куда попал выброс)."""
    if os.path.exists(DISTRICTS_FILE):
        with open(DISTRICTS_FILE, encoding="utf-8") as f:
            return json.load(f)
    result = {}
    for d in SPB_DISTRICTS:
        poly, name = geocode_polygon(f"{d} район, Санкт-Петербург")
        if poly is not None:
            result[d] = poly
            print(f"  получена граница района: {d}")
        else:
            print(f"  !! не получена граница района: {d}", file=sys.stderr)
    with open(DISTRICTS_FILE, "w", encoding="utf-8") as f:
        json.dump(result, f)
    return result


def district_of(lon, lat, districts):
    for name, poly in districts.items():
        if _in_poly(lon, lat, poly):
            return name + " район"
    return "вне Санкт-Петербурга"

# -------------------------------------------------------------------- главное


def main():
    _load_cache()

    with open(INPUT_FILE, encoding="utf-8") as f:
        lines = [ln.strip() for ln in f if ln.strip()]
    print(f"Всего адресов в файле: {len(lines)}")

    invalid, valid = [], []
    for raw in lines:
        street, house_raw, corp_raw = parse_line(raw)
        ok_h, house, reason_h = validate_house(house_raw)
        if not ok_h:
            invalid.append((raw, reason_h))
            continue
        ok_c, reason_c = validate_corp(corp_raw)
        if not ok_c:
            invalid.append((raw, reason_c))
            continue
        valid.append({"raw": raw, "street": street, "house": house, "corp": corp_raw})

    print(f"С некорректными номерами/корпусами/литерами: {len(invalid)}")
    print(f"Пригодно для проверки: {len(valid)}")

    districts = {}

    # группируем дома по улицам
    by_street = {}
    for a in valid:
        by_street.setdefault(a["street"], set()).add(a["house"])

    loc_cache = {}          # (street, house) -> (lat, lon, точность)
    street_decision = {}    # street -> 'inside'/'outside'/'unresolved'/None

    def locate(street, house):
        key = (street, house)
        if key not in loc_cache:
            loc_cache[key] = locate_house(street, house)
        return loc_cache[key]

    for street, houses in sorted(by_street.items()):
        houses_sorted = sorted(houses, key=lambda h: (int(first_number(h)), h))
        lat1, lon1, lvl1 = locate(street, houses_sorted[0])
        lat2, lon2, lvl2 = locate(street, houses_sorted[-1])
        # улицу считаем однородной, только если ОБА конца найдены
        # на уровне конкретного дома и попали в одну сторону границы
        if lvl1 == "дом" and lvl2 == "дом":
            in1 = in_moskovsky(lon1, lat1)
            in2 = in_moskovsky(lon2, lat2)
            if in1 == in2:
                street_decision[street] = "inside" if in1 else "outside"
                print(f"  -- {street}: все дома {'В' if in1 else 'НЕ В'} районе")
                continue
        if lvl1 == "нет" and lvl2 == "нет":
            street_decision[street] = "unresolved"
            print(f"  ?? улица не найдена геокодером: {street}")
            continue
        street_decision[street] = None
        print(f"  ** {street}: проверяем каждый дом")

    # разбор адресов
    inside, outside, pending = [], [], []
    decided_by_street = {}      # street -> {'inside'} / {'outside'} / оба
    for a in valid:
        street = a["street"]
        decision = street_decision[street]
        if decision is None:
            lat, lon, lvl = locate(street, a["house"])
            if lvl in ("дом", "улица", "СНТ"):
                decision = "inside" if in_moskovsky(lon, lat) else "outside"
                decided_by_street.setdefault(street, set()).add(decision)
            else:
                decision = "pending"   # дом не найден вовсе — решим ниже
        if decision == "inside":
            inside.append(a["raw"])
        elif decision == "pending":
            pending.append(a)
        elif decision == "unresolved":
            outside.append((a["raw"],
                            "адрес не определён, проверить вручную — улица не найдена"))
        else:
            lat, lon, lvl = locate(street, a["house"])
            if not districts:
                print("\nЗагружаю границы всех районов СПб для подписи выбросов...")
                districts = load_districts()
            if lat is not None:
                name = district_of(lon, lat, districts)
                if lvl != "дом":
                    name += " (определено по центру улицы/СНТ)"
            else:
                name = "адрес не определён"
            outside.append((a["raw"], name))

    # дома, которые геокодер не нашёл вовсе: если все найденные дома
    # этой же улицы легли в одну сторону границы — наследуем её
    for a in pending:
        street = a["street"]
        sides = decided_by_street.get(street, set())
        if street_decision[street] is None and sides == {"inside"}:
            inside.append(a["raw"])
        elif street_decision[street] is None and sides == {"outside"}:
            outside.append((a["raw"],
                            "адрес не определён, проверить вручную — дом не найден геокодером"))
        else:
            outside.append((a["raw"],
                            "адрес не определён, проверить вручную — дом не найден геокодером"))

    # -------------------------------------------------- ручные уточнения
    # Спорные адреса, проверенные вручную по независимым источникам
    # (нумерация Московского шоссе идёт двумя независимыми рядами:
    # городская часть до КАД и часть в пос. Шушары Пушкинского района;
    # геокодер не находит эти дома и «центр улицы» ненадёжен).
    MANUAL = {
        # между домами 19 и 22, находящимися в районе -> внутри
        "САНКТ-ПЕТЕРБУРГ, МОСКОВСКОЕ ШОССЕ, 20, корп. 5": ("в район", ""),
        # Шушары: дом не найден геокодером, номер относится к шушарскому
        # номерному ряду (115–165) по данным справочников
        "САНКТ-ПЕТЕРБУРГ, МОСКОВСКОЕ ШОССЕ, 128": (
            "вне района", "Пушкинский район (Шушары; дом не найден геокодером)"),
        "САНКТ-ПЕТЕРБУРГ, МОСКОВСКОЕ ШОССЕ, 130": (
            "вне района", "Пушкинский район (Шушары; дом не найден геокодером)"),
        "САНКТ-ПЕТЕРБУРГ, МОСКОВСКОЕ ШОССЕ, 163, корп. 2": (
            "вне района", "Пушкинский район (Шушары; дом не найден геокодером)"),
    }
    inside_set = set(inside)
    outside_map = dict(outside)
    for raw, (side, label) in MANUAL.items():
        if side == "в район" and raw in outside_map:
            del outside_map[raw]
            if raw not in inside_set:
                inside.append(raw)
                inside_set.add(raw)
        elif side == "вне района" and raw not in outside_map:
            if raw in inside_set:
                inside_set.discard(raw)
                inside[:] = [x for x in inside if x != raw]
            outside_map[raw] = label
    outside = [(raw, where) for raw, where in outside if raw in outside_map]
    outside += [(raw, lbl) for raw, (side, lbl) in MANUAL.items()
                if side == "вне района" and raw not in {r for r, _ in outside}]

    # ---------------------------------------------------------- запись файлов
    with open(OUT_INVALID, "w", encoding="utf-8") as f:
        for raw, reason in invalid:
            f.write(f"{raw} | {reason}\n")

    with open(OUT_OUTSIDE, "w", encoding="utf-8") as f:
        for raw, where in outside:
            f.write(f"{raw} | {where}\n")

    with open(OUT_INSIDE, "w", encoding="utf-8") as f:
        for raw in inside:
            f.write(raw + "\n")

    # ---------------------------------------------------------------- статистика
    total = len(lines)
    n_bad, n_out, n_in = len(invalid), len(outside), len(inside)
    n_checked = n_in + n_out
    print("\n" + "=" * 64)
    print("ИТОГОВАЯ СТАТИСТИКА")
    print("=" * 64)
    print(f"Всего адресов в файле:              {total}")
    print(f"Некорректные (на ручную проверку):  {n_bad} "
          f"({n_bad / total:.1%})")
    print(f"Проверено геокодером:               {n_checked}")
    print(f"В Московском районе:                {n_in} "
          f"({n_in / total:.1%} от общего числа)")
    print(f"Выбросы (вне района / не найдены):  {n_out} "
          f"({n_out / total:.1%} от общего числа)")
    if n_checked:
        print(f"Доля выбросов среди проверенных:    {n_out / n_checked:.1%}")
    print("-" * 64)
    print(f"Файлы: {OUT_INVALID}, {OUT_OUTSIDE}, {OUT_INSIDE}")


if __name__ == "__main__":
    main()
