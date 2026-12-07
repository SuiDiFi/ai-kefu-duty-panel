# -*- coding: utf-8 -*-
"""教练经验提炼纯函数自测：从生成文件里抽 _ngrams/_sim/_parse_items 出来单跑。"""
import io
import os
import re
import json

# 用 __file__ 定位，别依赖当前目录（之前必须在 dev/ 下跑，换个目录就 FileNotFoundError）
src = io.open(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                           "kefu_panel_v5.py"), encoding="utf-8").read()


def grab(name):
    m = re.search(r"(?ms)^def " + name + r"\(.*?(?=^\S|\Z)", src)
    assert m, name
    return m.group(0)


ns = {"re": re, "json": json}
for fn in ["_ngrams", "_sim", "_parse_items"]:
    exec(grab(fn), ns)

ok = 0
bad = 0


def t(name, cond):
    global ok, bad
    if cond:
        ok += 1
        print("PASS", name)
    else:
        bad += 1
        print("FAIL", name)


t("ngrams 去标点引号（保留中英文实词）",
  {u"你好", u"好世", u"世界"} <= ns["_ngrams"](u'你好，世界！"quote"')
  and u"" not in ns["_ngrams"](u'你好，世界！"quote"'))
t("sim 完全相同=1", ns["_sim"](u"苹果多开 兑换 流程", u"苹果多开 兑换 流程") == 1.0)
t("sim 完全不似<0.3", ns["_sim"](u"苹果多开兑换", u"充值未到账排查") < 0.3)
t("sim 近似>=0.6",
  ns["_sim"](u"苹果多开必须回到safari点下一步安装", u"苹果多开要回到safari点下一步安装按钮") >= 0.6)
p = ns["_parse_items"]
t("parse 正常JSON",
  p(u'[{"场景":"未发货","事实":"提交支付截图后联系客服","对客户说法":"您先发我截图"}]')
  == [{u"场景": u"未发货", u"事实": u"提交支付截图后联系客服", u"对客户说法": u"您先发我截图"}])
t("parse 带前后废话", p(u'好的，结果如下：\n[{"场景":"场景甲","事实":"12345678"}]\n以上。')
  == [{u"场景": u"场景甲", u"事实": u"12345678", u"对客户说法": u""}])
t("parse 非JSON返回空", p(u"这次没有新结论") == [])
t("parse 空数组", p(u"[]") == [])
t("parse 字段太短被滤掉", p(u'[{"场景":"短","事实":"短"}]') == [])
t("parse 最多3条",
  len(p(u'[{"场景":"甲一","事实":"12345678"},{"场景":"甲二","事实":"12345678"},'
       u'{"场景":"甲三","事实":"12345678"},{"场景":"甲四","事实":"12345678"}]')) == 3)
t("parse 场景超30截断",
  len(p(u'[{"场景":"' + u"场" * 50 + u'","事实":"12345678"}]')[0][u"场景"]) == 30)
t("parse 非字典元素跳过", p(u'["abc",{"场景":"场景甲","事实":"12345678"}]')
  == [{u"场景": u"场景甲", u"事实": u"12345678", u"对客户说法": u""}])
print("----", ok, "ok /", bad, "fail")
