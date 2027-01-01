# -*- coding: utf-8 -*-
"""PR-A 投诉待办投影自测：同步/存量 backlog/风险初判/SLA/认领进度状态机/审计。"""
import copy
import importlib
import json
import os
import shutil
import sys
import tempfile
import types

NOW = 1_800_000_000.0


def _thread(*msgs):
    return json.dumps([{"type": t, "time": ts, "content": c} for t, ts, c in msgs],
                      ensure_ascii=False)


def _row(cid, status=1, create=NOW - 600, thread=None, subject="问题", **extra):
    r = {
        "id": str(cid), "uid": "u%d" % cid, "goods_name": "商品%d" % cid,
        "goods_id": "9", "subject": subject, "ordersn": "SN%d" % cid,
        "order_id": str(100 + cid), "status": str(status),
        "create_time": str(int(create)), "update_time": str(int(create + 60)),
        "reply_time": "0", "delete_time": "0",
        "content": thread if thread is not None else _thread((0, int(create), "你好")),
    }
    r.update(extra)
    return r


def run():
    td = tempfile.mkdtemp(prefix="cpltq_")
    st = os.path.join(td, "state")
    os.makedirs(st, exist_ok=True)
    kw = types.ModuleType("kefu_watch")
    kw.ST_DIR = st
    kw.BASE = td
    names = ["kefu_watch", "complain_queue"]
    saved = {n: sys.modules.pop(n, None) for n in names}
    try:
        sys.modules["kefu_watch"] = kw
        here = os.path.dirname(os.path.abspath(__file__))
        if here not in sys.path:
            sys.path.insert(0, here)
        cq = importlib.import_module("complain_queue")
        assert cq.ST == st and cq.CPLT_Q == os.path.join(st, "complain_queue.json")

        # ---- 风险初判：只看主题 + 客户消息
        assert cq.classify_risk("订单退款申请", []) == "money"
        assert cq.classify_risk("点击选择问题并详细说明", ["你们少发了两个"]) == "money"
        assert cq.classify_risk("闪退无法使用", ["你们不支持退换吗"]) == "normal"
        assert cq.classify_risk("闪退无法使用", ["我要退货"]) == "money"
        assert cq.classify_risk("闪退无法使用", []) == "normal"
        assert cq.classify_risk("账号问题", ["打不开"]) == "normal"
        print("RISK_OK")

        # ---- 关联会话待办
        with open(os.path.join(st, "human_queue.json"), "w", encoding="utf-8") as f:
            json.dump({"u2": {"uid": "u2", "ordersn": "SN2", "order_id": 102,
                              "status": "unclaimed", "ts": NOW - 100}}, f)

        # 5 条：1 资金等待(45m前) / 2 普通等待(5m前) / 3 客户追问 / 4 客服已回复挂起 / 5 普通新
        r1 = _row(1, 1, NOW - 45 * 60, subject="订单退款申请",
                  thread=_thread((0, NOW - 45 * 60, "我要退款"),))
        r2 = _row(2, 1, NOW - 5 * 60, subject="闪退无法使用",
                  thread=_thread((0, NOW - 5 * 60, "闪退"),))
        r3 = _row(3, 2, NOW - 3 * 3600, subject="地址错误无法下载",
                  thread=_thread((0, NOW - 3 * 3600, "地址错"), (1, NOW - 2 * 3600, "已修正"),
                                 (0, NOW - 900, "还是不行")))
        r4 = _row(4, 2, NOW - 5 * 3600, subject="点击选择问题并详细说明",
                  thread=_thread((0, NOW - 5 * 3600, "问一下"), (1, NOW - 4 * 3600, "不支持退换")))
        r5 = _row(5, 1, NOW - 60, subject="闪退无法使用",
                  thread=_thread((0, NOW - 60, "闪退"), (1, NOW - 30, "不支持退换")))
        rows = [r1, r2, r3, r4, r5]

        out = cq.sync_from_rows(rows, [], now=NOW)
        assert out["first_sync"] is True and out["open"] == 5 and out["backlog"] == 5, out
        assert out["backlog_open"] == 5 and out["meta"]["summary_sent"] is False
        assert "未结 5 条" in out["summary"] and "资金类 1 条" in out["summary"], out["summary"]
        m = cq.get_map(now=NOW)
        it1 = m[1]
        assert it1["risk"] == "money" and it1["sla_class"] == "money", it1
        assert it1["sla_mode"] == "first_reply" and it1["backlog"] is True
        assert it1["first_due_at"] == cq._fmt_ts(NOW - 45 * 60 + 5 * 60), it1
        assert it1["claim_due_at"] == cq._fmt_ts(NOW - 45 * 60 + 10 * 60), it1
        assert it1["overdue_first"] and it1["overdue_claim"] and not it1["stale_overdue"]
        assert it1["level_now"] == 1, it1
        it2 = m[2]
        assert it2["risk"] == "normal" and it2["linked_session_uid"] == "u2", it2
        assert it2["level_now"] == 0 and not it2["overdue_first"] and not it2["overdue_claim"]
        it3 = m[3]
        assert it3["sla_mode"] == "customer_followup" and it3["clock_ts"] == int(NOW - 900)
        assert it3["backlog"] is True
        assert it3["overdue_first"] and it3["overdue_first_min"] >= 4, it3
        it4 = m[4]
        assert it4["sla_mode"] == "suspended" and it4["other_replied"] is True
        assert it4["stale_due_at"] == cq._fmt_ts(NOW - 4 * 3600 + 24 * 3600), it4
        assert not it4["overdue_first"] and not it4["stale_overdue"]
        it5 = m[5]
        assert it5["risk"] == "normal" and it5["other_replied"] is True, it5
        assert it5["sla_mode"] == "first_reply"
        c = cq.counts(now=NOW)
        assert c["open"] == 5 and c["overdue"] == 2 and c["unclaimed"] == 5, c
        assert c["money_open"] == 1 and c["suspended"] == 1 and c["backlog_open"] == 5, c
        assert c["badge"] == 4, c  # 4 条还在等首响/追问（挂起的 1 条不算）
        assert "未结 5 条" in cq.backlog_summary(now=NOW)
        print("SYNC_BOOTSTRAP_OK")

        # ---- 第二轮：新增 6（非 backlog）+ 关闭 2（库中 status=3）
        r6 = _row(6, 1, NOW - 120, subject="订单退款申请", ordersn="S1234567890",
                  thread=_thread((0, NOW - 120, "退我差价"),))
        rows2 = [r1, r3, r4, r5, r6]
        out2 = cq.sync_from_rows(rows2, [{"id": "2", "status": "3", "delete_time": "0"}], now=NOW)
        assert out2["first_sync"] is False
        assert 6 in out2["new"] and 2 in out2["closed"], out2
        assert out2["backlog_open"] == 4 and out2["open"] == 5
        m2 = cq.get_map(now=NOW)
        assert m2[6]["backlog"] is False and m2[6]["risk"] == "money"
        assert m2[2]["status"] == "closed" and m2[2]["mall_status"] == 3
        assert m2[2]["overdue_first"] is False and m2[2]["overdue_claim"] is False
        assert m2[2]["unclaimed"] is False
        audit = cq.audit_tail(50)
        actions = [a.get("action") for a in audit]
        assert "bootstrap" in actions and "new" in actions and "close" in actions, actions
        print("SYNC_DELTA_OK")

        # ---- 状态机：认领 / 并发 / 管理员改派 / 认领幂等
        bad = cq.claim(6, actor="alice", lock_ver=None)
        assert not bad["ok"] and bad.get("conflict"), bad
        bad = cq.claim(6, actor="alice", lock_ver=99)
        assert not bad["ok"] and bad["error"] == "lock conflict", bad
        ok = cq.claim(6, actor="alice", lock_ver=0)
        assert ok["ok"] and ok["item"]["status"] == "claimed", ok
        assert ok["item"]["assignee"] == "alice" and ok["item"]["lock_ver"] == 1
        assert ok["item"]["other_replied"] is False
        again = cq.claim(6, actor="alice", lock_ver=1)
        assert again["ok"] and again.get("idempotent") is True, again
        bob = cq.claim(6, actor="bob", lock_ver=1)
        assert not bob["ok"] and bob["error"] == "already claimed", bob
        take = cq.claim(6, actor="owner", lock_ver=1, admin_reassign=True)
        assert take["ok"] and take["item"]["assignee"] == "owner", take
        lv = take["item"]["lock_ver"]
        print("CLAIM_OK")

        # ---- 写进度：必须认领人 / 不能结单 / 待店主决策只能前进 / 改风险资金
        no = cq.progress(6, actor="alice", lock_ver=lv, note="x")
        assert not no["ok"] and no["error"] == "assignee mismatch", no
        no = cq.progress(6, actor="owner", lock_ver=lv, status="closed")
        assert not no["ok"] and no["error"] == "invalid status", no
        pg = cq.progress(6, actor="owner", lock_ver=lv, status="waiting_owner",
                         note="客户电话 13800001111 要求退款", owner_summary="订单 S1234567890 申请退款")
        assert pg["ok"] and pg["item"]["status"] == "waiting_owner", pg
        assert pg["item"]["needs_owner_decision"] is True
        assert "13800001111" not in pg["item"]["note"] and "S1234567890" not in pg["item"]["owner_summary"], pg
        lv = pg["item"]["lock_ver"]
        back = cq.progress(6, actor="owner", lock_ver=lv, status="claimed")
        assert not back["ok"] and back["error"] == "invalid transition", back
        pg2 = cq.progress(6, actor="owner", lock_ver=lv, note="等待财务确认")
        assert pg2["ok"] and pg2["item"]["status"] == "waiting_owner"
        lv = pg2["item"]["lock_ver"]
        # 退普通风险（人工）也应保留 risk_manual
        pg3 = cq.progress(6, actor="owner", lock_ver=lv, risk="normal", needs_owner_decision=False)
        assert pg3["ok"] and pg3["item"]["risk"] == "normal" and pg3["item"]["risk_manual"] is True
        assert pg3["item"]["sla_class"] == "money", pg3  # waiting_owner=needs_owner_decision 仍按资金档
        print("PROGRESS_OK")

        # ---- BOT 代理认领：固定 actor，不信请求方字段
        ag = cq.agent_claim(5, lock_ver=0)
        assert ag["ok"] and ag["item"]["assignee"] == cq.AGENT_ACTOR, ag
        ag2 = cq.agent_claim(5, lock_ver=1)
        assert ag2["ok"] and ag2.get("idempotent") is True, ag2
        print("AGENT_CLAIM_OK")

        # ---- 释放：非认领人拒绝 / 认领人释放
        r_bad = cq.release(5, actor="bob", lock_ver=1)
        assert not r_bad["ok"] and r_bad["error"] == "assignee mismatch", r_bad
        r_ok = cq.release(5, actor=cq.AGENT_ACTOR, lock_ver=1, reason="交接白班")
        assert r_ok["ok"] and r_ok["item"]["status"] == "unclaimed", r_ok
        assert r_ok["item"]["other_replied"] is True
        assert "交接白班" in r_ok["item"]["note"]
        print("RELEASE_OK")

        # ---- 再同步：认领元数据不被覆盖；客服回复后转挂起；closed 可重开
        r6b = _row(6, 2, NOW - 120, subject="订单退款申请",
                   thread=_thread((0, NOW - 120, "退我差价"), (1, NOW - 20, "已提交退款申请")))
        r5b = _row(5, 2, NOW - 60, subject="闪退无法使用",
                   thread=_thread((0, NOW - 60, "闪退"), (1, NOW - 10, "请更新到最新版")))
        out3 = cq.sync_from_rows([r1, r3, r4, r5b, r6b], [], now=NOW)
        m3 = cq.get_map(now=NOW)
        assert m3[6]["assignee"] == "owner" and m3[6]["status"] == "waiting_owner", m3[6]
        assert m3[6]["sla_mode"] == "suspended" and m3[6]["mall_status"] == 2
        assert m3[6]["first_reply_at"] != "" and m3[6]["last_kefu_at"] != ""
        assert m3[5]["status"] == "unclaimed" and m3[5]["sla_mode"] == "suspended"
        assert m3[5]["other_replied"] is True
        # 已关闭的 2 若重新出现在未结集合 -> 重开（unclaimed，保留 backlog 标记以外的执行状态重置）
        r2b = _row(2, 1, NOW - 5 * 60, subject="闪退无法使用")
        out4 = cq.sync_from_rows([r1, r2b, r3, r4, r5b, r6b], [], now=NOW)
        m4 = cq.get_map(now=NOW)
        assert m4[2]["status"] == "unclaimed"
        assert "reopen" in [a.get("action") for a in cq.audit_tail(80)]
        print("RESYNC_OK")

        # ---- 抄送 / 同步入口（db_rows 假实现）：SQL 只读，失败不误关单
        calls = []

        def fake_db(sql):
            calls.append(sql)
            if "status in (1,2)" in sql:
                return [copy.deepcopy(r1), copy.deepcopy(r6b)]
            if sql.startswith("select id,status,delete_time"):
                return [{"id": "3", "status": "4", "delete_time": "0"}]
            raise AssertionError("unexpected sql: " + sql)

        # 清空重来模拟首次同步
        if os.path.exists(cq.CPLT_Q):
            os.unlink(cq.CPLT_Q)
        res = cq.sync_from_db(now=NOW, db_rows=fake_db)
        assert res["open"] == 2 and res["backlog"] == 2 and res["first_sync"] is True, res
        assert all(s.strip().lower().startswith("select ") for s in calls), calls
        assert all((" update " not in s.lower() and " insert " not in s.lower()
                    and "delete from" not in s.lower()) for s in calls), calls
        assert any("delete_time=0" in s for s in calls)
        skipped = cq.sync_if_due(interval=30, now=NOW + 5, db_rows=fake_db)
        assert skipped.get("skipped") is True, skipped
        print("SYNC_DB_OK")

        print("AUDIT_COUNT", len(cq.audit_tail(200)))
        print("COMPLAIN_QUEUE_OK")
    finally:
        for n in names:
            sys.modules.pop(n, None)
        for n, old in saved.items():
            if old is not None:
                sys.modules[n] = old
        shutil.rmtree(td, ignore_errors=True)
    run_panel()


def run_panel():
    """panel_mall.complains() 合并投影、筛选与逾期优先排序（假 db_rows）。"""
    import re
    import time
    td = tempfile.mkdtemp(prefix="cpltp_")
    st = os.path.join(td, "state")
    os.makedirs(st, exist_ok=True)
    kw = types.ModuleType("kefu_watch")
    kw.ST_DIR = st
    kw.BASE = td
    pc = types.ModuleType("panel_common")
    for k in ("AI_CFG", "DEEPSEEK_KEY", "MYCNF", "SPEECH_JSON", "SPEECH_SYNC", "ST"):
        setattr(pc, k, "" if k != "ST" else st)
    pc.kw = kw
    pc.tsy = None
    po = types.ModuleType("panel_ops")
    po._kefu_ids = lambda *a, **k: []
    names = ["kefu_watch", "complain_queue", "panel_common", "panel_ops", "panel_mall"]
    saved = {n: sys.modules.pop(n, None) for n in names}
    try:
        sys.modules["kefu_watch"] = kw
        sys.modules["panel_common"] = pc
        sys.modules["panel_ops"] = po
        here = os.path.dirname(os.path.abspath(__file__))
        if here not in sys.path:
            sys.path.insert(0, here)
        cq = importlib.import_module("complain_queue")
        pm = importlib.import_module("panel_mall")
        assert pm.cpltq is cq
        pm.tsy = None
        T = time.time()
        allrows = [
            # id, status, create, subject, thread
            dict(id="11", uid="u11", nickname="n11", goods_name="g11", goods_id="1",
                 subject="闪退无法使用", ordersn="SN11", order_id="211", status="1",
                 create_time=str(int(T - 60)), update_time=str(int(T - 30)), reply_time="0",
                 delete_time="0", total_price="10", supplier_name="s",
                 content=_thread((0, int(T - 60), "闪退"))),
            dict(id="12", uid="u12", nickname="n12", goods_name="g12", goods_id="1",
                 subject="订单退款申请", ordersn="SN12", order_id="212", status="1",
                 create_time=str(int(T - 3600)), update_time=str(int(T - 1800)), reply_time="0",
                 delete_time="0", total_price="20", supplier_name="s",
                 content=_thread((0, int(T - 3600), "我要退款"))),
            dict(id="13", uid="u13", nickname="n13", goods_name="g13", goods_id="1",
                 subject="地址错误无法下载", ordersn="SN13", order_id="213", status="2",
                 create_time=str(int(T - 7200)), update_time=str(int(T - 1800)), reply_time="0",
                 delete_time="0", total_price="30", supplier_name="s",
                 content=_thread((0, int(T - 7200), "地址错"), (1, int(T - 1800), "已修正"))),
            dict(id="14", uid="u14", nickname="n14", goods_name="g14", goods_id="1",
                 subject="点击选择问题并详细说明", ordersn="SN14", order_id="214", status="3",
                 create_time=str(int(T - 90000)), update_time=str(int(T - 90000)), reply_time="0",
                 delete_time="0", total_price="40", supplier_name="s",
                 content=_thread((0, int(T - 90000), "问"), (1, int(T - 80000), "好了"))),
        ]

        def fake(sql):
            s = sql.lower()
            if "count(*) c" in s:
                if "status in (3,4)" in s:
                    return [{"c": str(sum(1 for r in allrows if int(r["status"]) in (3, 4)))}]
                if "status=1" in s and "status in" not in s:
                    return [{"c": str(sum(1 for r in allrows if int(r["status"]) == 1))}]
                return [{"c": str(len(allrows))}]
            if "status in (1,2)" in s:
                return [copy.deepcopy(r) for r in allrows if int(r["status"]) in (1, 2)]
            m_id = re.search(r"where id=(\d+)", s)
            if m_id:
                return [copy.deepcopy(r) for r in allrows if int(r["id"]) == int(m_id.group(1))]
            m_st = re.search(r"status=(\d+)\s+order by", s)
            if m_st:
                want = int(m_st.group(1))
                return [copy.deepcopy(r) for r in allrows if int(r["status"]) == want]
            m = re.search(r"limit (\d+) offset (\d+)", s)
            lim, off = int(m.group(1)), int(m.group(2))
            closed = sorted([r for r in allrows if int(r["status"]) in (3, 4)],
                            key=lambda x: -int(x["id"]))
            return [copy.deepcopy(r) for r in closed[off:off + lim]]

        pm.db_rows = fake
        cq.sync_from_rows([r for r in allrows if int(r["status"]) in (1, 2)],
                          [{"id": "14", "status": "3", "delete_time": "0"}], now=T)

        d = pm.complains(status=0, page=1, limit=30)
        ids = [it["id"] for it in d["items"]]
        # 12 资金逾期(1h) > 11 普通未逾期 > 13 挂起 > 14 已结
        assert ids == [12, 11, 13, 14], ids
        assert d["total"] == 4 and d["wait"] == 2 and not d.get("error"), d
        it12 = d["items"][0]
        assert it12["risk"] == "money" and it12["overdue_first"] and it12["overdue_claim"], it12
        assert it12["sla_class"] == "money" and it12["backlog"] is True, it12
        assert it12["q_status"] == "unclaimed" and it12["unclaimed"] is True, it12
        assert d["items"][2]["sla_mode"] == "suspended", d["items"][2]
        assert d["counts"]["overdue"] == 1 and d["counts"]["money_open"] == 1, d["counts"]
        assert d["counts"]["badge"] == 2 and d["counts"]["backlog_open"] == 3, d["counts"]
        assert "backlog_summary" in d["counts"]

        # 筛选：逾期 / 资金 / 挂起 / 未认领
        assert [it["id"] for it in pm.complains(status=0, flt="overdue")["items"]] == [12]
        assert [it["id"] for it in pm.complains(status=0, flt="money")["items"]] == [12]
        assert [it["id"] for it in pm.complains(status=0, flt="suspended")["items"]] == [13]
        assert [it["id"] for it in pm.complains(status=1, page=1, limit=1)["items"]] == [12]
        assert pm.complains(status=1, page=1, limit=1)["total"] == 2
        assert [it["id"] for it in pm.complains(status=3)["items"]] == [14]

        # 认领后合并状态
        cur = cq.get_item(11, now=T)
        ok = cq.claim(11, actor="alice", lock_ver=cur["lock_ver"])
        assert ok["ok"], ok
        d2 = pm.complains(status=0)
        it11 = [it for it in d2["items"] if it["id"] == 11][0]
        assert it11["assignee"] == "alice" and it11["q_status"] == "claimed", it11
        assert [it["id"] for it in pm.complains(status=0, flt="claimed")["items"]] == [11]
        # 详情接口
        one = pm.complain_get(12)
        assert one["id"] == 12 and one["risk"] == "money" and one["overdue_first"], one
        assert one["first_due_at"] and one["first_reply_at"] == "", one
        print("PANEL_COMPLAINS_OK")
    finally:
        for n in names:
            sys.modules.pop(n, None)
        for n, old in saved.items():
            if old is not None:
                sys.modules[n] = old
        shutil.rmtree(td, ignore_errors=True)


if __name__ == "__main__":
    run()
