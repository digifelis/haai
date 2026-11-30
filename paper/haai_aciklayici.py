import argparse, warnings, itertools
from pathlib import Path
import numpy as np, pandas as pd, scipy.stats as st
import statsmodels.formula.api as smf, statsmodels.api as sm
from statsmodels.stats.multitest import multipletests
import matplotlib; matplotlib.use("Agg"); import matplotlib.pyplot as plt
warnings.filterwarnings("ignore")
out=[]; pr=lambda *a: out.append(" ".join(str(x) for x in a))
SEG={"GZ":"Küresel zincir","GK":"Lüks grup/koleksiyon","TT":"Tekil tesis"}

def main(argv=None):
    ap=argparse.ArgumentParser(); ap.add_argument("--root",default=str(Path(__file__).resolve().parent.parent))
    root=Path(ap.parse_args(argv).root); P=root/"paper"
    h=pd.read_csv(P/"haai.csv"); m=pd.read_csv(P/"haai_model.csv"); md=pd.read_csv(P/"multimodel_dataset.csv")
    seg=md.groupby("site_id")[["segment","host"]].first(); h=h.join(seg,on="site_id")
    # ---- 1 site turu
    pr("== 1. Site turune gore HAAI ==")
    t=h.groupby("segment").agg(n=("HAAI","size"),alan_adi=("host","nunique"),ort=("HAAI","mean"),ss=("HAAI","std"),medyan=("HAAI","median"),
        E=("E","mean"),G=("G","mean"),V=("V","mean"))
    pr(t.round(3).to_string())
    kw=st.kruskal(*[g.HAAI for _,g in h.groupby("segment")]); n=len(h); eps=(kw.statistic-3+1)/(n-3)
    pr("Kruskal-Wallis H=%.2f sd=2 p=%.4g; epsilon^2=%.3f"%(kw.statistic,kw.pvalue,eps))
    pairs=list(itertools.combinations(sorted(h.segment.unique()),2)); ps=[]; rows=[]
    for a,b in pairs:
        x,y=h[h.segment==a].HAAI,h[h.segment==b].HAAI; u=st.mannwhitneyu(x,y); r=1-2*u.statistic/(len(x)*len(y))
        ps.append(u.pvalue); rows.append((a,b,u.statistic,r))
    adj=multipletests(ps,method="holm")[1]
    for (a,b,U,r),p,pa in zip(rows,ps,adj): pr("  %s vs %s: U=%.0f p=%.4g Holm=%.4g r_rb=%.3f"%(a,b,U,p,pa,r))
    # alan adi kumelenmis OLS (segment)
    o=smf.ols("HAAI ~ C(segment, Treatment('TT'))",h).fit(cov_type="cluster",cov_kwds={"groups":pd.factorize(h.host)[0]})
    pr("OLS (alan adi kumelenmis, ref=Tekil tesis):"); 
    for k in o.params.index[1:]: pr("  %s b=%.2f [%.2f, %.2f] p=%.4g"%(k,o.params[k],*o.conf_int().loc[k],o.pvalues[k]))
    # ---- 2 kayip ayristirmasi
    pr("\n== 2. Kayip ayristirmasi (model duzeyi kosular, eksikler haric) ==")
    v=m.dropna(subset=["haai_m"]).join(seg,on="site_id")
    def dec(x):
        nE=(x.E==0).mean(); nG=((x.E==1)&(x.G==0)).mean(); ok=(x.G==1).mean()
        return pd.Series({"kosu":len(x),"erisim_yok":nE,"erisildi_gorev_yok":nG,"dogrulanmis_basari":ok,"V_basarida":x[x.G==1].V.mean(),"adim_basarida":x[x.G==1].steps.median()})
    pr(v.groupby("segment").apply(dec).round(3).to_string()); pr("Tum:",dec(v).round(3).to_dict())
    w=v  # durum haai_model.csv'den (tum modeller)
    pr("Erisim yok nedeni (segment x durum):"); pr(pd.crosstab(w[w.E==0].segment,w[w.E==0].status).to_string())
    # ---- 3 sayfa gostergeleri
    pr("\n== 3. Sayfa gostergeleri ve HAAI (sayfasina en az bir model erisen oteller) ==")
    a=md[md.audited==True].groupby("site_id")[["hai","A","B","C","D","dom_depth","schema_pts","words","payload_ratio","n_inputs","interface_pts","burden_pts"]].mean()
    a=a.rename(columns={"A":"dA","B":"dB","C":"dC","D":"dD"})
    x=h.join(a,on="site_id",how="inner"); pr("n otel=%d, alan adi=%d"%(len(x),x.host.nunique()))
    for c in ["hai","dA","dB","dC","dD","dom_depth","schema_pts","words","payload_ratio","n_inputs"]:
        r,p=st.spearmanr(x[c],x.HAAI,nan_policy="omit"); pr("  %-14s rho=%.3f p=%.4g"%(c,r,p))
    x["hai10"]=x.hai/10; x["lwords"]=np.log1p(x.words); x["lpay"]=np.log1p(x.payload_ratio)
    cl={"groups":pd.factorize(x.host)[0]}
    for f in ["HAAI ~ hai10","HAAI ~ hai10 + C(segment, Treatment('TT'))","HAAI ~ dA + dB + dC + dD + C(segment, Treatment('TT'))",
              "HAAI ~ schema_pts + dom_depth + lwords + lpay + C(segment, Treatment('TT'))"]:
        r=smf.ols(f,x).fit(cov_type="cluster",cov_kwds=cl); pr("[%s] n=%d R2=%.3f adjR2=%.3f"%(f,r.nobs,r.rsquared,r.rsquared_adj))
        for k in r.params.index[1:]: pr("    %s b=%.3f [%.3f, %.3f] p=%.4g"%(k,r.params[k],*r.conf_int().loc[k],r.pvalues[k]))
    # kesirli logit duyarlilik
    x["y"]=x.HAAI/100
    fl=smf.glm("y ~ hai10 + C(segment, Treatment('TT'))",x,family=sm.families.Binomial()).fit(cov_type="cluster",cov_kwds=cl)
    pr("Kesirli logit (duyarlilik): hai10 b=%.3f OR=%.3f p=%.4g"%(fl.params.hai10,np.exp(fl.params.hai10),fl.pvalues.hai10))
    # ---- 4 maliyet
    pr("\n== 4. Maliyet (model) ==")
    c=m.dropna(subset=["haai_m"]).groupby("model").agg(kosu=("tokens","size"),token_toplam=("tokens","sum"),basari=("G","sum"),token_basarida_medyan=("tokens",lambda s: s[m.loc[s.index,"G"]==1].median()))
    c["token_per_dogrulanmis_basari"]=c.token_toplam/c.basari; pr(c.round(0).to_string())
    pr("\n== 5. Dogrulama ozet ==")
    nd=pd.read_csv(root/"dogrulama"/"nihai_dogrulama.csv",sep=";",encoding="utf-8-sig")
    pr(pd.crosstab([nd.outcome],nd.nihai_karar,margins=True).to_string())
    pr(pd.crosstab(nd.model,nd.nihai_karar,margins=True).to_string())
    pr(pd.crosstab(nd.kural_karar,nd.karar_kaynagi).to_string())
    # ---- sekiller
    plt.rcParams.update({"font.size":10})
    fig,ax=plt.subplots(1,2,figsize=(11,4))
    ax[0].hist(h.HAAI,bins=20,color="#4C72B0",edgecolor="white"); ax[0].set_xlabel("HAAI (0–100)"); ax[0].set_ylabel("Otel adresi sayısı"); ax[0].set_title("(a) Nihai HAAI dağılımı")
    order=["GZ","GK","TT"]; data=[h[h.segment==s].HAAI for s in order]
    bp=ax[1].boxplot(data,tick_labels=[f"{SEG[s]}\n(n={len(d)})" for s,d in zip(order,data)],patch_artist=True,widths=.55)
    for b in bp["boxes"]: b.set_facecolor("#DDE6F2")
    for i,d in enumerate(data,1): ax[1].scatter(np.random.RandomState(i).normal(i,.06,len(d)),d,s=8,alpha=.5,color="#4C72B0")
    ax[1].set_ylabel("HAAI"); ax[1].set_title("(b) Site türüne göre HAAI")
    for a_ in ax: a_.spines[["top","right"]].set_visible(False)
    fig.tight_layout(); fig.savefig(P/"fig_haai_dagilim.png",dpi=200); plt.close(fig)
    # bilesen ayrisma sekli
    dd=v.groupby("segment").apply(dec).reindex(order)
    fig,ax=plt.subplots(figsize=(7.5,3.2)); left=np.zeros(3)
    for col,lab,colr in [("dogrulanmis_basari","Doğrulanmış görev başarısı","#55A868"),("erisildi_gorev_yok","Erişildi, görev tamamlanamadı","#CCB974"),("erisim_yok","Erişim yok (engel/yüklenemedi)","#C44E52")]:
        ax.barh([SEG[s] for s in order],dd[col]*100,left=left,color=colr,label=lab); left+=dd[col].values*100
    ax.set_xlabel("Model düzeyi koşuların yüzdesi"); ax.legend(loc="upper center",bbox_to_anchor=(.5,-.28),ncol=3,frameon=False,fontsize=8)
    ax.spines[["top","right"]].set_visible(False); fig.tight_layout(); fig.savefig(P/"fig_haai_kayip.png",dpi=200); plt.close(fig)
    # model sira kararliligi
    W=m.pivot_table(index="site_id",columns="model",values="haai_m"); mods=list(W.columns)
    fig,ax=plt.subplots(2,(len(mods)+1)//2,figsize=(3.2*((len(mods)+1)//2),6),sharey=True); ax=ax.ravel()
    for i,mm in enumerate(mods):
        loo=W.drop(columns=mm).mean(axis=1); xx=pd.concat([W[mm],loo],axis=1).dropna()
        ax[i].scatter(xx.iloc[:,1],xx.iloc[:,0],s=8,alpha=.4,color="#4C72B0"); ax[i].set_title(mm,fontsize=9)
        ax[i].set_xlabel("Diğer modellerin ortalaması"); ax[i].spines[["top","right"]].set_visible(False)
    ax[0].set_ylabel("Modelin kendi skoru"); ax[len(ax)//2].set_ylabel("Modelin kendi skoru"); fig.tight_layout(); fig.savefig(P/"fig_haai_model.png",dpi=200); plt.close(fig)
    (P/"haai_aciklayici.txt").write_text("\n".join(out)+"\n",encoding="utf-8"); print("\n".join(out))
if __name__=="__main__": main()
