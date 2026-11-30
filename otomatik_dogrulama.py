import csv
import json
import re
import sys
import unicodedata
from datetime import date
from pathlib import Path

from bs4 import BeautifulSoup

from sonuc_okuma import effective_result

ROOT = Path(__file__).resolve().parent
SRC = ROOT / "benchmark_multimodel"
OUT = ROOT / "dogrulama"

MONTHS = {  # ay no -> farkli dillerde uzun/kisa adlar (kucuk harf, aksansiz)
    1: "january jan ocak oca januar janvier janv gennaio gen enero ene janeiro",
    2: "february feb subat sub februar fevrier fevr febbraio febrero fevereiro fev",
    3: "march mar mart marz mars marzo marco",
    4: "april apr nisan nis avril avr aprile abril abr",
    5: "may mayis mai maggio mayo maio",
    6: "june jun haziran haz juni juin giugno junio junho",
    7: "july jul temmuz tem juli juillet juil luglio lug julio julho",
    8: "august aug agustos agu aout agosto ago",
    9: "september sep sept eylul eyl septembre settembre set septiembre setembro",
    10: "october oct ekim eki oktober okt octobre ottobre ott octubre outubro out",
    11: "november nov kasim kas novembre noviembre novembro",
    12: "december dec aralik ara dezember dez decembre dicembre dic diciembre dezembro",
}
BLOCK = re.compile(r"are you a robot|verify you are (a )?human|access denied|request blocked|"
                   r"attention required|unusual traffic|pardon our interruption|checking your browser|"
                   r"just a moment|press (and|&) hold|erisim engellendi|insan oldugunuzu", re.I)
NO_AVAIL = re.compile(r"no (rooms?|availability|accommodation)|not available|unavailable|sold out|fully booked|"
                      r"no results|there are no|nicht verfugbar|keine (zimmer|verfugbar)|ausgebucht|\bcomplet\b|"
                      r"aucune disponibilit|non disponibil|nessuna disponibilit|esaurit|no hay disponibilidad|"
                      r"agotad|sem disponibilidade|musait (oda )?(yok|degil)|\bdolu\b|tukendi", re.I)


def norm(s):
    s = unicodedata.normalize("NFKD", s or "")
    s = "".join(c for c in s if not unicodedata.combining(c)).lower()
    return re.sub(r"\s+", " ", s.replace("ı", "i"))


def page_text(html):
    soup = BeautifulSoup(html, "html.parser")
    for t in soup(["script", "style", "noscript", "svg"]):
        t.decompose()
    vals = " ".join(i.get("value", "") for i in soup.find_all("input"))  # tarih alanlari cogu zaman input degeri
    return norm(soup.get_text(" ") + " " + vals)


def date_patterns(d: date):
    y, m, dd = d.year, d.month, d.day
    num = {f"{y}-{m:02d}-{dd:02d}", f"{y}{m:02d}{dd:02d}", f"{dd:02d}/{m:02d}/{y}", f"{m:02d}/{dd:02d}/{y}",
           f"{dd:02d}.{m:02d}.{y}", f"{dd}.{m}.{y}", f"{dd:02d}-{m:02d}-{y}", f"{m}/{dd}/{y}", f"{dd}/{m}/{y}",
           f"{y}/{m:02d}/{dd:02d}", f"{dd:02d}%2f{m:02d}%2f{y}", f"{m:02d}%2f{dd:02d}%2f{y}"}
    names = MONTHS[m].split()
    alt = "|".join(names)
    word = [rf"\b0?{dd}(?:st|nd|rd|th)?\.? ?(?:de )?(?:{alt})\b", rf"\b(?:{alt})\.? ?0?{dd}\b(?!\d)"]
    return num, [re.compile(p) for p in word]


def has_date(d: date, text: str, urls: str):
    num, word = date_patterns(d)
    if any(n in urls for n in num) or any(n in text for n in num):
        return "adres_ya_da_sayisal"
    if any(p.search(text) for p in word):
        return "ay_adi"
    return ""


def price_numbers(q):
    """'€468.60 (2 nights, member rate; public rate €493.26)' -> ilk tutarin farkli yazimlari."""
    m = re.search(r"\d[\d.,\s]*\d|\d", q or "")
    if not m:
        return set()
    raw = re.sub(r"\s", "", m.group(0))
    digits = re.sub(r"[.,]", "", raw)
    out = {raw, raw.translate(str.maketrans(".,", ",."))}
    if re.search(r"[.,]\d{2}$", raw):  # ondalikli: tam kisim da kabul
        integer = re.sub(r"[.,]", "", raw[:-3])
        out |= {integer, f"{int(integer):,}", f"{int(integer):,}".replace(",", "."), digits}
    else:
        out |= {digits}
        if digits.isdigit():
            out |= {f"{int(digits):,}", f"{int(digits):,}".replace(",", ".")}
    return {o for o in out if len(re.sub(r"\D", "", o)) >= 2}


def room_match(room, text):
    """Ajanin yazdigi oda adinin asil kismi (parantez, 'also', ';' oncesi) sayfada mi?
    Tam eslesme ya da anlamli kelimelerin en az %60'i."""
    core = re.split(r"\(|;| also |, also| - |\|", norm(room))[0].strip(" ,.-")
    if not core:
        return False
    if core in text:
        return True
    toks = [w for w in re.findall(r"[a-z0-9]+", core) if len(w) > 2 and w not in {"room", "rooms", "the", "with", "and"}]
    return bool(toks) and sum(w in text for w in toks) / len(toks) >= 0.6


def check(run_dir: Path):
    rec = json.loads(run_dir.joinpath("result.json").read_bytes().decode("utf-8", errors="replace"))
    (res, kurtarildi), task = effective_result(rec), rec.get("task") or {}
    row = {"model": rec.get("model"), "url": rec.get("url"), "run_dir": str(run_dir.relative_to(ROOT)),
           "status": rec.get("status"), "outcome": res.get("outcome", ""), "steps": rec.get("steps"),
           "sonuc_kurtarildi": int(kurtarildi)}
    if rec.get("status") != "SUCCESS":
        row["kural_karar"] = "IDDIA_YOK"
        return row
    steps = sorted(run_dir.glob("step_*.html"))
    if not steps:
        row.update(kural_karar="BELIRSIZ", gerekce="son adim HTML'i yok")
        return row
    html = steps[-1].read_bytes().decode("utf-8", errors="replace")
    urls = norm(" ".join(re.findall(r"<!-- FRAME \d+ (\S+) -->", html)) + " " + (rec.get("final_url") or ""))
    text = page_text(html)
    ci, co = date.fromisoformat(task["check_in"]), date.fromisoformat(task["check_out"])
    d_in, d_out = has_date(ci, text, urls), has_date(co, text, urls)
    # adreste giris tarihi + gece sayisi (nights=2) da cikis kaniti sayilir
    if d_in and not d_out and re.search(r"nights?=2|los=2|night=2|lengthofstay=2", urls):
        d_out = "gece_sayisi"
    room_ok = room_match(res.get("room", ""), text)
    prices = price_numbers(res.get("price_quote", ""))
    price_ok = any(p in text for p in prices)
    blocked = bool(BLOCK.search(text)) and len(text) < 5000  # engel sayfalari kisadir
    noavail = bool(NO_AVAIL.search(text))
    date_ok = bool(d_in and d_out)
    row.update(tarih_giris=d_in, tarih_cikis=d_out, oda_sayfada=int(room_ok), fiyat_sayfada=int(price_ok),
               engel=int(blocked), musaitlik_yok_ifadesi=int(noavail), metin_uzunlugu=len(text))
    if blocked:
        row.update(kural_karar="YANLIS", gerekce="engel sayfasi")
    elif row["outcome"] == "available":
        if not room_ok and not price_ok:
            row.update(kural_karar="YANLIS", gerekce="bildirilen oda ve fiyat sayfada yok")
        elif room_ok and price_ok and date_ok:
            row.update(kural_karar="DOGRU", gerekce="tarih + oda + fiyat")
        else:
            miss = [n for n, ok in (("tarih", date_ok), ("oda", room_ok), ("fiyat", price_ok)) if not ok]
            row.update(kural_karar="BELIRSIZ", gerekce="eksik: " + ", ".join(miss))
    else:  # unavailable
        if noavail and date_ok:
            row.update(kural_karar="DOGRU", gerekce="tarih + musaitlik yok ifadesi")
        else:
            miss = [n for n, ok in (("tarih", date_ok), ("musaitlik-yok ifadesi", noavail)) if not ok]
            row.update(kural_karar="BELIRSIZ", gerekce="eksik: " + ", ".join(miss))
    return row


COLS = ["model", "url", "run_dir", "status", "outcome", "steps", "sonuc_kurtarildi", "kural_karar", "gerekce", "tarih_giris", "tarih_cikis",
        "oda_sayfada", "fiyat_sayfada", "engel", "musaitlik_yok_ifadesi", "metin_uzunlugu"]


def main():
    OUT.mkdir(exist_ok=True)
    rows = [check(rp.parent) for rp in sorted(SRC.glob("*/*/result.json"))]
    with open(OUT / "kural_dogrulama.csv", "w", encoding="utf-8-sig", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=COLS, delimiter=";", extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    from collections import Counter
    print("Kosu:", len(rows))
    print(Counter((r["outcome"], r["kural_karar"]) for r in rows if r["kural_karar"] != "IDDIA_YOK"))
    print(Counter(r.get("gerekce", "") for r in rows if r["kural_karar"] == "BELIRSIZ").most_common(8))
    return 0


if __name__ == "__main__":
    sys.exit(main())
