#!/usr/bin/env python3
"""S&P 500 / NASDAQ-100 / Russell 2000 구성종목 수익률 Top/Bottom 20 데이터 생성기.

출력: docs/data.json  (docs/index.html 대시보드가 읽음)
      인버스 ETF 탭용 수익률·순자산도 같은 파일의 "inverse" 항목에 기록 (분류 목록: docs/inverse_catalog.json)

데이터 소스
  - S&P 500 구성종목   : Wikipedia "List of S&P 500 companies" (실패 시 GitHub datasets CSV)
  - NASDAQ-100 구성종목: Wikipedia "List of NASDAQ-100 companies"
  - Russell 2000 구성종목: iShares Russell 2000 ETF(IWM) 보유종목 CSV (지수 공식 목록의 대용치)
  - 가격               : Yahoo Finance (yfinance), 배당·분할 반영 수정주가(auto_adjust)

수익률 정의
  - 1D : 기준일 종가 / 직전 거래일 종가 - 1
  - 1W/1M/3M/6M : 기준일 종가 / (기준일 - 1주/1·3·6개월) 이전 마지막 거래일 종가 - 1  (달력 기준)
"""
from __future__ import annotations

import datetime as dt
import io
import json
import os
import sys
import time
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import requests

TOP_N = 20
MIN_COVERAGE = 0.90          # 지수별 가격 수집률이 이보다 낮으면 실패 처리(기존 data.json 유지)
CHUNK = 150
SETTLE_ET = dt.time(17, 0)   # 뉴욕 시각 이 이전의 당일 봉은 미확정으로 간주
OUT = Path(__file__).resolve().parent.parent / "docs" / "data.json"
INV_CATALOG = OUT.parent / "inverse_catalog.json"   # 인버스 ETF 분류 목록(화면과 공용)
AUM_BUDGET_SEC = 240         # 순자산 조회에 쓰는 최대 시간(초과분은 이전 값 유지)

HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
                  "Chrome/126.0 Safari/537.36 us-market-dashboard/1.0"
}

URL_SP500_WIKI = "https://en.wikipedia.org/wiki/List_of_S%26P_500_companies"
URL_SP500_FALLBACK = ("https://raw.githubusercontent.com/datasets/"
                      "s-and-p-500-companies/main/data/constituents.csv")
URL_NDX_WIKI = "https://en.wikipedia.org/wiki/List_of_NASDAQ-100_companies"
URL_IWM = ("https://www.ishares.com/us/products/239710/"
           "ishares-russell-2000-etf/latest-holdings.csv")

PERIODS = [  # (키, 한글 라벨, 달력 오프셋 — None이면 직전 거래일)
    ("1D", "1일", None),
    ("1W", "1주", pd.DateOffset(weeks=1)),
    ("1M", "1개월", pd.DateOffset(months=1)),
    ("3M", "3개월", pd.DateOffset(months=3)),
    ("6M", "6개월", pd.DateOffset(months=6)),
]


def log(msg: str) -> None:
    print(msg, flush=True)


def http_get(url: str) -> str:
    last = None
    for attempt in range(3):
        try:
            r = requests.get(url, headers=HEADERS, timeout=60)
            r.raise_for_status()
            return r.text
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(3 * (attempt + 1))
    raise RuntimeError(f"GET 실패: {url} ({last})")


def yahoo_symbol(ticker: str) -> str:
    """BRK.B / 'MOG A' → BRK-B / MOG-A (Yahoo 표기)."""
    return ticker.strip().upper().replace(".", "-").replace(" ", "-").replace("/", "-")


def _frame(df: pd.DataFrame, tcol: str, ncol: str, scol: str | None) -> pd.DataFrame:
    out = pd.DataFrame({
        "ticker": df[tcol].astype(str).str.strip(),
        "name": df[ncol].astype(str).str.strip(),
        "sector": df[scol].astype(str).str.strip() if scol else "",
    })
    out = out[out["ticker"].str.len() > 0]
    out["yahoo"] = out["ticker"].map(yahoo_symbol)
    return out.drop_duplicates("yahoo").reset_index(drop=True)


# ---------------------------------------------------------------- 구성종목
def get_sp500() -> tuple[pd.DataFrame, str]:
    try:
        for t in pd.read_html(io.StringIO(http_get(URL_SP500_WIKI))):
            cols = [str(c) for c in t.columns]
            if "Symbol" in cols and "GICS Sector" in cols:
                df = _frame(t, "Symbol", "Security", "GICS Sector")
                if len(df) >= 490:
                    return df, URL_SP500_WIKI
        raise RuntimeError("S&P 500 표를 찾지 못함")
    except Exception as e:  # noqa: BLE001
        log(f"  [경고] Wikipedia S&P 500 실패 → GitHub CSV 대체 ({e})")
        t = pd.read_csv(io.StringIO(http_get(URL_SP500_FALLBACK)))
        df = _frame(t, "Symbol", "Security", "GICS Sector")
        if len(df) < 490:
            raise RuntimeError(f"S&P 500 구성종목 수 이상: {len(df)}")
        return df, URL_SP500_FALLBACK


def get_ndx() -> tuple[pd.DataFrame, str]:
    for t in pd.read_html(io.StringIO(http_get(URL_NDX_WIKI))):
        cols = [str(c) for c in t.columns]
        tcol = next((c for c in ("Ticker", "Symbol") if c in cols), None)
        ncol = next((c for c in ("Company", "Security") if c in cols), None)
        if tcol and ncol and 95 <= len(t) <= 110:
            scol = next((c for c in cols if "Industry" in c or "Sector" in c), None)
            return _frame(t, tcol, ncol, scol), URL_NDX_WIKI
    raise RuntimeError("NASDAQ-100 구성종목 표를 찾지 못함")


def parse_ishares_csv(text: str) -> tuple[pd.DataFrame, str]:
    lines = text.lstrip("﻿").splitlines()
    start = next((i for i, ln in enumerate(lines)
                  if ln.lstrip('﻿"').startswith("Ticker")), None)
    if start is None:
        raise RuntimeError("iShares CSV 헤더(Ticker)를 찾지 못함")
    asof = ""
    for ln in lines[:start]:
        if "Fund Holdings as of" in ln:
            asof = ln.split(",", 1)[1].replace('"', "").strip() if "," in ln else ""
    t = pd.read_csv(io.StringIO("\n".join(lines[start:])), dtype=str, on_bad_lines="skip")
    t.columns = [str(c).strip() for c in t.columns]
    t = t[t["Asset Class"].astype(str).str.strip() == "Equity"]
    t = t[t["Ticker"].notna() & ~t["Ticker"].astype(str).str.strip().isin(["-", "", "nan"])]
    return _frame(t, "Ticker", "Name", "Sector" if "Sector" in t.columns else None), asof


def get_r2000() -> tuple[pd.DataFrame, str]:
    df, asof = parse_ishares_csv(http_get(URL_IWM))
    if len(df) < 1500:
        raise RuntimeError(f"Russell 2000(IWM) 종목 수 이상: {len(df)}")
    log(f"  IWM 보유종목 기준일: {asof}")
    return df, URL_IWM


# ---------------------------------------------------------------- 가격
def _download_chunk(symbols: list[str]) -> pd.DataFrame:
    import yfinance as yf
    for attempt in range(3):
        try:
            df = yf.download(symbols, period="9mo", interval="1d", auto_adjust=True,
                             progress=False, threads=True, group_by="column")
            if df is not None and not df.empty:
                close = df["Close"]
                if isinstance(close, pd.Series):
                    close = close.to_frame(symbols[0])
                return close.dropna(axis=1, how="all")
        except Exception as e:  # noqa: BLE001
            log(f"  [경고] 다운로드 오류(시도 {attempt + 1}): {e}")
        time.sleep(5 * (attempt + 1))
    return pd.DataFrame()


def download_prices(symbols: list[str]) -> pd.DataFrame:
    frames: list[pd.DataFrame] = []

    def run(batch: list[str], size: int) -> None:
        for i in range(0, len(batch), size):
            part = _download_chunk(batch[i:i + size])
            if not part.empty:
                frames.append(part)
            log(f"  가격 수집 {min(i + size, len(batch))}/{len(batch)}")
            time.sleep(1)

    run(symbols, CHUNK)
    got = {c for f in frames for c in f.columns}
    missing = [s for s in symbols if s not in got]
    if missing:                                   # 누락분 1회 재시도
        log(f"  누락 {len(missing)}종목 재시도")
        time.sleep(10)
        run(missing, 50)

    if not frames:
        raise RuntimeError("가격 데이터를 전혀 받지 못함 (Yahoo 차단 가능성)")
    prices = pd.concat(frames, axis=1)
    prices = prices.loc[:, ~prices.columns.duplicated()]
    idx = pd.to_datetime(prices.index)
    if idx.tz is not None:
        idx = idx.tz_localize(None)
    prices.index = idx.normalize()
    prices = prices[~prices.index.duplicated(keep="last")].sort_index()
    return prices.apply(pd.to_numeric, errors="coerce")


def _pending_close(symbol: str) -> tuple[dt.date, float] | None:
    """Yahoo 차트 메타의 (정규장 최종 체결일[뉴욕], 정규장 종가). 실패 시 None.

    장 마감 후 몇 시간 동안 Yahoo 일봉의 당일 종가가 비어(null) 있는 경우가 있는데,
    이때도 메타의 regularMarketPrice에는 정규장 종가가 들어 있다.
    """
    try:
        import yfinance as yf
        m = yf.Ticker(symbol).get_history_metadata()
        price, t = m.get("regularMarketPrice"), m.get("regularMarketTime")
        if price is None or t is None:
            return None
        ts = pd.Timestamp(t, unit="s", tz="UTC") if isinstance(t, (int, float)) else pd.Timestamp(t)
        if ts.tzinfo is None:
            ts = ts.tz_localize("UTC")
        price = float(price)
        if not price > 0:
            return None
        return ts.tz_convert("America/New_York").date(), price
    except Exception:  # noqa: BLE001
        return None


def _settled_today(now_ny: dt.datetime | None = None) -> dt.date | None:
    """지금이 평일 장 마감(SETTLE_ET) 이후이면 오늘(뉴욕) 날짜, 아니면 None."""
    now_ny = now_ny or dt.datetime.now(ZoneInfo("America/New_York"))
    return now_ny.date() if now_ny.weekday() < 5 and now_ny.time() >= SETTLE_ET else None


def fill_pending_close(prices: pd.DataFrame, now_ny: dt.datetime | None = None) -> pd.DataFrame:
    """장 마감 후인데 당일 일봉 종가가 아직 비어 있으면 정규장 종가(차트 메타)로 채운다."""
    today = _settled_today(now_ny)
    if today is None:
        return prices
    day = pd.Timestamp(today)
    have = float(prices.loc[day].notna().mean()) if day in prices.index else 0.0
    if have >= 0.5:
        return prices
    probe = _pending_close("SPY")
    if not probe or probe[0] != today:
        log(f"  당일({today}) 종가 없음 · 정규장 체결 기록도 없음 → 휴장일로 보고 직전 거래일 사용")
        return prices
    log(f"  당일({today}) 일봉 종가 미확정(보유율 {have:.0%}) → 정규장 종가로 보완")
    from concurrent.futures import ThreadPoolExecutor
    symbols = list(prices.columns)
    found: dict[str, tuple[dt.date, float]] = {}
    todo = symbols
    for workers, wait in ((8, 0), (4, 20), (2, 40), (2, 60)):   # 요청 제한(429) 대비: 실패분만 느리게 재시도
        if not todo:
            break
        if wait:
            log(f"  미응답 {len(todo)}종목 {wait}초 후 재시도")
            time.sleep(wait)
        with ThreadPoolExecutor(max_workers=workers) as ex:
            for sym, res in zip(todo, list(ex.map(_pending_close, todo))):
                if res:
                    found[sym] = res
        todo = [x for x in todo if x not in found]
    results = [found.get(x) for x in symbols]
    prices = prices.copy()
    if day not in prices.index:
        prices.loc[day] = float("nan")
        prices = prices.sort_index()
    filled = 0
    for sym, res in zip(symbols, results):
        if res and res[0] == today and pd.isna(prices.at[day, sym]):
            prices.at[day, sym] = res[1]
            filled += 1
    log(f"  정규장 종가 보완 {filled}/{len(symbols)}종목")
    return prices


def settle_asof(prices: pd.DataFrame, now_ny: dt.datetime | None = None) -> pd.DataFrame:
    """장중 미확정 봉 제거 + 과반 종목에 종가가 있는 마지막 날짜까지 자르기."""
    now_ny = now_ny or dt.datetime.now(ZoneInfo("America/New_York"))
    if prices.index[-1].date() == now_ny.date() and now_ny.time() < SETTLE_ET:
        log("  장 마감 전 실행 → 당일 미확정 봉 제외")
        prices = prices.iloc[:-1]
    cover = prices.notna().mean(axis=1)
    valid = cover[cover >= 0.5]
    if valid.empty:
        raise RuntimeError("유효한 거래일이 없음")
    return prices.loc[:valid.index[-1]]


def compute_returns(prices: pd.DataFrame) -> tuple[pd.DataFrame, dict[str, str], pd.Series]:
    """반환: (종목×기간 수익률 %, 기간별 비교 기준일, 기준일 종가)."""
    idx = prices.index
    asof = idx[-1]
    last = prices.loc[asof]                       # 기준일 종가가 없는 종목은 NaN → 제외
    filled = prices.ffill(limit=5)                # 비교 기준일의 단발성 결측만 보정
    rets, bases = {}, {}
    for key, _label, offset in PERIODS:
        if offset is None:
            base = idx[-2]
        else:
            prior = idx[idx <= asof - offset]
            if len(prior) == 0:
                raise RuntimeError(f"{key} 계산에 필요한 과거 데이터 부족")
            base = prior[-1]
        rets[key] = (last / filled.loc[base] - 1.0) * 100.0
        bases[key] = base.strftime("%Y-%m-%d")
    return pd.DataFrame(rets), bases, last


def build_index(meta: pd.DataFrame, rets: pd.DataFrame, last: pd.Series) -> dict:
    meta = meta.set_index("yahoo")
    have = [s for s in meta.index if s in rets.index and pd.notna(last.get(s))]
    sub = rets.loc[have]

    def rows(series: pd.Series) -> list[dict]:
        return [{
            "t": meta.at[s, "ticker"], "y": s, "n": meta.at[s, "name"],
            "s": meta.at[s, "sector"], "c": round(float(last[s]), 2), "r": round(float(v), 2),
        } for s, v in series.items()]

    top, bottom, stats = {}, {}, {}
    for key, _label, _off in PERIODS:
        col = sub[key].dropna()
        top[key] = rows(col.nlargest(TOP_N))
        bottom[key] = rows(col.nsmallest(TOP_N))
        stats[key] = {
            "n": int(col.size),
            "median": round(float(col.median()), 2) if col.size else None,
            "up": int((col > 0).sum()),
            "down": int((col < 0).sum()),
        }
    missing = sorted(meta.at[s, "ticker"] for s in meta.index if s not in have)
    return {"constituents": int(len(meta)), "priced": int(len(have)),
            "missing": missing, "stats": stats, "top": top, "bottom": bottom}


# ---------------------------------------------------------------- 인버스 ETF
def load_inverse_catalog() -> list[dict]:
    """docs/inverse_catalog.json의 상품 목록. 없거나 깨져 있으면 빈 목록(본 집계에는 영향 없음)."""
    try:
        items = json.loads(INV_CATALOG.read_text(encoding="utf-8"))["items"]
        return [i for i in items if i.get("t")]
    except Exception as e:  # noqa: BLE001
        log(f"  [경고] 인버스 목록을 읽지 못함 → 인버스 탭 데이터 생략 ({e})")
        return []


def _total_assets(symbol: str) -> float | None:
    """Yahoo 기준 순자산(달러). 실패 시 None."""
    try:
        import yfinance as yf
        info = yf.Ticker(symbol).info or {}
        v = info.get("totalAssets") or info.get("netAssets")
        v = float(v) if v is not None else None
        return v if v and v > 0 else None
    except Exception:  # noqa: BLE001
        return None


def fetch_aum(symbols: list[str]) -> dict[str, float]:
    """순자산(백만 달러). 일부·전부 실패해도 예외를 내지 않는다."""
    from concurrent.futures import ThreadPoolExecutor, wait
    out: dict[str, float] = {}
    if not symbols:
        return out
    ex = ThreadPoolExecutor(max_workers=4)
    futs = {ex.submit(_total_assets, s): s for s in symbols}
    done, pending = wait(futs, timeout=AUM_BUDGET_SEC)
    for f in done:
        v = f.result()
        if v:
            out[futs[f]] = round(v / 1e6, 2)
    for f in pending:
        f.cancel()
    ex.shutdown(wait=False, cancel_futures=True)
    return out


def build_inverse(items: list[dict], rets: pd.DataFrame, last: pd.Series, asof: str,
                  aum: dict[str, float], prev: dict | None) -> dict:
    """인버스 ETF별 종가·기간 수익률·순자산. 순자산은 새 값 → 직전 data.json 값 순으로 사용."""
    prev_rows = (prev or {}).get("rows", {}) if isinstance(prev, dict) else {}
    rows: dict[str, dict] = {}
    priced = 0
    for it in items:
        t, y = it["t"], yahoo_symbol(it["t"])
        row: dict = {}
        if y in rets.index and pd.notna(last.get(y)):
            row["c"] = round(float(last[y]), 2)
            row["r"] = {k: (round(float(rets.at[y, k]), 2) if pd.notna(rets.at[y, k]) else None)
                        for k, _lb, _off in PERIODS}
            priced += 1
        if y in aum:
            row["a"], row["ad"] = aum[y], asof
        elif isinstance(prev_rows.get(t), dict) and prev_rows[t].get("a"):
            row["a"], row["ad"] = prev_rows[t]["a"], prev_rows[t].get("ad")
        if row:
            rows[t] = row
    return {"count": len(items), "priced": priced, "aum_live": len(aum), "rows": rows}


def latest_settled_date() -> str | None:
    """SPY 일봉으로 확정된 최근 거래일(YYYY-MM-DD)을 확인. 실패 시 None."""
    try:
        import yfinance as yf
        df = yf.download(["SPY"], period="10d", interval="1d", auto_adjust=True, progress=False)
        idx = pd.to_datetime(df["Close"].dropna(how="all").index)
        if idx.tz is not None:
            idx = idx.tz_localize(None)
        idx = idx.normalize()
        now_ny = dt.datetime.now(ZoneInfo("America/New_York"))
        if len(idx) and idx[-1].date() == now_ny.date() and now_ny.time() < SETTLE_ET:
            idx = idx[:-1]
        today = _settled_today(now_ny)
        if today and (not len(idx) or idx[-1].date() < today):
            probe = _pending_close("SPY")      # 일봉 종가는 비어 있어도 정규장은 끝난 경우
            if probe and probe[0] == today:
                return today.strftime("%Y-%m-%d")
        return idx[-1].strftime("%Y-%m-%d") if len(idx) else None
    except Exception as e:  # noqa: BLE001
        log(f"  [경고] 최근 거래일 확인 실패 → 전체 수집 진행 ({e})")
        return None


def already_current() -> bool:
    if os.environ.get("FORCE"):
        return False
    try:
        stored = json.loads(OUT.read_text(encoding="utf-8"))
        have = stored.get("asof")
    except Exception:  # noqa: BLE001
        return False
    if INV_CATALOG.exists() and "inverse" not in stored:
        log("[확인] 인버스 탭 데이터가 아직 없음 → 수집 진행")
        return False
    latest = latest_settled_date()
    log(f"[확인] 저장된 기준일 {have} / 확정된 최근 거래일 {latest}")
    return bool(latest) and have is not None and have >= latest


def main() -> int:
    if already_current():
        log("[생략] 이미 최신 기준일 데이터임")
        return 0
    universe = [
        ("sp500", "S&P 500", get_sp500, "Wikipedia"),
        ("ndx100", "NASDAQ 100", get_ndx, "Wikipedia"),
        ("r2000", "Russell 2000", get_r2000, "iShares IWM 보유종목"),
    ]
    metas: dict[str, pd.DataFrame] = {}
    sources: dict[str, str] = {}
    for key, label, fn, _src in universe:
        log(f"[구성종목] {label}")
        metas[key], sources[key] = fn()
        log(f"  {len(metas[key])}종목")

    inv_items = load_inverse_catalog()
    inv_syms = sorted({yahoo_symbol(i["t"]) for i in inv_items})
    log(f"[인버스] 분류 목록 {len(inv_items)}종목")

    index_syms = set().union(*(m["yahoo"] for m in metas.values()))
    symbols = sorted(index_syms | set(inv_syms))
    log(f"[가격] 총 {len(symbols)}종목 다운로드")
    prices = download_prices(symbols)
    inv_only = [c for c in prices.columns if c not in index_syms]
    core = settle_asof(fill_pending_close(prices.drop(columns=inv_only)))   # 기준일은 지수 구성종목으로만 판정
    extra = prices[inv_only].reindex(core.index)
    if inv_only and _settled_today() == core.index[-1].date():              # 당일 종가가 빈 인버스 종목 보완
        for sym in [c for c in inv_only if pd.isna(extra.at[core.index[-1], c])]:
            res = _pending_close(sym)
            if res and res[0] == core.index[-1].date():
                extra.at[core.index[-1], sym] = res[1]
    prices = pd.concat([core, extra], axis=1)
    rets, bases, last = compute_returns(prices)
    asof = prices.index[-1].strftime("%Y-%m-%d")

    indices, failed = {}, []
    for key, label, _fn, src in universe:
        d = build_index(metas[key], rets, last)
        d.update({"label": label, "source": src, "source_url": sources[key]})
        indices[key] = d
        cov = d["priced"] / d["constituents"]
        log(f"[결과] {label}: {d['priced']}/{d['constituents']} ({cov:.1%})")
        if cov < MIN_COVERAGE:
            failed.append(label)
    if failed:
        log(f"[실패] 가격 수집률 {MIN_COVERAGE:.0%} 미만: {failed} → data.json 갱신하지 않음")
        return 1

    inverse = None
    if inv_items:
        try:
            prev = json.loads(OUT.read_text(encoding="utf-8")).get("inverse")
        except Exception:  # noqa: BLE001
            prev = None
        try:
            log(f"[인버스] 순자산 조회 {len(inv_syms)}종목")
            aum = fetch_aum(inv_syms)
            inverse = build_inverse(inv_items, rets, last, asof, aum, prev)
            log(f"[결과] 인버스 ETF: 가격 {inverse['priced']}/{inverse['count']} · 순자산 신규 {inverse['aum_live']}")
        except Exception as e:  # noqa: BLE001
            log(f"  [경고] 인버스 집계 실패 → 이전 값 유지 ({e})")
            inverse = prev

    payload = {
        "asof": asof,
        "generated_utc": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "top_n": TOP_N,
        "periods": [{"key": k, "label": lb, "base": bases[k]} for k, lb, _ in PERIODS],
        "indices": indices,
    }
    if inverse:
        payload["inverse"] = inverse
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False),
                   encoding="utf-8")
    log(f"[완료] 기준일 {asof} → {OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
