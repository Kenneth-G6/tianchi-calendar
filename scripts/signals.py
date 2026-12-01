"""旁证信号：官方逐日公报缺位时，用可证伪的物理信号做「预估」，官方入库后自动比对更正。

三条独立信号：
  S1 天池气象（Open-Meteo，42.0057N/128.0563E，海拔 2189m）——北坡天池能否开放的决定性物理约束是
     倒站车运营风速阈值，用 2026 年 272 天公报做分档校准，得到「阵风档 → 历史可游率」单调表；
  S2 票务（去哪儿主峰车票当日可订性，见 build.fetch_qunar_status）——官方售票系统当日是否仍在放票；
  S3 历史先验（分档率）——不是拍脑袋阈值，是从已核实公报反推的经验分布。

预估只写「估」，永不冒充官方结论；官方公报一旦入库，立即比对并在页面标注「已更正」。
"""
import datetime
import json
import os

CST = datetime.timezone(datetime.timedelta(hours=8))
LAT, LON, ELEV = 42.0057, 128.0563, 2189
API_FORECAST = "https://api.open-meteo.com/v1/forecast"
API_ARCHIVE = "https://archive-api.open-meteo.com/v1/archive"

SLOPES = ("n", "w", "s")
UP = {"OPEN", "OPEN_DELAY", "PARTIAL"}

# 各坡对「天池能否开放」最敏感的物理量不同：
#   北坡 —— 倒站车（越野车）上主峰，风力是第一约束，8 级以上即停运；
#   西坡 —— 区间车 + 1442 级台阶，清雪/结冰是第一约束，风影响次之；
#   南坡 —— 独立进山路，雨雾与道路结冰为主。
GUST_BINS = [(0, 40), (40, 55), (55, 70), (70, 90), (90, 120), (120, 999)]


def _parse_hourly(d, out=None):
    h = d["hourly"]
    out = out or {}
    for i, t in enumerate(h["time"]):
        day, hr = t[:10], int(t[11:13])
        if not (7 <= hr <= 17):
            continue
        o = out.setdefault(day, {"gust": 0.0, "wspd": 0.0, "snow": 0.0})
        o["gust"] = max(o["gust"], h["wind_gusts_10m"][i] or 0.0)
        o["wspd"] = max(o["wspd"], h["wind_speed_10m"][i] or 0.0)
        o["snow"] = max(o["snow"], h["snowfall"][i] or 0.0)
    dl = d.get("daily") or {}
    for i, day in enumerate(dl.get("time") or []):
        o = out.setdefault(day, {"gust": 0.0, "wspd": 0.0, "snow": 0.0})
        o["tmin"] = dl["temperature_2m_min"][i]
        o["tmax"] = dl["temperature_2m_max"][i]
        o["snow_day"] = dl["snowfall_sum"][i] or 0.0
    return out


def fetch_weather(past_days=8, forecast_days=3, timeout=30):
    """返回 {date: {gust, wspd, snow, tmin, tmax}}，均取 07–17 时（景区运营窗口）内的极值。"""
    import requests
    params = {
        "latitude": LAT, "longitude": LON, "elevation": ELEV,
        "hourly": "wind_gusts_10m,wind_speed_10m,snowfall,temperature_2m,precipitation",
        "daily": "temperature_2m_min,temperature_2m_max,snowfall_sum,precipitation_sum",
        "timezone": "Asia/Shanghai", "past_days": past_days, "forecast_days": forecast_days,
    }
    r = requests.get(API_FORECAST, params=params, timeout=timeout)
    r.raise_for_status()
    return _parse_hourly(r.json())


def fetch_archive(start, end, timeout=110):
    """历史再分析（ERA5），用于校准「阵风档→历史可游率」。archive 通常滞后 3–5 天。"""
    import requests
    params = {
        "latitude": LAT, "longitude": LON, "elevation": ELEV,
        "start_date": start, "end_date": end,
        "hourly": "wind_gusts_10m,wind_speed_10m,snowfall,temperature_2m,precipitation",
        "daily": "temperature_2m_min,temperature_2m_max,snowfall_sum,precipitation_sum",
        "timezone": "Asia/Shanghai",
    }
    r = requests.get(API_ARCHIVE, params=params, timeout=timeout)
    r.raise_for_status()
    return _parse_hourly(r.json())


def load_history(path, start, end, today, log=print):
    """磁盘缓存的全量历史气象，缺口才请求（避免每次 build 都打 archive）。"""
    hist = {}
    if os.path.exists(path):
        try:
            hist = json.load(open(path, encoding="utf-8"))
        except Exception:
            hist = {}
    # 用 archive 补齐 [start, min(end, today-4)] 的缺口（按缺口首尾一次请求）
    edge = (today - datetime.timedelta(days=4)).isoformat()
    lo = start
    need = [d for d in _daterange(start, min(end, edge)) if d not in hist]
    if need:
        try:
            got = fetch_archive(need[0], need[-1])
            hist.update(got)
            log(f"[wx] archive 补齐 {need[0]}~{need[-1]}（{len(got)} 天）")
        except Exception as e:  # noqa: BLE001
            log(f"[wx] archive 失败 {type(e).__name__}: {e}")
    # 最近 8 天用 forecast 覆盖（比 ERA5 更贴近实况，且 archive 有滞后）
    try:
        fresh = fetch_weather(past_days=8, forecast_days=3)
        for d, v in fresh.items():
            if d >= (today - datetime.timedelta(days=9)).isoformat():
                hist[d] = v
    except Exception as e:  # noqa: BLE001
        log(f"[wx] forecast 失败 {type(e).__name__}: {e}")
    try:
        json.dump(hist, open(path, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    except Exception:
        pass
    return hist


def build_calibration(day_status):
    """day_status: {date: {slope: status}}（仅含已核实公报日）。
    返回 {slope: [{lo,hi,n,play,rate}]}，以及各坡「阵风–可游」单调性检验值。
    """
    cal = {}
    for sk in SLOPES:
        rows = []
        pairs = []
        for lo, hi in GUST_BINS:
            n = play = 0
            for d, st in day_status.items():
                g = st.get("_gust")
                if g is None or not (lo <= g < hi):
                    continue
                s = st.get(sk) or "NO_RECORD"
                if s == "NO_RECORD":
                    continue
                n += 1
                if s in UP:
                    play += 1
            rows.append({"lo": lo, "hi": hi, "n": n, "play": play,
                         "rate": round(play / n * 100, 1) if n else None})
            if n:
                pairs.append((lo, play / n))
        # 单调性：低风档可游率应高于高风档（用加权线性相关判定）
        mono = None
        if len(pairs) >= 3:
            xs = [p[0] for p in pairs]
            ys = [p[1] for p in pairs]
            mx, my = sum(xs) / len(xs), sum(ys) / len(ys)
            num = sum((a - mx) * (b - my) for a, b in zip(xs, ys))
            den = (sum((a - mx) ** 2 for a in xs) ** 0.5) * (sum((b - my) ** 2 for b in ys) ** 0.5)
            mono = round(num / den, 3) if den else None
        cal[sk] = {"bins": rows, "corr": mono}
    return cal


def _south_offseason(date):
    """南景区季节性闭园窗口：10-17 → 次年 05-24（历年实际观测）。"""
    try:
        _, m, d = (int(x) for x in date.split("-"))
    except Exception:
        return False
    return (m, d) >= (10, 17) or (m, d) <= (5, 24)


def _bin_of(gust):
    for lo, hi in GUST_BINS:
        if lo <= gust < hi:
            return lo, hi
    return GUST_BINS[-1][0], GUST_BINS[-1][1]


def _daterange(a, b):
    d = datetime.date.fromisoformat(a)
    e = datetime.date.fromisoformat(b)
    while d <= e:
        yield d.isoformat()
        d += datetime.timedelta(days=1)


def estimate_one(sk, gust, wspd, snow_day, tmin, cal, qunar, qwin=None):
    """单坡预估。返回 (status, conf, basis_dict)"""
    lo, hi = _bin_of(gust)
    row = next((r for r in cal[sk]["bins"] if r["lo"] == lo), None)
    n, play, rate = (row or {}).get("n", 0), (row or {}).get("play", 0), (row or {}).get("rate")

    if not n:
        return "NO_RECORD", "低", {"why": "该风速档无历史样本，不做预估"}

    p = (rate if rate is not None else 50) / 100.0
    notes = [f"天池风场（ERA5/模型）07–17时最大阵风 {gust:.0f} km/h（{lo}–{hi} 档，历史 {n} 天可游 {play} 天 = {rate}%）"]

    # 降雪修正（西坡台阶/南坡道路对积雪更敏感）
    if snow_day and snow_day >= 3:
        adj = 0.25 if sk in ("w", "s") else 0.12
        p = p * (1 - adj)
        notes.append(f"当日新增积雪 {snow_day:.1f} cm，按 {int(adj*100)}% 折减")

    # 票务信号（仅北坡主峰车票）。注意：只有营业时段内（07:00–15:30）票务才带判据力；
    # 凌晨抓到的「今日可订」只是系统未做当日开关，傍晚抓到的「已停售」也只是过了 15:30 停售时间，均不计入。
    tk, tk_src = None, None
    if sk == "n" and ((qunar and qunar.get("ok")) or qwin):
        now_h = datetime.datetime.now(CST).strftime("%H:%M")
        inwin = bool(qunar and qunar.get("ok")) and "07:00" <= now_h < "15:30"
        if inwin:
            tk, tk_src = qunar.get("today_bookable"), "本次"
        elif qwin and qwin.get("bookable") in (True, False):
            # 当日营业窗口内曾抓到的票务读数要留存，不能因傍晚刷新而丢失判据力
            tk, tk_src = qwin["bookable"], f"留存 {qwin.get('at','')}"
        if tk is True:
            p = min(1.0, p + 0.12)
            notes.append(f"票务（{tk_src}）：营业时段内今日主峰票仍可订（+12%）")
        elif tk is False:
            p = max(0.0, p * 0.80)
            notes.append(f"票务（{tk_src}）：营业时段内今日主峰票已不可订（×0.80）")
        elif inwin:
            notes.append(f"票务抓取时刻 {now_h} 在判据窗口但无当日状态")
        else:
            notes.append(f"票务抓取时刻 {now_h} 不在判据窗口（07:00–15:30）且无窗口内留存，本次不计入")

    # 定性
    if p >= 0.70:
        s, conf = "OPEN", ("高" if n >= 20 else "中")
    elif p >= 0.50:
        s, conf = "OPEN", "中"
    elif p >= 0.30:
        s, conf = "UNCERTAIN", "低"
    elif p >= 0.10:
        s, conf = "CLOSED_TIANCHI", "中"
    else:
        s, conf = "CLOSED_TIANCHI", ("高" if n >= 20 else "中")
    basis = {"gust": round(gust, 1), "wspd": round(wspd or 0, 1), "snow": snow_day,
             "tmin": tmin, "p": round(p, 3), "n": n, "play": play, "rate": rate,
             "notes": notes, "bin": [lo, hi],
             "tk": tk, "tk_src": tk_src}
    return s, conf, basis


def estimate_day(date, wx, cal, day_status, qunar=None, qwin=None):
    """给缺失公报的一天出三坡预估。"""
    w = wx.get(date)
    if not w:
        return None
    out = {"date": date, "at": datetime.datetime.now(CST).strftime("%Y-%m-%d %H:%M"),
           "sn": None, "sw": None, "ss": None, "conf": {}, "sig": {}, "notes": {}}
    out["sig"] = {"gust": round(w.get("gust") or 0, 1), "wspd": round(w.get("wspd") or 0, 1),
                  "snow": w.get("snow_day"), "tmin": w.get("tmin"), "tmax": w.get("tmax")}
    for sk in SLOPES:
        if sk == "s" and _south_offseason(date):
            # 南景区每年 10 月中下旬起季节性闭园，次年 5 月下旬重开。
            # 此时段风场再大也不是「天池关闭」，不能套用分档率，否则整个冬天都在误标。
            out["ss"] = "CLOSED_SEASON"
            out["conf"]["s"] = "高"
            out["notes"]["s"] = {"notes": [
                "南景区季节性闭园（历年 10 月中下旬起、次年 5 月下旬重开），非当日天气导致"],
                "gust": round(w.get("gust") or 0, 1), "snow": w.get("snow_day")}
            continue
        s, conf, basis = estimate_one(sk, w.get("gust") or 0, w.get("wspd") or 0,
                                      w.get("snow_day") or 0, w.get("tmin"), cal, qunar, qwin)
        out["s" + sk] = s
        out["conf"][sk] = conf
        out["notes"][sk] = basis
    bn = out["notes"].get("n") or {}
    if bn.get("tk") in (True, False):
        # 留存窗口内读数，供同日傍晚刷新时继续沿用
        out["tkwin"] = ({"bookable": bn["tk"], "at": out["at"]}
                        if bn.get("tk_src") == "本次" else dict(qwin or {}))
    elif qwin:
        out["tkwin"] = dict(qwin)
    return out
