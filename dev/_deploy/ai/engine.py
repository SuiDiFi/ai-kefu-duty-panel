# -*- coding: utf-8 -*-
"""AI 售后决策引擎：分流闸门 + 工具调用循环 + 输出清洗。"""
import json
import re

from . import datatools
from .persona import system_prompt

# 硬闸门：命中即直接转人工，不消耗 LLM（投诉/资金/账号安全/监管）
HARD_TRANSFER = [
    "投诉", "举报", "退钱", "退款", "退我", "退一下", "退单", "赔", "赔偿", "索赔",
    "12315", "工商", "消协", "法院", "起诉", "报警", "曝光", "黑店", "骗子", "骗钱", "被骗",
    "差评", "维权", "欺诈", "诈骗", "律师",
    "提现", "解绑", "换绑", "改绑", "冻结", "无法登录", "登不上", "找回密码",
]

TRANSFER_REPLY = "这个我帮你找专人处理下 稍等一下"

# 老板说话风格里的称呼词。规则：默认直接说事，一轮对话里最多带一次称呼，
# 且只在开头用；连着几条回复不许每条都喊（prompt 是软规则，这里加硬闸门兜底）。
CALL_WORDS = ("帅哥", "哥们", "老弟")

# 视觉模型识别成功时，kefu_ai 会把图片文字拼成 "[图片内容] xxx" 再喂进来。
# 带这个前缀 == 模型"看得见"这张图，必须走正常 LLM 流程，不许按非文本消息转人工。
# （单一来源：kefu_ai.VISION_PREFIX 直接引用本常量，改这里即可。）
VISION_PREFIX = "[图片内容] "

# 图片识别成功后的追问提示：拼在用户消息尾部，逼模型"复述 + 作答 + 追问 + 记录"
_VISION_NUDGE = (
    "\n\n【系统提醒·图片已识别】上面这段是系统把客户发的图片识别成的文字，"
    "你就是看到了这张图，严禁以「客户发的是图片」为由转人工或敷衍。按下面四步做：\n"
    "1) 先复述你从图里看到的关键信息（订单号/金额/报错原文/商品名，有几条说几条）；\n"
    "2) 按内容判断并作答——能查的先用工具查（订单号查订单、商品名查商品），查到就给结论；\n"
    "3) 只要客户诉求还没完全清楚（还缺型号/数量/平台/预算/要办的哪件事），"
    "就在这一轮里顺势追问 1-2 个最关键的细节，别只回一句「稍等」就结束；\n"
    "4) 把已经确认下来的客户需求要点用 save_requirement 工具记下来（同一主题会自动合并更新）。"
)


# 售后分析卡提示头：kefu_ai 命中硬闸门但分析卡判定可自助时，
# 把卡片结论与纪律拼在用户消息尾部（与 _VISION_NUDGE 同套路，只影响本轮提示）
AFTERSALE_HINT_HEAD = "\n\n【系统提醒·售后分析卡】"


def _strip_call(txt):
    """去掉开头的称呼（帅哥/哥们/老弟）及其后紧跟的标点空格；没有就原样返回"""
    t = (txt or "").lstrip()
    for w in CALL_WORDS:
        if t.startswith(w):
            return t[len(w):].lstrip(" ，,。.！!？?~～、;；:：")
    return txt or ""


def _last_kefu_had_call(history):
    """上一句 AI 回复是否已经以称呼开头（是的话这句不许再带称呼开头）"""
    for h in reversed(history or []):
        if h.get("from") == "kefu":
            return (h.get("msn") or "").lstrip().startswith(CALL_WORDS)
    return False


def hard_transfer(text):
    t = text or ""
    for k in HARD_TRANSFER:
        if k in t:
            return k
    return ""


def clean(text):
    t = (text or "").strip()
    t = t.replace("**", "").replace("`", "").replace("##", "")
    t = re.sub(r"^\s*[#>*\-•]\s*", "", t, flags=re.M)
    t = re.sub(r"\n{3,}", "\n\n", t)
    t = t.strip().strip('"').strip("“”")
    if len(t) > 300:
        t = t[:300].rstrip() + "…"
    return t


def _trim_history(history):
    """裁掉尾部【没有客服答复的悬空用户消息】。

    成因：用户消息对应的回复若被节流/异常吞掉，该用户消息在下一轮 history 里就成了
    悬空消息，模型会把它当成"待补答的主题"，导致客户发"你好"却收到上一话题的答案。
    这里只保留以客服消息结尾的闭环片段，并合并相邻同角色消息。
    """
    h = [dict(x) for x in (history or [])]
    # 1) 裁掉尾部没有客服答复的悬空用户消息
    while h and h[-1].get("from") != "kefu":
        h.pop()
    # 2) 连续的用户消息（中间没有客服答复）只保留最后一条：
    #    客户连发时最新一条才代表当前诉求，避免更早的旧话题把回复带偏
    seq = []
    for x in h:
        role = x.get("from") or "user"
        if seq and (seq[-1].get("from") or "user") == role == "user":
            seq[-1] = dict(x)
        else:
            seq.append(dict(x))
    # 3) 合并相邻同角色（客服侧可能存在连续多条）
    out = []
    for x in seq:
        role = x.get("from") or "user"
        txt = x.get("msn") or ""
        if out and out[-1]["from"] == role:
            out[-1]["msn"] = (out[-1]["msn"] + " / " + txt)[:400]
        else:
            out.append({"from": role, "msn": txt})
    return out


def _build_messages(sess, history, user_text, hint=""):
    msgs = [{"role": "system", "content": system_prompt(sess)}]
    for h in _trim_history(history)[-8:]:
        msgs.append({"role": "assistant" if h.get("from") == "kefu" else "user",
                     "content": h.get("msn", "")})
    # 图片识别成功：尾部追加"复述→作答→追问→记录"四步提示（只影响本轮提示，不改动落库原文）
    tail = user_text or ""
    if tail.startswith(VISION_PREFIX):
        tail += _VISION_NUDGE
    if hint:
        tail += hint
    msgs.append({"role": "user", "content": tail})
    return msgs


_PRICE_CLAIM_RE = re.compile(
    r"(?:\d+(?:\.\d+)?\s*(?:元|块|钱|米|rmb|RMB)"
    r"|[¥￥]\s*\d+(?:\.\d+)?"
    r"|(?:售价|价格|报价|只要|一共|卖|是)\s*\d+(?:\.\d+)?)")

# 客户只要沾上这些，就必须先查商城再开口
_PRICE_INTENT = ("多少钱", "什么价", "价格", "售价", "报价", "怎么卖", "多少钱一个",
                 "贵吗", "贵不贵", "便宜", "几块", "多少米", "优惠", "打折", "活动价")
_STOCK_INTENT = ("有货", "没货", "库存", "还有吗", "有没有货", "能买吗", "可以买吗", "上架")
_GOODS_INTENT = ("怎么样", "好不好用", "好用吗", "能用吗", "是什么", "干嘛", "做什么",
                 "区别", "推荐", "介绍", "哪个", "这款", "这个商品", "这个卡", "这个码",
                 "支持吗", "怎么用", "功能")


def _has_price_claim(text):
    """这句话里有没有报出一个具体价格。"""
    return bool(_PRICE_CLAIM_RE.search(text or ""))


# 「空头支票」硬闸门：AI 说了要帮客户重发 / 补发 / 换货，却没真提交工单
# ——客户会一直等一个根本没人执行的动作。2026-10-18 uid 14564 就是这么卡的：
#   AI 回完「我这边也帮你重新发一次 稍等下」就没下文了，工单其实在等人点确认。
_ACTION_PROMISE = re.compile(
    r"(帮你(?:重|重新)?发|帮你补发|我这边(?:也)?帮你发|我给你(?:重|重新)?发|"
    r"补发给你|我这就(?:给你)?发|马上(?:给你)?发|重发一次|再发(?:一次)?给你)")


# 过去时陈述（"已经发了/早就发你了"）不是承诺，别误判——
# 误判会让 AI 去补一张重复的重发工单，反而添乱。
_ACTION_DONE = re.compile(r"(已经?发(?:了|给你|过去|出去)?|早就发|都(?:已经)?发了|已发|发过|发给你了)")


def _promises_action(text):
    """这句回复是不是在向客户承诺一个「我来给你发/补发」的**未来**动作。"""
    t = text or ""
    if _ACTION_DONE.search(t):
        return False
    return bool(_ACTION_PROMISE.search(t))


# 身份口径（2026-10-19 老板拍板：不否认不承认，自称「小美」）
# 命中即拦截：自称真人 / 否认是 AI。宁可被客户怀疑成 AI，也不做「我不是机器人」这种自证。
_IDENTITY_CLAIM = re.compile(
    r"(真人客服|我是真人|我不是机器人|我不是ai|不是机器人|真不是|人工客服|"
    r"我是人工|确实是人|确实是真人|我是人不是|我是真人|就是真人|本人是真人)")


def _claims_human(text):
    """这句是不是在自称真人 / 否认自己是 AI。"""
    return bool(_IDENTITY_CLAIM.search(text or ""))


# 复读机检测：空话配额
# 踩过的坑（uid 10826，2026-10-17）：客户连问 5 次「好了吗/要多久/还没反应吗」，
# AI 回「还在核实」「我盯着」「刚看了下还在核实」「我没敢放下」「还在等后台」——
# 同义复读五轮，这是比身份更致命的破绽（真人被催 5 次不可能原地打转）。
#
# 机制：同一会话里 AI 已经说过 2 次「无实质信息的安抚话」后，再来纯空话就打回。
# 为什么不按「和上句像不像」判：安抚话本来句式就相近，按相似度会误伤正常服务
# （「我帮你查下」「我查一下状态」其实是有进展的）。按**配额**判更准——
# 第 1、2 次放行（正常人也会安抚），第 3 次起必须给新信息或转人工。
_BOILER_WORDS = (
    "还在核实", "正在核实", "我盯着", "我没敢放下", "还在等", "等后台",
    "稍等", "等一下", "马上回", "第一时间", "有结果", "有动静", "应该快", "马上好",
    "别急", "急什么", "放心", "帮你催", "我催一下", "催一下",
    "找专人", "安排下", "帮你安排", "我这边", "这边帮你", "帮你查", "我看下", "查一下",
    "我看", "帮你想",
)


def _is_boiler(t):
    """这句是不是「纯安抚话」——去掉所有套话词后，几乎没剩实质内容。"""
    s = re.sub(r"[\s\W\d_]+", "", t or "")
    for w in _BOILER_WORDS:
        s = s.replace(w, "")
    return len(s) < 10


def _is_repeat(text, history, quota=2):
    """这句是不是又一句没新信息的安抚话（复读）。

    只拦**纯空话**且**该会话已经说过 quota 次以上**空话的情况：
    带订单号/金额/卡密等硬信息的一律放行（那是在给新进展）。
    """
    t = (text or "").strip()
    # 太短（「好」「嗯」「收到」）是正常短应答，不参与复读判定
    if len(t) < 4 or len(t) > 140:
        return False
    if re.search(r"\d{4,}", t):            # 带硬信息 = 有新进展，放行
        return False
    if not _is_boiler(t):                  # 不是纯空话，放行
        return False
    n = 0
    for h in (history or []):
        if not isinstance(h, dict) or h.get("role") != "assistant":
            continue
        c = h.get("content") or ""
        if c and not re.search(r"\d{4,}", c) and _is_boiler(c):
            n += 1
    return n >= quota


def _need_lookup(text):
    """客户这句话要不要先查商城才准开口。"""
    t = text or ""
    for k in _PRICE_INTENT:
        if k in t:
            return True
    for k in _STOCK_INTENT:
        if k in t:
            return True
    for k in _GOODS_INTENT:
        if k in t and re.search(u"[\u4e00-\u9fa5A-Za-z0-9]{2,}", t):
            return True
    return False


# 售后/投诉意图：客户在问售后进度、催处理、问换货结果——必须先查他自己的投诉工单
# 再开口。2026-10-18 踩过的坑：客户催「售后四天没人处理」，AI 看不见商城投诉表，
# 只会说「帮你找专人」；其实工单早在流程里、换货都安排好了，一句话就能稳住人。
_COMPLAINT_INTENT = (
    "售后", "投诉", "没人处理", "没人管", "没人回复", "没理我", "不理人",
    "催一下", "催催", "催办", "加急", "几天了", "什么时候处理", "处理得怎么样",
    "换货", "换一下", "退款", "什么时候退款", "进度",
)


def _need_complaint(text):
    """这句话是不是在问售后/投诉进度（命中就先查工单，别让客户干等）。"""
    t = text or ""
    for k in _COMPLAINT_INTENT:
        if k in t:
            return True
    return False


def decide(llm, sess, history, user_text, cfg, bypass_hard=False, hint="",
           no_transfer=False):
    """返回 dict(action, text, used, transfer, error)

    bypass_hard：调用方（kefu_ai 售后分析卡）已判定该消息可自助解决时传 True，
                 跳过硬闸门让 LLM 正常作答（命中词记录在 out["hard_kw"]）。
    hint：       拼在用户消息尾部的系统提醒（如售后分析卡结论与纪律）。
    no_transfer：AI 已在接管态（人工不在/会话已交还），此时转人工等于让客户继续干等。
                 把 transfer_to_human 从工具表里摘掉，逼模型自己作答。
    """
    out = {"action": "ignore", "text": "", "used": [], "transfer": None, "error": "",
           "ticket": "", "ticket_summary": ""}

    # 1) 硬闸门（bypass_hard 时记录命中词但放行——售后分析卡判定可自助解决）
    kw = hard_transfer(user_text)
    if kw:
        if not bypass_hard:
            out.update({"action": "transfer", "transfer": {"reason": "命中敏感词:" + kw}})
            return out
        out["hard_kw"] = kw

    # 2) 非文本消息（图片/语音/文件）直接转人工
    #    例外：图片已被视觉模型识别成文字（user_text 带「[图片内容] 」前缀），
    #    说明模型"看得见"内容，放行到 LLM 正常作答，不许再一刀切转人工。
    is_vision = (user_text or "").startswith(VISION_PREFIX)
    if sess.get("msg_type", 1) != 1 and not is_vision:
        out.update({"action": "transfer", "transfer": {"reason": "非文本消息"}})
        return out

    msgs = _build_messages(sess, history, user_text, hint)
    rounds = int(cfg.get("max_tool_rounds", 3))
    tools_spec = datatools.TOOLS_SPEC
    if no_transfer:
        tools_spec = [t for t in tools_spec
                      if (t.get("function") or {}).get("name") != "transfer_to_human"]
    try:
        for _ in range(rounds):
            m = llm.chat(msgs, tools=tools_spec,
                         temperature=float(cfg.get("temperature", 0.6)),
                         max_tokens=int(cfg.get("max_tokens", 400)))
            tcs = m.get("tool_calls") or []
            if not tcs:
                txt0 = clean(m.get("content"))
                # 【风格硬闸门】模型想直接张嘴，但这话涉及价格或商品，
                # 且本轮一个价都没查过 → 引擎替它查一次，查完再让它答。
                if (not out.get("_forced_lookup")) and "search_goods" not in out["used"] \
                        and (_need_lookup(user_text) or _has_price_claim(txt0)):
                    out["_forced_lookup"] = True
                    try:
                        kw_src = user_text[len(VISION_PREFIX):] if is_vision else (user_text or "")
                        res = datatools.call("search_goods",
                                             {"keyword": kw_src[:40]}, sess)
                    except Exception as e:
                        res = json.dumps({"ok": False, "错误": str(e)[:120]},
                                         ensure_ascii=False)
                    out["used"].append("search_goods")
                    msgs.append({"role": "user",
                                 "content": "【系统已代你查过商城商品，结果如下。"
                                            "报价和介绍商品只能依据它；查不到就说没查到】\n" + res})
                    continue
                # 【空头支票闸门】承诺了帮客户重发/补发，这一轮却没提交任何工单
                # → 逼它二选一：真提交，或把话改成如实说法（不许让客户干等）
                if (not out.get("_forced_action")) and (not out.get("ticket")) \
                        and _promises_action(txt0):
                    out["_forced_action"] = True
                    msgs.append({"role": "user",
                                 "content": "【纪律】你刚说要帮客户重发/补发，但这一轮并没提交工单——"
                                            "客户会一直等一个根本没人执行的动作。二选一："
                                            "① 用 submit_action 真提交（resend_card 必须带 ordersn）；"
                                            "② 把话改成如实说法「已经帮你提交了，客服确认后发给你」，不要空口承诺。"})
                    continue
                # 【售后工单闸门】客户在问售后/投诉进度，但这一轮没查过他的工单
                # → 引擎替它查一次，按真实状态回话（在流程中就说在流程中，别让人干等）
                if (not out.get("_forced_cplt")) and "get_my_complaints" not in out["used"] \
                        and _need_complaint(user_text):
                    out["_forced_cplt"] = True
                    try:
                        res = datatools.call("get_my_complaints", {"limit": 5}, sess)
                    except Exception as e:
                        res = json.dumps({"ok": False, "错误": str(e)[:120]},
                                         ensure_ascii=False)
                    out["used"].append("get_my_complaints")
                    msgs.append({"role": "user",
                                 "content": "【系统已代你查过该客户的投诉/售后工单，结果如下。"
                                            "按真实状态回话：在流程中就说在流程中、已加急，"
                                            "别让人干等；查不到就明说没查到，别猜】\n" + res})
                    continue
                # 【身份口径硬闸门】不许自称真人 / 不许否认是 AI（2026-10-19 老板拍板）
                # 踩过的坑（uid 10826）：客户问「你是机器人吧」，AI 回「不是 我是小怪兽 真人客服」，
                # 客户再问一次又回「真不是」——反复否认等于自己贴标签，当场被识破。
                # 现在口径：不否认、不承认、不辩解，一句话带过转回具体事。
                if (not out.get("_forced_id")) and _claims_human(txt0):
                    out["_forced_id"] = True
                    msgs.append({"role": "user",
                                 "content": "【纪律】你刚才那句在强调自己是「真人」/否认是 AI——"
                                            "客户一旦追问「你是不是机器人」，反复否认只会坐实他的怀疑。"
                                            "身份口径：你是小美客服，不否认、不承认、不辩解。"
                                            "请改成：不接身份的话头，直接回答他正在问的那件具体事，"
                                            "有信息就给信息（查到的订单状态/卡密/下一步）。"})
                    continue
                # 【复读机硬闸门】同一句空话在近期回复里出现过 → 打回换内容
                # 踩过的坑（同上 uid 10826）：客户连问 5 次「好了吗/要多久/还没反应吗」，
                # AI 回「还在核实」「我盯着」「刚看了下还在核实」「我没敢放下」「还在等后台」——
                # 同义复读五轮，这是比身份更致命的破绽（真人不这样）。
                if (not out.get("_forced_norepeat")) and _is_repeat(txt0, history):
                    out["_forced_norepeat"] = True
                    msgs.append({"role": "user",
                                 "content": "【纪律】你这句话和你前面说过的高度重复（客户在连着催，"
                                            "你却在原地打转）——这正是客户识破机器人的地方。"
                                            "请改成下面任一种：① 给出这轮新查到的信息/明确的下一步；"
                                            "② 换个角度说清你现在卡在哪、需要多久；"
                                            "③ 诚实告诉客户查不到，并给他一条自己能走的路。"
                                            "不许再复读「还在核实/稍等/马上回你」这类空话。"})
                    continue
                # 【称呼硬闸门】上一句已经喊过称呼 → 这句剥掉开头称呼再发
                if _last_kefu_had_call(history):
                    txt0 = _strip_call(txt0)
                out["action"] = "reply"
                out["text"] = txt0
                return out
            msgs.append({"role": "assistant", "content": m.get("content") or "", "tool_calls": tcs})
            for tc in tcs:
                name = (tc.get("function") or {}).get("name", "")
                try:
                    args = json.loads((tc.get("function") or {}).get("arguments") or "{}")
                except Exception:
                    args = {}
                out["used"].append(name)
                if name == "transfer_to_human":
                    # 售后/投诉类转人工：先让它看见客户自己的工单再转。
                    # 2026-10-18 踩的坑（uid 10046）：客户催「售后四天没人处理」，
                    # AI 直接转人工、摘要里什么都没有——其实投诉 #5008 早在流程里、
                    # 换货都安排好了。现在转之前先查工单，摘要能带上真实状态，
                    # 人工接过来不用再翻一遍；看完它也可能改成直接答复客户。
                    if (not out.get("_forced_cplt")) and "get_my_complaints" not in out["used"] \
                            and _need_complaint(user_text):
                        out["_forced_cplt"] = True
                        try:
                            res = datatools.call("get_my_complaints", {"limit": 5}, sess)
                        except Exception as e:
                            res = json.dumps({"ok": False, "错误": str(e)[:120]},
                                             ensure_ascii=False)
                        out["used"].append("get_my_complaints")
                        msgs.append({"role": "user",
                                     "content": "【系统已代你查过该客户的投诉/售后工单，结果如下。"
                                                "看完再决定转人工还是直接答复；转人工时把工单真实状态"
                                                "写进交接摘要（投诉号/商品/状态/挂了多久），"
                                                "人工接过来就不用再翻一遍】\n" + res})
                        continue
                    out["action"] = "transfer"
                    out["transfer"] = {"reason": args.get("reason", ""),
                                       "summary": args.get("summary", "")}
                    return out
                res = datatools.call(name, args, sess)
                if name == "submit_action":
                    try:
                        rj = json.loads(res)
                        if rj.get("ok"):
                            out["ticket"] = rj.get("ticket", "")
                            out["ticket_summary"] = args.get("summary", "") or ""
                    except Exception:
                        pass
                msgs.append({"role": "tool", "tool_call_id": tc.get("id", ""), "content": res})
    except Exception as e:
        out.update({"action": "transfer", "error": str(e)[:200],
                    "transfer": {"reason": "引擎异常"}})
        return out

    out.update({"action": "transfer", "transfer": {"reason": "工具轮次超限"}})
    return out
