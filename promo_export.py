#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把 promo_plan.py 出的计划导成两份交付物：明细 xlsx + 8:00 预告文案。

用法：
  python3 promo_export.py                       # 默认读 data/promo_plan_<明天>.json
  python3 promo_export.py --plan data/promo_plan_2026-12-10.json
"""
import argparse
import datetime
import json
import os

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(HERE, "data")
OUT = os.path.join(HERE, "周报")

# 30 字内的推广文案（按商品全名匹配；改文案只改这里）
COPY = {
    "福建东山墨鱼干": ("🐟", "冬补第一口！东山墨鱼干3包39.9，炖汤鲜到掉眉毛"),
    "54x77cm❗️【罗布麻枕巾一对装】天然抑菌还速干🌿透气不闷汗太爽了": ("🛏", "枕巾19.9一对，越洗越软，睡醒不闷汗"),
    "前48小时限时破价❗【1箱10根】麦愿 黑麦坚果棒560g": ("🍞", "坚果占到四成！10根黑麦棒19.9，早餐有着落"),
    "【6块】出口日本🇯🇵高保禾厨房去污洗碗布": ("🧽", "不用洗洁精！6块洗碗布29.9，油污一擦就没"),
    "乔尔卢布松·星空蝴蝶酥礼盒（90g/盒）": ("🥐", "米其林二星的蝴蝶酥，79拿下，送人有面子"),
    "恩施小土豆": ("🥔", "12.9五斤粉糯小土豆，炖肉一绝，手慢无"),
    "韩国🇰🇷𝐞𝐠𝐠 15色纯色围巾": ("🧣", "15色可选，29.9围出高级感，还显脸小"),
    "小红帽炽暖绒连帽打底衫": ("❤️", "过年红打底衫69，炽暖绒自带发热，显白"),
    "【6支礼盒装】欧舒丹护手霜经典礼盒装": ("🎁", "6支欧舒丹88，手霜界硬通货，送人稳"),
    "AKAK迪拜巧克力球/5粒礼盒装": ("🍫", "一年只做一个月！冠军巧克力球99，圣诞限定"),
    "8.5英寸沥水蒸盘": ("🥟", "饺子不再泡汤！24.9的沥水盘，厨房刚需"),
    "三款版型可选❗️条纹撞色针织衫系列": ("🧶", "三款领型任挑，55穿出复古松弛感"),
    "【雪花麋鹿7双】西班牙LUIS VECENTE新年大红羊毛袜": ("🧦", "7双羊毛袜29.9，新年红袜子，好运上头"),
    "秋冬必备神器！【五支装】Voliko木瓜膏C007": ("👄", "19.9五支木瓜膏，嘴唇干裂的救星"),
    "STIU®LU系羊毛蚕丝双向拉链外套": ("🧥", "羊毛蚕丝外套清仓39.9，最后一批手慢无"),
}

CAT_ICON = {1: "食品", 2: "日用", 3: "服饰", 5: "美妆"}


def short_name(p):
    """明细表里用的短名：去掉营销前缀。"""
    n = p["goodsName"].replace("❗️", "").replace("❗", "")
    for pre in ("前48小时限时破价", "秋冬必备神器！", "54x77cm"):
        n = n.replace(pre, "")
    return n.strip()[:34]


def build_xlsx(plan, path):
    wb = Workbook()
    ws = wb.active
    ws.title = "推广明细"
    head = ["时间", "类目", "商品", "到手价", "昨日单量", "昨日访客", "转化率",
            "累计单量", "退款率", "来源号", "链接"]
    ws.append(head)
    hfill = PatternFill("solid", fgColor="C00000")
    hfont = Font(color="FFFFFF", bold=True, size=11)
    thin = Side(style="thin", color="E6E6E6")
    bd = Border(left=thin, right=thin, top=thin, bottom=thin)
    for c in ws[1]:
        c.fill, c.font, c.border = hfill, hfont, bd
        c.alignment = Alignment(horizontal="center", vertical="center")

    for p in plan:
        ws.append([p["time"], CAT_ICON.get(p["cat"], ""), short_name(p), p["price"],
                   p["ord_y"], p["uv_y"], f'{p["turn"]}%', p["life_orders"],
                   f'{p["refund_rate"] * 100:.1f}%',
                   "汤团" if p["account"] == "tang" else "汤团²", p["link"]])
        r = ws.max_row
        ws.cell(row=r, column=11).font = Font(color="0563C1", underline="single")
        for c in range(1, 12):
            cell = ws.cell(row=r, column=c)
            cell.border = bd
            if c in (1, 2, 5, 6, 7, 8, 9, 10):
                cell.alignment = Alignment(horizontal="center")

    widths = [8, 7, 40, 9, 10, 10, 8, 9, 8, 8, 34]
    for i, w in enumerate(widths, 1):
        ws.column_dimensions[get_column_letter(i)].width = w
    ws.freeze_panes = "A2"

    # 第二张表：选品依据
    ws2 = wb.create_sheet("选品依据")
    ws2.append(["口径", "说明"])
    rows = [
        ("数据窗口", "昨日全天（queryPageGhGoodsRank dataType=20）"),
        ("销量", "昨日该款实际购买件数 buyQuantity"),
        ("访问量", "昨日该款 UV"),
        ("转化", "turnRate；UV<10 的样本按置信度收缩，避免「1 访客 1 单=100%」"),
        ("售后", "该款所在活动累计退款金额/成交金额，≥8% 直接剔除"),
        ("应季", "12 月权重词：冬季进补、年货礼盒、柑橘、保暖加绒、羊毛蚕丝、护肤"),
        ("类目", "DeepSeek 四分类（食品/日用/服饰美妆/杂物），缓存复用"),
        ("类目配额", "食品 5、日用 3（汤团）；服饰 5、美妆 2（汤团² 为主，美妆不够 1 条由汤团补）"),
        ("供货商", "同系列最多 2 条，避免单一家刷屏；药膏/治疗类不推"),
        ("排期", "9:00-21:00，早间吃喝、午间日用、下午到晚间穿戴美妆"),
    ]
    for a, b in rows:
        ws2.append([a, b])
    ws2.column_dimensions["A"].width = 12
    ws2.column_dimensions["B"].width = 86
    for c in ws2[1]:
        c.fill, c.font = hfill, hfont
    for r in ws2.iter_rows(min_row=2):
        for c in r:
            c.alignment = Alignment(wrap_text=True, vertical="top")

    wb.save(path)
    return path


def build_preview(plan, day):
    lines = [f"☀️ 早安～{day} 好物表来了！15 场，从早吃到晚 🛒",
             "点链接直接进团，手慢无👇"]
    for p in plan:
        icon, txt = COPY.get(p["goodsName"], ("🛍", short_name(p)))
        lines.append("")
        lines.append(f'{p["time"]} {icon} {txt}')
        lines.append(f"👉 {p['link']}")
    return "\n".join(lines) + "\n"


def build_md(plan, day, path):
    L = [f"# {day} 社群推广计划（15 条 · 9:00-21:00）", ""]
    L.append("| 时间 | 类目 | 商品 | 到手价 | 昨日单 | 昨日UV | 转化 | 累计单 | 退款率 | 来源 |")
    L.append("|---|---|---|---|---|---|---|---|---|---|")
    for p in plan:
        L.append("| {t} | {c} | {n} | ¥{pr} | {o} | {u} | {tr}% | {l} | {r}% | {a} |".format(
            t=p["time"], c=CAT_ICON.get(p["cat"], ""), n=short_name(p), pr=p["price"],
            o=p["ord_y"], u=p["uv_y"], tr=p["turn"], l=p["life_orders"],
            r=round(p["refund_rate"] * 100, 1),
            a="汤团" if p["account"] == "tang" else "汤团²"))
    L += ["", "## 8:00 预告文案（整段复制发群）", "", "```", build_preview(plan, day).strip(), "```"]
    body = "\n".join(L) + "\n"
    open(path, "w", encoding="utf-8").write(body)
    return path


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--plan", default="")
    a = ap.parse_args()
    if a.plan:
        pj = a.plan
    else:
        day = (datetime.date.today() + datetime.timedelta(days=1)).isoformat()
        pj = os.path.join(DATA, f"promo_plan_{day}.json")
    d = json.load(open(pj, encoding="utf-8"))
    plan, day = d["items"], d["date"]
    tag = day.replace("-", "")
    os.makedirs(OUT, exist_ok=True)
    x = build_xlsx(plan, os.path.join(OUT, f"群推广明细_{tag}.xlsx"))
    m = build_md(plan, day, os.path.join(OUT, f"群推广计划_{tag}.md"))
    t = os.path.join(OUT, f"群推广预告_{tag}.txt")
    open(t, "w", encoding="utf-8").write(build_preview(plan, day))
    print("→", x, "\n→", m, "\n→", t, flush=True)
    print("\n" + build_preview(plan, day))


if __name__ == "__main__":
    main()
