import csv
import json
import random
import sys
from pathlib import Path

from PIL import Image, ImageFile

ImageFile.LOAD_TRUNCATED_IMAGES = True  # yarim kaydedilmis birkac tam-sayfa PNG: okunabilen kismi kullanilir

ROOT = Path(__file__).resolve().parent
VER = ROOT / "verification"
DOG = ROOT / "dogrulama"


def rd(p):
    return list(csv.DictReader(open(p, encoding="utf-8-sig"), delimiter=";"))


def save(src, dst, width, max_h=None):
    try:
        im = Image.open(src).convert("RGB")
    except Exception as e:
        print(f"  ! {src.name} okunamadi: {e}")
        return []
    if im.width > width:
        im = im.resize((width, round(im.height * width / im.width)), Image.LANCZOS)
    tiles = [im] if not max_h else [im.crop((0, y, im.width, min(im.height, y + max_h)))
                                    for y in range(0, im.height, max_h)][:3]
    out = []
    for i, t in enumerate(tiles, 1):
        name = dst.with_name(dst.stem + (f"_{i}" if max_h else "") + ".jpg")
        t.save(name, "JPEG", quality=80)
        out.append(name.name)
    return out


def main():
    mode = sys.argv[1]
    key = {(r["model"], r["url"]): r for r in rd(VER / "anahtar.csv")}
    rules = [r for r in rd(DOG / "kural_dogrulama.csv") if r["kural_karar"] in ("DOGRU", "BELIRSIZ")]
    for r in rules:
        r["kid"] = key[(r["model"], r["url"])]["kanit_id"]
    rng = random.Random(20261126)
    bel = [r for r in rules if r["kural_karar"] == "BELIRSIZ"]
    dog = [r for r in rules if r["kural_karar"] == "DOGRU"]
    if mode == "yeni":
        out = DOG / sys.argv[2]
        models = sys.argv[3].split(",")
        per = int(sys.argv[4])
        sel = [r for r in bel if r["model"] in models]
        for m in models:
            pool = [r for r in dog if r["model"] == m]
            sel += rng.sample(pool, min(per, len(pool)))
    elif mode == "pilot":
        n = int(sys.argv[2])
        sel = rng.sample(bel, n // 2) + rng.sample(dog, n - n // 2)
        out = DOG / "hakem_pilot"
    else:
        pilot = {json.loads(l)["kanit_id"] for l in open(DOG / "hakem_pilot" / "kartlar.jsonl", encoding="utf-8")} \
            if (DOG / "hakem_pilot" / "kartlar.jsonl").exists() else set()
        sel = bel + rng.sample(dog, min(len(dog), 100))
        sel = [r for r in sel if r["kid"] not in pilot]
        out = DOG / "hakem_tam"
    rng.shuffle(sel)
    out.mkdir(parents=True, exist_ok=True)
    with open(out / "kartlar.jsonl", "w", encoding="utf-8") as fh:
        for r in sel:
            k, kid = key[(r["model"], r["url"])], r["kid"]
            img = VER / "gorseller"
            files = []
            if k["gorsel_ekran"]:
                files += save(img / k["gorsel_ekran"], out / f"{kid}_ekran.jpg", 1400)
            if k["gorsel_ajan"]:
                files += save(img / k["gorsel_ajan"], out / f"{kid}_ajan.jpg", 1400)
            if k["gorsel_tam"]:
                files += save(img / k["gorsel_tam"], out / f"{kid}_tam.jpg", 1000, max_h=1600)
            card = {"kanit_id": kid, "giris": k["check_in"], "cikis": k["check_out"], "yetiskin": k["yetiskin"],
                    "oda_sayisi": k["oda_sayisi"],
                    "ajan_iddiasi": "Musait oda ve fiyat bulundu" if k["outcome"] == "available"
                    else "Arama yapildi, tarihler icin musaitlik yok",
                    "iddia_edilen_oda": k["iddia_oda"], "iddia_edilen_fiyat": k["iddia_fiyat"],
                    "son_adres": k["son_adres"], "gorseller": files}
            fh.write(json.dumps(card, ensure_ascii=False) + "\n")
    # gizli eslesme: hakem degil, analiz icin
    with open(out / "secim_gizli.csv", "w", encoding="utf-8-sig", newline="") as fh:
        w = csv.writer(fh, delimiter=";")
        w.writerow(["kanit_id", "model", "url", "kural_karar", "gerekce"])
        for r in sel:
            w.writerow([r["kid"], r["model"], r["url"], r["kural_karar"], r.get("gerekce", "")])
    print(f"{len(sel)} kayit -> {out} (BELIRSIZ {sum(r['kural_karar']=='BELIRSIZ' for r in sel)}, "
          f"DOGRU {sum(r['kural_karar']=='DOGRU' for r in sel)})")


if __name__ == "__main__":
    main()
