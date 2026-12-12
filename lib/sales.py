# -*- coding: utf-8 -*-
"""売上・販売数量の共通の数え方。在庫・帳簿（20精米トン判定）・収支・分析は、すべてここを使う。

数えるもの（在庫の出庫と同じルール。lib/stock.build_movements が元）
- 消費者向け … 出荷確定した注文（同じ伝票番号の重複は1件）
- 請求先（請求先マスタのお客様）… 発行済みの領収書。領収書の無いものは確定済みの請求書
    （月まとめの請求書は、同じ月に確定した個別の請求書の分を引いた差額）
    書類がまだ無い出荷は、注文のまま数える（書類が出たら書類で数え直す）
- 在庫画面で「除外」にした行は、数量も金額も数えない

金額は、注文は商品の単価×個数、書類は書類の金額（税込）。
"""
from __future__ import annotations

from collections import defaultdict
from datetime import date

from . import db, ledger, logic, stock

DOC_GROUP = "店舗・請求先への納品"


def _f(v) -> float:
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def invoice_amount(p: dict, pendings: dict) -> float:
    """請求書の売上金額。月まとめの請求書は、同じ月に確定済みの個別の請求書と重ねない。"""
    amt = _f(p.get("amount"))
    if not p.get("monthly"):
        return amt
    done = sum(_f(q.get("amount")) for q in pendings.values()
               if q is not p and q.get("client_id") == p.get("client_id")
               and q.get("target_ym") == p.get("target_ym")
               and q.get("status") == "sent" and not q.get("monthly"))
    return max(amt - done, 0.0)


def records(orders=None, pendings=None, clients=None, receipts=None, cfg=None, flags=None) -> list[dict]:
    """売上1件ごとの行（日付の古い順）。

    各行: date / source（注文・領収書・請求書）/ customer / customer_id / product / group / qty /
          amount / genmai_kg / seimai_kg / rice_type / order_id（注文のときだけ）/ needs_check
    """
    from . import billing
    orders = db.list_orders() if orders is None else orders
    pendings = billing.get_pendings() if pendings is None else pendings
    clients = billing.get_clients() if clients is None else clients
    receipts = (db.get_setting(billing.RECEIPTS_KEY) or {}) if receipts is None else receipts
    cfg = stock.load_config() if cfg is None else cfg
    flags = ledger.load_flags() if flags is None else flags

    out, _ = stock.build_movements(orders, pendings, clients, cfg, flags, receipts)
    kg: dict[tuple, dict] = defaultdict(lambda: defaultdict(float))   # ref -> (うるち/もち, 形態) -> kg
    whole: dict[tuple, float] = defaultdict(float)                    # ref -> 除外する前のkg
    for r in out:
        if r["dup"] or r.get("skip"):
            continue
        whole[r["ref"]] += r["kg"]
        if not r["excluded"] and r["kg"] > 0:
            kg[r["ref"]][(r["rice_type"], r["form"])] += r["kg"]

    def share(ref) -> float:
        """在庫画面で一部（または全部）を除外した書類・注文は、金額も同じ割合で外す。"""
        t = whole.get(ref, 0.0)
        return sum(kg[ref].values()) / t if t > 0 else 1.0

    def row(d, ref, source, customer, cid, product, group, qty, amount, order_id=0, needs_check=False):
        parts = kg.get(ref) or {}
        rt = next(iter(parts))[0] if parts else ledger.product_rice_type(product, flags)
        return {"date": d, "ref": ref, "source": source, "customer": customer, "customer_id": cid,
                "product": product, "group": group, "qty": qty, "amount": amount,
                "genmai_kg": sum(v for (_, f), v in parts.items() if f == "玄米"),
                "seimai_kg": sum(v for (_, f), v in parts.items() if f == "精米"),
                "rice_type": rt, "order_id": order_id, "needs_check": needs_check}

    rows: list[dict] = []
    covered = stock.covered_order_ids(orders, pendings, clients, cfg, receipts)
    for o in logic.countable_orders(orders):
        oid = int(o.get("id") or 0)
        if o.get("status") != "shipped" or oid in covered:
            continue
        d = stock._order_date(o)
        if d is None:
            continue
        ref = ("order", oid)
        qty = int(o.get("qty") or 1)
        _, needs_check = ledger.split_order(o, flags)
        rows.append(row(d, ref, "注文", o.get("customer_name") or "", int(o.get("customer_id") or 0),
                        o.get("product_name") or "", o.get("product_name") or "(不明)", qty,
                        _f(o.get("price")) * qty * share(ref), oid, needs_check))

    cl_by_id = {c["id"]: c for c in clients}

    def client_info(client_id: str, fallback: str = "") -> tuple[str, int, str]:
        c = cl_by_id.get(client_id) or {}
        name = stock._clean_name(c.get("name") or fallback or client_id or "").rstrip("様").strip()
        return name, int(c.get("customer_id") or 0), (c.get("item_desc") or "お米")

    for rid, v in receipts.items():
        d = ledger.parse_date(v.get("issue_date"))
        if d is None:
            continue
        ref = ("receipt", rid)
        name, cid, item = client_info(v.get("client_id"))
        rows.append(row(d, ref, "領収書", name, cid, f"{item}（領収書）", DOC_GROUP, 1,
                        _f(v.get("amount")) * share(ref)))

    if cfg.get("count_sent_invoices", True):
        rec_keys = {v.get("invoice_key") for v in receipts.values() if v.get("invoice_key")}
        rec_pairs = {(v.get("client_id"), v.get("issue_date")) for v in receipts.values()
                     if not v.get("invoice_key")}
        for k, p in pendings.items():
            if p.get("status") != "sent" or k in rec_keys \
                    or (p.get("client_id"), p.get("issue_date")) in rec_pairs:
                continue
            d = ledger.parse_date(p.get("issue_date"))
            if d is None:
                continue
            ref = ("invoice", k)
            amount = invoice_amount(p, pendings) * share(ref)
            if amount <= 0 and not kg.get(ref):
                continue            # 月まとめで、個別の請求書と全部重なっているもの
            name, cid, item = client_info(p.get("client_id"), p.get("client_name") or "")
            rows.append(row(d, ref, "請求書", name, cid, f"{item}（請求書 {p.get('doc_number') or ''}）".replace(" ）", "）"),
                            DOC_GROUP, 1, amount))

    rows = [r for r in rows if r["amount"] > 0 or r["genmai_kg"] + r["seimai_kg"] > 0]
    rows.sort(key=lambda r: (r["date"], r["order_id"], str(r["ref"])))
    return rows


def in_range(rows: list[dict], start: date, end: date) -> list[dict]:
    return [r for r in rows if start <= r["date"] <= end]


def as_order_rows(rows: list[dict]) -> list[dict]:
    """分析画面の集計（注文の形のデータを受け取る）に渡せる形にする。"""
    out = []
    for r in rows:
        qty = int(r["qty"] or 1)
        out.append({"order_date": r["date"].isoformat(), "price": r["amount"] / qty, "qty": qty,
                    "product_name": r["group"], "customer_name": r["customer"],
                    "customer_id": r["customer_id"], "needs_milling": r["seimai_kg"] > 0,
                    "weight_kg": r["seimai_kg"] / qty, "source": r["source"]})
    return out
