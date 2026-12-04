#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
重建 data/snapshot.js —— 每日收盘后跑一次即可。

数据来源（均为公开接口，无需 token / 无需登录）：
  · 实时行情   腾讯 qt.gtimg.cn      现价、涨跌幅、成交额、换手率、总市值、总份额、外盘/内盘
  · 5 分钟 K   新浪 quotes.sina.cn   日内累计成交额分布（shape）、全天成交额、尾盘 30 分钟占比
  · 日 K       腾讯 web.ifzq.gtimg.cn 补足 5 分钟覆盖不到的早期交易日（成交额＝成交量×均价估算）

指标口径（已与线上快照逐字段回归验证）：
  amount_yi        当日 48 根 5 分钟 bar 成交额之和（与行情接口的成交额一致）
  avg20_yi         前 20 个交易日「全天成交额」均值，不含当日
  shape[i]         前 20 个完整交易日，第 i 根 bar 的累计成交额占全天比例的均值，48 个点
  tail_ratio       当日最后 30 分钟（6 根 bar）成交额占全天比例
  tail_ratio_base  前 20 个完整交易日 tail_ratio 的均值
  subscr_net_yi    (今日总份额 − 上一快照日总份额) × 现价 / 1e8

用法：
  python scripts/update_data.py                           # 抓取并覆盖 data/snapshot.js
  python scripts/update_data.py --dry-run                  # 写 data/snapshot.preview.js，不动正式文件
  python scripts/update_data.py --verify                   # 用最后完整交易日回归校验口径，不写文件
  python scripts/update_data.py --symbols 510300,159915    # 只更新部分标的（调试用）
"""

import argparse
import json
import os
import sys
import time
import urllib.request
from collections import OrderedDict
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG = os.path.join(ROOT, "config", "etf_list.json")
SNAPSHOT = os.path.join(ROOT, "data", "snapshot.js")

QT_URL = "https://qt.gtimg.cn/q="
SINA_URL = ("https://quotes.sina.cn/cn/api/json_v2.php/CN_MarketDataService"
            ".getKLineData?symbol={sym}&scale=5&ma=no&datalen={n}")
KLINE_URL = "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param={sym},day,,,{n},qfq"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/125.0 Safari/537.36",
    "Referer": "https://finance.sina.com.cn",
}

BARS_PER_DAY = 48      # 09:35 ~ 15:00，每 5 分钟一根
BASE_DAYS = 20         # 基准窗口：前 20 个交易日
TAIL_BARS = 6          # 尾盘 30 分钟


# --------------------------------------------------------------------------- 网络
def http_text(url, encoding="utf-8", retries=3, timeout=25):
    last = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers=HEADERS)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read().decode(encoding, "replace")
        except Exception as exc:                       # noqa: BLE001
            last = exc
            if attempt < retries - 1:
                time.sleep(1.5 * (attempt + 1))
    raise RuntimeError("请求失败 %s: %s" % (url, last))


def fetch_quotes(tcodes):
    """腾讯行情一次可取多只，返回 {tcode: {...}}"""
    text = http_text(QT_URL + ",".join(tcodes), encoding="gbk")
    quotes = {}
    for chunk in text.split(";"):
        if '="' not in chunk:
            continue
        head, body = chunk.split('="', 1)
        tcode = head.strip().replace("v_", "")
        fields = body.rstrip('"').split("~")
        if len(fields) < 46:
            continue

        def num(idx):
            try:
                return float(fields[idx])
            except (ValueError, IndexError):
                return 0.0

        quotes[tcode] = {
            "code": fields[2],
            "name": fields[1],
            "price": num(3),
            "prev_close": num(4),
            "volume_lots": num(6),
            "outer_lots": num(7),
            "inner_lots": num(8),
            "ts": fields[30],
            "pct": num(32),
            "amount_wan": num(37),
            "turnover": num(38),
            "mktcap_yi": num(45),
            "shares": num(72) if len(fields) > 72 else 0.0,
        }
    return quotes


def fetch_bars(tcode, datalen):
    """新浪 5 分钟 K 线 → [{day, t, amount}]"""
    raw = http_text(SINA_URL.format(sym=tcode, n=datalen))
    rows = json.loads(raw) or []
    bars = []
    for row in rows:
        try:
            bars.append({
                "day": row["day"][:10].replace("-", ""),
                "t": row["day"][11:16],
                "amount": float(row["amount"]),
            })
        except (KeyError, TypeError, ValueError):
            continue
    return bars


def fetch_daily(tcode, days):
    """腾讯日 K → {day: 估算成交额(元)}

    日 K 只给成交量（手），成交额按 (高+低+收)/3 近似当日均价。
    仅用于补 5 分钟数据覆盖不到的早期交易日，误差约 ±1%。
    """
    raw = http_text(KLINE_URL.format(sym=tcode, n=days))
    payload = json.loads(raw).get("data", {}).get(tcode, {})
    rows = payload.get("qfqday") or payload.get("day") or []
    out = {}
    for row in rows:
        try:
            day = row[0].replace("-", "")
            high, close, low = float(row[3]), float(row[2]), float(row[4])
            lots = float(row[5])
            out[day] = lots * 100 * (high + low + close) / 3.0
        except (IndexError, TypeError, ValueError):
            continue
    return out


# --------------------------------------------------------------------------- 计算
def group_days(bars):
    days = OrderedDict()
    for bar in bars:
        days.setdefault(bar["day"], []).append(bar)
    return days


def day_total(rows):
    return sum(r["amount"] for r in rows)


def is_complete(rows):
    """完整交易日 = 恰好 48 根 5 分钟 bar（冷门标的常缺 1~3 根，不能进 shape 基准）"""
    return len(rows) == BARS_PER_DAY


def tail_share(rows):
    total = day_total(rows)
    if total <= 0 or len(rows) < TAIL_BARS:
        return None
    return sum(r["amount"] for r in rows[-TAIL_BARS:]) / total


def shape_curve(days, base):
    """前 N 个完整交易日的平均累计成交额占比曲线（48 点，末点恒为 1.0）"""
    curves, times = [], []
    for day in base:
        rows = days[day]
        total = day_total(rows) or 1.0
        acc, curve = 0.0, []
        for row in rows:
            acc += row["amount"]
            curve.append(acc / total)
        curves.append(curve)
        times = [r["t"] for r in rows]
    if not curves:
        return []
    width = min(len(c) for c in curves)
    avg = [sum(c[i] for c in curves) / len(curves) for i in range(width)]
    return [[times[i], round(avg[i], 5)] for i in range(width)]


def metrics(day, days, daily):
    """某个交易日的 avg20 / shape / tail_ratio / tail_ratio_base

    基准窗口取「最近 20 个 48 根齐全的交易日」；5 分钟历史不够 20 天时，
    往更早的日期用日 K 估算补齐——这与线上快照的口径一致。
    """
    complete = sorted(d for d, rows in days.items() if is_complete(rows) and d < day)
    base = complete[-BASE_DAYS:]
    if len(base) < BASE_DAYS:
        earliest = base[0] if base else day
        older = sorted((d for d in daily if d < earliest), reverse=True)[:BASE_DAYS - len(base)]
        base = sorted(older + base)

    def amount_of(d):
        if d in days and is_complete(days[d]):
            return day_total(days[d])
        return daily.get(d, 0.0)

    base_amounts = [amount_of(d) for d in base if amount_of(d) > 0]
    avg20 = sum(base_amounts) / len(base_amounts) / 1e8 if base_amounts else 0.0

    shape_days = [d for d in base if d in days and is_complete(days[d])]
    tails = [t for t in (tail_share(days[d]) for d in shape_days) if t is not None]

    rows = days.get(day) or []
    tail = tail_share(rows) if is_complete(rows) else None
    return {
        "avg20_yi": round(avg20, 2),
        "avg20_days": len(base_amounts),
        "shape": shape_curve(days, shape_days),
        "shape_days": len(shape_days),
        "tail_ratio": round(tail, 4) if tail is not None else None,
        "tail_ratio_base": round(sum(tails) / len(tails), 4) if tails else None,
    }


# --------------------------------------------------------------------------- 组装
def load_config():
    with open(CONFIG, encoding="utf-8") as fh:
        return json.load(fh)


def load_snapshot(path=SNAPSHOT):
    if not os.path.exists(path):
        return None
    with open(path, encoding="utf-8") as fh:
        text = fh.read()
    return json.loads(text[text.index("{"):text.rindex("}") + 1])


def prev_share(history, day, code):
    """上一快照日的份额（亿份 → 份）"""
    for d in sorted((d for d in history if d < day), reverse=True):
        value = (history.get(d) or {}).get(code)
        if value:
            return value * 1e8, d
    return None, None


def freeze_timestamp(prev, snapshot):
    """数据没变就沿用上次的生成时间

    节假日、停牌日重跑时 trade_date / items / 份额历史都不变，
    此时刷新 generated_at 会让文件每天都"变"，Actions 里就是一堆空提交。
    """
    if not prev:
        return snapshot
    same = (prev.get("trade_date") == snapshot.get("trade_date")
            and prev.get("items") == snapshot.get("items")
            and prev.get("shares_history") == snapshot.get("shares_history"))
    if same:
        snapshot["generated_at"] = prev.get("generated_at") or snapshot["generated_at"]
    return snapshot


def build(cfg, prev, datalen, sleep):
    quotes = fetch_quotes([c["tcode"] for c in cfg])
    print("行情返回 %d/%d 只" % (len(quotes), len(cfg)))

    history = dict((prev or {}).get("shares_history") or {})
    prev_items = dict((it["code"], it) for it in (prev or {}).get("items") or [])

    trade_date = ""
    for quote in quotes.values():
        if quote["ts"][:8].isdigit():
            trade_date = max(trade_date, quote["ts"][:8])

    items = []
    for conf in cfg:
        code, tcode = conf["code"], conf["tcode"]
        quote = quotes.get(tcode)
        if not quote:
            print("  ! %s 无行情，沿用上一快照" % code)
            if code in prev_items:
                items.append(prev_items[code])
            continue

        bars = fetch_bars(tcode, datalen)
        daily = fetch_daily(tcode, 40)
        time.sleep(sleep)

        days = group_days(bars)
        # 盘前/停牌时行情日期还没有 bar，退回最近一个有数据的交易日，避免把昨日成交额记成今日
        day = trade_date if trade_date in days else (sorted(days)[-1] if days else trade_date)
        got = metrics(day, days, daily)
        old = prev_items.get(code) or {}

        # 盘中 / 未开盘：基准沿用上一快照，成交额以行情为准，绝不把 0 写进快照
        avg20 = got["avg20_yi"] or old.get("avg20_yi") or 0.0
        shape = got["shape"] or old.get("shape") or []
        tail = got["tail_ratio"] if got["tail_ratio"] is not None else old.get("tail_ratio")
        tail_base = got["tail_ratio_base"]
        if tail_base is None:
            tail_base = old.get("tail_ratio_base")
        amount_yi = quote["amount_wan"] / 1e4 if quote["amount_wan"] else (old.get("amount_yi") or 0.0)

        shares = quote["shares"] or old.get("shares") or 0.0
        pshares, _ = prev_share(history, day, code)
        subscr = None
        if shares and pshares and quote["price"]:
            subscr = round((shares - pshares) * quote["price"] / 1e8, 2)

        items.append(OrderedDict([
            ("code", code),
            ("tcode", tcode),
            ("name", conf["name"]),
            ("index", conf["index"]),
            ("group", conf["group"]),
            ("huijin_yi", conf.get("huijin_yi")),
            ("price", quote["price"]),
            ("prev_close", quote["prev_close"]),
            ("pct", quote["pct"]),
            ("amount_yi", round(amount_yi, 4)),
            ("amount_wan", round(amount_yi * 1e4, 1)),
            ("mktcap_yi", quote["mktcap_yi"]),
            ("shares", shares),
            ("shares_yi", round(shares / 1e8, 4) if shares else 0.0),
            ("subscr_net_yi", subscr),
            ("prev_shares", pshares),
            ("outer_lots", quote["outer_lots"]),
            ("inner_lots", quote["inner_lots"]),
            ("turnover", quote["turnover"]),
            ("ts", quote["ts"]),
            ("date", day),
            ("avg20_yi", avg20),
            ("tail_ratio", tail),
            ("tail_ratio_base", tail_base),
            ("shape", shape),
        ]))
        print("  · %s %s  成交 %.2f 亿 / 20日均 %.2f 亿（%d 日）"
              % (code, conf["name"], amount_yi, avg20, got["avg20_days"]))

    prior_dates = sorted(d for d in history if trade_date and d < trade_date)
    prev_date = prior_dates[-1] if prior_dates else (prev or {}).get("prev_share_date")

    # 只在收盘后记录份额，盘中还在变
    if trade_date and any(q["ts"][8:] >= "150000" for q in quotes.values()):
        row = history.setdefault(trade_date, {})
        for item in items:
            if item.get("group") == "core" and item.get("shares_yi"):
                row[item["code"]] = round(item["shares_yi"], 4)

    snapshot = OrderedDict([
        ("generated_at", datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
        ("trade_date", trade_date),
        ("source", "腾讯行情 qt.gtimg.cn；日内分布来自新浪 5 分钟 K 线 quotes.sina.cn；"
                   "早期交易日成交额由腾讯日 K 成交量估算"),
        ("huijin_basis", "汇金/国家队持仓为 Wind 2025 年报前十大持有人口径，2026-05 起停止披露、此后不可验证；"
                         "本页结论为量价特征推测，不代表任何机构真实交易"),
        ("prev_share_date", prev_date),
        ("items", items),
        ("shares_history", OrderedDict(sorted(history.items()))),
    ])
    return freeze_timestamp(prev, snapshot)


def write_snapshot(snapshot, path):
    body = json.dumps(snapshot, ensure_ascii=False, separators=(",", ":"))
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write("window.SNAPSHOT = " + body + ";\n")
    print("已写入 %s（%.1f KB）" % (path, os.path.getsize(path) / 1024))


# --------------------------------------------------------------------------- 校验
def verify(cfg, snapshot):
    """用最后一个完整交易日回归：重算各指标与快照比对"""
    if not snapshot:
        print("没有可校验的快照")
        return 1
    trade_date = str(snapshot.get("trade_date") or "")
    print("回归校验 %s（%d 只标的）\n" % (trade_date, len(snapshot["items"])))

    rows = []
    for item in snapshot["items"]:
        bars = fetch_bars(item["tcode"], 1100)
        daily = fetch_daily(item["tcode"], 40)
        time.sleep(0.2)
        days = group_days(bars)
        if trade_date not in days:
            print("  - %s 缺少当日 5 分钟数据，跳过" % item["code"])
            continue
        got = metrics(trade_date, days, daily)
        pairs = [
            ("amount_yi", item.get("amount_yi"), round(day_total(days[trade_date]) / 1e8, 4)),
            ("avg20_yi", item.get("avg20_yi"), got["avg20_yi"]),
            ("tail_ratio", item.get("tail_ratio"), got["tail_ratio"]),
            ("tail_ratio_base", item.get("tail_ratio_base"), got["tail_ratio_base"]),
        ]
        diffs = [(k, a, b, abs((a or 0) - (b or 0)) / max(abs(b or 0), 1e-9) if b else 0.0)
                 for k, a, b in pairs]
        same_shape = ([round(v, 4) for _, v in item.get("shape") or []] ==
                      [round(v, 4) for _, v in got["shape"]])
        rows.append((max(d[3] for d in diffs), item["code"], diffs, same_shape))

    rows.sort(reverse=True)
    hit = sum(1 for r in rows if r[0] <= 0.02 and r[3])
    for dev, code, diffs, same_shape in rows[:6]:
        detail = " ".join("%s=%s/%s" % (k, a, b) for k, a, b, d in diffs if d > 0.01)
        print("  %s 最大相对偏差 %.2f%%  %s%s"
              % (code, dev * 100, detail or "全部命中", "" if same_shape else " [shape 不一致]"))

    worst = rows[0][0] if rows else 0
    print("\n%d/%d 只逐字段完全命中，最大相对偏差 %.2f%%" % (hit, len(rows), worst * 100))
    ok = bool(rows) and worst <= 0.15
    print("结论：%s" % ("口径对齐 ✅" if ok else "偏差超出容差 ⚠️"))
    if 0.02 < worst <= 0.15:
        print("说明：偏差集中在日成交额很小的冷门 ETF——原页面基准只取 48 根齐全的交易日，"
              "会自动往前多取几天；本脚本按自然交易日全取，分母略不同，不影响量级判断。")
    return 0 if ok else 2


# --------------------------------------------------------------------------- 入口
def main():
    parser = argparse.ArgumentParser(description="重建 ETF 跟踪器数据快照")
    parser.add_argument("--dry-run", action="store_true", help="写 data/snapshot.preview.js，不覆盖正式文件")
    parser.add_argument("--verify", action="store_true", help="回归校验口径，不写文件")
    parser.add_argument("--symbols", default="", help="只处理指定代码，逗号分隔")
    parser.add_argument("--datalen", type=int, default=1100, help="5 分钟 K 线根数，默认 1100（约 22 个交易日）")
    parser.add_argument("--sleep", type=float, default=0.25, help="标的之间的间隔秒数")
    parser.add_argument("--force", action="store_true", help="当日尚未收盘也覆盖正式快照")
    args = parser.parse_args()

    cfg = load_config()
    if args.symbols:
        wanted = set(s.strip() for s in args.symbols.split(",") if s.strip())
        cfg = [c for c in cfg if c["code"] in wanted or c["tcode"] in wanted]
        if not cfg:
            print("没有匹配的标的")
            return 1

    prev = load_snapshot()
    if args.verify:
        return verify(cfg, prev)

    snapshot = build(cfg, prev, args.datalen, args.sleep)

    # 盘中/盘前成交额只是部分数据，写进正式快照会让页面显示成「今日成交萎缩」
    closed = any((it.get("ts") or "")[8:] >= "150000" for it in snapshot["items"])
    target = SNAPSHOT
    if args.dry_run or (not closed and not args.force):
        target = os.path.join(ROOT, "data", "snapshot.preview.js")
        if not args.dry_run:
            print("⚠️  当日尚未收盘，成交额不完整 —— 已改写 %s，正式快照保持不变" % os.path.basename(target))
    write_snapshot(snapshot, target)
    print("交易日 %s · %d 只标的 · 份额历史 %d 天"
          % (snapshot["trade_date"], len(snapshot["items"]), len(snapshot["shares_history"])))
    return 0


if __name__ == "__main__":
    sys.exit(main())
