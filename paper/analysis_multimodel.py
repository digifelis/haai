import argparse
import itertools
import json
import warnings
from collections import Counter
from pathlib import Path
from urllib.parse import urlparse

import numpy as np
import pandas as pd
import scipy.stats as st
import statsmodels.api as sm
import statsmodels.formula.api as smf
from statsmodels.genmod.bayes_mixed_glm import BinomialBayesMixedGLM
from statsmodels.stats.contingency_tables import cochrans_q, mcnemar
from statsmodels.stats.multitest import multipletests
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

warnings.filterwarnings("ignore")
DEFAULT_ROOT = Path(__file__).resolve().parent.parent
HEADERS = ["1. Kapsam", "2. Erisim asamasi (model x site)", "3. Gorev basarisi (model)",
           "4. H4: HAI x model (GEE, denetlenen kosular)", "5. Site zorlugu tutarliligi (rastgele kesisim)",
           "6. HAI olcum kararliligi (ayni site, farkli model kosulari)", "7. Hesaplama maliyeti (model)",
           "8. Insan dogrulamasi (sahte basari)", "9. Sifir-atamali HAI duyarliligi (H4)",
           "10. H1 yeniden sinama (alan adi kumelenmis, site turu denetimli)"]
out = []


def pr(*a):
    out.append(" ".join(str(x) for x in a))


def H(t):
    pr("\n" + "=" * 8, t, "=" * 8)


def wilson(k, n):
    lo, hi = sm.stats.proportion_confint(k, n, method="wilson")
    return "%d/%d = %.1f%% [%.1f, %.1f]" % (k, n, 100 * k / n, 100 * lo, 100 * hi)


def iqr(s):
    return "%.0f (IQR %.0f-%.0f)" % (s.median(), s.quantile(.25), s.quantile(.75))


# ---- Veri ----
def dim_points(dim):
    """build_final_report.dim_points ile ayni (kopya: o dosya ice aktarilinca calisiyor)."""
    if not isinstance(dim, dict):
        return None
    det = dim.get("details") or {}
    if not isinstance(det, dict):  # C: "No inputs found"
        return dim.get("score", 0)
    if "depth_pts" in det:
        return det.get("depth_pts", 0) + det.get("schema_pts", 0) + det.get("proto_pts", 0)
    if "noise_pts" in det:
        return det.get("noise_pts", 0) + det.get("policy_pts", 0)
    if "binding_pts" in det:
        return det.get("binding_pts", 0) + det.get("interface_pts", 0)
    if "burden_pts" in det:
        return det.get("burden_pts", 0) + det.get("waf_pts", 0)
    return dim.get("score", 0)


def run_row(d, site_ids, segments):
    status = d.get("status", "")
    res, task = d.get("result") or {}, d.get("task") or {}
    dims = (d.get("hai_metrics") or {}).get("dimensions", {}) or {}
    det = lambda k: (dims.get(k) or {}).get("details") if isinstance(dims.get(k), dict) else None
    a, b, c, dd = det("A_Structural"), det("B_Contextual"), det("C_Executable"), det("D_Network")
    audited = isinstance(a, dict) and status != "ERR_WAF_CHALLENGE"
    pts = {k[0]: (round(dim_points(dims.get(k)), 2) if audited else None)
           for k in ("A_Structural", "B_Contextual", "C_Executable", "D_Network")}
    facts = words = binds = inputs = None
    if audited:
        facts, words = map(int, b["fact_density"].split("/"))
        binds, inputs = map(int, c["aria_bindings"].split("/")) if isinstance(c, dict) else (0, 0)
    url = d.get("url", "")
    host = urlparse(url).netloc.replace("www.", "")
    stage = ("yuklenemedi" if status == "ERR_NAVIGATION" else "waf_engeli" if status == "ERR_WAF_CHALLENGE"
             else "denetlendi" if audited else "diger")
    g = lambda dct, k: dct.get(k) if audited and isinstance(dct, dict) else None
    return {
        "model": d.get("model", ""), "url": url, "site_id": site_ids.get(url, ""), "host": host,
        "segment": segments.get(host, "NA"), "status": status, "outcome": res.get("outcome", ""),
        "stage": stage, "audited": int(audited),
        "success": int(status == "SUCCESS"), "success_strict": int(res.get("outcome") == "available"),
        # models differ in finish vs stop for the same "no rooms for these dates" finding (pilot: Bawah, Eden Rock)
        "success_outcome": int(status in ("SUCCESS", "AGENT_STOPPED") and res.get("outcome") in ("available", "unavailable")),
        "steps": d.get("steps", 0), "latency_s": round((d.get("latency_ms") or 0) / 1000, 1),
        "tokens": d.get("total_tokens", 0) or 0,
        "hai": round(sum(pts.values()), 2) if audited else None, **pts,
        "dom_depth": g(a, "dom_depth"), "schema_pts": g(a, "schema_pts"), "proto_pts": g(a, "proto_pts"),
        "proto_probed": g(a, "proto_probed"), "schema_from_raw": g(a, "schema_from_raw"),
        "facts": facts, "words": words, "noise_pts": g(b, "noise_pts"), "policy_pts": g(b, "policy_pts"),
        "aria_bound": binds, "n_inputs": inputs,
        "interface_pts": (c.get("interface_pts") if isinstance(c, dict) else 0) if audited else None,
        "payload_ratio": g(dd, "payload_ratio"), "burden_pts": g(dd, "burden_pts"),
        "check_in": task.get("check_in"), "api_key_fp": d.get("api_key_fp", ""),
        "final_url": d.get("final_url", ""),
    }


def merge_verdicts(k1, k2, uzlasi):
    """kanit_id -> nihai KARAR. Iki kodlayici ayni -> o deger; farkli -> UZLASI_KARAR (bossa None);
    tek kodlayici girmisse None."""
    res = {}
    for kid in set(k1) | set(k2):
        a, b = (k1.get(kid) or "").strip().upper(), (k2.get(kid) or "").strip().upper()
        if not a or not b:
            res[kid] = None
        elif a == b:
            res[kid] = a
        else:
            res[kid] = (uzlasi.get(kid) or "").strip().upper() or None
    return res


def read_sheet(path):
    if not path.exists():
        return None
    return pd.read_csv(path, sep=";", encoding="utf-8-sig", dtype=str, keep_default_na=False)


def attach_verification(d, root):
    ver = root / "verification"
    key, s1, s2 = read_sheet(ver / "anahtar.csv"), read_sheet(ver / "kodlama_K1.csv"), read_sheet(ver / "kodlama_K2.csv")
    d["kanit_id"], d["verdict"], d["verified_success"] = None, None, np.nan
    if key is None or s1 is None or s2 is None:
        return False
    dis = read_sheet(ver / "anlasmazliklar.csv")
    uz = dict(zip(dis.kanit_id, dis.UZLASI_KARAR)) if dis is not None and "UZLASI_KARAR" in dis else {}
    verdict = merge_verdicts(dict(zip(s1.kanit_id, s1.KARAR)), dict(zip(s2.kanit_id, s2.KARAR)), uz)
    kid = {(m, u): k for m, u, k in zip(key.model, key.url, key.kanit_id)}
    d["kanit_id"] = [kid.get((m, u)) for m, u in zip(d.model, d.url)]
    d["verdict"] = d.kanit_id.map(lambda k: verdict.get(k) if k else None)
    # Basarisiz kosu 0 kalir (iddia edilen basari yok); SUCCESS yalnizca DOGRU/YANLIS kararla 1/0, digerleri eksik.
    d["verified_success"] = np.where(d.success == 0, 0.0,
                                     np.where(d.verdict == "DOGRU", 1.0, np.where(d.verdict == "YANLIS", 0.0, np.nan)))
    return True


def load(root):
    sf = root / "multimodel_sites.txt"
    lines = [u.strip() for u in sf.read_text(encoding="utf-8").splitlines() if u.strip()] if sf.exists() else []
    site_ids = {u: f"S{i:03d}" for i, u in enumerate(lines, 1)}
    segments = {}
    if (root / "paper" / "segment_coding.csv").exists():
        sc = pd.read_csv(root / "paper" / "segment_coding.csv", encoding="utf-8-sig")
        segments = dict(zip(sc.host, sc.segment))
    rows, partial = [], Counter()
    for rp in sorted((root / "benchmark_multimodel").glob("*/*/result.json")):
        try:
            d = json.loads(rp.read_text(encoding="utf-8"))
        except Exception:
            partial[rp.parent.parent.name] += 1
            continue
        if not d.get("complete"):
            partial[d.get("model") or rp.parent.parent.name] += 1
            continue
        rows.append(run_row(d, site_ids, segments))
    d = pd.DataFrame(rows)
    if not d.empty:
        d["gid"] = d.site_id.where(d.site_id != "", d.url)
        d["hai10"] = d.hai / 10
    return d, len(lines), partial


def complete_sites(d, col):
    """Tum modellerin tamamladigi siteler icin site x model tablosu."""
    w = d.pivot_table(index="gid", columns="model", values=col, aggfunc="first")
    return w.dropna()


# ---- Yardimci istatistikler ----
def fleiss_kappa(labels):
    """labels: satir = ozne (site), sutun = degerlendirici (model), deger = kategori."""
    lab = pd.DataFrame(labels)
    N, n = lab.shape
    counts = lab.apply(lambda r: r.value_counts(), axis=1).fillna(0).to_numpy(float)
    p = counts.sum(0) / (N * n)
    P = ((counts ** 2).sum(1) - n) / (n * (n - 1))
    pe = (p ** 2).sum()
    return np.nan if pe == 1 else (P.mean() - pe) / (1 - pe)


def icc21(x):
    """Shrout-Fleiss ICC(2,1): iki yonlu rastgele, tek olcum, mutlak uyum. x: n site x k model."""
    x = np.asarray(x, float)
    n, k = x.shape
    gm = x.mean()
    ssr, ssc = k * ((x.mean(1) - gm) ** 2).sum(), n * ((x.mean(0) - gm) ** 2).sum()
    sse = ((x - gm) ** 2).sum() - ssr - ssc
    msr, msc, mse = ssr / (n - 1), ssc / (k - 1), sse / ((n - 1) * (k - 1))
    den = msr + (k - 1) * mse + k * (msc - mse) / n
    return np.nan if den == 0 else (msr - mse) / den


def gee(data, formula, y="success"):
    data = data[[y, "hai10", "model", "gid"]]  # dim column "C" would shadow patsy's C()
    m = smf.gee(formula.replace("Y", y), groups="gid", data=data, family=sm.families.Binomial(),
                cov_struct=sm.cov_struct.Exchangeable())
    return m.fit()


def print_or(res, skip_intercept=True):
    ci = res.conf_int()
    for k in res.params.index:
        if skip_intercept and k == "Intercept":
            continue
        pr("   %s: b=%.3f OR=%.3f [%.3f, %.3f] p=%.4g" % (k, res.params[k], np.exp(res.params[k]),
                                                       np.exp(ci.loc[k, 0]), np.exp(ci.loc[k, 1]), res.pvalues[k]))


def h4_models(a, y, label):
    """Etkilesimli ve ortak egimli GEE; model basina egim {model: (b, lo, hi, p)} dondurur."""
    models = sorted(a.model.unique())
    if len(a) < 20 or len(models) < 2 or a[y].nunique() < 2:
        pr("ATLANDI (%s): yetersiz veri (n=%d, model=%d)" % (label, len(a), len(models)))
        return None
    pr("[%s] n=%d kosu, %d site, modeller=%s (referans=%s)" % (label, len(a), a.gid.nunique(), models, models[0]))
    r = gee(a, "Y ~ hai10 * C(model)", y)
    names = list(r.params.index)
    inter = [i for i, k in enumerate(names) if k.startswith("hai10:")]
    R = np.zeros((len(inter), len(names)))
    R[np.arange(len(inter)), inter] = 1
    w = r.wald_test(R, scalar=True)
    pr("  Etkilesim (tum hai10:model = 0) Wald chi2=%.2f df=%d p=%.4g" % (float(w.statistic), len(inter), float(w.pvalue)))
    print_or(r)
    # Egimler ayni modelden dogrusal kontrastla (hai10 + hai10:model); kume-saglam GEE kovaryansi korunur.
    slopes = {}
    for m in models:
        L = np.zeros(len(names))
        L[names.index("hai10")] = 1
        if f"hai10:C(model)[T.{m}]" in names:
            L[names.index(f"hai10:C(model)[T.{m}]")] = 1
        t = r.t_test(L)
        b, (lo, hi), p = float(np.squeeze(t.effect)), np.squeeze(t.conf_int()), float(np.squeeze(t.pvalue))
        slopes[m] = (b, lo, hi, p)
        pr("  egim %s: OR/10puan=%.3f [%.3f, %.3f] p=%.4g" % (m, np.exp(b), np.exp(lo), np.exp(hi), p))
    r2 = gee(a, "Y ~ hai10 + C(model)", y)
    pr("  Ortak egim + model sabit etkileri:")
    print_or(r2)
    return slopes


# ---- Bolumler ----
def s1_coverage(d, ctx):
    n_sites, partial = ctx["n_sites"], ctx["partial"]
    if d.empty:
        pr("VERI YOK: %s altinda tamamlanmis kosu (complete=True) bulunamadi." % (ctx["root"] / "benchmark_multimodel"))
        pr("Site listesi: %d adres | yarim/okunamayan kosu: %s" % (n_sites, dict(partial)))
        return
    models = sorted(d.model.unique())
    exp_sites = n_sites or d.url.nunique()
    pr("Modeller (veriden):", models)
    pr("Tamamlanan kosu: %d / beklenen %d (%d site x %d model) = %.1f%%" % (
        len(d), exp_sites * len(models), exp_sites, len(models), 100 * len(d) / (exp_sites * len(models))))
    pr("Model basina tamamlanan:", d.model.value_counts().sort_index().to_dict(), "| yarim/okunamayan:", dict(partial))
    pr("Tum modellerle tamamlanan site:", len(complete_sites(d, "success")))
    off = d[d.site_id == ""].url.unique()
    if len(off):
        pr("UYARI: site listesinde olmayan adres:", len(off))
    pr("Durum x model:\n" + pd.crosstab(d.status, d.model, margins=True).to_string())
    ci = d.dropna(subset=["check_in"]).groupby("model").check_in.agg(["min", "max"])
    pr("Giris tarihi araligi:\n" + ci.to_string())
    pr("api_key_fp x model:\n" + pd.crosstab(d.api_key_fp.replace("", "(bos)"), d.model).to_string())


def s2_access(d, ctx):
    pr(pd.crosstab(d.model, d.stage, margins=True).to_string())
    pr(pd.crosstab(d.model, d.stage, normalize="index").round(3).to_string())
    pr("Segment x asama (tum kosular):\n" + pd.crosstab(d.segment, d.stage).to_string())
    w = complete_sites(d, "stage")
    if len(w) < 2 or w.shape[1] < 2:
        pr("ATLANDI: tum modellerle tamamlanan site < 2")
        return
    waf = (w == "waf_engeli")
    pr("Tum modellerin tamamladigi site: %d" % len(w))
    pr("WAF konusunda tum modeller ayni: %d/%d = %.1f%% | en az bir modelde WAF: %d | hepsinde WAF: %d" % (
        (waf.all(axis=1) | ~waf.any(axis=1)).sum(), len(w), 100 * (waf.all(axis=1) | ~waf.any(axis=1)).mean(), waf.any(axis=1).sum(), waf.all(axis=1).sum()))
    pr("Asama (tum kategoriler) tum modellerde ayni: %d/%d" % ((w.nunique(axis=1) == 1).sum(), len(w)))
    pr("Fleiss kappa (erisim asamasi, kategoriler=%s): %.3f" % (sorted(pd.unique(w.values.ravel())), fleiss_kappa(w)))


def s3_success(d, ctx):
    for m, g in d.groupby("model"):
        a = g[g.audited == 1]
        pr("%s | tum hedefler: %s | denetlenen: %s | kati (available, denetlenen): %s" % (
            m, wilson(g.success.sum(), len(g)), wilson(a.success.sum(), len(a)) if len(a) else "n=0",
            wilson(a.success_strict.sum(), len(a)) if len(a) else "n=0"))
        pr("%s | sonuc temelli (finish/stop + available/unavailable, denetlenen): %s" % (
            m, wilson(a.success_outcome.sum(), len(a)) if len(a) else "n=0"))
    ctx["paired"] = paired_tests(complete_sites(d, "success"), "success")
    pr("Duyarlilik: eslestirilmis testler, sonuc temelli basari")
    paired_tests(complete_sites(d, "success_outcome"), "success_outcome")


def paired_tests(w, label):
    if len(w) < 2 or w.shape[1] < 2:
        pr("ATLANDI (%s): tum modellerle tamamlanan site < 2" % label)
        return None
    q = cochrans_q(w.to_numpy(int))
    pr("[%s] Cochran Q=%.2f df=%d p=%.4g (n=%d site, %d model)" % (label, q.statistic, q.df, q.pvalue, len(w), w.shape[1]))
    pairs, ps = [], []
    for x, y in itertools.combinations(w.columns, 2):
        a, b = w[x].astype(int), w[y].astype(int)
        t = [[((a == 1) & (b == 1)).sum(), ((a == 1) & (b == 0)).sum()], [((a == 0) & (b == 1)).sum(), ((a == 0) & (b == 0)).sum()]]
        pairs.append((x, y, t[0][1], t[1][0]))
        ps.append(mcnemar(t, exact=True).pvalue)
    holm = multipletests(ps, method="holm")[1]
    for (x, y, b, c), p, ph in zip(pairs, ps, holm):
        pr("   McNemar %s vs %s: yalniz-ilk=%d yalniz-ikinci=%d p=%.4g Holm p=%.4g" % (x, y, b, c, p, ph))
    return q.pvalue


def s4_h4(d, ctx):
    ctx["slopes"] = h4_models(d[d.audited == 1], "success", "H4 basari ~ hai10 * model")


def s5_icc(d, ctx):
    a = d[d.audited == 1]
    if a.gid.nunique() < 5 or a.model.nunique() < 2 or a.success.nunique() < 2:
        pr("ATLANDI: yetersiz veri")
        return
    pr("Denetlenen kosular: n=%d, %d site; model sabit etki, site rastgele kesisim" % (len(a), a.gid.nunique()))
    m = BinomialBayesMixedGLM.from_formula("success ~ C(model)", {"site": "0 + C(gid)"}, a[["success", "model", "gid"]])
    for fit in ("fit_vb", "fit_map"):
        try:
            r = getattr(m, fit)()
            v = float(np.exp(2 * r.vcp_mean[0]))  # vcp_mean = log SD
            pr("BinomialBayesMixedGLM.%s: site varyansi=%.3f | gizil olcek ICC=%.3f" % (fit, v, v / (v + np.pi ** 2 / 3)))
            return
        except Exception as e:
            pr("%s basarisiz: %r" % (fit, e))
    w = a.pivot_table(index="gid", columns="model", values="success").dropna()
    pr("YEDEK: gozlenen olcekte ICC(2,1) (0/1 basari, tum modellerde denetlenen %d site): %.3f" % (len(w), icc21(w)))


def s6_stability(d, ctx):
    a = d[d.audited == 1]
    w = a.pivot_table(index="gid", columns="model", values="hai")
    w = w[w.notna().sum(1) >= 2]
    if len(w) < 2:
        pr("ATLANDI: en az iki modelle denetlenen site < 2")
    else:
        rng = w.max(1) - w.min(1)
        pr("En az iki modelle denetlenen site: %d" % len(w))
        pr("Site ici HAI araligi: medyan %.2f, IQR %.2f-%.2f, maks %.2f | ozdes (aralik<0.01): %d/%d = %.1f%%" % (
            rng.median(), rng.quantile(.25), rng.quantile(.75), rng.max(), (rng < .01).sum(), len(rng), 100 * (rng < .01).mean()))
        full = w.dropna()
        if len(full) >= 3 and full.shape[1] >= 2:
            pr("ICC(2,1) mutlak uyum (tum modellerde denetlenen %d site): %.3f" % (len(full), icc21(full)))
            within = full.var(axis=1, ddof=1).mean()
            pr("Varyans ayristirma: site ici (model) ort. varyans=%.3f, toplam varyans=%.3f, site-ici pay=%.3f" % (
                within, full.values.var(ddof=1), within / full.values.var(ddof=1) if full.values.var() else np.nan))
        else:
            pr("ICC ATLANDI: tum modellerde denetlenen site < 3")
    if a.empty:
        return
    pr("JSON-LD (schema_pts==10) yayginligi, denetlenen kosular:",
       a.groupby("model").schema_pts.apply(lambda s: "%d/%d" % ((s == 10).sum(), len(s))).to_dict())
    site = a.groupby("gid").schema_pts.agg(lambda s: (s == 10).mean())
    pr("Site duzeyi: JSON-LD cogunluk kosuda var: %d/%d = %.1f%% | modeller arasi celisen site: %d" % (
        (site > .5).sum(), len(site), 100 * (site > .5).mean(), ((site > 0) & (site < 1)).sum()))
    if a.schema_from_raw.notna().any():
        pr("schema_from_raw:", a.schema_from_raw.value_counts(dropna=False).to_dict())


def s7_cost(d, ctx):
    for m, g in d.groupby("model"):
        s = g[g.success == 1]
        pr("%s | token %s | basari basina toplam token %s | basarili kosuda token %s | sure sn %s | adim %s" % (
            m, iqr(g.tokens), "%.0f" % (g.tokens.sum() / len(s)) if len(s) else "-", iqr(s.tokens) if len(s) else "-",
            iqr(g.latency_s), iqr(g.steps)))
    a = d[d.audited == 1]
    groups = [g for _, g in a.groupby("model")]
    if len(groups) < 2:
        pr("Kruskal-Wallis ATLANDI: denetlenen kosusu olan model < 2")
        return
    for v in ["tokens", "latency_s", "steps"]:
        k = st.kruskal(*[g[v] for g in groups])
        pr("Kruskal-Wallis %s ~ model (denetlenen): H=%.2f p=%.4g" % (v, k.statistic, k.pvalue))


def s8_verification(d, ctx):
    if not ctx["has_ver"]:
        pr("ATLANDI: verification/anahtar.csv, kodlama_K1.csv veya kodlama_K2.csv yok")
        return
    pr("Anahtarda eslesen kosu: %d/%d | nihai karari olan: %d" % (d.kanit_id.notna().sum(), len(d), d.verdict.notna().sum()))
    s = d[d.success == 1]
    for m, g in s.groupby("model"):
        dy = g[g.verdict.isin(["DOGRU", "YANLIS"])]
        pr("%s | SUCCESS=%d, kanitli=%d, karar DOGRU/YANLIS=%d, BELIRSIZ=%d | sahte basari: %s" % (
            m, len(g), g.kanit_id.notna().sum(), len(dy), (g.verdict == "BELIRSIZ").sum(),
            wilson((dy.verdict == "YANLIS").sum(), len(dy)) if len(dy) else "kodlanmamis"))
    pr("Duyarlilik: dogrulanmis basari (basarisiz=0, SUCCESS+DOGRU=1, SUCCESS+YANLIS=0, digerleri eksik)")
    v = d.dropna(subset=["verified_success"])
    paired_tests(complete_sites(v, "verified_success"), "dogrulanmis basari")
    h4_models(v[v.audited == 1], "verified_success", "H4 dogrulanmis basari ~ hai10 * model")


def s9_zero(d, ctx):
    z = d.copy()
    z["hai10"] = z.hai.fillna(0) / 10
    pr("Erisilemeyen siteler HAI=0 (dongusel: WAF/yuklenemedi hem HAI=0 hem basarisiz); tum tamamlanan kosular")
    h4_models(z, "success", "S HAI(0-atamali)")


def gee_host(a, formula, y="success"):
    """Ana analizle (Tablo 4) ayni kumeleme: alan adi (host). Boyut sutunlari A-D patsy C() ile cakismasin diye yeniden adlandirilir."""
    data = a.rename(columns={"A": "dA", "B": "dB", "C": "dC", "D": "dD"})
    return smf.gee(formula.replace("Y", y), groups="host", data=data, family=sm.families.Binomial(),
                   cov_struct=sm.cov_struct.Exchangeable()).fit()


def or_line(res, k, label):
    lo, hi = np.exp(res.conf_int().loc[k])
    pr("  %s: OR=%.3f [%.3f, %.3f] p=%.4g" % (label, np.exp(res.params[k]), lo, hi, res.pvalues[k]))


def s10_h1_rerun(d, ctx):
    a = d[d.audited == 1].dropna(subset=["hai10", "host", "segment"])
    if len(a) < 20 or a.success.nunique() < 2:
        pr("ATLANDI: yetersiz veri (n=%d)" % len(a))
        return
    pr("Denetlenen kosular n=%d, %d site, %d alan adi; GEE, alan adi kumelenmis (exchangeable)"
       % (len(a), a.gid.nunique(), a.host.nunique()))
    or_line(gee_host(a, "Y ~ hai10 + C(model)"), "hai10", "basari ~ hai10 + model")
    or_line(gee_host(a, "Y ~ hai10 + C(model) + C(segment)"), "hai10", "basari ~ hai10 + model + site turu")
    for y in ("success_outcome", "success_strict"):
        if a[y].nunique() == 2:
            or_line(gee_host(a, "Y ~ hai10 + C(model) + C(segment)", y), "hai10", "%s ~ hai10 + model + site turu" % y)
    for f in ("Y ~ hai10 * C(model)", "Y ~ hai10 * C(model) + C(segment)"):
        r = gee_host(a, f)
        names = list(r.params.index)
        inter = [i for i, k in enumerate(names) if k.startswith("hai10:")]
        R = np.zeros((len(inter), len(names)))
        R[np.arange(len(inter)), inter] = 1
        w = r.wald_test(R, scalar=True)
        pr("  Etkilesim (%s) Wald chi2=%.2f df=%d p=%.4g" % (f.replace("Y", "basari"), float(w.statistic), len(inter), float(w.pvalue)))
    r = gee_host(a, "Y ~ dA + dB + dC + dD + C(model) + C(segment)")
    for k, lab in zip(("dA", "dB", "dC", "dD"), ("A", "B", "C", "D")):
        or_line(r, k, "boyut %s (puan basina)" % lab)
    for seg, g in a.groupby("segment"):
        if g.host.nunique() >= 5 and g.success.nunique() == 2:
            or_line(gee_host(g, "Y ~ hai10 + C(model)"), "hai10", "site turu %s (n=%d)" % (seg, len(g)))
    for m in sorted(a.model.unique()):
        q = a[a.model == m].drop(columns=["A", "B", "C", "D"], errors="ignore")  # patsy C() ile cakisma
        for f, lab in (("success ~ hai10", "yalniz"), ("success ~ hai10 + C(segment)", "+ site turu")):
            r = smf.glm(f, q, family=sm.families.Binomial()).fit(cov_type="cluster",
                                                                   cov_kwds={"groups": pd.factorize(q.host)[0]})
            or_line(r, "hai10", "%s %s (n=%d, lojistik, alan adi kumelenmis)" % (m, lab, len(q)))


SECTIONS = [s1_coverage, s2_access, s3_success, s4_h4, s5_icc, s6_stability, s7_cost, s8_verification, s9_zero,
            s10_h1_rerun]


def figure(d, ctx, path):
    plt.rcParams.update({"font.size": 10, "axes.spines.top": False, "axes.spines.right": False})
    fig, ax = plt.subplots(1, 2, figsize=(10, 3.8))
    models = sorted(d.model.unique())
    ct = pd.crosstab(d.model, d.stage, normalize="index").reindex(models).fillna(0) * 100
    ok = d.groupby("model").success.mean().reindex(models) * 100
    col = lambda k: ct[k] if k in ct else 0 * ok
    vals = [("Görev başarılı", ok, "#55a868"), ("Erişildi, görev başarısız", col("denetlendi") - ok, "#ccb974"),
            ("WAF engeli", col("waf_engeli"), "#c44e52"), ("Sayfa yüklenemedi", col("yuklenemedi"), "#8c8c8c"),
            ("Diğer hata", col("diger"), "#64b5cd")]
    left = np.zeros(len(models))
    for name, vv, c in vals:
        ax[0].barh(models, vv.values, left=left, color=c, label=name)
        left += vv.values
    ax[0].set_xlabel("Hedef URL yüzdesi")
    ax[0].invert_yaxis()
    ax[0].set_title("(a) Model başına sonuç")
    ax[0].legend(ncol=2, fontsize=7, loc="upper center", bbox_to_anchor=(0.5, -0.18), frameon=False)
    sl = ctx.get("slopes")
    if sl:
        ms = list(sl)
        orr = np.exp([sl[m][0] for m in ms])
        lo, hi = np.exp([sl[m][1] for m in ms]), np.exp([sl[m][2] for m in ms])
        ax[1].errorbar(orr, range(len(ms)), xerr=[orr - lo, hi - orr], fmt="o", color="#4c72b0", capsize=3)
        ax[1].axvline(1, color="k", ls="--", lw=1)
        ax[1].set_xscale("log")
        ax[1].set_yticks(range(len(ms)), ms)
        ax[1].invert_yaxis()
        ax[1].set_xlabel("Olasılık oranı (HAI +10 puan, %95 GA)")
    else:
        ax[1].text(0.5, 0.5, "H4 modeli için yetersiz veri", ha="center", va="center")
        ax[1].set_axis_off()
    ax[1].set_title("(b) HAI etkisi (GEE)")
    fig.tight_layout()
    fig.savefig(path, dpi=300)
    plt.close(fig)


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=str(DEFAULT_ROOT))
    root = Path(ap.parse_args(argv).root).resolve()
    out.clear()
    d, n_sites, partial = load(root)
    P = root / "paper"
    P.mkdir(parents=True, exist_ok=True)
    ctx = {"root": root, "n_sites": n_sites, "partial": partial, "has_ver": False}
    if not d.empty:
        ctx["has_ver"] = attach_verification(d, root)
        d.to_csv(P / "multimodel_dataset.csv", index=False, encoding="utf-8-sig")
    for title, fn in zip(HEADERS, SECTIONS):
        H(title)
        if d.empty and fn is not s1_coverage:
            pr("ATLANDI: veri yok")
            continue
        try:
            fn(d, ctx)
        except Exception as e:  # kismi veride bir bolumun cokmesi digerlerini durdurmasin
            pr("ATLANDI (hata): %r" % e)
    (P / "results_multimodel.txt").write_text("\n".join(out), encoding="utf-8")
    print("\n".join(out))
    if not d.empty:
        figure(d, ctx, P / "fig3_model_basari.png")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
