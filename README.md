# HAAI — Hotel Agent Accessibility Index

Data and code for the paper *How Accessible Are Hotel Websites to AI Agents? A Hotel Agent Accessibility Index (HAAI) Derived from Agent Behavior*.

The HAAI scores a hotel website by the behavior of a panel of LLM browser agents on that website. For each model, a run is scored from three components — access (E), verified task completion (G) and efficiency (V) — as `HAAI_m(h) = 100 × (E + G + V) / 3`. The final score of a hotel is the mean of its non-missing model scores.

## Repository layout

| Path | Content |
|---|---|
| `generic_agent.py` | Perceive–decide–act browser agent (Playwright + Chromium) |
| `run_multimodel_parallel.py` | Runs every URL in `multimodel_sites.txt` with every model under the same protocol |
| `otomatik_dogrulama.py`, `sonuc_okuma.py` | Rule layer of claim verification |
| `hakem_paketi.py` | Builds the evidence packages (screenshots + claim card) for the AI judge |
| `haai_build.py` | Computes model-level and hotel-level HAAI scores |
| `multimodel_sites.txt` | The 204 hotel URLs |
| `paper/haai.csv` | Hotel-level scores (HAAI, E, G, V, number of models) |
| `paper/haai_model.csv` | Model-level scores per run (status, E, G, V, steps, tokens) |
| `paper/multimodel_dataset.csv` | Run-level dataset with page features (four-model round) |
| `paper/segment_coding.csv` | Site-type coding by domain (`GZ` global chain, `GK` luxury group/collection, `TT` single property) |
| `paper/analysis_multimodel.py`, `paper/haai_aciklayici.py` | Analyses reported in the paper |
| `paper/haai_figures_en.py` | English-labelled Figures 1–3 |
| `dogrulama/nihai_dogrulama.csv` | Final verification verdicts for all 531 success claims (rule, first judge, second judge, final) |
| `dogrulama/HAKEM_TALIMATI.md` | Coding protocol / prompt given to the AI judges |

Column names and some comments are in Turkish (e.g. `nihai_karar` = final verdict, `kural_karar` = rule verdict, `DOGRU/YANLIS/BELIRSIZ` = correct/incorrect/undetermined).

## Reproducing the analyses

```bash
pip install -r requirements.txt pandas numpy scipy statsmodels matplotlib
python paper/haai_aciklayici.py --root .     # site type, loss decomposition, page features, cost
python paper/haai_figures_en.py --root .     # Figures 1–3 (English)
```

`haai_build.py` and the verification scripts need the raw run artefacts (per-step HTML, screenshots and `result.json` files). These are not included because of their size and because they contain third-party page content; they are available from the author on request.

## Running the agent

```bash
pip install -r requirements.txt && playwright install chromium
cp .env.example .env   # add your gateway URL and API key(s)
python run_multimodel_parallel.py --parallel 3 --wait
```

The agent never enters personal data, logs in, confirms a booking or pays. Please respect the terms of use of the websites you test.
