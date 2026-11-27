"""米国株 天井・底シグナル 更新スクリプト

材料値を自動取得し、config/thresholds.json のしきい値で点数を計算して
data/dashboard.json を生成する。動画の読み上げ値（reference/*.csv）とも突き合わせる。

  python scripts/update.py                 # 通常（GitHub Actions から毎日）
  python scripts/update.py --offline DIR   # DIR/*.csv の保存済みデータで動作確認
"""
from __future__ import annotations

import argparse
import io
import json
import math
import sys
import traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import requests

ROOT = Path(__file__).resolve().parents[1]
CFG = json.loads((ROOT / "config" / "thresholds.json").read_text(encoding="utf-8"))
JST = timezone(timedelta(hours=9))
UA = {"User-Agent": "Mozilla/5.0 (personal dashboard; daily fetch)"}
ERRORS: list[str] = []

FINRA_URL = "https://www.finra.org/sites/default/files/2021-03/margin-statistics.xlsx"
MULTPL_URL = "https://www.multpl.com/shiller-pe/table/by-month"
SHILLER_PAGE = "https://shillerdata.com/"
CAPE_SOURCE = {"name": None}


# ================================================================ 取得
def yf_close(ticker: str, offline: Path | None) -> pd.Series:
    if offline:
        s = pd.read_csv(offline / f"{ticker.strip('^')}.csv", index_col=0, parse_dates=True).iloc[:, 0]
    else:
        import yfinance as yf
        df = yf.download(ticker, period="6y", interval="1d", progress=False, auto_adjust=False)
        s = df["Close"]
        if isinstance(s, pd.DataFrame):
            s = s.iloc[:, 0]
    s = s.dropna()
    s.index = pd.to_datetime(s.index).tz_localize(None).normalize()
    if len(s) < 250:
        raise RuntimeError(f"{ticker}: データが少なすぎます（{len(s)}件）")
    return s


def fred(series_id: str, offline: Path | None) -> pd.Series:
    if offline:
        text = (offline / f"{series_id}.csv").read_text()
    else:
        r = requests.get(f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={series_id}", headers=UA, timeout=30)
        r.raise_for_status()
        text = r.text
    df = pd.read_csv(io.StringIO(text))
    df.columns = ["date", "v"]
    df["date"] = pd.to_datetime(df["date"])
    df["v"] = pd.to_numeric(df["v"], errors="coerce")
    return df.dropna().set_index("date")["v"]


def finra_margin(offline: Path | None) -> pd.Series:
    """証拠金債務（Debit Balances, $百万）の月次系列"""
    if offline:
        raw = pd.read_csv(offline / "finra.csv", header=None)
    else:
        r = requests.get(FINRA_URL, headers=UA, timeout=60)
        r.raise_for_status()
        raw = pd.read_excel(io.BytesIO(r.content), header=None)
    out = {}
    for _, row in raw.iterrows():
        d, v = row.iloc[0], row.iloc[1]
        if isinstance(d, str):
            # 現行ファイルは "2026-10"、旧形式は "Oct-26"
            s = d.strip()
            d = pd.to_datetime(s, format="%Y-%m", errors="coerce")
            if pd.isna(d):
                d = pd.to_datetime(s, format="%b-%y", errors="coerce")
        d = pd.to_datetime(d, errors="coerce")
        v = pd.to_numeric(str(v).replace(",", ""), errors="coerce")
        if pd.notna(d) and pd.notna(v) and v > 0:
            out[d.to_period("M")] = float(v)
    if len(out) < 24:
        raise RuntimeError("FINRA: 月次データを読み取れません（ファイル構成が変わった可能性）")
    return pd.Series(out).sort_index()


def shiller_cape(offline: Path | None) -> pd.Series:
    if offline:
        df = pd.read_csv(offline / "cape.csv")
    else:
        r = requests.get(MULTPL_URL, headers=UA, timeout=30)
        r.raise_for_status()
        df = pd.read_html(io.StringIO(r.text))[0]
    df.columns = ["date", "v"]
    df["date"] = pd.to_datetime(df["date"], errors="coerce")
    df["v"] = pd.to_numeric(df["v"].astype(str).str.extract(r"([\d.]+)")[0], errors="coerce")
    df = df.dropna()
    s = pd.Series(df["v"].values, index=df["date"].dt.to_period("M")).sort_index()
    return s[~s.index.duplicated(keep="last")]


def shillerdata_cape(offline: Path | None) -> pd.Series:
    """Shiller教授の公式データ（shillerdata.com の ie_data.xls、Data シートの CAPE 列）。
    ファイルのURLは更新のたびに変わるので、トップページからリンクを探す。"""
    import re
    if offline:
        raw = pd.read_csv(offline / "shiller.csv", header=None)
    else:
        page = requests.get(SHILLER_PAGE, headers=UA, timeout=30)
        page.raise_for_status()
        m = re.search(r'(?:https?:)?//[^"\']+ie_data\.xls[^"\']*', page.text)
        if not m:
            raise RuntimeError("shillerdata.com: ie_data.xls のリンクが見つかりません（サイト構成が変わった可能性）")
        url = m.group(0)
        url = "https:" + url if url.startswith("//") else url
        r = requests.get(url, headers=UA, timeout=60)
        r.raise_for_status()
        raw = pd.read_excel(io.BytesIO(r.content), sheet_name="Data", header=None)
    # 見出し行から "CAPE" の列を探す（列位置が変わっても追従する）
    head = raw.head(12).astype(str)
    cols = [c for c in raw.columns if head[c].str.strip().eq("CAPE").any()]
    if not cols:
        raise RuntimeError("shillerdata.com: CAPE 列が見つかりません")
    out = {}
    for d, v in zip(raw.iloc[:, 0], raw[cols[0]]):
        d, v = pd.to_numeric(d, errors="coerce"), pd.to_numeric(v, errors="coerce")
        if pd.isna(d) or pd.isna(v):
            continue
        # 年月は 2026.01=1月、2026.1=10月 という小数表記。小数2桁にそろえて読む
        y, mth = f"{d:.2f}".split(".")
        out[pd.Period(f"{y}-{mth}", "M")] = float(v)
    if len(out) < 24:
        raise RuntimeError("shillerdata.com: CAPE を読み取れません")
    return pd.Series(out).sort_index()


def cape_series(offline: Path | None) -> pd.Series:
    """multpl.com → 失敗したら shillerdata.com。両方失敗したときだけエラー扱い。"""
    errs = []
    for name, fn in (("multpl.com", shiller_cape), ("shillerdata.com（Shiller教授の公式データ）", shillerdata_cape)):
        try:
            s = fn(offline)
            CAPE_SOURCE["name"] = name
            if errs:
                print(f"  CAPE: {errs[0]} → {name} から取得")
            return s
        except Exception as e:  # noqa: BLE001
            errs.append(f"{name} 失敗（{type(e).__name__}）")
    raise RuntimeError(" / ".join(errs))


def safe(name: str, fn, *a):
    try:
        return fn(*a)
    except Exception as e:  # noqa: BLE001
        ERRORS.append(f"{name}: {e}")
        print(f"  ! {name} 取得失敗: {e}")
        traceback.print_exc(limit=1)
        return None


# ================================================================ 計算
def rsi(close: pd.Series, n: int = 2) -> pd.Series:
    d = close.diff()
    up = d.clip(lower=0).ewm(alpha=1 / n, adjust=False).mean()
    dn = (-d.clip(upper=0)).ewm(alpha=1 / n, adjust=False).mean()
    return 100 - 100 / (1 + up / dn.replace(0, np.nan))


def pt(value, m: dict):
    """しきい値から点数。値が無ければ None"""
    if value is None or (isinstance(value, float) and math.isnan(value)):
        return None
    hi = m["dir"] == "high"
    hit = (lambda th: value >= th) if hi else (lambda th: value <= th)
    if m.get("p5") is not None and hit(m["p5"]):
        return 5.0
    if m.get("p25") is not None and hit(m["p25"]):
        return 2.5
    return 0.0


def r(v, n=2):
    return None if v is None or (isinstance(v, float) and math.isnan(v)) else round(float(v), n)


def score_rows(df: pd.DataFrame, model: str) -> pd.DataFrame:
    mats = CFG[model]["materials"]
    for k, m in mats.items():
        if m.get("manual"):
            continue
        df[f"{k}_pt"] = [pt(v, m) for v in df[k]]
    pcols = [f"{k}_pt" for k in mats]
    df["total"] = df[pcols].sum(axis=1, min_count=1)
    df["complete"] = df[pcols].notna().all(axis=1)
    return df


def build(offline: Path | None) -> dict:
    print("取得中…")
    ndx = yf_close("^NDX", offline)
    vix = safe("VIX", yf_close, "^VIX", offline)
    vix3m = safe("VIX3M", yf_close, "^VIX3M", offline)
    fsi = safe("STLFSI4", fred, "STLFSI4", offline)
    real = safe("DFII10", fred, "DFII10", offline)
    margin = safe("FINRA証拠金債務", finra_margin, offline)
    cape = safe("シラーCAPE", cape_series, offline)

    # ---------- 日次：有頂天・パニック
    d = pd.DataFrame({"ndx": ndx})
    d["dev"] = (ndx / ndx.rolling(200).mean() - 1) * 100
    d["rsi2"] = rsi(ndx, 2)
    # STLFSI4 は金曜付けの値が翌週木曜ごろ公表される。付け日+7日から使う（動画の記録と一致する方式）
    if fsi is not None:
        fsi_eff = fsi.copy()
        fsi_eff.index = fsi_eff.index + pd.Timedelta(days=7)
        d["fsi"] = fsi_eff.reindex(d.index, method="ffill")
    else:
        d["fsi"] = np.nan
    d["vix"] = vix.reindex(d.index) if vix is not None else np.nan
    d["ratio"] = (vix / vix3m).reindex(d.index) if vix is not None and vix3m is not None else np.nan
    d = d.dropna(subset=["dev"])

    top = score_rows(d[["dev", "fsi", "rsi2"]].copy(), "top")
    pan = score_rows(d[["ratio", "vix", "rsi2"]].copy(), "panic")

    # ---------- 週次：潮位
    wk = pd.DataFrame(index=ndx.resample("W-FRI").last().index)
    if real is not None:
        rw = real.resample("W-FRI").last()
        wk["rate"] = (rw - rw.shift(13)).reindex(wk.index)
    else:
        wk["rate"] = np.nan
    eps = pd.read_csv(ROOT / "manual" / "eps.csv", parse_dates=["week"])
    eps_last = None
    if len(eps):
        e = eps.set_index("week")["eps_pt"].astype(float)
        wk["eps_pt"] = e.reindex(wk.index, method="ffill")
        eps_last = eps.week.max()
    else:
        wk["eps_pt"] = np.nan
    tide = score_rows(wk, "tide").dropna(subset=["rate"])
    tide = tide[tide.index <= ndx.index[-1] + pd.Timedelta(days=6)]

    # ---------- 月次：バブル判定
    ov = pd.read_csv(ROOT / "manual" / "overrides.csv", dtype={"month": str})
    mo = pd.DataFrame(index=ndx.resample("ME").last().index.to_period("M"))
    dev_m = d["dev"].resample("ME").last()
    dev_m.index = dev_m.index.to_period("M")
    mo["dev"] = dev_m.reindex(mo.index)
    mo["cape"] = cape.reindex(mo.index) if cape is not None else np.nan
    # FINRA は前月分を翌月下旬に公表するため、月 M の判定には M-1 月分の前年比を使う
    # （動画の 2026-05=+53.3%・2026-10=+31.4% は、それぞれ FINRA の 4月分・9月分と一致）
    if margin is not None:
        yoy = margin.pct_change(12) * 100
        yoy.index = yoy.index + 1
        mo["margin"] = yoy.reindex(mo.index)
    else:
        mo["margin"] = np.nan
    for o in ov.itertuples():
        p = pd.Period(o.month, "M")
        if p in mo.index:
            if pd.notna(o.cape):
                mo.at[p, "cape"] = o.cape
            if pd.notna(o.margin_yoy):
                mo.at[p, "margin"] = o.margin_yoy
    # 当月はまだ確定しないので除く
    mo = mo[mo.index < pd.Timestamp(ndx.index[-1]).to_period("M")]
    bub = score_rows(mo, "bubble")

    # ---------- カード
    def card(key, df, label_date, extra=None):
        cfg = CFG[key]
        last = df.iloc[-1]
        mats = []
        for k, m in cfg["materials"].items():
            val = last.get(k) if not m.get("manual") else last.get(f"{k}_pt")
            mats.append({"key": k, "label": m["label"], "unit": m["unit"],
                         "value": r(val, 4 if k in ("fsi", "ratio") else 2),
                         "pt": r(last.get(f"{k}_pt"), 1), "manual": bool(m.get("manual")),
                         "p5": m.get("p5"), "p25": m.get("p25"), "dir": m.get("dir"),
                         "basis": m["basis"]})
        total = r(last["total"], 1)
        prev = r(df["total"].iloc[-2], 1) if len(df) > 1 else None
        status = ("シグナル点灯" if total is not None and total >= cfg["signal"]
                  else "平常")
        # 直近のシグナル
        sig = df[df["total"] >= cfg["signal"]]
        last_sig = label_date(sig.index[-1]) if len(sig) else None
        c = {"key": key, "name": cfg["name"], "freq": cfg["freq"], "max": cfg["max"],
             "signal": cfg["signal"], "score": total, "prev": prev, "status": status,
             "complete": bool(last["complete"]), "asof": label_date(df.index[-1]),
             "last_signal": last_sig, "materials": mats}
        if extra:
            c.update(extra)
        return c

    dd = lambda x: x.strftime("%Y-%m-%d")  # noqa: E731
    mm = lambda x: str(x)  # noqa: E731
    cards = [
        card("top", top, dd, {"ndx": r(ndx.iloc[-1], 2)}),
        card("panic", pan, dd),
        card("tide", tide, dd, {"eps_last": dd(eps_last) if eps_last is not None else None,
                                "eps_age_weeks": int((tide.index[-1] - eps_last).days // 7) if eps_last is not None else None}),
        card("bubble", bub, mm),
    ]

    # ---------- 履歴（直近2年）
    cut = ndx.index[-1] - pd.DateOffset(years=2)
    hist_daily = [{"d": dd(i), "ndx": r(ndx.get(i), 2), "top": r(top.at[i, "total"], 1),
                   "pan": r(pan.at[i, "total"], 1), "vix": r(d.at[i, "vix"], 2)}
                  for i in d.index if i >= cut]
    hist_weekly = [{"d": dd(i), "tide": r(row.total, 1), "rate": r(row.rate, 3)}
                   for i, row in tide.iterrows() if i >= cut]
    hist_monthly = [{"d": mm(i), "bubble": r(row.total, 1), "cape": r(row.cape, 2),
                     "margin": r(row.margin, 1), "dev": r(row.dev, 1)}
                    for i, row in bub.iterrows() if i.to_timestamp() >= cut - pd.DateOffset(years=1)]

    # ---------- 動画値との突き合わせ
    ref = reference_check(top, pan, tide, bub, d)

    return {
        "generated_at": datetime.now(JST).strftime("%Y-%m-%d %H:%M JST"),
        "data_date": dd(ndx.index[-1]),
        "cards": cards,
        "daily": hist_daily, "weekly": hist_weekly, "monthly": hist_monthly,
        "reference": ref,
        "errors": ERRORS,
        "sources": {
            "NDX・VIX・VIX3M": "Yahoo Finance（yfinance）",
            "STLFSI4・米10年実質金利(DFII10)": "FRED（セントルイス連銀）",
            "証拠金債務": "FINRA Margin Statistics",
            "シラーCAPE": (CAPE_SOURCE["name"] or "取得できず") + "（manual/overrides.csv があればそちらを優先）",
            "予想EPS修正ランプ": "手入力（manual/eps.csv）",
        },
    }


def reference_check(top, pan, tide, bub, d) -> dict:
    """reference/ の動画読み上げ値と、自前計算の点数・材料値を並べる"""
    refd = pd.read_csv(ROOT / "reference" / "daily.csv", parse_dates=["date"])
    rows, hit, n = [], 0, 0
    pairs = [("top", top, "top_dev", "dev"), ("top", top, "top_fsi", "fsi"), ("top", top, "top_rsi", "rsi2"),
             ("panic", pan, "pan_ratio", "ratio"), ("panic", pan, "pan_vix", "vix"), ("panic", pan, "pan_rsi", "rsi2")]
    for x in refd.itertuples():
        for model, df, rcol, k in pairs:
            vpt = getattr(x, f"{rcol}_pt")
            if pd.isna(vpt) or x.date not in df.index:
                continue
            raw_col = {"top_rsi": "top_rsi2", "pan_rsi": "pan_rsi2"}.get(rcol, rcol)
            vval = getattr(x, raw_col, np.nan)
            mine_v = df.at[x.date, k]
            mine_pt = df.at[x.date, f"{k}_pt"]
            ok = None if pd.isna(mine_pt) else bool(abs(mine_pt - vpt) < 0.01)
            if ok is not None:
                n += 1
                hit += ok
            rows.append({"d": x.date.strftime("%Y-%m-%d"), "model": CFG[model]["name"],
                         "label": CFG[model]["materials"][k]["label"],
                         "video_value": r(vval, 4), "mine_value": r(mine_v, 4),
                         "video_pt": float(vpt), "mine_pt": r(mine_pt, 1), "match": ok})
    totals = []
    for x in refd.itertuples():
        for model, df, col in [("top", top, "top_total"), ("panic", pan, "pan_total")]:
            v = getattr(x, col)
            if pd.notna(v) and x.date in df.index:
                totals.append({"d": x.date.strftime("%Y-%m-%d"), "model": model, "video": float(v),
                               "mine": r(df.at[x.date, "total"], 1)})
    refw = pd.read_csv(ROOT / "reference" / "weekly.csv", parse_dates=["week"])
    for x in refw.itertuples():
        totals.append({"d": x.week.strftime("%Y-%m-%d"), "model": "tide", "video": float(x.score),
                       "mine": r(tide.total.get(x.week), 1)})
    refm = pd.read_csv(ROOT / "reference" / "monthly.csv", dtype={"month": str})
    for x in refm.itertuples():
        p = pd.Period(x.month, "M")
        totals.append({"d": x.month, "model": "bubble", "video": float(x.score),
                       "mine": r(bub.total.get(p), 1) if p in bub.index else None})
    return {"materials": rows, "totals": totals, "hit": hit, "n": n}


def clean(o):
    """NaN を null に（JSON 用）"""
    if isinstance(o, float) and (math.isnan(o) or math.isinf(o)):
        return None
    if isinstance(o, dict):
        return {k: clean(v) for k, v in o.items()}
    if isinstance(o, list):
        return [clean(v) for v in o]
    return o


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--offline", type=Path)
    a = ap.parse_args()
    out = clean(build(a.offline))
    (ROOT / "data").mkdir(exist_ok=True)
    (ROOT / "data" / "dashboard.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    for c in out["cards"]:
        print(f"  {c['name']:<6} {c['score']}/{c['max']}  {c['status']}（{c['asof']}）")
    ref = out["reference"]
    print(f"  動画値との点数一致 {ref['hit']}/{ref['n']}")
    if out["errors"]:
        print("  取得失敗:", *out["errors"], sep="\n    ")
    return 0


if __name__ == "__main__":
    sys.exit(main())
