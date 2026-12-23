# -*- coding: utf-8 -*-
"""
geocode_houses.py — геокодирует ВСЕ дома из объединённой таблички
(МОСКОВСКИЙ.csv минус адреса вне района и некорректные).

Использует ту же логику, что и check_addresses.py (Nominatim + проверка
номера дома + защита от улиц-одноимёнников + кэш запросов), поэтому повторный
запуск почти не делает новых запросов.

Результат: houses_coords.csv
  street, house  — нормализованные улица и дом (ключ для объединения),
  lat, lon       — координаты,
  lvl            — точность: "дом" (найден конкретный дом),
                   "улица"/"СНТ" (приблизительно, центр улицы), "нет" (не найден).

Запуск:  python3 geocode_houses.py
"""
import csv
import importlib.util
import os
import sys
import time

import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))

# --- подключаем модуль геокодирования из прошлой задачи -------------------
spec = importlib.util.spec_from_file_location(
    "ca", os.path.join(HERE, "check_addresses.py"))
ca = importlib.util.module_from_spec(spec)
sys.argv = ["geocode_houses"]
spec.loader.exec_module(ca)
ca._load_cache()          # подхватываем кэш запросов Nominatim


# --- та же нормализация адресов, что в ноутбуке ---------------------------
def clean_street(s):
    s = str(s).lower()
    for w in ["пр-кт.", "проспект", "пр.", "ул.", "улица", "пер.", "переулок",
              "наб.", "набережная", "пл.", "площадь", "б-р.", "бульвар",
              "ш.", "шоссе", "проезд", "аллея", "линия", "тупик", "дорога"]:
        s = s.replace(w, " ")
    return " ".join(s.split())


def clean_num(s):
    return str(s).strip().lower().replace(" ", "")


def main():
    houses = pd.read_csv(os.path.join(HERE, "uploads", "МОСКОВСКИЙ.csv"),
                         encoding="utf-8-sig",
                         dtype={"regaddresshouse": str,
                                "regaddressbuilding": str})

    # исключаем адреса вне района и некорректные (результат прошлой задачи)
    bad = set()
    for fname in ("addresses_outside_moskovsky.txt", "addresses_invalid.txt"):
        path = os.path.join(HERE, fname)
        if not os.path.exists(path):
            continue
        for line in open(path, encoding="utf-8"):
            parts = [p.strip() for p in line.split("|")[0].split(",")]
            if len(parts) < 3:
                continue
            bld = clean_num(parts[3].replace("корп.", "")) if len(parts) > 3 else ""
            bad.add(clean_street(parts[1]) + "|" + clean_num(parts[2]) + "|" + bld)

    houses["street"] = houses["regaddressstreet"].apply(clean_street)
    houses["house"] = houses["regaddresshouse"].apply(clean_num)
    houses["bld"] = houses["regaddressbuilding"].fillna("").apply(clean_num)
    key3 = houses["street"] + "|" + houses["house"] + "|" + houses["bld"]
    clean_houses = houses[~key3.isin(bad)]
    print(f"строк в таблице: {len(houses)}, после исключения: {len(clean_houses)}")

    # уникальные дома (корпуса объединяем): ключ -> исходные улица/дом для геокодера
    pairs = {}
    for _, r in clean_houses.iterrows():
        k = (r["street"], r["house"])
        if k not in pairs:
            pairs[k] = (r["regaddressstreet"],
                        ca.normalize_house(str(r["regaddresshouse"])))
    print(f"уникальных домов для геокодирования: {len(pairs)}")

    out_path = os.path.join(HERE, "houses_coords.csv")
    done = set()
    if os.path.exists(out_path):
        with open(out_path, encoding="utf-8") as f:
            for row in csv.DictReader(f):
                done.add((row["street"], row["house"]))
        print(f"уже геокодировано ранее: {len(done)} (продолжаю)")

    new_file = not os.path.exists(out_path)
    t0 = time.time()
    n_new = 0
    with open(out_path, "a", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        if new_file:
            w.writerow(["street", "house", "lat", "lon", "lvl",
                        "street_raw", "house_raw"])
        for i, ((st, ho), (st_raw, ho_norm)) in enumerate(sorted(pairs.items()), 1):
            if (st, ho) in done:
                continue
            try:
                lat, lon, lvl = ca.locate_house(st_raw, ho_norm)
            except Exception as e:                      # сеть и т.п.
                print(f"  !! {st_raw} {ho_norm}: {e}", file=sys.stderr)
                lat, lon, lvl = "", "", "нет"
            w.writerow([st, ho,
                        f"{lat:.7f}" if lat is not None and lat != "" else "",
                        f"{lon:.7f}" if lon is not None and lon != "" else "",
                        lvl, st_raw, ho_norm])
            f.flush()
            n_new += 1
            if n_new % 25 == 0:
                sp = n_new / max(time.time() - t0, 1)
                left = (len(pairs) - len(done) - n_new) / max(sp, 1e-9)
                print(f"  {n_new} новых ({i}/{len(pairs)} всего), "
                      f"~{left / 60:.0f} мин осталось", flush=True)

    print(f"ГОТОВО: {out_path}")
    coords = pd.read_csv(out_path, encoding="utf-8")
    print("точность:", coords["lvl"].value_counts().to_dict())


if __name__ == "__main__":
    main()
