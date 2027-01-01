#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
长白山北景区天池逐日开放台账 · 构建脚本

流程：抓取「长白山发布」澎湃号每日《今日长白山》公报 -> 规则解析北景区天池状态
      -> 合并历史锚点与媒体公告 -> 生成逐日日历 index.html

设计要点：
  * 增量抓取：已抓过的 contId 不重复请求，data/dailies.json 为缓存
  * 容错：网络/接口失败时保留旧数据继续渲染，不使 CI 失败
  * 口径：区分「景点关闭 / 景区整体关闭 / 车辆停运 / 中途停检 / 待定 / 开放」
"""
import json, os, re, sys, time, datetime
from collections import Counter
import requests

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "data")
DAILIES = os.path.join(DATA, "dailies.json")
ANCHORS = os.path.join(DATA, "anchors.json")
TPL = os.path.join(ROOT, "scripts", "template.html")
OUT = os.path.join(ROOT, "index.html")

PPH_ID = "111214"
START_DATE = datetime.date(2023, 11, 9)
LIST_STOP_BEFORE = datetime.date(2023, 9, 1)   # 全量模式的停止线
LOOKBACK_DAYS = 14                                  # 增量模式回看天数（容错漏跑）
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/120.0 Safari/537.36",
    "Referer": "https://m.thepaper.cn/",
}

# 交叉验证：票务平台侧写。天池主峰车票与天池开放强绑定——主峰停运当天官方会停止售票/退票，
# 因此“某日主峰车票可订”可作为官方公报缺失时的独立信号（预期开放，不等于当天实际）。
QUNAR_URL = "https://touch.piao.qunar.com/touch/detail.htm?id=9462"
CROSSCHECK = os.path.join(DATA, "crosscheck.json")
CST = datetime.timezone(datetime.timedelta(hours=8))

# 单篇核查（历史段可直接取到的公报）
ANCHOR_IDS = [
    29952376, 30089460, 30126949, 30236005, 30480602, 30610720, 30734091,
    32095658, 32102722, 32130996, 32177675, 32532349, 32908900, 34213321,
    34283817, 34376421, 34432878,
]

# 媒体公告（仅作为“该日确已关闭”的最低确认，不作频率推断）
MEDIA = [
    ("2023-11-06", "CLOSED_AREA", "北、西景区全天关闭", "澎湃新闻"),
    ("2023-11-26", "CLOSED_TIANCHI", "北、西景区天池景点全天关闭（大风降雪）", "光明网"),
    ("2023-12-02", "CLOSED_TIANCHI", "北、西景区天池景点全天关闭（积雪结冰）", "今日头条·平安吉林"),
    ("2023-12-03", "CLOSED_TIANCHI", "北、西景区天池景点全天关闭（积雪结冰）", "腾讯新闻"),
    ("2023-12-15", "CLOSED_AREA", "北、西景区全天关闭（持续降雪、道路结冰）", "城市晚报"),
    ("2023-12-19", "CLOSED_TIANCHI", "北、西天池景点全天关闭（主峰大风、路面积雪结冰）", "光明网"),
    ("2024-02-12", "CLOSED_AREA", "早7时天池关闭；中午升级为北景区全天关闭", "光明网"),
    ("2024-02-13", "CLOSED_TIANCHI", "北、西天池+北景区谷底森林全天关闭，全价票半价（瞬间风力10级）", "央视网"),
    ("2024-05-05", "CLOSED_TIANCHI", "北、西天池景点全天关闭（主峰降雪）", "央视网 / 金羊网"),
    ("2024-05-31", "CLOSED_TIANCHI", "北景区天池景点全天关闭（大雾降雪）", "中国吉林网"),
    ("2024-06-01", "CLOSED_TIANCHI", "北景区天池景点全天关闭（公路栈道积雪结冰）", "中国吉林网 / 光明网"),
    ("2024-08-11", "CLOSED_TIANCHI", "北景区天池景点全天关闭（中雨、7-8级风、大雾）", "环球网"),
    ("2025-05-01", "CLOSED_TIANCHI", "北、南天池关闭，西景区关闭；当日 10:46、11:12 两次停检公告", "海报新闻 / 极目新闻"),
    ("2025-05-02", "CLOSED_TIANCHI", "北、南天池关闭（主峰降雪、栈道结冰）", "海报新闻 / 极目新闻"),
    ("2025-10-27", "CLOSED_AREA", "北、西景区全天关闭（降雪、栈道公路结冰）", "光明网"),
]

BOILER_RE = re.compile(
    "|".join(["视天气情况随时关闭", "视天气情况随时停运", "视天气情况随时开放",
              "随时关闭", "随时停运", "视天气情况"]))

REASON_RULES = [
    ("大风", r"\d+[-~～]?\d*级|风力|大风|阵风|偏西风|西北风|西南风"),
    ("降雪", r"降雪|中雪|大雪|小雪|阵雪|雨夹雪|风吹雪|风飘雪"),
    ("结冰/积雪", r"结冰|积雪|冰冻"),
    ("大雾/能见度", r"大雾|能见度"),
    ("降雨", r"中雨|大雨|小雨|降雨"),
    ("极寒", r"体感温度-|极寒|冻伤"),
    ("设施维修", r"维修|倒树|基础设施|维护"),
]
PLAY = {"OPEN", "OPEN_DELAY", "PARTIAL"}
BLOCK = {"CLOSED_TIANCHI", "CLOSED_AREA", "VEHICLE_STOP", "PARTIAL", "UNCERTAIN",
         "CLOSED_SEASON", "CLOSED_REPAIR"}

# 三坡（同一篇公报里分段播报，北、西逐日播报，南多为季节性闭园）
SLOPES = ("n", "w", "s")
SLOPE_LABEL = {"n": "北景区", "w": "西景区", "s": "南景区"}


# ----------------------------- 抓取 -----------------------------
def list_articles(max_pages=40, stop_before=None):
    """按 startTime 游标回翻政务号文章列表。

    stop_before: 翻到比该日期更早的条目即停（增量模式用，避免每次扫全量）。
    """
    out, cursor = [], None
    limit = stop_before or LIST_STOP_BEFORE
    for _ in range(max_pages):
        body = {"pphId": PPH_ID, "pageNum": 1, "pageSize": 50}
        if cursor:
            body["startTime"] = cursor
        r = requests.post("https://api.thepaper.cn/contentapi/cont/pph/gov",
                          headers=HEADERS, json=body, timeout=25)
        j = r.json()
        d = j.get("data") or {}
        lst = d.get("list") or []
        out.extend(lst)
        cursor = d.get("startTime")
        oldest = min((x.get("publishTime") or "9")[:10] for x in lst) if lst else "9"
        if not d.get("hasNext") or not lst or not cursor:
            break
        try:
            if datetime.date.fromisoformat(oldest) < limit:
                break
        except ValueError:
            pass
        time.sleep(0.2)
    return out


def clean_html(h):
    h = re.sub(r"<br\s*/?>", "\n", h)
    h = re.sub(r"</p>|</div>|</section>", "\n", h)
    h = re.sub(r"<[^>]+>", "", h)
    h = h.replace("&nbsp;", " ").replace("&amp;", "&").replace("&quot;", '"').replace("&#39;", "'")
    return re.sub(r"\n{2,}", "\n", h).strip()


def fetch_detail(cid):
    r = requests.get(f"https://api.thepaper.cn/contentapi/article/mdetail/{cid}",
                     headers=HEADERS, params={"contId": cid}, timeout=25)
    d = r.json()["data"]["contentDetail"]
    return {
        "contId": str(cid),
        "title": d.get("name") or "",
        "pub": d.get("pubTime") or "",
        "text": clean_html(d.get("content") or "")[:6000],
        "url": f"https://m.thepaper.cn/newsDetail_forward_{cid}",
    }


# ----------------------------- 解析 -----------------------------
def north_text(text):
    ps = [p.strip() for p in re.split(r"\n", text or "") if p.strip()]
    hit = [p for p in ps if ("北景区" in p) or ("北、西景区" in p) or ("北，西景区" in p)]
    if not hit:
        hit = [p for p in ps if "天池" in p and ("关闭" in p or "开放" in p)]
    return " ".join(hit)


def classify(raw):
    j = BOILER_RE.sub("", raw).replace("小天池", "小水池")   # 小天池是独立景点，别当成天池
    if not raw.strip():
        return "NO_RECORD", "无北景区段落"
    if re.search(r"天池(景点|主峰景点)[^。，]{0,8}(全天关闭|关闭|暂停游览|暂停开放)", j) or \
       re.search(r"天池[^。，]{0,6}景点(全天)?关闭", j) or \
       re.search(r"天池(主峰)?[^。]{0,15}(全天关闭|暂停游览)", j):
        return "CLOSED_TIANCHI", "天池景点关闭 / 暂停游览"
    if re.search(r"不具备安全运营条件[^。]{0,12}(全天关闭|全天暂停开放)", j) or \
       re.search(r"北(、西)?景区[^。]{0,30}(全天关闭|全天停运|全天暂停开放)", j) or \
       re.search(r"北(、西)?景区[^。]{0,25}不具备安全运营条件[^。]{0,12}(全天关闭|今日关闭|全天暂停开放|全天停运)", j):
        return "CLOSED_AREA", "北景区整体关闭 / 停运"
    if re.search(r"天池(车辆|主峰车辆|主峰车)[^。]{0,30}(停运|停止运营|暂停运营)", j):
        return "VEHICLE_STOP", "天池车辆停运（景点未明示关闭）"
    if re.search(r"天池[^。]{0,25}\d{1,2}(?:时\d{1,2}分|[：:.．]\d{2})\s*停止检票", j) or \
       re.search(r"天池[^。]{0,12}停止检票", j):
        return "PARTIAL", "天池中途停止检票"
    if re.search(r"北(、西)?景区[^。]{0,25}\d{1,2}(?:时\d{1,2}分|[：:.．]\d{2})\s*停止检票", j):
        return "PARTIAL", "北景区中途停止检票"
    if re.search(r"是否开放[^。]{0,8}(?:确定|而定|待定)", j) or \
       re.search(r"视(?:清雪进度|天气情况)[^。]{0,6}(?:确定|而定)", j):
        return "UNCERTAIN", "是否开放视天气 / 清雪进度确定"
    if re.search(r"天池[^。]{0,25}(开始检票|延缓|推迟)", j) or \
       re.search(r"预计\s*\d{1,2}(?:时\d{1,2}分|[：:.．]\d{2})\s*(?:分)?\s*(?:通车|运营|开放)", j) or \
       re.search(r"\d{1,2}(?:时\d{1,2}分|[：:.．]\d{2})\s*分?\s*(?:通车|开始运营)", j):
        return "OPEN_DELAY", "天池延迟 / 限时开放"
    if re.search(r"天池[^。]{0,25}(正常开放|开放)", j) or \
       (re.search(r"天池、", j) and re.search(r"正常开放", j)):
        return "OPEN", "天池正常开放"
    if re.search(r"(正常开放|开放)", j):
        return "OPEN_OTHER", "仅其他景点给出口径"
    return "UNKNOWN", "未识别"


def split_slopes(text):
    """把《今日长白山》正文按三坡切段。

    官方体例：`X月X日长白山北景区：…` → `X月X日长白山西景区：…` → `长白山南景区：…`
    → `长白山气象台发布…`（气温、指数、公交等噪声都在末段之后，切掉即可）。
    """
    t = " ".join(re.sub(r"\s+", " ", text or "").split())
    mn = re.search(r"长白山北景区[：:]", t)
    mw = re.search(r"长白山西景区[：:]", t)
    ms = re.search(r"长白山南景区[：:]", t)
    # 末段结束线：新版体例用“长白山气象台发布”，旧版（2025 年前）用“预计X日白天…”
    me = re.search(r"长白山气象台|预计\s*\d{1,2}\s*日白天", t)
    out = {}
    if mn and mw and mw.start() > mn.end():
        out["n"] = t[mn.end():mw.start()].strip()
    if mw and ms and ms.start() > mw.end():
        out["w"] = t[mw.end():ms.start()].strip()
    if ms:
        out["s"] = t[ms.end():(me.start() if me and me.start() > ms.end() else len(t))].strip()
    return out


def classify_west(raw):
    """西坡：天池景点在海拔高处，单独停游；其余景点（锦江大峡谷等）常开。"""
    j = BOILER_RE.sub("", raw or "").replace("小天池", "小水池")
    if not j.strip():
        return "NO_RECORD", "无西景区段落"
    if re.search(r"西景区[^。]{0,40}不具备安全运营条件[^。]{0,20}(全天暂停开放|暂停开放|全天关闭)", j) or \
       re.search(r"西景区[^。]{0,30}(全天关闭|全天暂停开放)", j) or \
       re.search(r"不具备安全运营条件[^。]{0,12}(全天关闭|全天暂停开放)", j):
        return "CLOSED_AREA", "西景区整体关闭"
    if re.search(r"西景区[^。]{0,50}停止检票", j):
        return "PARTIAL", "西景区中途停止检票"
    if re.search(r"天池景点[^。]{0,12}(暂停游览|全天关闭|关闭)", j) or \
       re.search(r"天池[^。]{0,10}(暂停游览|全天关闭)", j):
        return "CLOSED_TIANCHI", "西坡天池景点关闭"
    if re.search(r"天池车辆[^。]{0,30}(停运|暂停运营)", j):
        return "VEHICLE_STOP", "西坡天池车辆停运"
    if re.search(r"预计延缓\s*\d+\s*分钟开放", j) or re.search(r"清理积雪[^。]{0,25}延缓", j):
        return "OPEN_DELAY", "西坡延缓 / 限时开放"
    if re.search(r"天池[^。]{0,12}(正常开放|暂时开放)", j) or "天池、锦江大峡谷" in j or \
       re.search(r"天池[、，][^。]{0,25}(正常开放|暂时开放)", j):
        return "OPEN", "西坡天池正常开放"
    if re.search(r"正常开放", j):
        return "OPEN_OTHER", "仅其他景点给出口径"
    return "UNKNOWN", "未识别"


def classify_south(raw):
    """南坡：每年 5 月中—10 月开放，其余时间为季节性闭园；开季后逐日播报。"""
    j = BOILER_RE.sub("", raw or "").replace("小天池", "小水池")
    if not j.strip():
        return "NO_RECORD", "无南景区段落"
    if ("季节性闭园" in j) or ("季节性关闭" in j) or ("实行季节性" in j):
        return "CLOSED_SEASON", "南坡季节性闭园（每年 5 月中—10 月开放）"
    if re.search(r"将于[^。]{0,20}开放", j):
        return "CLOSED_SEASON", "南坡尚未到开放日"
    if re.search(r"(山体滑坡|临时关闭|抢修施工)", j):
        return "CLOSED_REPAIR", "南坡抢修 / 临时关闭"
    if re.search(r"不具备安全运营条件[^。]{0,15}(全天暂停|全天关闭)", j) or \
       re.search(r"南景区[^。]{0,15}(暂停游览|全天暂停开放|全天关闭)", j):
        return "CLOSED_AREA", "南景区整体关闭"
    if re.search(r"天池[^。]{0,12}(暂停游览|全天关闭|关闭)", j):
        return "CLOSED_TIANCHI", "南坡天池景点关闭"
    if re.search(r"停止检票", j):
        return "PARTIAL", "南坡中途停止检票"
    if re.search(r"预计延缓\s*\d+\s*分钟开放", j):
        return "OPEN_DELAY", "南坡延缓开放"
    if re.search(r"正常开放", j):
        return "OPEN", "南坡正常开放"
    return "UNKNOWN", "未识别"


def classify_slope(raw, slope):
    if slope == "n":
        return classify(raw)
    if slope == "w":
        return classify_west(raw)
    return classify_south(raw)


def build_record(raw_text, title, pub, cid, src, url, level):
    segs = split_slopes(raw_text)
    raw = segs.get("n") or north_text(raw_text)
    st, why = classify(raw)
    rs = [n for n, p in REASON_RULES if st in BLOCK and re.search(p, raw)]
    # 三坡：同一篇公报里各自判定，missing 段落按 NO_RECORD 留空
    slopes = {}
    for sl in SLOPES:
        sst, swhy = classify_slope(segs.get(sl, ""), sl)
        rs2 = [n for n, p in REASON_RULES if sst in BLOCK and re.search(p, segs.get(sl, ""))]
        slopes[sl] = dict(s=sst, w=swhy, r=rs2, g=(segs.get(sl) or "")[:140])
    m = re.search(r"(\d{1,2})月(\d{1,2})日", title or "")
    mo, da = (int(m.group(1)), int(m.group(2))) if m else (None, None)
    y = int(pub[:4]) if pub else None
    if y and mo and pub and mo - int(pub[5:7]) >= 6:
        y -= 1
    return dict(contId=str(cid), title=title, pub=pub, year=y, month=mo, day=da,
                status=st, why=why, reason=rs, north=raw[:400], src=src, url=url, level=level,
                slopes=slopes)


# ----------------------------- 主流程 -----------------------------
def fetch_qunar_status(today=None):
    """票务平台侧写：解析“天池主峰车票”的可订日期，作为官方公报之外的独立交叉验证信号。

    口径说明：
      * 「某日主峰车票可订」= 官方系统仍在该日售票 → 预期天池开放（不是当日实际状态）
      * 「今日不可订」在售票时段内（<15:30）是强信号（主峰停运/停售）；
        在 18:00 之后抓，票已停售，不可据此判关闭，只记录事实。
    """
    now_cst = datetime.datetime.now(CST)
    today = today or now_cst.date()
    out = {
        "ok": False, "bookable": [], "today_bookable": None,
        "tomorrow_bookable": None, "past_sale_cutoff": now_cst.strftime("%H:%M") >= "15:30",
        "checked_at": now_cst.strftime("%Y-%m-%d %H:%M"), "err": "",
    }
    try:
        r = requests.get(QUNAR_URL, timeout=25, headers={
            "User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 16_0 like Mac OS X) "
                          "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/16.0 "
                          "Mobile/15E148 Safari/604.1",
            "Referer": "https://touch.piao.qunar.com/"})
        r.raise_for_status()
        h = r.text
        if "天池主峰车票" not in h:
            out["err"] = "页面未出现“天池主峰车票”字样，结构可能变化"
            return out
        dates = set()
        for m in re.finditer(r"可订(今日|明日|\d{1,2}月\d{1,2}日)", h):
            pre = re.sub(r"<[^>]+>", " ", h[max(0, m.start() - 420):m.start()])
            # 只要“含主峰车票”的 SKU，排除“不含北景区天池主峰车票”的坑位
            if "天池主峰车票" not in pre or "不含" in pre[-160:]:
                continue
            lab = m.group(1)
            if lab == "今日":
                dates.add(today.isoformat())
            elif lab == "明日":
                dates.add((today + datetime.timedelta(days=1)).isoformat())
            else:
                mm = re.match(r"(\d{1,2})月(\d{1,2})日", lab)
                try:
                    dates.add(datetime.date(today.year, int(mm.group(1)), int(mm.group(2))).isoformat())
                except ValueError:
                    pass
        out["bookable"] = sorted(dates)
        out["ok"] = True
        out["today_bookable"] = today.isoformat() in dates
        out["tomorrow_bookable"] = (today + datetime.timedelta(days=1)).isoformat() in dates
    except Exception as e:
        out["err"] = f"{type(e).__name__}: {e}"
    return out


def main():
    os.makedirs(DATA, exist_ok=True)
    cache = {}
    if os.path.exists(DAILIES):
        cache = json.load(open(DAILIES, encoding="utf-8"))

    # 1) 列表：默认增量（只看最近 LOOKBACK_DAYS 天），FULL_REFRESH=true 才全量回扫
    full = (os.environ.get("FULL_REFRESH") or "").strip().lower() == "true"
    list_ok, n_arts = False, 0
    stop, max_pages, mode = LIST_STOP_BEFORE, 40, "full"
    if not full and cache:
        pubs = [v.get("pub", "")[:10] for v in cache.values() if v.get("pub")]
        if pubs:
            stop = datetime.date.fromisoformat(max(pubs)) - datetime.timedelta(days=LOOKBACK_DAYS)
            max_pages, mode = 8, "incremental"
    print(f"[mode] {mode} | stop_before={stop} | max_pages={max_pages}")
    try:
        arts = list_articles(max_pages=max_pages, stop_before=stop)
        dailies = [x for x in arts if "今日长白山" in (x.get("name") or "")]
        n_arts = len(arts)
        list_ok = True
        print(f"[list] scanned={len(arts)} dailies={len(dailies)}")
    except Exception as e:
        print(f"[list] FAILED {type(e).__name__}: {e} — 使用缓存继续", file=sys.stderr)
        dailies = []

    # 2) 增量抓详情
    new = 0
    for it in dailies:
        cid = str(it["contId"])
        if cid in cache:
            continue
        try:
            cache[cid] = fetch_detail(cid)
            new += 1
            time.sleep(0.15)
        except Exception as e:
            print(f"[detail] {cid} failed: {type(e).__name__}", file=sys.stderr)
    print(f"[detail] new={new} total={len(cache)}")
    if cache:
        json.dump(cache, open(DAILIES, "w", encoding="utf-8"), ensure_ascii=False, indent=1)

    # 3) 历史锚点
    anchors = {}
    if os.path.exists(ANCHORS):
        anchors = json.load(open(ANCHORS, encoding="utf-8"))
    for cid in ANCHOR_IDS:
        cid = str(cid)
        if cid in anchors or cid in cache:
            continue
        try:
            anchors[cid] = fetch_detail(cid)
        except Exception as e:
            print(f"[anchor] {cid} failed: {type(e).__name__}", file=sys.stderr)
    if anchors:
        json.dump(anchors, open(ANCHORS, "w", encoding="utf-8"), ensure_ascii=False, indent=1)

    if not cache:
        print("[fatal] 无任何可用公报数据，且缓存为空", file=sys.stderr)
        sys.exit(1)

    # 4) 组装逐日
    recs = [build_record(v["text"], v["title"], v["pub"], v["contId"],
                         "澎湃·长白山发布（官方逐日）", v["url"], "daily") for v in cache.values()]
    arecs = [build_record(v["text"], v["title"], v["pub"], v["contId"],
                          "长白山发布（单篇核查）", v["url"], "single") for v in anchors.values()]

    day = {}
    def put(d, r):
        k = d.isoformat()
        if k in day and day[k]["level"] == "daily" and r["level"] != "daily":
            return
        day[k] = dict(date=k, status=r["status"], why=r["why"], reason=r["reason"],
                      title=r["title"], url=r["url"], src=r["src"], range=r["north"],
                      level=r["level"], note="", note_src="",
                      slopes=r.get("slopes") or {})

    for r in recs + arecs:
        if r["year"] and r["month"] and r["day"]:
            try:
                put(datetime.date(r["year"], r["month"], r["day"]), r)
            except ValueError:
                pass
    for ds, st, why, srcn in MEDIA:
        # 媒体公告只说“北、西景区”，能覆盖到的坡同状态，其余坡留空不臆测
        med = {sl: dict(s="NO_RECORD", w="媒体公告未分坡播报", r=[], g="") for sl in SLOPES}
        med["n"] = dict(s=st, w=why, r=[], g=why)
        if "西" in why:
            med["w"] = dict(s=st, w=why, r=[], g=why)
        if ds in day:
            day[ds]["note"] = why; day[ds]["note_src"] = srcn
        else:
            day[ds] = dict(date=ds, status=st, why=why, reason=[], title=why, url="",
                           src=srcn + "（公告转载，非逐日公报）", range=why, level="media",
                           note=why, note_src=srcn, slopes=med)

    latest = max((d for d in day if day[d]["status"] != "NO_RECORD"), default=None)
    if not latest:
        print("[fatal] 无有效日期", file=sys.stderr); sys.exit(1)
    end = datetime.date.fromisoformat(latest)
    # 页面要能显示「今天」：当天即便尚无官方公报，也要占一格（否则 19:00 打开是空白）
    today_cst = datetime.datetime.now(CST).date()
    # 跨年也要延伸：否则 1 月 1 日当天既无格子也无预估
    if today_cst > end:
        end = today_cst
    serial, d = [], START_DATE
    while d <= end:
        k = d.isoformat()
        serial.append(day.get(k, dict(date=k, status="NO_RECORD", why="无公开逐日记录",
                                     reason=[], title="", url="", src="", range="",
                                     level="none", note="", note_src="", slopes={})))
        d += datetime.timedelta(days=1)

    # 5) 统计
    YR = int(max(x["date"][:4] for x in serial if x["status"] != "NO_RECORD"))
    # 疫情/存档未覆盖的期间不计入分母：以当年或全局最早公报日中的较晚者为起点
    first_daily = datetime.date.fromisoformat(min(x["date"] for x in serial if x["level"] == "daily"))
    y_start = max(START_DATE, datetime.date(YR, 1, 1), first_daily).isoformat()
    yv = [x for x in serial if y_start <= x["date"] <= f"{YR}-12-31"]
    rec = [x for x in yv if x["status"] != "NO_RECORD"]
    play = [x for x in rec if x["status"] in PLAY]
    c = Counter(x["status"] for x in rec)
    month = {}
    for m in range(1, 13):
        ds = [x for x in yv if x["date"][:7] == f"{YR}-{m:02d}"]
        r2 = [x for x in ds if x["status"] != "NO_RECORD"]
        p2 = [x for x in r2 if x["status"] in PLAY]
        month[m] = dict(days=len(ds), rec=len(r2), play=len(p2),
                        rate=(round(len(p2) / len(r2) * 100, 1) if r2 else None))
    reason = Counter()
    for x in rec:
        if x["status"] in BLOCK:
            for r in x["reason"]:
                reason[r] += 1

    dailies_min = min(x["date"] for x in serial if x["level"] == "daily")
    hist = [x for x in serial if x["level"] != "daily" and x["status"] != "NO_RECORD"]
    ndaily = sum(1 for x in serial if x["level"] == "daily")
    nsingle = sum(1 for x in serial if x["level"] == "single")
    nmedia = sum(1 for x in serial if x["level"] == "media")

    rate = round(len(play) / len(rec) * 100, 1) if rec else 0
    gap = len(yv) - len(rec)

    # 4.7) 旁证预估：官方逐日公报缺位（澎湃政务号整日批量延迟入库，实测 19–47 小时）时，
    #      用「天池气象 × 历史分档率 × 票务」给出可证伪的「估」，并在官方入库后自动比对更正。
    xc = fetch_qunar_status()
    try:
        import signals as SIG
    except Exception as e:  # noqa: BLE001
        SIG = None
        print(f"[est] signals 模块不可用：{type(e).__name__}: {e}", file=sys.stderr)

    PROV = os.path.join(DATA, "provisional.json")
    CORR = os.path.join(DATA, "corrections.json")
    prov = {}
    if os.path.exists(PROV):
        try:
            prov = {r["date"]: r for r in json.load(open(PROV, encoding="utf-8"))}
        except Exception:
            prov = {}
    corr = {}
    if os.path.exists(CORR):
        try:
            corr = {r["date"]: r for r in json.load(open(CORR, encoding="utf-8"))}
        except Exception:
            corr = {}

    cal = {}
    if SIG:
        truth = {}
        for x in serial:
            if x["level"] != "daily" or x["status"] == "NO_RECORD":
                continue
            sl = x.get("slopes") or {}
            truth[x["date"]] = {sk: (sl.get(sk) or {}).get("s", "NO_RECORD")
                                for sk in ("n", "w", "s")}
        try:
            wx = SIG.load_history(os.path.join(DATA, "weather_hist.json"),
                                  START_DATE.isoformat(), end.isoformat(), today_cst)
        except Exception as e:  # noqa: BLE001
            wx = {}
            print(f"[est] 气象取数失败：{type(e).__name__}: {e}", file=sys.stderr)
        for d0 in list(truth):
            if d0 in wx:
                truth[d0]["_gust"] = wx[d0]["gust"]
        cal = SIG.build_calibration(truth)
        print("[est] 阵风–可游率单调性 corr:",
              {k: cal[k]["corr"] for k in ("n", "w", "s")})
        for sk, nm in (("n", "北"), ("w", "西"), ("s", "南")):
            print(f"[est]   {nm}坡分档:",
              " | ".join(f"{r['lo']}-{r['hi']}: {r['rate']}%({r['n']}天)" for r in cal[sk]["bins"]))

        # (a) 已核实的日子：与旧预估比对，不同则记入更正
        for d0, rec0 in list(prov.items()):
            if d0 not in truth or rec0.get("resolved"):
                continue
            real = {sk: truth[d0][sk] for sk in ("n", "w", "s")}
            # 若当日先被公告级旁证覆盖，比对须回到「覆盖前的原始预估」，否则会误判为一致
            base = rec0.get("raw") or rec0
            est = {sk: (base.get("s" + sk) or "NO_RECORD") for sk in ("n", "w", "s")}

            def _b(s):
                return "可游" if s in PLAY else ("存疑" if s == "UNCERTAIN" else "不可游")

            diffs = {sk: {"est": est[sk], "real": real[sk], "est_b": _b(est[sk]), "real_b": _b(real[sk])}
                     for sk in ("n", "w", "s") if _b(est[sk]) != _b(real[sk])}
            rec0["resolved"] = {"at": datetime.datetime.now(CST).strftime("%Y-%m-%d %H:%M"),
                                "real": real, "diffs": diffs}
            if diffs:
                corr[d0] = {"date": d0, "est": est, "real": real, "diffs": diffs,
                            "at": rec0["resolved"]["at"]}
            print(f"[est] {d0} 官方入库 → 比对：{'一致' if not diffs else '有差异 ' + ','.join(diffs)}")

        # (b) 官方缺位且无预估的最近若干天：出「估」
        cutoff = (today_cst - datetime.timedelta(days=4)).isoformat()
        for x in serial:
            if x["status"] != "NO_RECORD" or x["date"] < cutoff:
                continue
            if x["date"] in prov:
                continue
            q = xc if x["date"] == today_cst.isoformat() else None
            e0 = SIG.estimate_day(x["date"], wx, cal, truth, qunar=q)
            if e0:
                prov[x["date"]] = e0
                print(f"[est] {x['date']} 预估 北={e0['sn']}({e0['conf']['n']}) "
                      f"西={e0['sw']}({e0['conf']['w']}) 南={e0['ss']}({e0['conf']['s']}) "
                      f"| 阵风{e0['sig']['gust']}km/h")
        # 每日刷新「今天」的预估（气象更新更准）
        if today_cst.isoformat() in prov and today_cst.isoformat() in wx:
            q = xc
            prev = prov[today_cst.isoformat()]
            e0 = SIG.estimate_day(today_cst.isoformat(), wx, cal, truth, qunar=q,
                                  qwin=prev.get("tkwin"))
            if e0:
                e0["resolved"] = prev.get("resolved")
                # 当天预估会随气象刷新而变，但「原估」应固定为用户当天最早看到的那一版，
                # 否则官方入库后比对用的是晚间重算值，更正记录会失真
                if prev.get("raw"):
                    e0["raw"] = prev["raw"]
                elif prev.get("sn") and not prev.get("xv") and prev.get("at") != e0.get("at"):
                    e0["raw"] = {"sn": prev.get("sn"), "sw": prev.get("sw"), "ss": prev.get("ss"),
                                 "conf": prev.get("conf") or {}, "sig": prev.get("sig") or {},
                                 "at": prev.get("at")}
                prov[today_cst.isoformat()] = e0

        # (c) 外部公告级旁证：澎湃未入库时，用景区公告（转载）覆盖同日预估
        try:
            exts = json.load(open(os.path.join(DATA, "external.json"), encoding="utf-8"))
        except Exception:  # noqa: BLE001
            exts = []
        for ex in exts or []:
            d0 = (ex or {}).get("date")
            if not d0 or d0 in truth:
                continue
            rec0 = prov.get(d0) or {"date": d0, "at": (ex.get("at") or "")[:16],
                                    "conf": {}, "notes": {}, "sig": {}}
            # 覆盖前把原始预估留存到 raw，供官方入库后的比对与「原估」气泡使用
            if "raw" not in rec0 and rec0.get("sn") and not rec0.get("xv"):
                rec0["raw"] = {"sn": rec0.get("sn"), "sw": rec0.get("sw"), "ss": rec0.get("ss"),
                               "conf": rec0.get("conf") or {}, "sig": rec0.get("sig") or {},
                               "at": rec0.get("at")}
            for sk in ("n", "w", "s"):
                v = ((ex.get("slopes") or {}).get(sk))
                if not v:
                    continue
                rec0["s" + sk] = v
                rec0.setdefault("conf", {})[sk] = "公告"
                nb = (rec0.get("notes") or {}).get(sk)
                if not isinstance(nb, dict):
                    nb = {"notes": []}
                nb = dict(nb)
                nb["notes"] = [t for t in (nb.get("notes") or []) if "公告级" not in t]
                nb["notes"].append("公告级旁证：" + (ex.get("note") or ""))
                rec0["notes"] = dict(rec0.get("notes") or {})
                rec0["notes"][sk] = nb
            rec0["xv"] = {"at": (ex.get("at") or "")[:16], "src": ex.get("source") or "",
                          "url": ex.get("url") or "", "note": ex.get("note") or ""}
            prov[d0] = rec0
            print(f"[est] {d0} 已用公告级旁证覆盖：北={rec0.get('sn')} 西={rec0.get('sw')} 南={rec0.get('ss')}")

        try:
            old = json.load(open(PROV, encoding="utf-8")) if os.path.exists(PROV) else []
        except Exception:
            old = []
        merged = {r["date"]: r for r in old}
        merged.update(prov)
        json.dump(sorted(merged.values(), key=lambda r: r["date"]),
                  open(PROV, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
        json.dump(sorted(corr.values(), key=lambda r: r["date"]),
                  open(CORR, "w", encoding="utf-8"), ensure_ascii=False, indent=1)

    D = []
    for x in serial:
        sl = x.get("slopes") or {}
        D.append({"d": x["date"], "s": x["status"], "w": x["why"], "r": x["reason"],
                  "t": (x["title"] or "")[:60], "u": x["url"], "src": (x["src"] or "")[:40],
                  "g": (x["range"] or "")[:160], "lv": x["level"],
                  "n": (x["note"] or "")[:80], "ns": (x["note_src"] or "")[:20],
                  "sn": (sl.get("n") or {}).get("s", "NO_RECORD"),
                  "sw": (sl.get("w") or {}).get("s", "NO_RECORD"),
                  "ss": (sl.get("s") or {}).get("s", "NO_RECORD"),
                  "gw": ((sl.get("w") or {}).get("g") or "")[:60],
                  "gs": ((sl.get("s") or {}).get("g") or "")[:45],
                  "e": (lambda r: None if not r else {
                      "n": r.get("sn"), "w": r.get("sw"), "s": r.get("ss"),
                      "c": r.get("conf") or {}, "at": (r.get("at") or "")[:16],
                      "sig": r.get("sig") or {},
                      "nt": {k: (((r.get("notes") or {}).get(k) or {}).get("notes") or [])[:2]
                             for k in ("n", "w", "s")},
                      "pp": {k: ((r.get("notes") or {}).get(k) or {}).get("p")
                             for k in ("n", "w", "s")},
                      "xv": r.get("xv"),
                  })(prov.get(x["date"])) if x["status"] == "NO_RECORD" else None,
                  "cr": (lambda r: None if not r else {
                      "est": r.get("est"), "real": r.get("real"),
                      "d": r.get("diffs") or {}, "at": (r.get("at") or "")[:16]
                  })(corr.get(x["date"]))})
    est_meta = {"cal": cal, "np": len(prov)}
    payload = json.dumps({"days": D, "stats": dict(month=month, reason=dict(reason)),
                          "est": est_meta},
                         ensure_ascii=False, separators=(",", ":"))

    # 5.5) 交叉验证：票务平台侧写（官方公报之外的独立信号）
    try:
        hist_xc = json.load(open(CROSSCHECK, encoding="utf-8")) if os.path.exists(CROSSCHECK) else []
        if not isinstance(hist_xc, list):
            hist_xc = []
    except Exception:
        hist_xc = []
    hist_xc.append(xc)
    hist_xc = hist_xc[-60:]
    json.dump(hist_xc, open(CROSSCHECK, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print(f"[xcheck] qunar ok={xc['ok']} today={xc['today_bookable']} "
          f"tomorrow={xc['tomorrow_bookable']} dates={xc['bookable']}")

    # 6) 渲染
    tpl = open(TPL, encoding="utf-8").read()
    findings = f"""
    <p><b>① 天池的“关”不是例外，而是常态的一半。</b>{YR} 年有公报的 {len(rec)} 天里，可游览 {len(play)} 天（{rate}%），关闭或不可达 {len(rec)-len(play)} 天。若把“天池车辆停运”（{c.get('VEHICLE_STOP',0)} 天）与“北景区整体关闭”（{c.get('CLOSED_AREA',0)} 天）都算作不可游览——这是游客视角的真实口径——则不可游比例约 {round((len(rec)-len(play))/len(rec)*100,1)}%。</p>
    <p><b>② 季节曲线极陡：盛夏到初秋是唯一的高可游窗口。</b>可游率最高的月份与最低的月份相差数十个百分点，冬季与春雪季几乎全线关闭。</p>
    <p><b>③ 关闭的主因是大风，不是降雪。</b>关闭日成因中“大风”出现 {reason.get('大风',0)} 次、“结冰/积雪” {reason.get('结冰/积雪',0)} 次、“降雪” {reason.get('降雪',0)} 次。天池海拔 2,000 米以上，8–9 级风即构成“不具备安全运营条件”，而这在春秋两季几乎天天出现。</p>
    <p><b>④ 公报本身有缺口。</b>{YR} 年已覆盖的 {len(yv)} 天中 {gap} 天无公报（{round(gap/len(yv)*100,1) if yv else 0}%）。缺档不等于“开放”，也不等于“关闭”——它是信息真空，本报告一律留灰，不做插值。</p>
    <p><b>⑤ 历史段无法逐日回溯。</b>政务号在澎湃的存档被服务端限制在约最近 10 个月（最早 {dailies_min}），更早内容只能以单篇公报与媒体公告“点状锚定”，因此 2023–2025 不给开放率。</p>
    """

    # 交叉验证文案
    def _md(d):
        return d[5:].replace("-", "/")
    if xc["ok"]:
        bk = "、".join(_md(x) for x in xc["bookable"][:6]) or "无可订日期"
        if xc["today_bookable"]:
            today_line = f"今日（{xc['checked_at'][:10]}）主峰车票可订"
        elif xc["past_sale_cutoff"]:
            today_line = "今日主峰车票已停售（已过 15:30 停止检票，不能据此判关闭）"
        else:
            today_line = "今日主峰车票不可订"
        xcheck_html = (f'<div class="xc"><b>交叉验证 · 票务侧写</b>　天池主峰车票可订日期：<b>{bk}</b>；'
                       f'{today_line}。'
                       f'票务只说明“官方这两天仍在卖主峰票”，属于<b>预期开放</b>，不等于当日实际；'
                       f'当天是否真能上主峰，以官方公众号/小程序当日播报为准。</div>')
    else:
        xcheck_html = (f'<div class="xc"><b>交叉验证 · 票务侧写</b>　本次未取到票务平台数据'
                       f'（{(xc.get("err") or "")[:60]}），本页仅以官方公报为准。</div>')

    repl = {
        "{{XCHECK}}": xcheck_html,
        "{{RANGE}}": f"{START_DATE.isoformat()} — {end.isoformat()}",
        "{{TOTAL}}": f"{len(serial):,}",
        "{{NDAILY}}": str(ndaily),
        "{{NSINGLE}}": str(nsingle),
        "{{NMEDIA}}": str(nmedia),
        "{{DAILY_FROM}}": dailies_min,
        "{{WARN_BADGE}}": f"{dailies_min} 之前无逐日公报可获取 → 该段以灰色留空，不臆测",
        "{{HEADNOTE}}": f"""<strong>先看这一句：</strong>全部 {len(serial):,} 天中，真正有“每日官方公报”可逐日核对的，是从 {dailies_min} 起的 {ndaily} 天。
    {dailies_min} 之前的日期，官方逐日公报在公开渠道<b>无法批量回溯</b>（澎湃政务号存档上限约 1,184 条即止于该日），
    只能用已核实的单篇公报与媒体公告做“点状锚定”。因此下文所有开放率<b>只对 {YR} 年成立</b>，历史段仅给出“已确认关闭日”清单，<b>不计算开放率</b>——分母不可知时算出的比率是伪精度。""",
        "{{EXEC_SUB}}": f"{YR} 年可游览天数占“有公报天数”的 {rate}%，几乎一半时间处于关闭或不可达状态。",
        "{{YR}}": str(YR),
        "{{RATE}}": str(rate),
        "{{PLAY}}": str(len(play)),
        "{{REC}}": str(len(rec)),
        "{{CLOSED}}": str(c.get("CLOSED_TIANCHI", 0)),
        "{{CLOSEDPCT}}": f"{c.get('CLOSED_TIANCHI',0)/len(rec)*100:.1f}" if rec else "0",
        "{{AREA}}": str(c.get("CLOSED_AREA", 0)),
        "{{VEH}}": str(c.get("VEHICLE_STOP", 0)),
        "{{GAP}}": str(gap),
        "{{GAPBASE}}": str(len(yv)),
        "{{GAPPCT}}": f"{gap/len(yv)*100:.1f}" if yv else "0",
        "{{HIST}}": str(len(hist)),
        "{{HIST_NOTE}}": f"{START_DATE.isoformat()} 至 {dailies_min}，为关闭日或个别开放日",
        "{{HIST_FROM}}": START_DATE.isoformat(),
        "{{LATEST}}": latest,
        "{{BUILT_AT}}": datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8))).strftime("%Y-%m-%d %H:%M"),
        "{{FETCH_STATE}}": ("官方接口正常" if list_ok else "官方接口未响应，沿用缓存数据"),
        "{{FINDINGS}}": findings,
        "{{DATA}}": payload,
        "{{BOOK}}": json.dumps({"ok": xc.get("ok"), "tb": xc.get("today_bookable"),
                                "bk": xc.get("bookable"), "at": xc.get("checked_at")},
                               ensure_ascii=False),
    }
    html = tpl
    for k, v in repl.items():
        html = html.replace(k, v)
    open(OUT, "w", encoding="utf-8").write(html)
    cst = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8)))
    # 缺口自检：最近 7 天里缓存没有的日期。两种可能——官方当天没发，或已发但因
    # 澎湃列表索引延迟（发布到列表可见约 1 天）没被扫到。写进 last-run 便于每天核对。
    cst_date = cst.date()
    pub_set = {v.get("pub", "")[:10] for v in cache.values() if v.get("pub")}
    missing_recent = []
    for i in range(0, 8):
        d = cst_date - datetime.timedelta(days=i)
        if d >= first_daily and d.isoformat() not in pub_set:
            # 当天公报官方一般在 08:45-09:20 才发布，早轮跑时本就不存在，不报缺；
            # 过了 12:00 仍缺才算异常（多为澎湃列表索引延迟）。
            if i == 0 and cst.hour < 12:
                continue
            missing_recent.append(d.isoformat())
    if missing_recent:
        print(f"[gap] 最近7天缓存缺: {missing_recent}")
    json.dump({
        "updated_at_cst": cst.strftime("%Y-%m-%d %H:%M:%S"),
        "missing_recent_dates": missing_recent,
        "today_in_cache": cst_date.isoformat() in pub_set,
        "latest_data_date": end.isoformat(),
        "mode": mode,
        "list_api_ok": list_ok,
        "scanned_articles": n_arts,
        "dailies_in_cache": len(cache),
        "new_details_fetched": new,
        "window_days": len(serial),
        "figures": str(YR),
        "play_rate_pct": rate,
        "daily_bulletins": ndaily,
        "qunar_ok": xc["ok"],
        "qunar_today_bookable": xc["today_bookable"],
        "qunar_tomorrow_bookable": xc["tomorrow_bookable"],
        "qunar_bookable_dates": xc["bookable"],
    }, open(os.path.join(DATA, "last-run.json"), "w", encoding="utf-8"),
        ensure_ascii=False, indent=1)
    print(f"[done] {OUT} {len(html.encode('utf-8'))//1024} KB | {len(serial)} days | {YR} rate {rate}% | daily {ndaily}")


if __name__ == "__main__":
    main()
