import argparse
import csv
import json
import os
import random
import re
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parent
OUT = ROOT / "benchmark_multimodel"
SITES_FILE = ROOT / "multimodel_sites.txt"
EXIT_ALL_KEYS_EXHAUSTED = 3  # generic_agent.py
# matched only against the gateway error that ended the run (room "capacity" is common page text)
TRANSIENT = ("HTTP 429", "HTTP 503", "HTTP 502", "model_capac", "capacity", "connection error",
             "claude-cli infra", "codex-cli infra")
MAX_CONSECUTIVE_INFRA_FAILS = 5  # stop instead of burning through the site list on a broken gateway
RUN_BUDGET_S = 2400  # same wall-clock budget for every model (glm-5.3 pilot: ~4 min/step on 200k-token pages)
HARD_KILL_S = RUN_BUDGET_S + 900  # budget + one 600 s LLM call + evidence capture


CLAUDE_ALIASES = {"haiku": "claude-haiku-5-5", "opus": "claude-opus-5-5"}
CLAUDE_EFFORTS = ("low", "medium")
CLAUDE_LIMIT_MARK = "claude-cli usage limit"  # generic_agent.py
CLAUDE_FALLBACK_WAIT_MIN = 30
CLAUDE_MAX_WAIT_H = 6  # bundan uzak bir reset (haftalik / model limiti) beklenmez: program kapanir
# generic_agent.py limiti taniyamazsa bile (ornek: "5-hour limit") burada yakalanir; asla model x site sonucu olmaz
CLAUDE_LIMIT_RE = re.compile(r"hit your [\w\s.-]{0,40}limit|usage limit|limit reached|out of extra usage|"
                             r"limit\W{0,5}resets\b", re.I)
_RESET_RE = re.compile(r"resets?\s+(?:at\s+)?(?:(mon|tue|wed|thu|fri|sat|sun)[a-z]*\.?\s+)?(\d{1,2})(?::(\d{2}))?\s*(am|pm)?",
                       re.I)
_DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


def normalize_model(name, effort="low"):
    """'haiku' -> 'claude-haiku-5-5'; 'opus' + effort high -> 'claude-opus-5-5@high'; diger modeller aynen."""
    base, _, own = name.strip().partition("@")
    mid = CLAUDE_ALIASES.get(base.strip().lower(), base.strip())
    if not mid.lower().startswith("claude-") and mid != "gpt-5.6-luna":
        return name.strip()
    eff = (own.strip().lower() or effort)
    if eff not in CLAUDE_EFFORTS:
        raise SystemExit(f"Bilinmeyen effort '{eff}'. Secenekler: {', '.join(CLAUDE_EFFORTS)}")
    return mid if eff == "low" else f"{mid}@{eff}"


def is_claude(model):
    return model.lower().startswith("claude-")


def parse_claude_reset(msg, now):
    """'You've hit your session limit · resets 3:45pm' -> o saat (yerel). Bulunamazsa None."""
    m = _RESET_RE.search(msg or "")
    if not m:
        return None
    day, hh, mm, ap = m.groups()
    h = int(hh)
    if ap:
        if not 1 <= h <= 12:
            return None
        h = h % 12 + (12 if ap.lower() == "pm" else 0)
    if h > 23 or int(mm or 0) > 59:
        return None
    cand = now.replace(hour=h, minute=int(mm or 0), second=0, microsecond=0)
    if day:
        cand += timedelta(days=(_DAYS.index(day[:3].lower()) - now.weekday()) % 7)
        if cand <= now:
            cand += timedelta(days=7)
    elif cand <= now:
        cand += timedelta(days=1)
    return cand


def last_error(rec):
    errs = [h.get("error", "") for h in rec.get("history") or [] if isinstance(h, dict) and h.get("error")]
    return errs[-1] if errs else ""


LOG_COLS = ["zaman", "model", "url", "durum", "sonuc", "adim", "token", "giris", "anahtar"]
LOG_LOCK = threading.Lock()  # isciler ayni CSV'ye yazar


def log_run(url, model, status, rec):
    """Append-only progress log that survives console loss / shutdown (one line per finished run)."""
    path = OUT / "kosu_gunlugu.csv"
    path.parent.mkdir(parents=True, exist_ok=True)
    with LOG_LOCK:
        new = not path.exists()
        with open(path, "a", encoding="utf-8-sig" if new else "utf-8", newline="") as fh:
            w = csv.writer(fh, delimiter=";")
            if new:
                w.writerow(LOG_COLS)
            w.writerow([time.strftime("%Y-%m-%d %H:%M:%S"), model, url, status, (rec.get("result") or {}).get("outcome", ""),
                        rec.get("steps", ""), rec.get("total_tokens", ""), (rec.get("task") or {}).get("check_in", ""),
                        rec.get("api_key_fp", "")])


def run_with_tree_kill(cmd, env, timeout):
    """Returns exit code, or None on timeout. Kills the whole process tree (Windows: taskkill /T, POSIX: process group)."""
    posix = os.name != "nt"
    # POSIX: own process group, so the timeout kills Chromium children too (proc.kill() alone leaks them)
    proc = subprocess.Popen(cmd, env=env, cwd=ROOT, start_new_session=posix)
    try:
        return proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        if not posix:
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True)
        else:
            import signal
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        proc.wait()
        return None


def slugify(url):
    return url.split("//")[-1].replace("/", "_").replace(":", "_")


def build_sites(seed):
    """Calisma orneklemindeki tum adresler (qwen ana turunun 204 adresi), sabit tohumla karistirilmis.
    Karistirma, yarida kalan bir kosunun rastgele bir alt orneklem olmasini saglar. Site kimligi = satir no."""
    rows = csv.DictReader(open(ROOT / "paper" / "analysis_dataset.csv", encoding="utf-8-sig"))
    urls = sorted({r["url"] for r in rows if r["model"] == "qwen3.8-flash-next"})
    random.Random(seed).shuffle(urls)
    return urls


def run_state(rp: Path) -> str:
    """'done' | 'partial' | 'missing'. Only a result.json with complete=True counts as done."""
    if not rp.exists():
        return "missing"
    try:
        return "done" if json.loads(rp.read_text(encoding="utf-8")).get("complete") else "partial"
    except Exception:
        return "partial"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--models", help="virgullu liste (varsayilan: .env MODEL_NAMES)")
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--limit", type=int, help="bu oturumda yalnizca ilk N site")
    ap.add_argument("--max-steps", default="15")
    ap.add_argument("--html-max-chars", default="400000")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--effort", choices=CLAUDE_EFFORTS, default="low",
                    help="Claude ve Codex CLI effort seviyesi (medium icin model@medium klasorune yazilir)")
    ap.add_argument("--out", help="cikti klasoru (varsayilan benchmark_multimodel); pilot icin ornek: pilot_claude")
    ap.add_argument("--parallel", type=int, default=1,
                    help="es zamanli isci sayisi; her isci API anahtarlarindan birine sabitlenir (anahtar sayisini gecemez)")
    ap.add_argument("--wait", action="store_true",
                    help="tum anahtarlarin kotasi bitince kapanma; 03:00 (Istanbul) yenilenmesini bekle ve devam et")
    ap.add_argument("--shutdown-on-quota", action="store_true",
                    help="kota bitince bilgisayari 2 dk sonra kapat (iptal: shutdown /a). Ertesi gun ayni komutla devam.")
    args = ap.parse_args()
    global OUT
    if args.out:
        OUT = (ROOT / args.out).resolve()
    if args.wait and args.shutdown_on_quota:
        raise SystemExit("--wait ve --shutdown-on-quota birlikte kullanilamaz.")
    if args.parallel < 1:
        raise SystemExit("--parallel en az 1 olmali.")

    env_file = dotenv_values(ROOT / ".env", encoding="utf-8-sig")
    models = [normalize_model(m, args.effort)
              for m in (args.models or env_file.get("MODEL_NAMES") or "").split(",") if m.strip()]
    models = list(dict.fromkeys(models))
    if not models:
        raise SystemExit(".env MODEL_NAMES bos; --models verin.")
    claude_models = [m for m in models if is_claude(m)]
    codex_models = [m for m in models if m.partition("@")[0] == "gpt-5.6-luna"]
    subscriptions = claude_models + codex_models
    if subscriptions and args.parallel > 1:
        raise SystemExit("Abonelik modelleri icin --parallel 1 kullanin.")
    if claude_models and not args.shutdown_on_quota:
        args.wait = True  # abonelik limiti saatler icinde yenilenir: bekleyip devam et
    if not SITES_FILE.exists():
        SITES_FILE.write_text("\n".join(build_sites(args.seed)) + "\n", encoding="utf-8")
    sites = [l.strip() for l in SITES_FILE.read_text(encoding="utf-8-sig").splitlines() if l.strip()]
    if args.limit:
        sites = sites[:args.limit]

    plan = []
    for i, url in enumerate(sites):
        k = i % len(models)
        for model in models[k:] + models[:k]:  # sira dengeleme
            plan.append((url, model, OUT / model / slugify(url)))
    todo = [p for p in plan if run_state(p[2] / "result.json") != "done"]
    print(f"Modeller: {models}\nSite: {len(sites)} | toplam kosu: {len(plan)} | kalan: {len(todo)} | isci: {args.parallel}"
          f" | cikti: {OUT}", flush=True)
    print(f"Protokol: tarih = kosu gunu +30 gun (2 gece, 2 yetiskin, 1 oda), max-steps {args.max_steps}, "
          f"html-max-chars {args.html_max_chars}, sure butcesi {RUN_BUDGET_S} sn/kosu, headless, vekil yok", flush=True)
    if args.dry_run:
        for url, model, _ in todo[:12]:
            print("  ", model, url)
        return

    pre = subprocess.run([sys.executable, "-c", "import generic_agent; print(len(generic_agent.KEYS))"],
                         cwd=ROOT, capture_output=True, text=True)
    if pre.returncode != 0:  # missing package etc.: fail once, clearly, instead of per run
        last = (pre.stderr.strip().splitlines() or ["?"])[-1]
        raise SystemExit(f"generic_agent.py bu Python ile yuklenemiyor ({sys.executable}):\n  {last}\n"
                         f"Cozum: \"{sys.executable}\" -m pip install -r requirements.txt")
    n_keys = int((pre.stdout.strip().splitlines() or ["0"])[-1])
    if len(subscriptions) < len(models) and args.parallel > n_keys:
        raise SystemExit(f"--parallel {args.parallel} istendi ama yalnizca {n_keys} API anahtari var.")
    for m in claude_models:  # tek kucuk cagri: CLI kurulu mu, giris yapilmis mi, model ve effort kabul ediliyor mu
        print(f"Claude on kontrol: {m} ...", flush=True)
        chk = subprocess.run([sys.executable, "-c", f"import generic_agent as g; g.claude_selftest({m!r})"],
                             cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace")
        line = (chk.stdout.strip().splitlines() or [""])[-1]
        if chk.returncode != 0:
            raise SystemExit(f"Claude on kontrolu basarisiz ({m}): {line or chk.stderr.strip()[-400:]}\n"
                             "Kontrol: terminalde `claude` acip /login ile Claude hesabina giris yapin; "
                             "`claude --version` calismali.")
        print(f"   {line}", flush=True)

    for m in codex_models:
        subprocess.run([sys.executable, "-c", f"import generic_agent as g; g.codex_selftest({m!r})"],
                       cwd=ROOT, check=True)

    env = os.environ.copy()
    if claude_models and os.environ.get("ANTHROPIC_API_KEY"):
        print("Not: ANTHROPIC_API_KEY ortam degiskeni Claude cagrilarinda kullanilmaz (abonelik kullanilir).", flush=True)
    for k in ["PROXY_POOL", "PROXY_SERVERS", "PROXY_SERVER", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
              "http_proxy", "https_proxy", "all_proxy"]:
        env[k] = ""
    env["NO_PROXY"] = env["no_proxy"] = "*"

    queue = list(todo)
    dead = set()  # isci slotlari: kendi anahtarinin gunluk kotasi doldu
    stop = threading.Event()  # arka arkaya altyapi hatasi: tum isciler dursun
    lock = threading.Lock()

    def take():
        with lock:
            return queue.pop(0) if queue and not stop.is_set() else None

    quota_note = {"msg": "", "claude": False}

    def on_quota(slot, item):
        """Kosuyu kuyrugun basina geri koy, isciyi kapat. Diger anahtarlardaki isciler devam eder."""
        try:
            quota_note["msg"] = last_error(json.loads((item[2] / "result.json").read_bytes().decode("utf-8", "replace"))
                                           ).encode("ascii", "replace").decode("ascii")  # Windows konsolu icin
        except Exception:
            quota_note["msg"] = ""
        quota_note["claude"] = is_claude(item[1])
        quota_note["codex"] = item[1] in codex_models
        if item[2].exists():
            shutil.rmtree(item[2])  # kota site ozelligi degil
        with lock:
            queue.insert(0, item)
            dead.add(slot)
        what = "abonelik limiti" if quota_note["claude"] or quota_note["codex"] else "anahtar kotasi"
        print(f"!! [isci {slot}] {what} doldu; isci durdu, kosu kuyruga geri alindi"
              f"{' (' + quota_note['msg'][-160:] + ')' if quota_note['msg'] else ''}", flush=True)

    def worker(slot):
        env_w = dict(env)
        if args.parallel > 1:
            env_w["HAI_KEY_SLOT"] = str(slot)  # generic_agent.py yalniz bu anahtari kullanir
        infra_fails = 0
        while True:
            if infra_fails >= MAX_CONSECUTIVE_INFRA_FAILS:
                print(f"\n!! Arka arkaya {infra_fails} altyapi hatasi (ag gecidi/kota). Durduruldu; "
                      "sorunu giderip ayni komutla devam edin.", flush=True)
                stop.set()
                return
            item = take()
            if item is None:
                return
            url, model, run_dir = item
            if run_dir.exists():
                shutil.rmtree(run_dir)  # yarim kalan kosu: eski adim dosyalari kanitla karismasin, bastan kos
            print(f"\n[isci {slot}] {model} -> {url}", flush=True)
            cmd = [sys.executable, "generic_agent.py", "--url", url, "--models", model, "--headless",
                   "--max-steps", args.max_steps, "--html-max-chars", args.html_max_chars, "--out", str(OUT),
                   "--run-deadline", str(RUN_BUDGET_S)]
            code = run_with_tree_kill(cmd, env_w, HARD_KILL_S)
            rp = run_dir / "result.json"
            if code is None:
                # Hung past budget + one LLM call: record as a model x site failure, otherwise it reruns forever.
                rec = {"model": model, "url": url, "status": "ERR_TIMEOUT", "steps": 0, "result": {"outcome": "unknown"},
                       "latency_ms": HARD_KILL_S * 1000, "total_tokens": 0, "hard_kill": True, "complete": True}
                if rp.exists():
                    try:
                        old = json.loads(rp.read_bytes().decode("utf-8", errors="replace"))
                        rec.update({k: old[k] for k in ("steps", "total_tokens", "task", "history", "hai_metrics",
                                                        "final_url") if k in old})
                    except Exception:
                        pass
                run_dir.mkdir(parents=True, exist_ok=True)
                rp.write_text(json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8")
                log_run(url, model, "ERR_TIMEOUT", rec)
                print(f"   ~ [isci {slot}] {HARD_KILL_S} sn sonra zorla durduruldu; ERR_TIMEOUT olarak kaydedildi", flush=True)
                continue
            if code == EXIT_ALL_KEYS_EXHAUSTED:
                on_quota(slot, item)
                return
            if not rp.exists():
                infra_fails += 1
                print(f"   ! [isci {slot}] result.json yok (cikis kodu {code})", flush=True)
                continue
            rec = json.loads(rp.read_bytes().decode("utf-8", errors="replace"))
            if rec.get("status") == "ERR_QUOTA" or (
                    is_claude(model) and rec.get("status") == "ERR_LLM_CALL" and CLAUDE_LIMIT_RE.search(last_error(rec))):
                on_quota(slot, item)
                return
            if rec.get("status") == "ERR_LLM_CALL" and any(m in last_error(rec) for m in TRANSIENT):
                shutil.rmtree(run_dir)  # gecici ag gecidi hatasi: kaydi sil, sonraki oturumda yeniden kos
                infra_fails += 1
                print(f"   ~ [isci {slot}] gecici ag gecidi hatasi; sonraki oturumda yeniden kosulacak", flush=True)
                continue
            infra_fails = 0
            log_run(url, model, rec.get("status"), rec)
            ev = rec.get("evidence") or {}
            print(f"   => [isci {slot}] {rec.get('status')} | {(rec.get('result') or {}).get('outcome')} | "
                  f"adim={rec.get('steps')} | token={rec.get('total_tokens')} | "
                  f"tarih={(rec.get('task') or {}).get('check_in')} | "
                  f"kanit={'tam' if ev.get('fullpage') else 'YOK'}{'+isaret' if ev.get('highlight_text') else ''}",
                  flush=True)

    def quota_stop():
        """Tum isciler kota yuzunden durdu. True = kos bitti; --wait ise 03:00 (Istanbul) yenilenmesini bekler, False.
        Claude: mesajdaki 'resets ...' saatine (yoksa 30 dk) kadar bekler."""
        if quota_note.get("codex"):
            print(f"Codex abonelik limiti doldu. {quota_note['msg']} Yenilenince ayni komutla devam edin.", flush=True)
            log_run("", "", "CODEX_LIMIT", {})
            return True
        if quota_note["claude"]:
            msg = quota_note["msg"]
            now = datetime.now()
            reset = parse_claude_reset(msg, now)
            short = bool(re.search(r"5-hour|five-hour|session", msg, re.I)) and not re.search(r"week", msg, re.I)
            if reset is not None:
                short = short and (reset - now) <= timedelta(hours=CLAUDE_MAX_WAIT_H)
            if not args.wait or not short:
                when = f"{reset:%Y-%m-%d %H:%M}" if reset else "bilinmiyor"
                print(f"\n!! Claude abonelik limiti doldu ({msg[-120:] or 'mesaj yok'}).\n"
                      f"!! Program durduruldu; yeni otel denenmedi. Reset: {when}. "
                      "O saatten sonra ayni komutla devam edin.", flush=True)
                log_run("", "", "LIMIT_KAPANDI", {})
                return True
            wake = (reset + timedelta(minutes=3)) if reset else now + timedelta(minutes=CLAUDE_FALLBACK_WAIT_MIN)
            log_run("", "", "LIMIT_BEKLE", {})
            print(f"\n.. Claude abonelik limiti dolu; {wake:%Y-%m-%d %H:%M} saatine kadar bekleniyor, sonra devam "
                  "(Ctrl+C ile durdurabilirsiniz).", flush=True)
            time.sleep(max(60.0, (wake - now).total_seconds()))
            return False
        if not args.wait:
            print("\n!! Tum API anahtarlarinin gunluk kotasi doldu (yenilenme 03:00). "
                  "Sonra ayni komutla devam edin.", flush=True)
            log_run("", "", "KOTA_BITTI", {})
            if args.shutdown_on_quota:
                print("!! Bilgisayar 2 dakika icinde kapanacak. Iptal icin: shutdown /a", flush=True)
                if os.name == "nt":
                    subprocess.run(["shutdown", "/s", "/t", "120", "/c", "HAI deneyi: gunluk kota doldu"])
            return True
        from generic_agent import IST, next_quota_reset  # lazy: preflight already proved the import works
        wake = next_quota_reset(datetime.now(IST)) + timedelta(minutes=2)
        print(f"\n.. Tum anahtarlarin kotasi dolu; {wake:%Y-%m-%d %H:%M} (Istanbul) saatine kadar bekleniyor "
              "(Ctrl+C ile durdurabilirsiniz).", flush=True)
        time.sleep(max(60.0, (wake - datetime.now(IST)).total_seconds()))
        return False

    while True:
        with lock:
            pending = len(queue)
        if pending == 0 or stop.is_set():
            break
        if len(dead) == args.parallel:
            if quota_stop():
                break
            dead.clear()  # 03:00 sonrasi tum anahtarlar yeniden kullanilabilir
            continue
        threads = [threading.Thread(target=worker, args=(s,), daemon=True)
                   for s in range(args.parallel) if s not in dead]
        for t in threads:
            t.start()
        for t in threads:
            while t.is_alive():  # join(timeout) Ctrl+C'yi kesmeden alir
                t.join(1)


if __name__ == "__main__":
    main()
