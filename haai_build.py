import argparse
import csv
import itertools
import json
from pathlib import Path

import numpy as np
import pandas as pd
import scipy.stats as st

MODEL_FAIL = {"ERR_LLM_CALL", "ERR_LLM_JSON", "ERR_TIMEOUT"}
NO_ACCESS = {"ERR_NAVIGATION", "ERR_WAF_CHALLENGE"}
MAX_STEPS = 15
out = []


def pr(*a):
    out.append(" ".join(str(x) for x in a))


def load(root):
    ver = {}
    p = root / "dogrulama" / "nihai_dogrulama.csv"
    for r in csv.DictReader(open(p, encoding="utf-8-sig"), delimiter=";"):
        ver[(r["model"], r["url"])] = r["nihai_karar"]
    sites = [l.strip() for l in (root / "multimodel_sites.txt").read_text(encoding="utf-8-sig").splitlines() if l.strip()]
    sid = {u: f"S{i:03d}" for i, u in enumerate(sites, 1)}
    rows, unverified = [], 0
    for rp in sorted((root / "benchmark_multimodel").glob("*/*/result.json")):
        rec = json.loads(rp.read_bytes().decode("utf-8", errors="replace"))
        if not rec.get("complete"):
            continue
        s, url, m = rec.get("status", ""), rec["url"], rec["model"]
        s_raw = s
        if s == "ERR_LLM_JSON" and (rec.get("steps") or 0) >= MAX_STEPS:
            s = "ERR_MAX_STEPS"
        if s in MODEL_FAIL:
            E = G = V = np.nan
        else:
            E = 0 if s in NO_ACCESS else 1
            claim = s == "SUCCESS"
            v = ver.get((m, url))
            if claim and v is None:
                unverified += 1
            G = int(claim and v == "DOGRU")
            V = (1 - (rec.get("steps") or MAX_STEPS) / MAX_STEPS) if G else 0.0
        rows.append({"site_id": sid.get(url, ""), "url": url, "model": m, "status": s, "status_ham": s_raw, "E": E, "G": G, "V": V,
                     "G_iddia": int(s == "SUCCESS"), "steps": rec.get("steps"), "tokens": rec.get("total_tokens")})
    d = pd.DataFrame(rows)
    d["haai_m"] = 100 * d[["E", "G", "V"]].mean(axis=1, skipna=False)
    d["haai_m_iddia"] = np.where(d.haai_m.isna(), np.nan, 100 * (d.E + d.G_iddia +
                                 np.where(d.G_iddia == 1, 1 - d.steps.fillna(MAX_STEPS) / MAX_STEPS, 0)) / 3)
    return d, unverified


def icc_a1(x):
    """ICC(2,1) mutlak uyum, tam satirlar (otel x model)."""
    n, k = x.shape
    gm = x.mean()
    ssr = k * ((x.mean(1) - gm) ** 2).sum()
    ssc = n * ((x.mean(0) - gm) ** 2).sum()
    sse = ((x - gm) ** 2).sum() - ssr - ssc
    msr, msc, mse = ssr / (n - 1), ssc / (k - 1), sse / ((n - 1) * (k - 1))
    return (msr - mse) / (msr + (k - 1) * mse + k * (msc - mse) / n)


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=str(Path(__file__).resolve().parent))
    root = Path(ap.parse_args(argv).root)
    d, unverified = load(root)
    models = sorted(d.model.unique())
    pr("== Kapsam ==")
    pr("Kosu: %d | model: %s | otel: %d" % (len(d), models, d.site_id.nunique()))
    pr("Model altyapi hatasi (eksik): %d | dogrulanmamis basari iddiasi: %d" % (d.haai_m.isna().sum(), unverified))
    pr("ERR_LLM_JSON -> ERR_MAX_STEPS duzeltmesi (adim siniri dolmus): %d kosu %s" % (
        int((d.status_ham != d.status).sum()), d[d.status_ham != d.status].groupby("model").size().to_dict()))
    pr("Basari iddiasi %d -> dogrulanmis %d (%.1f%%)" % (d.G_iddia.sum(), d.G.sum(), 100 * d.G.sum() / d.G_iddia.sum()))

    W = d.pivot_table(index="site_id", columns="model", values="haai_m")
    h = pd.DataFrame({"HAAI": W.mean(axis=1), "n_model": W.notna().sum(axis=1)})
    comp = d.groupby("site_id")[["E", "G", "V"]].mean()
    h = h.join(comp).join(d.groupby("site_id").url.first())
    h["HAAI_iddia"] = d.pivot_table(index="site_id", columns="model", values="haai_m_iddia").mean(axis=1)

    pr("\n== Model duzeyi ozet (ortalama, eksikler haric) ==")
    g = d.groupby("model")
    pr(pd.DataFrame({"n": g.haai_m.count(), "E": g.E.mean(), "G": g.G.mean(), "V": g.V.mean(),
                     "HAAI_m": g.haai_m.mean(), "HAAI_m_medyan": g.haai_m.median()}).round(3).to_string())
    pr("\n== Nihai HAAI dagilimi ==")
    pr(h.HAAI.describe().round(2).to_string())
    pr("Model sayisi dagilimi: %s" % h.n_model.value_counts().sort_index().to_dict())
    bins, lab = [-0.1, 25, 50, 75, 100.1], ["dusuk 0-25", "sinirli 25-50", "orta 50-75", "yuksek 75-100"]
    pr("Duzeyler: %s" % pd.cut(h.HAAI, bins, labels=lab).value_counts().reindex(lab).to_dict())

    pr("\n== Guvenirlik ve model bagimsizligi ==")
    full = W.dropna()
    pr("Modeller arasi ICC(2,1) (tek model, mutlak uyum; %d tam otel): %.3f" % (len(full), icc_a1(full.values)))
    k = full.shape[1]
    icc1 = icc_a1(full.values)
    icck = k * icc1 / (1 + (k - 1) * icc1)
    pr("Panel ortalamasinin guvenirligi ICC(2,%d): %.3f" % (k, icck))
    for target in (0.80, 0.90, 0.95):
        need = target * (1 - icc1) / (icc1 * (1 - target))
        pr("  %.2f guvenirlik icin gereken model sayisi (Spearman-Brown): %.1f" % (target, need))
    for m in models:
        o = W.drop(columns=m).mean(axis=1)
        pr("  %s cikarilinca siralama: Spearman rho=%.3f" % (m, st.spearmanr(h.HAAI, o, nan_policy="omit")[0]))
    pr("Ikili model Spearman korelasyonlari (otel duzeyi):")
    for a, b in itertools.combinations(models, 2):
        x = W[[a, b]].dropna()
        pr("  %s ~ %s: %.3f (n=%d)" % (a, b, st.spearmanr(x[a], x[b])[0], len(x)))

    pr("\n== Dogrulamanin etkisi ==")
    pr("HAAI (dogrulanmis) ort %.2f vs iddiaya dayali ort %.2f; Spearman rho=%.3f; skoru degisen otel: %d" % (
        h.HAAI.mean(), h.HAAI_iddia.mean(), st.spearmanr(h.HAAI, h.HAAI_iddia)[0], int((h.HAAI - h.HAAI_iddia).abs().gt(0.01).sum())))

    P = root / "paper"
    P.mkdir(exist_ok=True)
    d.to_csv(P / "haai_model.csv", index=False, encoding="utf-8-sig")
    h.reset_index().to_csv(P / "haai.csv", index=False, encoding="utf-8-sig")
    (P / "haai_rapor.txt").write_text("\n".join(out) + "\n", encoding="utf-8")
    print("\n".join(out))


if __name__ == "__main__":
    main()
