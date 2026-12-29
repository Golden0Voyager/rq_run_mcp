#!/usr/bin/env python3
"""纯逻辑单元测试（不联网、不依赖登录态）。

覆盖几个曾经出过问题的地方：
  * 运动类型解析（数字 sport_id 被误当成跑步）
  * 月历按周探测是否真的覆盖整月（月末漏天）
  * 周跑量是否包含休息周（周均失真）

用法:  ./.venv/bin/python scripts/unit_tests.py
"""
import builtins
import contextlib
import datetime as dt
import io
import json
import pathlib
import sys
import tempfile
import urllib.error
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import rq_mcp as rq  # noqa: E402

FAILS: list[str] = []


def check(name, cond, detail=""):
    if cond:
        print(f"  ✓ {name}")
    else:
        print(f"  ✗ {name}  {detail}")
        FAILS.append(name)


def test_sport_id():
    print("运动类型解析")
    check("名称 run -> 1", rq._sport_id("run") == "1")
    check("名称 ride -> 3", rq._sport_id("ride") == "3")
    check("大写 RUN -> 1", rq._sport_id("RUN") == "1")
    check("数字 3 -> 3", rq._sport_id("3") == "3")
    check("数字 99 -> 99", rq._sport_id("99") == "99")
    check("空值走默认", rq._sport_id(None, "1") == "1")
    check("空串走默认", rq._sport_id("", "2") == "2")
    raised = False
    try:
        rq._sport_id("rowing")
    except rq.RQError:
        raised = True
    check("非法值报错而不是回落跑步", raised)


def test_calendar_days():
    print("月历按周探测")
    cases = [
        (dt.date(2026, 11, 1), dt.date(2026, 11, 30)),
        (dt.date(2026, 2, 1), dt.date(2026, 2, 28)),
        (dt.date(2027, 1, 1), dt.date(2027, 1, 31)),
        (dt.date(2026, 6, 1), dt.date(2026, 6, 30)),
    ]
    for first, last in cases:
        probes = rq._calendar_probe_dates(first, last)
        covered = set()
        for p in probes:
            for i in range(7):
                covered.add(p + dt.timedelta(days=i))
        missing = [d for d in (first + dt.timedelta(days=i)
                               for i in range((last - first).days + 1))
                   if d not in covered]
        check(f"{first:%Y-%m} 全月被覆盖（{len(probes)} 次探测）", not missing,
              f"漏掉: {missing[:3]}")
        check(f"{first:%Y-%m} 探测点都是周一", all(p.weekday() == 0 for p in probes))


def test_weekly_series():
    print("周跑量聚合")
    today = dt.date(2026, 11, 5)          # 周四
    rows = [(dt.date(2026, 11, 3), 10.0)]
    series = rq._weekly_series(rows, 2, today=today)
    check("返回 2 个自然周", len(series) == 2)
    check("上周（休息周）为 0", series[0]["km"] == 0, series[0])
    check("本周为 10", series[1]["km"] == 10, series[1])
    check("本周被标记", series[1]["current"] is True and series[0]["current"] is False)
    avg = sum(w["km"] for w in series) / len(series)
    check("周均含休息周 = 5", avg == 5.0, avg)

    rows2 = [(dt.date(2026, 10, 20), 8.0), (dt.date(2026, 11, 3), 6.0)]
    s2 = rq._weekly_series(rows2, 3, today=today)
    check("跨周不合并", [w["km"] for w in s2] == [8.0, 0.0, 6.0], [w["km"] for w in s2])
    check("周起始都是周一", all(w["start"].weekday() == 0 for w in s2))
    check("周按时间升序", s2[0]["start"] < s2[-1]["start"])


def test_format_helpers():
    print("格式化与单位换算")
    check("配速 9.2132 km/h -> 6'31\"", rq._pace_txt(3600 / 9.2132) == "6'31\"")
    check("km(5333.4) = 5.33", rq.km(5333.4) == 5.33)
    check("hms(2084) = 34:44", rq.hms(2084) == "34:44")
    check("hms(3661) 带小时", rq.hms(3661) == "1:01:01")
    check("速度过小返回 None", rq.pace_str(0) is None)


def test_codex_merge():
    print("Codex TOML 合并")
    import tempfile
    import tomllib
    from pathlib import Path

    sys.path.insert(0, str(ROOT / "scripts"))
    import merge_codex_toml as mc

    d = Path(tempfile.mkdtemp())
    f = d / "config.toml"
    f.write_text(
        '[model]\nname = "gpt-5"\n\n'
        '[mcp_servers.rqrun] # existing\n'
        'command = "/old/python"\n'
        'args = [\n  "/old/rq_mcp.py",\n]\n'
        'enabled = false\n'
        'enabled_tools = ["a"]\n\n'
        '[mcp_servers.other]\ncommand = "x"\n',
        encoding="utf-8")

    mc.merge(str(f), "/new/python", "/new/rq_mcp.py")
    text = f.read_text(encoding="utf-8")
    data = tomllib.loads(text)
    rq = data["mcp_servers"]["rqrun"]

    check("路径已更新", rq["command"] == "/new/python")
    check("超时更新为 600", rq["tool_timeout_sec"] == 600.0)
    check("跨行 args 被整体替换", rq["args"] == ["/new/rq_mcp.py"])
    check("保留 enabled=false", rq.get("enabled") is False)
    check("保留 enabled_tools", rq.get("enabled_tools") == ["a"])
    check("带行尾注释的表头不重复", text.count("[mcp_servers.rqrun]") == 1)
    check("其它 MCP 段保留", data["mcp_servers"]["other"]["command"] == "x")
    check("其它顶层段保留", data["model"]["name"] == "gpt-5")

    # 路径里带方括号，曾导致字符计数的数组边界判断吞掉后续用户设置
    f4 = d / "c4.toml"
    f4.write_text(
        '[mcp_servers.rqrun] # existing\n'
        'command = "/old/[local/python"\n'
        'args = ["/old/rq_mcp.py"]\n'
        'enabled = false\n'
        'env_vars = { FOO = "bar" }\n',
        encoding="utf-8")
    mc.merge(str(f4), "/new/python", "/new/rq_mcp.py")
    d4 = tomllib.loads(f4.read_text(encoding="utf-8"))["mcp_servers"]["rqrun"]
    check("路径含方括号不误吞后续设置", d4.get("enabled") is False, d4)
    check("路径含方括号时 env_vars 保留", d4.get("env_vars") == {"FOO": "bar"}, d4)

    f2 = d / "c2.toml"
    f2.write_text("[a]\nx = 1\n", encoding="utf-8")
    mc.merge(str(f2), "/py", "/s.py")
    data2 = tomllib.loads(f2.read_text(encoding="utf-8"))
    check("没有该段时新增", "rqrun" in data2["mcp_servers"] and data2["a"]["x"] == 1)

    f3 = d / "c3.toml"
    f3.write_text("this is not toml\n", encoding="utf-8")
    raised = False
    try:
        mc.merge(str(f3), "/py", "/s.py")
    except SystemExit:
        raised = True
    check("非法 TOML 拒绝修改且原样保留", raised and f3.read_text(encoding="utf-8") == "this is not toml\n")


def test_chart_pagination_boundary():
    """用假 API 验证两个边界：
    1) 目标起始周当天有 100+ 条记录时，不能读完第一页就停
    2) 本月累计来自周期接口，而不是分页读到的部分记录
    """
    print("周跑量分页边界（假 API）")
    from datetime import date, timedelta

    today = date.today()
    curw = today - timedelta(days=today.weekday())
    target_start = curw - timedelta(days=7)      # weeks=2
    calls = {"list": 0, "month": 0}

    def fake_api(action, **kw):
        if action == "User/Record/get_list":
            calls["list"] += 1
            if calls["list"] == 1:               # 整页都是起始周周一
                return {"total": 500, "list": [
                    {"training_at": f"{target_start} 08:00:00",
                     "sport_id": "1", "distance": "1000"} for _ in range(100)]}
            if calls["list"] == 2:               # 第二页才出现更早的记录
                older = target_start - timedelta(days=1)
                return {"total": 500, "list": [
                    {"training_at": f"{older} 08:00:00",
                     "sport_id": "1", "distance": "2000"}]}
            return {"total": 500, "list": []}
        if action == "User/Mydata/record_data_period_total":
            calls["month"] += 1
            return {"total_distance": 17.8}
        raise AssertionError(f"未预期的接口调用: {action}")

    original = rq.api
    rq.api = fake_api
    try:
        png = rq._chart_volume(2)
    finally:
        rq.api = original

    check("起始周当天满页时继续翻页", calls["list"] >= 2, f"只调用了 {calls['list']} 次")
    check("本月累计单独查询周期接口", calls["month"] == 1)
    check("图表仍能正常生成", isinstance(png, bytes) and len(png) > 1000)


def test_period_all_branch():
    """生涯分支曾因变量提前引用而崩溃，用假数据把三个别名都覆盖一遍。"""
    print("生涯统计分支")
    payload = {
        "total_distance": 921.2, "total_time": 114.1, "total_count": 142,
        "total_point": 2195.2, "pace": "7'26\"", "avg_hr": 149,
        "last_runlevel": 37.7, "user_rq_level": "中阶级跑者", "join_days": 489,
        "total_marathon_count": 0,
        "period_list": [
            {"period": 2026, "total_distance": 471.3, "pace": "6'58\"",
             "total_point": 1024.6, "last_runlevel": "37.7"},
            {"period": 2025, "total_distance": 449.9, "pace": "7'55\"",
             "total_point": 1170.6, "last_runlevel": "31.8"},
        ],
    }
    original = rq.api
    rq.api = lambda action, **kw: payload if action == "User/Mydata/record_data_all_total" \
        else (_ for _ in ()).throw(AssertionError(action))
    try:
        for alias in ("all", "alltime", "total"):
            try:
                d = rq.t_get_period_stats(alias)
                ok = (d["距离_km"] == 921.2 and d["时长"] == "114:06:00"
                      and len(d["分年"]) == 2 and isinstance(d["分年"][0]["跑力"], float))
                check(f"period={alias} 正常返回且键名统一", ok,
                      (d.get("距离_km"), d.get("时长"), d.get("分年")))
            except Exception as e:                       # noqa: BLE001
                check(f"period={alias} 正常返回且键名统一", False, repr(e))
    finally:
        rq.api = original


def test_series_seconds():
    print("周期时长求和")
    items = [{"total_time": 2567}, {"total_time": 2084}, {"total_time": 2415}]
    check("按明细秒数求和", rq._series_total_seconds(items) == 7066)
    check("空明细返回 0", rq._series_total_seconds([]) == 0)
    check("缺字段按 0 处理", rq._series_total_seconds([{"total_time": 10}, {}]) == 10)


def test_month_total_fallback():
    print("本月累计回退语义")
    from datetime import date, timedelta

    today = date.today()
    month_start = today.replace(day=1)
    original = rq.api

    def failing_api(action, **kw):
        if action == "User/Mydata/record_data_period_total":
            raise rq.RQError("模拟接口失败")
        raise AssertionError(action)

    rq.api = failing_api
    try:
        # 分页没有覆盖到月初 -> 不能拿部分数据冒充整月
        val, note = rq._month_total_km(today, "1", [(today, 5.0)], oldest=today)
        check("未覆盖月初时返回不可用", val is None and note == "暂不可用", (val, note))

        # 恰好停在月初当天：读到了，但不能证明当天已读完 -> 仍不可用
        val_b, note_b = rq._month_total_km(today, "1", [(month_start, 5.0)],
                                          oldest=month_start, history_complete=False)
        check("停在月初当天时不兜底", val_b is None and note_b == "暂不可用", (val_b, note_b))

        # 历史已确认读完 -> 可以兜底
        val_c, _ = rq._month_total_km(today, "1", [(month_start, 5.0)],
                                     oldest=month_start, history_complete=True)
        check("历史读完时可兜底", val_c == 5.0, val_c)

        # 已覆盖到月初 -> 可以用本地求和兜底
        rows = [(month_start, 6.0), (today, 5.0)]
        val2, note2 = rq._month_total_km(today, "1", rows, oldest=month_start - timedelta(days=3))
        check("已覆盖月初时本地兜底求和", val2 == 11.0 and note2 == "", (val2, note2))
    finally:
        rq.api = original


def test_incomplete_note():
    print("图表不完整提示")
    from datetime import date
    start = date(2026, 10, 26)
    check("未触顶不提示", rq._incomplete_note(False, start, start) == "")
    check("触顶且日期相等要提示", rq._incomplete_note(True, start, start) != "")
    check("触顶且更晚要提示", rq._incomplete_note(True, date(2026, 11, 2), start) != "")
    check("触顶但已严格更早不提示", rq._incomplete_note(True, date(2026, 10, 25), start) == "")
    check("触顶且无数据要提示", rq._incomplete_note(True, None, start) != "")


def test_append_dsh_patch():
    print("DSH patch 合并")
    import tempfile
    from pathlib import Path

    sys.path.insert(0, str(ROOT / "scripts"))
    import append_dsh_patch as dsh
    from ruamel.yaml import YAML

    def load(path):
        return YAML().load(Path(path).read_text(encoding="utf-8"))

    def ids(data):
        return [i.get("id") for i in (data or []) if isinstance(i, dict)]

    d = Path(tempfile.mkdtemp())

    # 1) 合法空列表 []（曾导致"报告成功但没注册"）
    f = d / "empty_list.yml"
    f.write_text("[]\n", encoding="utf-8")
    dsh.append(str(f), "/py", "/s.py")
    check("空列表 [] 能正确追加", ids(load(f)) == ["mcp-rqrun"], ids(load(f)))

    # 2) 只有注释，且注释里出现同名 id（不能被误判为已安装，注释也不能丢）
    f = d / "comment_only.yml"
    f.write_text("# 说明\n# id: mcp-rqrun\n", encoding="utf-8")
    status = dsh.append(str(f), "/py", "/s.py")
    text2 = f.read_text(encoding="utf-8")
    check("注释里的同名 id 不算已安装", status == "added" and ids(load(f)) == ["mcp-rqrun"])
    check("纯注释文件的注释被保留", "# 说明" in text2 and "# id: mcp-rqrun" in text2, text2[:40])

    # 2b) 多段注释 + 空行
    f2b = d / "comments_multi.yml"
    f2b.write_text("# 头注释\n\n# 第二段\n", encoding="utf-8")
    dsh.append(str(f2b), "/py", "/s.py")
    text2b = f2b.read_text(encoding="utf-8")
    check("多段注释都保留",
          "# 头注释" in text2b and "# 第二段" in text2b and ids(load(f2b)) == ["mcp-rqrun"])

    # 3) 追加到已有条目之后，保留原条目与头部注释
    f = d / "with_entries.yml"
    f.write_text("# 头注释\n- id: existing\n  config:\n    provider: deepseek-account\n",
                 encoding="utf-8")
    dsh.append(str(f), "/py", "/s.py")
    text = f.read_text(encoding="utf-8")
    check("原有条目保留且顺序在前", ids(load(f)) == ["existing", "mcp-rqrun"], ids(load(f)))
    check("头部注释保留", "# 头注释" in text)
    check("没粘行", "-account- id:" not in text)

    # 4) 末尾无换行
    f = d / "no_newline.yml"
    f.write_text("- id: existing\n  config:\n    x: 1", encoding="utf-8")
    dsh.append(str(f), "/py", "/s.py")
    check("无换行文件也能追加", ids(load(f)) == ["existing", "mcp-rqrun"])

    # 5) 已存在（按解析结果）则不重复写
    before = f.read_text(encoding="utf-8")
    status = dsh.append(str(f), "/py", "/s.py")
    check("已安装时不重复追加", status == "already" and f.read_text(encoding="utf-8") == before)

    # 6) 顶层不是列表要拒绝
    f = d / "bad.yml"
    f.write_text("key: value\n", encoding="utf-8")
    raised = False
    try:
        dsh.append(str(f), "/py", "/s.py")
    except SystemExit:
        raised = True
    check("顶层非列表时拒绝", raised and f.read_text(encoding="utf-8") == "key: value\n")


def test_compare_helpers():
    print("对比与分析辅助函数")
    check("配速 5'22\" -> 322 秒", rq._pace_sec("5'22\"") == 322)
    check("配速 5:22 -> 322 秒", rq._pace_sec("5:22") == 322)
    check("数值配速原样返回", rq._pace_sec(322) == 322)
    check("空/非法配速返回 None", rq._pace_sec(None) is None and rq._pace_sec("abc") is None)
    check("hms_sec 1:23:45", rq._hms_sec("1:23:45") == 5025)
    check("hms_sec 23:45", rq._hms_sec("23:45") == 1425)
    check("hms_sec 非法", rq._hms_sec("-") is None)


def test_period_window():
    print("周/月窗口")
    t = dt.date(2026, 12, 15)          # 周二
    w = rq._period_window("week", 0, t)
    check("本周从周一开始", w.start == dt.date(2026, 12, 14) and w.days == 7, (w.start, w.days))
    w = rq._period_window("week", 1, t)
    check("上周整体前移 7 天", w.start == dt.date(2026, 12, 7), w.start)
    w = rq._period_window("month", 0, t)
    check("本月标签与天数", w.label == "2026年12月" and w.days == 31, (w.label, w.days))
    w = rq._period_window("month", 12, t)
    check("跨年回看 12 个月", w.label == "2025年12月" and w.days == 31, (w.label, w.days))
    w = rq._period_window("month", 1, dt.date(2027, 1, 5))
    check("1 月看上一月跨年", w.label == "2026年12月", w.label)


def test_best_segments_and_brief():
    print("最佳段与记录摘要")
    segs = rq._best_segments([{"distance": 5000, "label": "5公里", "sec": 1250},
                             {"distance": 1000, "label": "1公里", "sec": 0},
                             {"distance": 1609, "label": "1.6公里"}])
    check("只保留有成绩的并转成可读项", segs == [{"项目": "5公里", "用时": "20:50"}], segs)
    brief = rq._record_brief({"id": 1, "name": "跑", "training_at": "2026-12-14 16:40:00"})
    check("记录摘要字段且 id 转字符串",
          brief == {"id": "1", "标题": "跑", "日期": "2026-12-14 16:40"}, brief)


def test_period_summary():
    print("周期摘要聚合")
    fake = {
        "total_distance": 21.0, "total_count": 2, "total_point": 30.5,
        "pace": "5'16\"", "avg_hr": 148, "total_time": 1.5,
        "period_list": [
            {"count": 1, "total_time": 3600, "speed_stable": 0.6, "avg_pd_ratio": 1.5},
            {"count": 0, "total_time": 0},
            {"count": 2, "total_time": 1800, "speed_stable": 0.4, "avg_pd_ratio": 1.1},
        ],
        "duration_data": [{"key": "e", "sec_rate": 75}, {"key": "m", "sec_rate": 25},
                          {"key": "t", "sec_rate": 0}],
    }
    s = rq._period_summary(fake)
    check("距离/次数/负荷", (s["距离_km"], s["次数"], s["负荷"]) == (21.0, 2, 30.5), s)
    check("训练天数只算有记录的天", s["训练天数"] == 2, s["训练天数"])
    check("强度区用中文标签且去掉 0", s["强度结构"] == {"强度1区": 75, "强度2区": 25}, s["强度结构"])
    check("时长按明细秒求和", s["时长"] == "1:30:00", s["时长"])
    check("波动/衰减取有训练日均值", s["配速波动_RQ"] == 0.5 and s["配速衰减"] == 1.3, s)


def test_stream_metrics():
    print("流数据处理")
    steady = [{"sec": i, "speed": 10.0, "heart_rate": 140, "is_pause": False} for i in range(100)]
    m = rq._stream_metrics(steady)
    check("匀速时配速波动为 0", m["配速波动_%"] == 0.0, m)
    check("稳定时心率漂移约 0", abs(m["心率漂移_%"]) <= 0.1, m)
    drift = [{"sec": i, "speed": 10.0, "heart_rate": 140 if i < 50 else 160,
              "is_pause": False} for i in range(100)]
    check("后半程心率升高产生正漂移", rq._stream_metrics(drift)["心率漂移_%"] == 12.5,
          rq._stream_metrics(drift))
    paused = [{"sec": 0, "speed": 10, "heart_rate": 140, "is_pause": False},
              {"sec": 10, "speed": 0, "heart_rate": 140, "is_pause": True},
              {"sec": 30, "speed": 0, "heart_rate": 140, "is_pause": True},
              {"sec": 31, "speed": 10, "heart_rate": 140, "is_pause": False}]
    p = rq._pause_stats(paused)
    check("停顿次数按连续段计数", p["次数"] == 1, p)
    check("停顿时长", p["时长"] == "0:30", p)
    m0 = rq._stream_metrics([])
    check("无数据不报错且不瞎编指标", "配速波动_%" not in m0 and m0["次数"] == 0, m0)


def test_compare_periods_fake():
    print("周月对比（假 API）")
    calls = {"n": 0}

    def fake_api(action, **kw):
        assert action == "User/Mydata/record_data_period_total"
        calls["n"] += 1
        dist = 20 if calls["n"] == 1 else 10      # 先查旧的一期
        return {"start_date": "a", "end_date": "b", "total_distance": dist,
                "total_count": 1, "total_point": dist, "pace": "5'30\"", "avg_hr": 140,
                "total_time": 1,
                "period_list": [{"count": 1, "total_time": 3600,
                                 "speed_stable": 0.5, "avg_pd_ratio": 1.2}],
                "duration_data": [{"key": "e", "sec_rate": 100}]}

    original = rq.api
    rq.api = fake_api
    try:
        s = rq.t_compare_periods("week", 2)
    finally:
        rq.api = original
    check("各期按时间升序且含本期", len(s["各期"]) == 2
          and s["对比"].endswith(s["各期"][-1]["期"]), s["对比"])
    check("本期 vs 上期变化", s["变化"]["距离_km"]["差"] == -10, s["变化"]["距离_km"])
    if s["本期进度"] != "已结束":
        check("均值不含进行中的本期", s["均值"]["距离_km"] == 20, s["均值"])
    else:
        check("均值含已结束本期", s["均值"]["距离_km"] == 15, s["均值"])


def test_compare_activities_fake():
    print("两次训练对比（假 API）")
    trk = [{"sec": i, "speed": 12.0, "heart_rate": 140, "is_pause": False} for i in range(60)]
    records = {
        "a": {"summary": {"id": "a", "name": "本次", "training_at": "2026-12-10 08:00:00",
                          "sport_id": "1", "total_time": 3000},
              "motion": {"distance": 10000, "avg_speed": 12.0, "avg_hr": 145, "total_point": 20,
                         "avg_step_length": 0, "total_ascent": 0, "total_descent": 0},
              "lap_sum": {"avg_stance_time": 0, "avg_step_length": 1100.0,
                          "avg_vertical_oscillation": 82.0},
              "trkpt": trk,
              "lap": [{"total_distance": 1000, "total_timer_time": 300, "avg_speed": 12,
                       "avg_hr": 145, "avg_stance_time": 250}]},
        "b": {"summary": {"id": "b", "name": "对比", "training_at": "2026-12-08 08:00:00",
                          "sport_id": "2", "total_time": 3600},
              "motion": {"distance": 8000, "avg_speed": 10.0, "avg_hr": 150, "total_point": 15,
                         "avg_step_length": 0},
              "lap_sum": {}, "trkpt": trk, "lap": []},
    }
    original = rq.api
    rq.api = lambda action, **kw: records[kw["record_id"]]
    try:
        s = rq.t_compare_activities("a", "b")
    finally:
        rq.api = original
    metrics = {r["指标"]: r for r in s["指标对比"]}
    check("距离差 = 本次 − 对比", metrics["距离_km"]["差"] == 2.0, metrics.get("距离_km"))
    check("配速差为正表示更慢", metrics["平均配速_秒"]["差"] == -60.0, metrics.get("平均配速_秒"))
    check("步幅/触地参与对比", metrics["步幅_米"]["本次"] == 1.1
          and metrics["触地_ms"]["本次"] == 250, (metrics.get("步幅_米"), metrics.get("触地_ms")))
    check("垂直振幅按 cm 对比", metrics["垂直振幅_厘米"]["本次"] == 8.2,
          metrics.get("垂直振幅_厘米"))
    check("两边都缺的指标不占版面但在缺失指标列出",
          "爬升_米" not in metrics and "爬升_米" in s.get("缺失指标", []), s.get("缺失指标"))
    check("运动类型不同会提示", "注意" in s, s.get("注意"))
    check("无分段时不输出空的分段对比并说明原因",
          "分段对比" not in s and "lap 为空" in s.get("分段说明", ""), s.get("分段说明"))


# ==========================================================================
# 假 API / 假传输层测试：覆盖接口整形、MCP 工具注册与 CLI 分支
# ==========================================================================
_MISSING = object()


@contextlib.contextmanager
def patched(obj, **attrs):
    """临时替换属性，退出时恢复（异常也不漏恢复）。"""
    old = {k: getattr(obj, k) for k in attrs}
    for k, v in attrs.items():
        setattr(obj, k, v)
    try:
        yield
    finally:
        for k, v in old.items():
            setattr(obj, k, v)


@contextlib.contextmanager
def temp_home():
    """把凭据目录指到临时目录，绝不碰真实 ~/.rq-mcp。"""
    with tempfile.TemporaryDirectory() as td:
        home = pathlib.Path(td)
        with patched(rq, HOME=home, SESSION=home / "session.json",
                     PROFILE=home / "chrome-profile"):
            yield home


def fake_api(table):
    """按 action 分发假响应；值可以是数据、异常或 callable(**params)。"""
    calls = []

    def _api(action, **kw):
        calls.append((action, kw))
        v = table.get(action, _MISSING)
        if v is _MISSING:
            raise AssertionError(f"未预期的接口调用: {action}")
        if callable(v):
            return v(**kw)
        if isinstance(v, BaseException):
            raise v
        return v

    _api.calls = calls
    return _api


class FakeResp:
    def __init__(self, body: str | bytes, url: str = "https://rq.run/x"):
        self._body = body.encode() if isinstance(body, str) else body
        self._url = url

    def read(self):
        return self._body

    def geturl(self):
        return self._url

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_cookie_lifecycle():
    print("凭据读写")
    with temp_home() as home:
        check("没有文件时返回 None", rq.load_cookie() is None)
        rq.save_cookie("RQWEBSESSID=abc123")
        check("保存后能读回", rq.load_cookie() == "RQWEBSESSID=abc123")
        check("目录被创建", home.exists())
        check("权限 600", oct(rq.SESSION.stat().st_mode)[-3:] == "600",
              oct(rq.SESSION.stat().st_mode)[-3:])
        meta = json.loads(rq.SESSION.read_text())
        check("记录了保存时间与到期日", bool(meta.get("saved_at") and meta.get("approx_expires")), meta)

        rq.SESSION.write_text(json.dumps({"cookie": "OTHER=1"}))
        check("没有 RQWEBSESSID 视为未登录", rq.load_cookie() is None)
        rq.SESSION.write_text("{broken")
        check("损坏的 JSON 返回 None", rq.load_cookie() is None)

        rq.clear_cookie()
        check("清除后文件不存在", not rq.SESSION.exists())
        rq.clear_cookie()
        check("重复清除不报错", True)


def test_http_client():
    print("HTTP 客户端（假 urlopen）")
    captured = {}

    def ok_urlopen(req, timeout=30):
        captured["url"] = req.full_url
        captured["headers"] = dict(req.header_items())
        return FakeResp(json.dumps({"status": 0, "data": {"ok": 1}}))

    with patched(rq, load_cookie=lambda: "RQWEBSESSID=abc"), \
            patched(urllib.request, urlopen=ok_urlopen):
        data = rq.api("User/X", a=1, b=None, c="")
    check("status=0 返回 data", data == {"ok": 1}, data)
    check("None/空串参数不进 query", "b=" not in captured["url"] and "c=" not in captured["url"],
          captured["url"])
    check("action 作为 _ 参数", "_=User%2FX" in captured["url"], captured["url"])
    check("带 Cookie 与 XHR 头", captured["headers"].get("Cookie") == "RQWEBSESSID=abc"
          and captured["headers"].get("X-requested-with") == "XMLHttpRequest", captured["headers"])

    def resp(status, **extra):
        return lambda req, timeout=30: FakeResp(json.dumps({"status": status, **extra}))

    with patched(rq, load_cookie=lambda: "RQWEBSESSID=abc"):
        for code in (401, 403):
            with patched(urllib.request, urlopen=resp(code)):
                raised = False
                try:
                    rq.api("X")
                except rq.AuthRequiredError:
                    raised = True
                check(f"status={code} 抛 AuthRequiredError", raised)
        with patched(urllib.request, urlopen=resp(1, error="接口炸了")):
            try:
                rq.api("X")
                msg = ""
            except rq.RQError as e:
                msg = str(e)
        check("status!=0 抛 RQError 并带 error 文案", msg == "接口炸了", msg)
        with patched(urllib.request, urlopen=resp(2)):
            try:
                rq.api("X")
                msg2 = ""
            except rq.RQError as e:
                msg2 = str(e)
        check("无 error 文案时带 status", "status=2" in msg2, msg2)

        def boom(req, timeout=30):
            raise urllib.error.URLError("断网")

        with patched(urllib.request, urlopen=boom):
            try:
                rq.api("X")
                msg3 = ""
            except rq.RQError as e:
                msg3 = str(e)
        check("网络错误转 RQError", "网络请求失败" in msg3, msg3)

    with patched(rq, load_cookie=lambda: None):
        for fn, name in ((rq.api, "api"), (rq.api_html, "api_html")):
            raised = False
            try:
                fn("X") if fn is rq.api else fn("/x")
            except rq.AuthRequiredError:
                raised = True
            check(f"{name} 未登录时报错", raised)

    with patched(rq, load_cookie=lambda: "RQWEBSESSID=abc"):
        with patched(urllib.request, urlopen=lambda req, timeout=30: FakeResp("<html>ok</html>")):
            check("api_html 正常返回", rq.api_html("/x") == "<html>ok</html>")
        with patched(urllib.request,
                     urlopen=lambda req, timeout=30: FakeResp("<html>ok</html>",
                                                              url="https://rq.run/login.html")):
            raised = False
            try:
                rq.api_html("/x")
            except rq.AuthRequiredError:
                raised = True
            check("被重定向到登录页时报错", raised)
        with patched(urllib.request,
                     urlopen=lambda req, timeout=30: FakeResp("<html>登录/注册</html>")):
            raised = False
            try:
                rq.api_html("/x")
            except rq.AuthRequiredError:
                raised = True
            check("页面出现登录文案时报错", raised)


def test_cookie_valid():
    print("Cookie 有效性探测")
    with patched(urllib.request,
                 urlopen=lambda req, timeout=15: FakeResp(json.dumps({"status": 0}))):
        check("status=0 视为有效", rq._cookie_valid("RQWEBSESSID=x") is True)
    with patched(urllib.request,
                 urlopen=lambda req, timeout=15: FakeResp(json.dumps({"status": 1}))):
        check("status!=0 视为无效", rq._cookie_valid("RQWEBSESSID=x") is False)

    def boom(req, timeout=15):
        raise urllib.error.URLError("断网")

    calls = []

    def flaky(req, timeout=15):
        calls.append(1)
        raise urllib.error.URLError("断网")

    with patched(urllib.request, urlopen=flaky):
        try:
            rq._cookie_valid("RQWEBSESSID=x")
            msg = ""
        except rq.RQError as e:
            msg = str(e)
    check("网络错误不再误判为无效 Cookie", "网络请求失败" in msg, msg)
    check("网络瞬断只重试一次", len(calls) == 2, len(calls))


def test_profile_fake():
    print("账号概览（假 API）")
    hr = {"run_max_hr": 186, "run_rest_hr": 54, "e_min_hr": 120, "m_min_hr": 140,
          "t_min_hr": 155, "a_min_hr": 166, "i_min_hr": 176}
    pb = [{"text": "5公里", "new_grade": "20:30", "new_at": "2026-03-01"},
          {"text": "10公里", "new_grade": None}]
    table = {
        "Api/Profile/get_user_hr_data": hr,
        "Api/User/get_pb_contrast": pb,
    }
    html = "<table><tr><td>RQ币余额</td><td>90</td></tr></table>"
    with patched(rq, api=fake_api(table), api_html=lambda path: html):
        d = rq.t_get_profile()
    check("心率字段", d["最大心率"] == 186 and d["静息心率"] == 54, d)
    check("RQ币从 HTML 解析", d["RQ币余额"] == 90, d.get("RQ币余额"))
    check("没有成绩的 PB 被过滤", d["最好成绩"] == [{"项目": "5公里", "最新": "20:30",
                                                     "时间": "2026-03-01"}], d.get("最好成绩"))

    def boom_html(path):
        raise RuntimeError("页面失败")

    with patched(rq, api=fake_api({"Api/Profile/get_user_hr_data": hr,
                                   "Api/User/get_pb_contrast": rq.RQError("没权限")}),
                 api_html=boom_html):
        d2 = rq.t_get_profile()
    check("PB 接口失败时降级为空", d2["最好成绩"] == [], d2.get("最好成绩"))
    check("HTML 失败时余额为 None", "RQ币余额" not in d2, d2)


def test_list_activities_fake():
    print("记录列表（假 API）")

    def row(day, sid="1", **kw):
        base = {"id": f"{day}-{sid}", "training_at": f"{day} 08:00:00", "sport_id": sid,
                "name": "训练", "distance": 10000, "total_time": 3000, "avg_speed": 12,
                "avg_hr": 145, "total_point": 20.5, "runlevel": 38.2, "avg_cadence": 180}
        base.update(kw)
        return base

    table = {"User/Record/get_list": lambda **kw: {
        "total": 3, "list": [row("2026-12-10"), row("2026-12-05"), row("2026-12-01")]}}
    with patched(rq, api=fake_api(table)):
        d = rq.t_list_activities(limit=2)
    check("limit 生效", d["数量"] == 2 and len(d["记录"]) == 2, d["数量"])
    check("字段整形", d["记录"][0]["距离_km"] == 10.0 and d["记录"][0]["运动"] == "跑步",
          d["记录"][0])

    api = fake_api(table)
    with patched(rq, api=api):
        d = rq.t_list_activities(start_date="2026-12-05", limit=10)
    check("早于 start_date 即停止翻页", d["数量"] == 2, d["数量"])
    check("只请求一页", len(api.calls) == 1, len(api.calls))

    api = fake_api({"User/Record/get_list": {
        "total": 2, "list": [row("2026-12-20"), row("2026-12-10")]}})
    with patched(rq, api=api):
        d = rq.t_list_activities(end_date="2026-12-10", limit=10)
    check("晚于 end_date 的记录被跳过", d["数量"] == 1
          and d["记录"][0]["日期"] == "2026-12-10", d)

    api = fake_api({"User/Record/get_list": {
        "total": 2, "list": [row("2026-12-10", "1"), row("2026-12-09", "2")]}})
    with patched(rq, api=api):
        d = rq.t_list_activities(sport="run", limit=10)
    check("运动类型过滤", d["数量"] == 1 and d["记录"][0]["运动"] == "跑步", d)

    full = [row("2026-12-10") for _ in range(100)]
    api = fake_api({"User/Record/get_list": {"total": 10 ** 9, "list": full}})
    with patched(rq, api=api, MAX_LIST_LIMIT=50000):
        d = rq.t_list_activities(limit=50000)
    check("页数上限触发不完整提示", d.get("不完整") is True and d["数量"] == 20000,
          (d.get("不完整"), d["数量"]))
    check("翻满 200 页即停止", len(api.calls) == 200, len(api.calls))


def test_activity_fake():
    print("单次训练（假 API）")
    trk = [{"sec": i, "speed": 12.0, "heart_rate": 150, "cadence": 180,
            "power": 250, "distance": i * 3.3, "is_pause": 20 <= i <= 25}
           for i in range(120)]
    payload = {
        "summary": {"id": 12345, "name": "晨跑", "training_at": "2026-12-10 08:00:00",
                    "sport_id": "1", "total_time": 3000, "start_temp_c": -999,
                    "start_humidity": 55},
        "motion": {"distance": 10000, "avg_speed": 12, "max_speed": 15, "avg_hr": 150,
                   "max_hr": 170, "avg_cadence": 180, "avg_step_length": 0,
                   "avg_power": 250, "total_ascent": 50, "total_descent": 20, "calorie": 600,
                   "total_point": 25.5, "runlevel": 38.5, "runlevel_diff": 0.5,
                   "running_efficiency": 1.52},
        "lap_sum": {"avg_stance_time": 0, "avg_step_length": 1184.35,
                    "avg_vertical_oscillation": 82.05},
        "map": {"start_position_lat": 31.2},
        "lap": [{"total_distance": 1000, "total_timer_time": 300, "avg_speed": 12,
                 "avg_hr": 148, "max_hr": 155, "avg_cadence": 180, "avg_power": 250,
                 "avg_stance_time": 240}],
        "hr_zone": [{"label": "1区", "hr_zone_content": "120-140", "value": 1000},
                    {"label": "2区", "hr_zone_content": "140-155", "value": 2000}],
        "trkpt": trk,
        "best_time": [{"label": "1公里", "sec": 300}, {"label": "5公里", "sec": 0}],
        "previous": {"id": "p1", "name": "上次", "training_at": "2026-12-08 08:00:00"},
        "next": {"id": "n1", "name": "下次", "training_at": "2026-12-12 08:00:00"},
    }
    with patched(rq, api=fake_api({"User/Record/get_record_info": payload})):
        d = rq.t_get_activity("r1", include_streams=True, resolution_sec=30)
    check("距离与时长", d["距离_km"] == 10.0 and d["时长"] == "50:00", (d["距离_km"], d["时长"]))
    check("-999 气温不当作真实值", "气温_C" not in d["技术"], d["技术"])
    check("有 GPS 轨迹", d["有GPS轨迹"] is True)
    check("分段整形", d["分段"][0]["距离_km"] == 1.0 and d["分段"][0]["触地_ms"] == 240,
          d["分段"][0])
    check("步幅取 lap_sum 毫米转米", d["步幅_米"] == 1.18, d.get("步幅_米"))
    check("垂直振幅毫米转厘米", d["技术"]["垂直振幅_厘米"] == 8.2, d["技术"])
    check("触地均值从分段加权取", d["技术"]["触地_ms"] == 240, d["技术"])
    check("id 统一输出字符串", isinstance(d["id"], str) and d["id"] == "12345", d["id"])
    check("心率区间占比", d["心率区间"][0]["占比"] == "33%", d["心率区间"])
    check("停顿统计", d["停顿"]["次数"] == 1, d["停顿"])
    check("本次最佳段过滤无成绩项", d["本次最佳段"] == [{"项目": "1公里", "用时": "5:00"}],
          d["本次最佳段"])
    check("前后记录", d["前后记录"]["上次"]["id"] == "p1"
          and d["前后记录"]["下次"]["id"] == "n1", d["前后记录"])
    streams = d["时序数据"]
    check("按时间网格重采样", streams["t"] == [0, 30, 60, 90], streams["t"])
    check("序列字段对齐", len(streams["hr"]) == len(streams["t"]) == len(streams["pace"]), streams.keys())
    grid = rq.downsample([{"sec": s} for s in list(range(0, 60)) + [60] + list(range(62, 130))], 30)
    check("重采样不按下标跳点且不追加尾部跳变",
          [p["sec"] for p in grid] == [0, 30, 60, 90, 120], [p["sec"] for p in grid])
    with patched(rq, api=fake_api({"User/Record/get_record_info": payload})):
        raised = False
        try:
            rq.t_get_activity("r1", include_streams=True, resolution_sec=0)
        except rq.RQError as e:
            raised = "resolution_sec" in str(e)
    check("resolution_sec < 1 报错", raised)
    no_lap = dict(payload, lap=[])
    with patched(rq, api=fake_api({"User/Record/get_record_info": no_lap})):
        d = rq.t_get_activity("r1")
    check("无分段记录给出原因说明", "lap 为空" in d.get("分段说明", ""), d.get("分段说明"))
    suspicious = dict(payload, motion=dict(payload["motion"], total_ascent=0, total_descent=2302))
    with patched(rq, api=fake_api({"User/Record/get_record_info": suspicious})):
        d = rq.t_get_activity("r1")
    check("爬升为 0 下降非 0 时不输出 0 米",
          "爬升_米" not in d and d.get("下降_米") == 2302 and "爬升_说明" in d,
          (d.get("爬升_米"), d.get("下降_米")))

    swim = dict(payload)
    swim["summary"] = dict(payload["summary"], sport_id="2")
    swim["swim_length"] = [{"x": 1}, {"x": 2}]
    swim["swim_length_sum"] = {"swim_stroke": "自由泳", "avg_swolf": 42.3,
                               "avg_stroke_rate": 30.5, "avg_stroke_length": 1.85}
    with patched(rq, api=fake_api({"User/Record/get_record_info": swim})):
        d = rq.t_get_activity("r1")
    check("游泳记录有专属字段且不用跑步步幅",
          d["游泳"]["泳姿代码"] == "自由泳" and d["游泳"]["趟数"] == 2
          and "步幅_米" not in d and "跑力" not in d, d.get("游泳"))
    check("未要求时不返回时序数据", "时序数据" not in d)

    no_gps = dict(payload, map={"start_position_lat": 360})
    with patched(rq, api=fake_api({"User/Record/get_record_info": no_gps})):
        d = rq.t_get_activity("r1")
    check("无轨迹判定", d["有GPS轨迹"] is False)


def test_period_stats_fake():
    print("周期统计（假 API）")
    today = dt.date.today()
    payload = {
        "time_section": "2026年12月", "start_date": "2026-12-01", "end_date": "2026-12-31",
        "total_distance": 42.5, "total_time": 4.2, "total_count": 5, "total_point": 60.0,
        "pace": "5'30\"", "avg_hr": 145, "avg_cadence": 180, "total_elev_gain": 120,
        "last_runlevel": 38.1,
        "period_list": [
            {"day_str": "12-01", "total_distance": 10.0, "total_time": 3000,
             "total_point": 20, "count": 1},
            {"day_str": "12-02", "total_distance": 0, "total_time": 0, "count": 0},
            {"day_str": "12-03", "total_distance": 32.5, "total_time": 12000,
             "total_point": 40, "count": 4},
        ],
        "best_record": [{"best_name": "5公里", "best_time": "20:30", "best_day": "2026-12-03"},
                        {"best_name": "10公里", "best_time": "-", "best_day": "2026-12-03"}],
    }
    api = fake_api({"User/Mydata/record_data_period_total": payload})
    with patched(rq, api=api):
        d = rq.t_get_period_stats("month", "2026-12")
    check("总距离/次数", d["距离_km"] == 42.5 and d["次数"] == 5, (d["距离_km"], d["次数"]))
    check("时长按明细秒求和", d["时长"] == "4:10:00", d["时长"])
    check("0 距离明细被过滤", [s["期"] for s in d["明细"]] == ["12-01", "12-03"], d["明细"])
    check("无成绩的 PB 被过滤", d["最好成绩"] == [{"项目": "5公里", "成绩": "20:30",
                                                   "日期": "2026-12-03"}], d["最好成绩"])

    api = fake_api({"User/Mydata/record_data_period_total": dict(payload, period_list=[])})
    with patched(rq, api=api):
        d = rq.t_get_period_stats("year")
    check("year 默认传完整日期", api.calls[0][1]["date"] == f"{today.year}-01-01",
          api.calls[0][1])
    check("没有明细时按顶层小时折算", d["时长"] == "4:12:00", d["时长"])

    api = fake_api({"User/Mydata/record_data_period_total": payload})
    with patched(rq, api=api):
        rq.t_get_period_stats("week")
    check("week 默认传今天", api.calls[0][1]["date"] == today.isoformat(), api.calls[0][1])
    check("week 用 ttype=3", api.calls[0][1]["ttype"] == 3)

    api = fake_api({"User/Mydata/record_data_period_total": payload})
    with patched(rq, api=api):
        rq.t_get_period_stats("year", "2025")
    check("year date_str 补全为 YYYY-01-01", api.calls[0][1]["date"] == "2025-01-01",
          api.calls[0][1])

    def expect_err(fn, *a, **kw):
        try:
            fn(*a, **kw)
            return ""
        except rq.RQError as e:
            return str(e)

    msg = expect_err(rq.t_get_period_stats, "custom", "2026-11-01 ~ 2026-11-30")
    check("custom 暂不可用显式报错", "custom" in msg and "暂不可用" in msg, msg)
    msg_unknown = expect_err(rq.t_get_period_stats, "day")
    check("非法 period 报错", "未知 period" in msg_unknown, msg_unknown)
    msg_month = expect_err(rq.t_get_period_stats, "month", "2026-13")
    check("month 日期格式校验", "YYYY-MM" in msg_month, msg_month)
    msg_none = expect_err(rq.t_get_period_stats, "month", None, None)
    check("sport=None 不再静默当跑步", "显式指定 sport" in msg_none, msg_none)
    with patched(rq, api=fake_api({})):
        msg_all = expect_err(rq.t_get_period_stats, "all", sport="swim")
    check("all 不支持非跑步运动", "仅统计跑步" in msg_all, msg_all)

    bad = dict(payload, start_date="1970-01-01", end_date="1970-01-31")
    with patched(rq, api=fake_api({"User/Mydata/record_data_period_total": bad})):
        msg_bad = expect_err(rq.t_get_period_stats, "month", "2026-12")
    check("接口返回 1970 区间时报错", "异常区间" in msg_bad, msg_bad)

    many = dict(payload, period_list=[
        {"day_str": f"12-{i:02d}", "total_distance": 5.0, "total_time": 1500,
         "total_point": 5, "count": 1} for i in range(1, 32)])
    with patched(rq, api=fake_api({"User/Mydata/record_data_period_total": many})):
        d = rq.t_get_period_stats("month", "2026-12")
    check("明细超过 30 条不截断", len(d["明细"]) == 31, len(d["明细"]))


def test_training_status_fake():
    print("训练状态（假 API）")
    cond = {"fitness": 45.6, "fatigue": 30.2, "condition": 15.4, "condition_title": "状态良好",
            "condition_description": "可以正常训练", "week_total_point": 88.8,
            "week_total_distance": 42000, "recovery_time_full": 7200,
            "recovery_time_50": 3600, "recovery_time_80": 1440}
    trend = [{"date": "2026-12-10", "fitness": 45, "fatigue": 30, "condition": 15, "point": 20},
             {"date": "2026-12-11", "fitness": 46, "fatigue": 28, "condition": 18, "point": 0}]
    table = {"User/Analytics/module_training_trend": trend,
             "User/Analytics/module_condition": cond}
    with patched(rq, api=fake_api(table)):
        d = rq.t_get_training_status(30)
    check("今日状态", d["今日"]["体能"] == 45.6 and d["今日"]["评估"] == "状态良好", d["今日"])
    check("本周距离折算 km", d["本周"]["距离_km"] == 42.0, d["本周"])
    check("恢复时间按小时", d["恢复时间"]["完全休息_小时"] == 2.0
          and d["恢复时间"]["减量20%_小时"] == 0.4, d["恢复时间"])
    check("逐日曲线", len(d["逐日"]) == 2 and d["逐日"][0]["状态"] == 15, d["逐日"])
    check("说明不再类比 CTL", "≈CTL" not in d["说明"] and "自有量纲" in d["说明"], d["说明"])

    api = fake_api(table)
    with patched(rq, api=api):
        rq.t_get_training_status(7)
    r1 = api.calls[0][1]["range1"]
    s, e = r1.split(" ~ ")
    span = (dt.date.fromisoformat(e) - dt.date.fromisoformat(s)).days + 1
    check("days=7 精确覆盖 7 天", span == 7, r1)

    raised = False
    try:
        rq.t_get_training_status(0)
    except rq.RQError as ex:
        raised = "days" in str(ex)
    check("days<1 报错", raised)


def test_runlevel_fake():
    print("跑力（假 API）")
    cur = {"runlevel": 38.4, "overtake_rate": "78%", "rownum": 1234,
           "self_user_count": 10000, "title": "进阶跑者", "level": 4}
    pred = {"items": [{"name": "全马", "score": "03:45:00", "pace": "5'20\""}]}
    trend = {"rlArr": [{"ts": 1700000000, "crl": 30.0},
                       {"ts": 1700086400, "crl": 31.5},
                       {"ts": 1700172800, "crl": None}]}
    table = {"User/Analytics/module_current_runlevel": cur,
             "User/Analytics/module_prediction": pred,
             "User/Analytics/module_runlevel_trend": trend,
             "User/Analytics/module_runlevel_analysis": {"items": []}}
    with patched(rq, api=fake_api(table)):
        d = rq.t_get_runlevel()
    check("当前跑力与排名", d["当前跑力"] == 38.4 and d["排名"] == "1234 / 10000", d)
    check("完赛预测", d["完赛预测"] == [{"项目": "全马", "成绩": "3:45:00", "配速": "5'20\""}],
          d["完赛预测"])
    check("跑力走势按时间正序且过滤空值", [p["跑力"] for p in d["近90天跑力"]] == [31.5, 30.0],
          d["近90天跑力"])
    check("跑力走势日期含年份", all(len(p["日期"]) == 10 for p in d["近90天跑力"]),
          d["近90天跑力"])

    many = {"rlArr": [{"ts": 1700000000 + i * 86400, "crl": 30 + i} for i in range(50)]}
    with patched(rq, api=fake_api(dict(table, **{"User/Analytics/module_runlevel_trend": many}))):
        d3 = rq.t_get_runlevel()
    check("跑力走势不再截断 40 点", len(d3["近90天跑力"]) == 50, len(d3["近90天跑力"]))

    table2 = {k: v for k, v in table.items() if k != "User/Analytics/module_runlevel_trend"}
    table2["User/Analytics/module_runlevel_trend"] = rq.RQError("没权限")
    with patched(rq, api=fake_api(table2)):
        d2 = rq.t_get_runlevel()
    check("走势接口失败不影响主体", d2["当前跑力"] == 38.4 and d2["近90天跑力"] == [], d2)


def test_intensity_fake():
    print("强度分布（假 API）")
    secs = {"items": [{"key": "e", "name": "强度1区", "pace_sec": 3600, "hr_sec": 3000},
                      {"key": "m", "name": "强度2区", "pace_sec": 1800, "hr_sec": 2400}]}
    point = {"items": [{"key": "d", "name": "强度0区", "point": 12, "point_ratio": 10},
                       {"key": "e", "name": "强度1区", "point": 30, "point_ratio": 60},
                       {"key": "m", "name": "强度2区", "point": 20, "point_ratio": 40}]}

    def skill(**kw):
        if kw["skill_type"] == "gc_time":
            raise rq.RQError("该运动无此指标")
        return {"items": [{"zone": 1, "key": "e", "value": 180.5},
                          {"zone": 2, "key": "m", "value": 182.0},
                          {"zone": 3, "key": "t", "value": 0}]}

    table = {"User/Analytics/module_intensity_secs": secs,
             "User/Analytics/module_intensity_point": point,
             "User/Analytics/module_skill": skill}
    api = fake_api(table)
    with patched(rq, api=api):
        d = rq.t_get_intensity(30)
    check("时间口径统一为 hms", d["按时间"][0]["配速口径"] == "1:00:00"
          and d["按时间"][0]["心率口径"] == "50:00", d["按时间"])
    check("负荷占比带百分号", d["按负荷"][1]["占比"] == "60%", d["按负荷"])
    check("技术指标两类可用", set(d["技术"]) == {"步频", "步幅_米"}, d.get("技术"))
    check("技术区号映射为强度区名", d["技术"]["步频"][0] == {"区": "强度1区", "值": 180.5},
          d["技术"]["步频"])
    check("无样本的 0 值被过滤", len(d["技术"]["步频"]) == 2, d["技术"]["步频"])
    check("不可用的一类被跳过", "触地_ms" not in d["技术"])
    check("各子接口传一致 sport_id", all(kw.get("sport_id") == "1" for _, kw in api.calls),
          [(a, kw.get("sport_id")) for a, kw in api.calls])

    before = len(api.calls)
    with patched(rq, api=api):
        rq.t_get_intensity(7, "swim")
    check("intensity sport 参数透传",
          all(kw.get("sport_id") == "2" for _, kw in api.calls[before:]),
          [(a, kw.get("sport_id")) for a, kw in api.calls[before:]])


def test_calendar_fake():
    print("月历（假 API）")
    # 两次探测都返回同一周，验证按日期去重；同时含月初之外的天与无记录的天
    def summary(**kw):
        return {"day_list": [
            {"2026-11-30": {"date": "2026-11-30", "record_count": 1, "distance": 5000}},
            {"2026-12-01": {"date": "2026-12-01", "record_count": 1, "distance": 10000,
                            "total_time": 3000, "total_point": 20,
                            "records": [{"id": "a", "title": "跑", "distance": 10000,
                                         "avg_speed": 12, "total_point": 20}]}},
            {"2026-12-02": {"date": "2026-12-02", "record_count": 0, "distance": 0}},
            {"2026-12-31": {"date": "2026-12-31", "record_count": 1, "distance": 8000,
                            "total_time": 2400, "total_point": 16, "records": []}},
        ]}

    api = fake_api({"User/Calendar/calendar_summary": summary})
    with patched(rq, api=api):
        d = rq.t_get_calendar("2026-12")
    check("月份内且有记录的天数", d["训练天数"] == 2, d["训练天数"])
    check("月外日期被过滤", [x["日期"] for x in d["每天"]] == ["2026-12-01", "2026-12-31"],
          d["每天"])
    check("整月距离去重后求和", d["距离_km"] == 18.0, d["距离_km"])
    check("记录明细", d["每天"][0]["记录"][0]["配速"] == "5'00\"", d["每天"][0])
    check("按周探测多次", len(api.calls) >= 4, len(api.calls))

    with patched(rq, api=fake_api({"User/Calendar/calendar_summary": summary})):
        d2 = rq.t_get_calendar()
    check("缺省用当前月", d2["月份"] == dt.date.today().strftime("%Y-%m"), d2["月份"])


def test_pb_progress_fake():
    print("PB 演进（假 API）")
    by_month = {
        "2026-10": [{"best_name": "5公里最佳成绩", "best_time": "20:00", "best_day": "2026-10-01"},
                    {"best_name": "单次训练最长时间", "best_time": "1:30:00",
                     "best_day": "2026-10-02"}],
        "2026-11": [{"best_name": "5公里最佳成绩", "best_time": "19:50", "best_day": "2026-11-01"},
                    {"best_name": "10公里最佳成绩", "best_time": "-", "best_day": "2026-11-02"}],
        "2026-12": [{"best_name": "全程马拉松最佳成绩", "best_time": "3:30:00",
                     "best_day": "2026-12-01"},
                    {"best_name": "5公里最佳成绩", "best_time": "20:10", "best_day": "2026-12-02"}],
    }
    api = fake_api({"User/Mydata/record_data_period_total": lambda **kw: {
        "best_record": by_month.get(kw["date"], [])}})
    with patched(rq, api=api):
        d = rq.t_get_pb_progress(3)
    items = {i["项目"]: i for i in d["项目"]}
    check("只保留距离类项目", set(items) == {"5公里", "全程马拉松"}, sorted(items))
    check("PB 取最快而非最后一次", items["5公里"]["最好成绩"] == "19:50", items["5公里"])
    check("刷新次数", items["5公里"]["刷新次数"] == 2, items["5公里"])
    check("提升秒数", [g.get("提升_秒") for g in items["5公里"]["提升"]] == [None, 10],
          items["5公里"]["提升"])
    check("按距离排序", [i["项目"] for i in d["项目"]] == ["5公里", "全程马拉松"],
          [i["项目"] for i in d["项目"]])

    api = fake_api({"User/Mydata/record_data_period_total": {"best_record": []}})
    with patched(rq, api=api):
        d2 = rq.t_get_pb_progress(-5)
    check("months 下限钳到 1", d2["扫描月数"] == 1 and len(api.calls) == 1, d2["扫描月数"])

    raised = False
    try:
        rq.t_get_pb_progress("abc")
    except rq.RQError:
        raised = True
    check("非法 months 报错", raised)


def test_chart_activity_fake():
    print("单次训练图表（假 API）")
    payload = {
        "summary": {"name": "晨跑", "training_at": "2026-12-10 08:00:00", "total_time": 3000},
        "motion": {"distance": 10000, "avg_speed": 12, "avg_hr": 150, "avg_cadence": 180,
                   "total_point": 25.5, "runlevel": 38.5},
        "lap": [{"total_distance": 1000, "total_timer_time": 300, "avg_hr": 148,
                 "avg_cadence": 180},
                {"total_distance": 100, "total_timer_time": 30, "avg_hr": 150,
                 "avg_cadence": 180}],
        "hr_zone": [{"label": "1区", "value": 1000}, {"label": "2区", "value": 2000}],
    }
    with patched(rq, api=fake_api({"User/Record/get_record_info": payload})):
        png = rq._chart_activity("r1")
    check("生成 PNG", isinstance(png, bytes) and png[:8] == b"\x89PNG\r\n\x1a\n", png[:8])
    check("短分段被跳过不报错", len(png) > 1000)

    no_lap = dict(payload, lap=[{"total_distance": 100, "total_timer_time": 30}])
    with patched(rq, api=fake_api({"User/Record/get_record_info": no_lap})):
        raised = False
        try:
            rq._chart_activity("r1")
        except rq.RQError:
            raised = True
    check("没有可用分段时报错", raised)


def test_chart_volume_errors():
    print("跑量图参数校验")
    for weeks in (0, -3):
        raised = False
        try:
            rq._chart_volume(weeks)
        except rq.RQError:
            raised = True
        check(f"weeks={weeks} 报错", raised)

    api = fake_api({"User/Record/get_list": {"total": 0, "list": []}})
    with patched(rq, api=api):
        raised = False
        try:
            rq._chart_volume(2)
        except rq.RQError:
            raised = True
    check("没有记录时报错", raised)


def test_misc_helpers():
    print("其它整形辅助")
    check("compact 去掉 None 且递归", rq.compact({"a": None, "b": {"c": None, "d": 1},
                                                 "e": [{"f": None, "g": 2}]}) == {"b": {"d": 1},
                                                                                 "e": [{"g": 2}]})
    pts = [{"sec": i} for i in range(10)]
    check("downsample 步长<=1 原样返回", rq.downsample(pts, 1) is pts)
    short = pts[:2]
    check("downsample 短列表原样返回", rq.downsample(short, 5) is short)
    out = rq.downsample(pts, 4)
    check("downsample 按时间网格取点", [p["sec"] for p in out] == [0, 4, 8], out)
    check("_hm 小于一小时", rq._hm(125) == "2:05", rq._hm(125))
    check("_hm 超过一小时", rq._hm(3725) == "1:02:05", rq._hm(3725))
    check("_pace_txt", rq._pace_txt(321.6) == "5'22\"", rq._pace_txt(321.6))

    # 字体兜底：找不到系统中文字体时退回 Pillow 默认字体，且结果被缓存
    with patched(rq, _FONT_REG_PATHS=[], _FONT_BOLD_PATHS=[], _RESOLVED_FONT={}, _FONTS={}):
        check("找不到字体路径返回 None", rq._find_font(False) is None)
        f = rq._font(12)
        check("退回默认字体", f is not None)
        check("字体被缓存", rq._font(12) is f)


def test_guard():
    print("MCP 错误翻译")
    from mcp.server.mcpserver.tools.base import ToolError

    wrapped = rq._guard(lambda: (_ for _ in ()).throw(rq.AuthRequiredError()))
    try:
        wrapped()
        msg = ""
    except ToolError as e:
        msg = str(e)
    check("未登录 -> ToolError", "尚未登录" in msg, msg)

    wrapped = rq._guard(lambda: (_ for _ in ()).throw(rq.RQError("接口失败")))
    try:
        wrapped()
        msg = ""
    except ToolError as e:
        msg = str(e)
    check("接口错误 -> ToolError", "RQrun 接口错误" in msg, msg)

    check("正常返回原样透传", rq._guard(lambda: 42)() == 42)


def test_server_tools():
    print("MCP 工具注册与调用")
    import asyncio
    import base64

    server = rq.build_server()
    names = {t.name for t in asyncio.run(server.list_tools())}
    expected = {"get_profile", "list_activities", "get_activity", "get_period_stats",
                "get_training_status", "get_runlevel", "get_intensity", "get_calendar",
                "compare_periods", "compare_activities", "get_pb_progress",
                "export_activity", "login", "render_chart"}
    check("注册了 14 个工具", names == expected, sorted(names ^ expected))

    def run(name, args):
        return asyncio.run(server.call_tool(name, args))

    profile = {"Api/Profile/get_user_hr_data": {"run_max_hr": 186, "run_rest_hr": 54},
               "Api/User/get_pb_contrast": []}
    with patched(rq, api=fake_api(profile), api_html=lambda p: "RQ币余额</td><td>9</td>"):
        res = run("get_profile", {})
    text = json.loads(res.content[0].text)
    check("工具返回 JSON 文本", text["最大心率"] == 186, text)
    sc = res.structured_content
    check("同时返回 structuredContent 免二次解析", sc == text, sc)
    tools = {t.name: t for t in asyncio.run(server.list_tools())}
    check("数据工具发布 outputSchema", tools["get_activity"].output_schema is not None,
          tools["get_activity"].output_schema)
    check("图表工具不发布 outputSchema", tools["render_chart"].output_schema is None,
          tools["render_chart"].output_schema)
    payload = {"summary": {"id": "r1", "name": "跑", "training_at": "2026-12-10 08:00:00",
                           "sport_id": "1", "total_time": 3000, "runlevel": None},
               "motion": {"distance": 10000, "avg_speed": 12, "avg_hr": 150},
               "lap": []}
    with patched(rq, api=fake_api({"User/Record/get_record_info": payload})):
        res = run("get_activity", {"activity_id": "r1"})
    check("get_activity 结构化字段直取", res.structured_content["id"] == "r1",
          res.structured_content)

    payload = {"summary": {"id": "r1", "name": "跑", "training_at": "2026-12-10 08:00:00",
                           "sport_id": "1", "total_time": 3000},
               "motion": {"distance": 10000, "avg_speed": 12, "avg_hr": 150},
               "lap": [{"total_distance": 1000, "total_timer_time": 300, "avg_hr": 150,
                        "avg_cadence": 180}]}
    with patched(rq, api=fake_api({"User/Record/get_record_info": payload})):
        res = run("render_chart", {"kind": "activity", "activity_id": "r1"})
    img = res.content[0]
    check("图表以图片返回", img.type == "image"
          and base64.b64decode(img.data)[:4] == b"\x89PNG", img.type)

    with patched(rq, api=fake_api({})):
        try:
            run("render_chart", {"kind": "activity"})
            raised = False
        except Exception as e:                       # noqa: BLE001
            raised = "activity_id" in str(e)
    check("缺 activity_id 时给出提示", raised)

    with temp_home():
        rq.save_cookie("RQWEBSESSID=x")
        with patched(rq, _cookie_valid=lambda c: True):
            res = run("login", {})
        check("已登录时不重复登录", json.loads(res.content[0].text).get("already") is True,
              res.content[0].text)

    def auth_fail(*a, **kw):
        raise rq.AuthRequiredError()

    with patched(rq, api=auth_fail):
        try:
            run("get_profile", {})
            raised = False
        except Exception as e:                       # noqa: BLE001
            raised = "登录" in str(e)
    check("工具异常翻译成可读错误", raised)


def test_login_helpers():
    print("登录辅助（不启动浏览器）")
    from unittest import mock

    with patched(rq, _chrome_candidates=list), \
            mock.patch.dict(rq.os.environ, {"RQ_CHROME_PATH": ""}):
        raised = False
        try:
            rq._chrome_path()
        except rq.RQError as e:
            raised = "login --manual" in str(e)
        check("无浏览器时明确报错并提示手动登录", raised)

    with tempfile.TemporaryDirectory() as td:
        prof = pathlib.Path(td)
        with patched(rq.time, sleep=lambda s: None):
            raised = False
            try:
                rq._read_devtools_port(prof, timeout=0.05)
            except rq.RQError:
                raised = True
        check("调试端口超时报错", raised)
        (prof / "DevToolsActivePort").write_text("9222\n/devtools/browser/x\n")
        check("读到端口与路径", rq._read_devtools_port(prof, timeout=1) ==
              (9222, "/devtools/browser/x"))


def test_cdp_client():
    print("CDP 客户端（假 websocket）")
    import websockets.sync.client as wsc

    class FakeWS:
        def __init__(self, replies):
            self.replies = list(replies)
            self.sent = []
            self.closed = False

        def send(self, raw):
            self.sent.append(json.loads(raw))

        def recv(self, timeout=None):
            return self.replies.pop(0)

        def close(self):
            self.closed = True

    ws = FakeWS([json.dumps({"id": 1, "result": {"ok": 1}})])
    with patched(wsc, connect=lambda url, **kw: ws):
        cdp = rq.CDP("ws://x")
    check("send 返回 result", cdp.send("A") == {"ok": 1})
    check("请求带自增 id", ws.sent[-1]["id"] == 1, ws.sent)

    ws2 = FakeWS([json.dumps({"id": 1, "error": {"message": "bad"}})])
    with patched(wsc, connect=lambda url, **kw: ws2):
        cdp2 = rq.CDP("ws://x")
    raised = False
    try:
        cdp2.send("A")
    except rq.RQError as e:
        raised = "bad" in str(e)
    check("CDP error 转 RQError", raised)

    ws3 = FakeWS([json.dumps({"id": 1, "result": {"targetInfos": []}}),
                  json.dumps({"id": 2, "result": {"targetId": "t1"}}),
                  json.dumps({"id": 3, "result": {"sessionId": "s1"}})])
    with patched(wsc, connect=lambda url, **kw: ws3):
        cdp3 = rq.CDP("ws://x")
        sid = cdp3.attach_first_page()
    check("没有页面时新建标签页", sid == "s1" and cdp3._target_id == "t1", (sid, cdp3._target_id))

    ws4 = FakeWS([json.dumps({"id": 1, "result": {"targetInfos": [{"type": "page",
                                                                   "targetId": "p1"}]}}),
                  json.dumps({"id": 2, "result": {"sessionId": "s2"}})])
    with patched(wsc, connect=lambda url, **kw: ws4):
        cdp4 = rq.CDP("ws://x")
        sid4 = cdp4.attach_first_page()
    check("复用已有页面", sid4 == "s2" and cdp4._target_id == "p1", sid4)

    ws5 = FakeWS([json.dumps({"id": 1, "result": {"result": {"value": "v"}}})])
    with patched(wsc, connect=lambda url, **kw: ws5):
        cdp5 = rq.CDP("ws://x")
        check("eval 取 value", cdp5.eval("1+1") == "v")
    cdp5.close()
    check("close 不抛错", True)


def test_do_login_flow():
    print("自动登录流程（全 mock）")

    class FakeProc:
        def __init__(self, exit_code=None):
            self.exit_code = exit_code
            self.terminated = False

        def poll(self):
            return self.exit_code

        def terminate(self):
            self.terminated = True

        def wait(self, timeout=None):
            return 0

    class FakeCDP:
        last = None

        def __init__(self, ws):
            self.ws = ws
            self.sent = []
            self.eval_value = ""
            self.closed = False
            FakeCDP.last = self

        def attach_first_page(self):
            return "sid"

        def send(self, method, params=None, sid=None):
            self.sent.append(method)
            return {}

        def eval(self, expr):
            return self.eval_value

        def close(self):
            self.closed = True

    with temp_home() as home:
        proc = FakeProc()
        with patched(rq, _chrome_path=lambda: "/fake/chrome",
                     load_cookie=lambda: None, _cookie_valid=lambda c: True):
            with patched(rq.subprocess, Popen=lambda *a, **k: proc), \
                    patched(rq, _read_devtools_port=lambda p, timeout=25: (9222, "/d")), \
                    patched(rq.time, sleep=lambda s: None):
                FakeCDP.last = None
                # 第一次 eval 没拿到 Cookie，第二次拿到
                class TwoStepCDP(FakeCDP):
                    def __init__(self, ws):
                        super().__init__(ws)
                        self.n = 0

                    def eval(self, expr):
                        self.n += 1
                        return "" if self.n == 1 else "a=1; RQWEBSESSID=xyz; b=2"

                with patched(rq, CDP=TwoStepCDP):
                    rc = rq.do_login(timeout_sec=5)
        check("登录成功返回 0", rc == 0, rc)
        check("Cookie 已保存", (home / "session.json").exists()
              and rq.load_cookie() is not None)
        check("窗口被关闭", proc.terminated is True)

        # 已有有效会话：直接返回，不启动浏览器
        rq.save_cookie("RQWEBSESSID=old")
        started = {"n": 0}

        def no_popen(*a, **k):
            started["n"] += 1
            raise AssertionError("不应启动浏览器")

        with patched(rq, _chrome_path=lambda: "/fake/chrome",
                     load_cookie=lambda: "RQWEBSESSID=old", _cookie_valid=lambda c: True), \
                patched(rq.subprocess, Popen=no_popen):
            rc = rq.do_login()
        check("已有有效会话直接返回", rc == 0 and started["n"] == 0, (rc, started))

        # 窗口被用户关掉
        closed = FakeProc(exit_code=1)
        with patched(rq, _chrome_path=lambda: "/fake/chrome", CDP=FakeCDP,
                     load_cookie=lambda: None, _cookie_valid=lambda c: True), \
                patched(rq.subprocess, Popen=lambda *a, **k: closed), \
                patched(rq, _read_devtools_port=lambda p, timeout=25: (9222, "/d")), \
                patched(rq.time, sleep=lambda s: None):
            raised = False
            try:
                rq.do_login(timeout_sec=5)
            except rq.RQError as e:
                raised = "被关闭" in str(e)
        check("窗口关闭时报错", raised and closed.terminated is True)

        # 超时
        with patched(rq, _chrome_path=lambda: "/fake/chrome", CDP=FakeCDP,
                     load_cookie=lambda: None, _cookie_valid=lambda c: True), \
                patched(rq.subprocess, Popen=lambda *a, **k: FakeProc()), \
                patched(rq, _read_devtools_port=lambda p, timeout=25: (9222, "/d")), \
                patched(rq.time, sleep=lambda s: None):
            raised = False
            try:
                rq.do_login(timeout_sec=0)
            except rq.RQError as e:
                raised = "超时" in str(e)
        check("等待超时报错", raised)


def test_login_manual():
    print("手动登录兜底")
    with temp_home():
        with patched(rq, _cookie_valid=lambda c: True), \
                patched(builtins, input=lambda prompt="": "  abc  "):
            rc = rq.do_login_manual()
        check("粘贴裸值成功", rc == 0 and rq.load_cookie() == "RQWEBSESSID=abc",
              (rc, rq.load_cookie()))

        with patched(rq, _cookie_valid=lambda c: True), \
                patched(builtins, input=lambda prompt="": 'RQWEBSESSID="zzz"'):
            rq.do_login_manual()
        check("带前缀与引号也能解析", rq.load_cookie() == "RQWEBSESSID=zzz",
              rq.load_cookie())

        with patched(rq, _cookie_valid=lambda c: False), \
                patched(builtins, input=lambda prompt="": "bad"):
            rc = rq.do_login_manual()
        check("校验失败返回 2", rc == 2, rc)

        with patched(builtins, input=lambda prompt="": ""):
            rc = rq.do_login_manual()
        check("直接回车取消", rc == 1, rc)

        def eof(prompt=""):
            raise EOFError

        with patched(builtins, input=eof):
            rc = rq.do_login_manual()
        check("EOF 视为取消", rc == 1, rc)


def test_main_cli():
    print("命令行入口（不联网）")
    buf = io.StringIO()
    with temp_home(), contextlib.redirect_stdout(buf):
        check("未登录 status 返回 1", rq.main(["status"]) == 1)

        rq.save_cookie("RQWEBSESSID=abc")
        with patched(rq, _cookie_valid=lambda c: True, t_get_profile=lambda: {"最大心率": 186,
                                                                            "静息心率": 54,
                                                                            "RQ币余额": 9}):
            check("登录有效 status 返回 0", rq.main(["status"]) == 0)
        with patched(rq, _cookie_valid=lambda c: False):
            check("凭据失效 status 返回 2", rq.main(["status"]) == 2)

        table = {"User/Mydata/record_data_all_total": {"total_distance": 921.2,
                                                       "total_time": 114.1,
                                                       "total_count": 142,
                                                       "total_point": 2195.2,
                                                       "pace": "7'26\"", "avg_hr": 149,
                                                       "last_runlevel": 37.7,
                                                       "user_rq_level": "中阶",
                                                       "join_days": 489,
                                                       "total_marathon_count": 0,
                                                       "period_list": []}}
        with patched(rq, api=fake_api(table)):
            check("call 正常返回 0", rq.main(["call", "get_period_stats",
                                             "--args", '{"period":"all"}']) == 0)
        check("call 参数被传递", "生涯" in buf.getvalue(), buf.getvalue()[-80:])
        check("未知工具返回 1", rq.main(["call", "nope"]) == 1)
        check("缺工具名返回 1", rq.main(["call"]) == 1)

        def auth_fail_call(*a, **kw):
            raise rq.AuthRequiredError()

        with patched(rq, api=auth_fail_call):
            check("未登录时 call 返回 2", rq.main(["call", "get_profile"]) == 2)

        def rq_fail_call(*a, **kw):
            raise rq.RQError("炸了")

        with patched(rq, api=rq_fail_call):
            check("接口错误时 call 返回 3", rq.main(["call", "get_profile"]) == 3)

        check("未知命令打印帮助并返回 1", rq.main(["what"]) == 1)
        check("logout 清除凭据", rq.main(["logout"]) == 0
              and rq.load_cookie() is None)



def test_chrome_path():
    print("跨平台浏览器探测")
    from unittest import mock

    def probe(platform, exists=(), which=None, env=None):
        with mock.patch.object(rq.sys, "platform", platform), \
                mock.patch.object(rq.os.path, "exists", lambda p: p in exists), \
                mock.patch.object(rq.shutil, "which", lambda n: (which or {}).get(n)), \
                mock.patch.dict(rq.os.environ, env or {}, clear=True):
            try:
                return rq._chrome_path(), ""
            except rq.RQError as e:
                return None, str(e)

    got, _ = probe("darwin", exists={"/custom/chrome"},
                   env={"RQ_CHROME_PATH": "/custom/chrome"})
    check("RQ_CHROME_PATH 覆盖生效", got == "/custom/chrome", got)
    got, err = probe("darwin", env={"RQ_CHROME_PATH": "/nope"})
    check("RQ_CHROME_PATH 不存在时报错", got is None and "/nope" in err, err)

    edge = "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"
    got, _ = probe("darwin", exists={edge})
    check("macOS 回退到 Edge", got == edge, got)
    got, err = probe("darwin", exists=set())
    check("macOS 都没有时报错", got is None and "login --manual" in err, err)

    chrome_win = r"C:\Users\me\AppData\Local\Google\Chrome\Application\chrome.exe"
    got, _ = probe("win32", exists={chrome_win},
                   env={"LOCALAPPDATA": r"C:\Users\me\AppData\Local",
                        "PROGRAMFILES": r"C:\Program Files"})
    check("Windows 找到 LocalAppData 下的 Chrome", got == chrome_win, got)
    edge_win = r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"
    got, _ = probe("win32", exists={edge_win}, env={"PROGRAMFILES": r"C:\Program Files"})
    check("Windows 回退到 Edge", got == edge_win, got)
    got, _ = probe("win32", exists=set())
    check("Windows 都没有时报错", got is None, got)

    got, _ = probe("linux", exists={"/usr/bin/chromium"},
                   which={"google-chrome": None, "chromium": "/usr/bin/chromium"})
    check("Linux 用 PATH 查找浏览器", got == "/usr/bin/chromium", got)
    got, err = probe("linux", exists=set(), which={})
    check("Linux 都没有时报错", got is None and "未找到" in err, err)


def test_version_and_update():
    print("版本与更新命令")
    import contextlib
    import io
    import tempfile
    from unittest import mock

    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = rq.main(["--version"])
    check("--version 输出当前版本", rc == 0 and rq.VERSION in buf.getvalue(), buf.getvalue())

    class R:
        def __init__(self, rc):
            self.returncode = rc
            self.stdout = "Already up to date."
            self.stderr = ""

    with tempfile.TemporaryDirectory() as td:
        fake_file = f"{td}/rq_mcp.py"
        with mock.patch.object(rq, "__file__", fake_file), \
                contextlib.redirect_stdout(io.StringIO()):
            rc = rq.main(["update"])
        check("非 git 目录返回 1", rc == 1, rc)

        (pathlib.Path(td) / ".git").mkdir()
        calls: list = []

        def ok_run(args, **kw):
            calls.append(args)
            return R(0)

        with mock.patch.object(rq, "__file__", fake_file), \
                mock.patch.object(rq.subprocess, "run", ok_run), \
                contextlib.redirect_stdout(io.StringIO()):
            rc = rq.main(["update"])
        check("更新成功返回 0", rc == 0, rc)
        check("先 git pull --ff-only 再装依赖",
              calls[0][:2] == ["git", "-C"] and "pull" in calls[0]
              and "--ff-only" in calls[0]
              and calls[1][:3] == [rq.sys.executable, "-m", "pip"], calls)

        calls.clear()

        def pull_fail(args, **kw):
            calls.append(args)
            return R(1)

        with mock.patch.object(rq, "__file__", fake_file), \
                mock.patch.object(rq.subprocess, "run", pull_fail), \
                contextlib.redirect_stdout(io.StringIO()):
            rc = rq.main(["update"])
        check("git pull 失败返回 2 且不装依赖", rc == 2 and len(calls) == 1, (rc, calls))

        calls.clear()

        def pip_fail(args, **kw):
            calls.append(args)
            return R(1 if len(calls) == 2 else 0)

        with mock.patch.object(rq, "__file__", fake_file), \
                mock.patch.object(rq.subprocess, "run", pip_fail), \
                contextlib.redirect_stdout(io.StringIO()):
            rc = rq.main(["update"])
        check("依赖安装失败返回 3", rc == 3, rc)


def test_cache():
    print("接口 TTL 缓存")
    import tempfile
    from unittest import mock

    rq.clear_cache()
    calls = {"n": 0}

    class R:
        def read(self):
            return b'{"status":0,"data":{"n":1}}'

        def geturl(self):
            return "https://rq.run/dc/api"

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def urlopen(req, timeout=30):
        calls["n"] += 1
        return R()

    now = {"t": 1000.0}
    with mock.patch.object(rq, "load_cookie", lambda: "RQWEBSESSID=x"), \
            mock.patch("urllib.request.urlopen", urlopen), \
            mock.patch.object(rq, "CACHE_TTL", 300.0), \
            mock.patch.object(rq.time, "time", lambda: now["t"]):
        a = rq.api("User/X", p=1)
        b = rq.api("User/X", p=1)
        check("重复请求命中缓存", calls["n"] == 1 and a == b and a is b, calls["n"])
        rq.api("User/X", p=2)
        check("参数不同不串缓存", calls["n"] == 2, calls["n"])
        now["t"] += 301
        rq.api("User/X", p=1)
        check("过期后重新请求", calls["n"] == 3, calls["n"])
        rq.clear_cache()
        rq.api("User/X", p=1)
        check("clear_cache 后重新请求", calls["n"] == 4, calls["n"])
        with mock.patch.dict(rq.os.environ, {"RQ_MCP_CACHE_TTL": "0"}):
            rq.api("User/X", p=1)
            rq.api("User/X", p=1)
        check("RQ_MCP_CACHE_TTL=0 关闭缓存", calls["n"] == 6, calls["n"])

    with tempfile.TemporaryDirectory() as td, \
            mock.patch.object(rq, "HOME", pathlib.Path(td)), \
            mock.patch.object(rq, "SESSION", pathlib.Path(td) / "session.json"):
        rq._CACHE["k"] = (9e18, 1)
        rq.save_cookie("RQWEBSESSID=x")
        check("重新登录清空缓存", not rq._CACHE)
        rq._CACHE["k"] = (9e18, 1)
        rq.clear_cookie()
        check("退出登录清空缓存", not rq._CACHE)
    rq.clear_cache()


def test_export_activity():
    print("导出 GPX / TCX")
    import tempfile
    import xml.etree.ElementTree as ET
    from unittest import mock

    payload = {
        "summary": {"id": "r1", "name": "晨跑 <A&B>", "training_at": "2026-12-10 08:00:00",
                    "sport_id": "1", "total_time": 3000},
        "motion": {"distance": 10000},
        "trkpt": [
            {"sec": 0, "timestamp": 1796860800, "position_lat": 31.2, "position_long": 121.3,
             "altitude": 5.0, "heart_rate": 140, "cadence": 180, "power": 250,
             "speed": 12.0, "distance": 0, "is_pause": False},
            {"sec": 1, "timestamp": 1796860801, "position_lat": 31.2001,
             "position_long": 121.3001, "altitude": 5.5, "heart_rate": 142,
             "cadence": 182, "power": 260, "speed": 12.1, "distance": 3.3,
             "is_pause": False},
            {"sec": 2, "position_lat": 0, "position_long": 0},
        ],
    }
    state = {"payload": payload}

    def fake_api(action, **kw):
        if action != "User/Record/get_record_info":
            raise AssertionError(action)
        return state["payload"]

    original = rq.api
    rq.api = fake_api
    try:
        with tempfile.TemporaryDirectory() as td, \
                mock.patch.object(rq, "HOME", pathlib.Path(td)):
            g = rq.t_export_activity("r1", "gpx")
            check("GPX 文件写入", pathlib.Path(g["文件"]).exists() and g["格式"] == "GPX", g)
            check("只计有效 GPS 点", g["轨迹点"] == 2, g)
            gpx_text = pathlib.Path(g["文件"]).read_text(encoding="utf-8")
            root = ET.fromstring(gpx_text)
            ns = {"g": "http://www.topografix.com/GPX/1/1"}
            pts = root.findall(".//g:trkpt", ns)
            check("GPX 含 2 个轨迹点", len(pts) == 2, len(pts))
            check("GPX 名称转义", root.find("g:metadata/g:name", ns).text == "晨跑 <A&B>")
            check("GPX 带海拔/心率/步频", pts[0].find("g:ele", ns) is not None
                  and "gpxtpx:hr>140<" in gpx_text and "gpxtpx:cad>180<" in gpx_text)
            check("GPX 带 UTC 时间", "2026-12-10T00:00:00Z" in gpx_text, gpx_text[:400])

            t = rq.t_export_activity("r1", "tcx")
            check("TCX 文件写入", pathlib.Path(t["文件"]).exists() and t["格式"] == "TCX", t)
            troot = ET.fromstring(pathlib.Path(t["文件"]).read_text(encoding="utf-8"))
            tns = {"t": "http://www.garmin.com/xmlschemas/TrainingCenterDatabase/v2"}
            check("TCX 含 Trackpoint", len(troot.findall(".//t:Trackpoint", tns)) == 2)
            check("TCX 运动类型", troot.find(".//t:Activity", tns).get("Sport") == "Running")

            state["payload"] = dict(payload, trkpt=[{"sec": 0, "position_lat": 0,
                                                     "position_long": 0}])
            raised = False
            try:
                rq.t_export_activity("r1")
            except rq.RQError as e:
                raised = "GPS" in str(e)
            check("无 GPS 明确报错", raised)

            for bad in (("r1", "kml"), ("", "gpx")):
                raised = False
                try:
                    rq.t_export_activity(*bad)
                except rq.RQError:
                    raised = True
                check(f"非法参数 {bad} 报错", raised)
    finally:
        rq.api = original


def test_runlevel_analysis_and_route():
    print("各距离跑力与路线图（假 API）")
    analysis = {"items": [
        {"index": 5, "text": "全程马拉松", "lv": 0, "grade": None, "record_id": None},
        {"index": 3, "text": "10公里", "lv": 45.8, "grade": "00:46:50",
         "at": "2026-11-01 07:31:08"},
        {"index": 0, "text": "1.6公里", "lv": 44.8, "grade": "00:07:04",
         "at": "2026-11-01 07:31:08"},
        {"index": 1, "text": "3公里", "lv": 44.9},
    ]}
    table = {
        "User/Analytics/module_current_runlevel": {"runlevel": 44.8},
        "User/Analytics/module_prediction": {"items": []},
        "User/Analytics/module_runlevel_trend": {"rlArr": []},
        "User/Analytics/module_runlevel_analysis": analysis,
    }
    original = rq.api

    def route_api(action, **kw):
        if action == "User/Record/get_record_info":
            return state["payload"]
        return table[action]

    state = {"payload": {}}
    rq.api = route_api
    try:
        d = rq.t_get_runlevel()
        check("各距离跑力按 index 升序", [x["距离"] for x in d["各距离跑力"]] ==
              ["1.6公里", "3公里", "10公里"], d.get("各距离跑力"))
        check("0 跑力项被过滤", all(x["跑力"] for x in d["各距离跑力"]))
        check("成绩与日期字段", d["各距离跑力"][2].get("成绩") == "00:46:50"
              and d["各距离跑力"][2]["日期"].startswith("2026-11-01"), d["各距离跑力"][2])

        def fail(**kw):
            raise rq.RQError("no")

        t2 = dict(table, **{"User/Analytics/module_runlevel_analysis": fail})
        rq.api = lambda action, **kw: t2[action](**kw) if callable(t2[action]) else t2[action]
        d2 = rq.t_get_runlevel()
        check("分析接口失败时为空列表", d2["当前跑力"] == 44.8 and d2["各距离跑力"] == [], d2)

        state["payload"] = {
            "summary": {"name": "晨跑", "training_at": "2026-12-10 08:00:00",
                        "total_time": 3000},
            "motion": {"distance": 10000, "total_ascent": 45},
            "trkpt": [
                {"sec": 0, "position_lat": 31.2000, "position_long": 121.3000},
                {"sec": 1, "position_lat": 31.2005, "position_long": 121.3005},
                {"sec": 2, "position_lat": 31.2010, "position_long": 121.3010},
                {"sec": 3, "position_lat": 0, "position_long": 0},
            ],
        }
        rq.api = route_api
        png = rq._chart_route("r1")
        check("路线图生成 PNG", isinstance(png, bytes) and png[:8] == b"\x89PNG\r\n\x1a\n",
              png[:8])

        state["payload"] = dict(state["payload"],
                                trkpt=[{"sec": 0, "position_lat": 31.2, "position_long": 121.3}])
        raised = False
        try:
            rq._chart_route("r1")
        except rq.RQError as e:
            raised = "GPS" in str(e)
        check("轨迹点不足时报错", raised)

        state["payload"] = dict(state["payload"], trkpt=[])
        raised = False
        try:
            rq._chart_route("r1")
        except rq.RQError:
            raised = True
        check("无轨迹时报错", raised)
    finally:
        rq.api = original


def test_list_validation_and_binary_search():
    print("list_activities 参数校验与二分定位")
    try:
        limit_err = None
        rq.t_list_activities(limit=0)
    except rq.RQError as e:
        limit_err = str(e)
    check("limit<1 报错", limit_err is not None and "limit" in limit_err, limit_err)

    def err_of(**kw):
        try:
            rq.t_list_activities(**kw)
            return ""
        except rq.RQError as e:
            return str(e)

    check("日期格式非法报错", "YYYY-MM-DD" in err_of(start_date="2026/01/01"))
    check("起止倒置报错", "不能晚于" in err_of(start_date="2026-12-20", end_date="2026-12-01"))

    # 20 页（共 2000 条），每 10 天一条递减，验证二分跳过早期页
    base_day = dt.date(2026, 12, 27)
    all_rows = [{"id": str(i), "sport_id": "1",
                 "training_at": (base_day - dt.timedelta(days=i // 5)).isoformat() + " 08:00:00"}
                for i in range(2000)]
    seen_pages = []

    def api_page(action, **kw):
        p = kw["page"]
        seen_pages.append(p)
        return {"total": len(all_rows), "list": all_rows[(p - 1) * 100:p * 100]}

    with patched(rq, api=api_page):
        d = rq.t_list_activities(start_date="2025-10-01", end_date="2025-12-31", limit=5)
    check("二分定位后只拉少量页（远少于全量翻页）",
          len(seen_pages) < 15 and d["数量"] == 5 and all(r["日期"] <= "2025-12-31" for r in d["记录"]),
          (seen_pages, d.get("数量")))


def test_sport_aliases():
    print("运动类型别名与报错文案")
    check("cycling/biking 映射骑行", rq._sport_id("cycling") == "3" and rq._sport_id("biking") == "3")
    try:
        rq._sport_id("bogus")
        msg = ""
    except rq.RQError as e:
        msg = str(e)
    check("报错文案包含 strength 与全部 sport_id",
          "strength" in msg and "5" in msg and "99" in msg and "run" in msg, msg)
    check("'all' 在 list_activities 视为不过滤", rq._sport_id("all", default="") == "")


def test_guard_and_calendar_errors():
    print("_guard 兜底与月历格式校验")
    import asyncio

    from mcp.server.mcpserver.tools.base import ToolError

    wrapped = rq._guard(lambda: (_ for _ in ()).throw(ValueError("月份格式不对")))
    try:
        wrapped()
        msg = ""
    except ToolError as e:
        msg = str(e)
    check("ValueError 带具体信息转成 ToolError", "月份格式不对" in msg, msg)

    server = rq.build_server()
    for bad in ("2026-13", "abc"):
        try:
            asyncio.run(server.call_tool("get_calendar", {"month": bad}))
            msg = ""
        except Exception as e:                       # noqa: BLE001
            msg = str(e)
        check(f"get_calendar({bad}) 错误文本指明格式", "YYYY-MM" in msg, msg)

    tools = asyncio.run(server.list_tools())
    missing = []
    for t in tools:
        props = (t.input_schema or {}).get("properties", {})
        for pname, pspec in props.items():
            if not pspec.get("description"):
                missing.append(f"{t.name}.{pname}")
    check("所有工具的参数 schema 都带 description", not missing, missing)


def test_login_tool_options():
    print("login 工具 force / timeout 参数")
    import asyncio
    import contextlib as _ctx

    from mcp.server.mcpserver.tools.base import ToolError

    server = rq.build_server()
    calls = []

    def fake_login(timeout_sec=300, force=False):
        calls.append((timeout_sec, force))
        return 0

    with patched(rq, load_cookie=lambda: "RQWEBSESSID=x", _cookie_valid=lambda c: True,
                 SESSION=rq.SESSION, do_login=fake_login, clear_cookie=lambda: None):
        with _ctx.suppress(Exception):
            r = asyncio.run(server.call_tool("login", {}))
            check("已登录默认返回 already", r.structured_content.get("already") is True, r.structured_content)
        r2 = asyncio.run(server.call_tool("login", {"force": True, "timeout_sec": 60}))
        check("force=True 触发重新登录且传 timeout", calls == [(60, True)]
              and r2.structured_content["ok"] is True, (calls, r2.structured_content))
        try:
            asyncio.run(server.call_tool("login", {"force": True, "timeout_sec": 5}))
            msg = ""
        except ToolError as e:
            msg = str(e)
        except Exception as e:                       # noqa: BLE001
            msg = str(e)
        check("timeout_sec 超范围报错", "timeout_sec" in msg, msg)


def test_cache_hygiene():
    print("缓存淘汰 / 跨进程失效 / refresh")
    import tempfile
    from unittest import mock

    urls = []

    class R:
        def read(self):
            return b'{"status":0,"data":{"v":1}}'

        def geturl(self):
            return "https://rq.run/dc/api"

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def urlopen(req, timeout=30):
        urls.append(req.full_url if hasattr(req, "full_url") else str(req))
        return R()

    with tempfile.TemporaryDirectory() as td, \
            mock.patch.object(rq, "HOME", pathlib.Path(td)), \
            mock.patch.object(rq, "SESSION", pathlib.Path(td) / "session.json"), \
            mock.patch.object(rq, "load_cookie", lambda: "RQWEBSESSID=x"), \
            mock.patch("urllib.request.urlopen", urlopen), \
            mock.patch.object(rq, "CACHE_TTL", 300.0), \
            mock.patch.dict(rq.os.environ, {}, clear=False):
        rq.os.environ.pop("RQ_MCP_CACHE_TTL", None)
        rq.clear_cache()
        check("时效接口默认 TTL 30s、普通接口 300s",
              rq._cache_ttl("User/Analytics/module_condition") == 30.0
              and rq._cache_ttl("User/Custom") == 300.0, rq._cache_ttl("User/Custom"))
        rq.api("User/Custom", p=1)
        n0 = len(urls)
        rq.api("User/Custom", p=1, refresh=True)
        rq.api("User/Custom", p=1, refresh=True)
        check("refresh=True 绕过缓存且不污染查询参数",
              len(urls) == n0 + 2 and all("refresh=" not in u for u in urls), urls[-2:])

        # 过期冷键清理 + 容量上限
        rq.clear_cache()
        now = rq.time.time()
        rq._CACHE["expired"] = (now - 10, 1)
        rq._CACHE["keep"] = (now + 1000, 2)
        for i in range(rq.CACHE_MAX_ENTRIES + 5):
            rq.api("User/Custom", p=1000 + i)
        check("过期项被清理且缓存容量有上限",
              "expired" not in rq._CACHE and len(rq._CACHE) <= rq.CACHE_MAX_ENTRIES,
              (len(rq._CACHE), "expired" in rq._CACHE))

        # 另一个进程改了凭据文件 -> 本进程下次 api 调用自动清缓存
        rq.SESSION.write_text('{"cookie":"RQWEBSESSID=x"}')
        rq.api("User/Custom", p=7)
        cached_hit_n = len(urls)
        rq.api("User/Custom", p=7)
        check("未改 session 时命中缓存", len(urls) == cached_hit_n)
        rq.SESSION.write_text('{"cookie":"RQWEBSESSID=y","extra":1}')
        rq.api("User/Custom", p=7)
        check("session 文件变化触发缓存清空重拉", len(urls) == cached_hit_n + 1, len(urls))
    rq.clear_cache()


def test_cli_extra_tools():
    print("CLI call 支持 render_chart / export_activity / login")
    import tempfile

    with tempfile.TemporaryDirectory() as td:
        real_cls = rq.Path

        class FakePath(type(pathlib.Path())):
            @classmethod
            def cwd(cls):
                return pathlib.Path(td)

        rq.Path = FakePath
        try:
            with patched(rq, _chart_activity=lambda aid: b"\x89PNG\r\n\x1a\n"):
                rc = rq.main(["call", "render_chart", "--args", '{"activity_id": "r1"}'])
        finally:
            rq.Path = real_cls
        p = pathlib.Path(td) / "charts" / "activity_r1.png"
        check("CLI render_chart 落盘返回 0", rc == 0 and p.is_file(), (rc, str(p)))

    with patched(rq, t_export_activity=lambda **kw: {"ok": True}):
        check("CLI export_activity 在 tools_map",
              rq.main(["call", "export_activity", "--args", '{"activity_id": "r1"}']) == 0)
    with patched(rq, load_cookie=lambda: "RQWEBSESSID=x", _cookie_valid=lambda c: True):
        check("CLI login 在 tools_map", rq.main(["call", "login"]) == 0)


def test_review_regressions():
    print("代码审查修复回归（并发/缓存/运动字段/上限/时区/重试）")
    import os
    import threading
    import time
    from unittest import mock

    try:
        rq.t_list_activities(limit=201)
        msg = ""
    except rq.RQError as e:
        msg = str(e)
    check("列表 limit 超过 200 明确报错", "不能超过 200" in msg, msg)

    rows = [
        {"id": 1, "sport_id": "2", "training_at": "2026-12-01 08:00:00",
         "title": "游泳", "distance": 1000, "avg_speed": 2.0, "avg_cadence": 0,
         "runlevel": 0, "avg_hr": 0},
        {"id": 2, "sport_id": "3", "training_at": "2026-12-02 08:00:00",
         "title": "骑行", "distance": 20000, "avg_speed": 20.0, "avg_cadence": 80,
         "runlevel": 0, "avg_hr": 130},
    ]
    api = fake_api({"User/Record/get_list": {"total": 2, "list": rows}})
    with patched(rq, api=api):
        d = rq.t_list_activities(limit=10)
    swim, ride = d["记录"]
    check("游泳配速换算为每 100 米且无跑步字段",
          swim["配速"] == "3'00\"" and swim["配速单位"] == "分/100米"
          and not {"跑力", "步频", "平均心率"} & swim.keys(), swim)
    check("骑行用踏频且不输出 0 跑力",
          ride["踏频"] == 80 and "步频" not in ride and "跑力" not in ride, ride)

    payload = {
        "summary": {"id": 1, "sport_id": "2", "training_at": "2026-12-01 08:00:00",
                    "total_time": 1800},
        "motion": {"distance": 1000, "avg_speed": 2.0, "avg_cadence": 0, "runlevel": 0},
        "lap_sum": {"avg_step_length": 1750},
        "hr_zone": [{"label": "强度1区", "value": 0}],
        "swim_length_sum": {"avg_stroke_length": 1.75},
        "trkpt": [{"sec": i, "speed": 12} for i in range(10)],
    }
    with patched(rq, api=fake_api({"User/Record/get_record_info": payload})):
        d = rq.t_get_activity("1")
    check("游泳详情不重复划水距离为步幅，空技术/全零心率区省略",
          "步幅_米" not in d and "跑力" not in d and "技术" not in d
          and "心率区间" not in d and d["游泳"]["平均划水距离_米"] == 1.75, d)
    with patched(rq, api=fake_api({"User/Record/get_record_info": payload}), MAX_STREAM_POINTS=5):
        try:
            rq.t_get_activity("1", include_streams=True, resolution_sec=1)
            msg = ""
        except rq.RQError as e:
            msg = str(e)
    check("时序点超上限时报错并建议采样间隔",
          "超过单次上限 5" in msg and "resolution_sec" in msg, msg)

    check("历史月使用长缓存、当前月保持短缓存",
          rq._cache_ttl("User/Mydata/record_data_period_total",
                        {"ttype": 2, "date": "2020-01"}) == rq.HISTORICAL_PERIOD_TTL
          and rq._cache_ttl("User/Mydata/record_data_period_total",
                            {"ttype": 2, "date": dt.date.today().strftime("%Y-%m")}) == 30.0)
    check("历史年和历史周也识别为长缓存",
          rq._cache_ttl("User/Mydata/record_data_period_total",
                        {"ttype": 1, "date": "2020-01-01"}) == rq.HISTORICAL_PERIOD_TTL
          and rq._cache_ttl("User/Mydata/record_data_period_total",
                            {"ttype": 3, "date": "2020-01-06"}) == rq.HISTORICAL_PERIOD_TTL)

    calls = []

    class Resp:
        def read(self):
            return b'{"ok": true}'

        def geturl(self):
            return "https://rq.run/"

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def flaky(req, timeout=30):
        calls.append(1)
        if len(calls) == 1:
            raise urllib.error.URLError("瞬断")
        return Resp()

    with patched(urllib.request, urlopen=flaky), mock.patch.object(rq.time, "sleep", lambda _: None):
        raw, _ = rq._read_url(urllib.request.Request("https://rq.run/"))
    check("网络瞬断第二次成功且只调用两次", raw == b'{"ok": true}' and len(calls) == 2, len(calls))

    old_tz = os.environ.get("TZ")
    try:
        os.environ["TZ"] = "UTC"
        time.tzset()
        a = rq._start_epoch({"training_at": "2026-12-20 08:00:00"})
        os.environ["TZ"] = "Asia/Shanghai"
        time.tzset()
        b = rq._start_epoch({"training_at": "2026-12-20 08:00:00"})
    finally:
        if old_tz is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = old_tz
        time.tzset()
    check("导出时间不受宿主机时区影响", a == b and a is not None, (a, b))

    active = {"now": 0, "max": 0}
    lock = threading.Lock()

    def work(x):
        with lock:
            active["now"] += 1
            active["max"] = max(active["max"], active["now"])
        time.sleep(0.03)
        with lock:
            active["now"] -= 1
        return x * 2

    got = rq._parallel_map(work, [1, 2, 3, 4], workers=4)
    check("独立请求并发且保持结果顺序", got == [2, 4, 6, 8] and active["max"] > 1,
          (got, active["max"]))


def main():
    test_sport_id()
    test_calendar_days()
    test_weekly_series()
    test_format_helpers()
    test_codex_merge()
    test_chart_pagination_boundary()
    test_month_total_fallback()
    test_period_all_branch()
    test_series_seconds()
    test_incomplete_note()
    test_compare_helpers()
    test_period_window()
    test_best_segments_and_brief()
    test_period_summary()
    test_stream_metrics()
    test_compare_periods_fake()
    test_compare_activities_fake()
    test_append_dsh_patch()
    test_cookie_lifecycle()
    test_http_client()
    test_cookie_valid()
    test_profile_fake()
    test_list_activities_fake()
    test_activity_fake()
    test_period_stats_fake()
    test_training_status_fake()
    test_runlevel_fake()
    test_intensity_fake()
    test_calendar_fake()
    test_pb_progress_fake()
    test_chart_activity_fake()
    test_chart_volume_errors()
    test_misc_helpers()
    test_guard()
    test_server_tools()
    test_login_helpers()
    test_cdp_client()
    test_do_login_flow()
    test_login_manual()
    test_main_cli()
    test_chrome_path()
    test_version_and_update()
    test_cache()
    test_export_activity()
    test_runlevel_analysis_and_route()
    test_list_validation_and_binary_search()
    test_sport_aliases()
    test_guard_and_calendar_errors()
    test_login_tool_options()
    test_cache_hygiene()
    test_cli_extra_tools()
    test_review_regressions()
    print()
    if FAILS:
        print(f"❌ {len(FAILS)} 项失败: {FAILS}")
        return 1
    print("✅ 全部通过")
    return 0


def test_suite():
    """pytest 入口：整套 check() 跑一遍，有任何失败就断言失败。"""
    assert main() == 0


if __name__ == "__main__":
    sys.exit(main())
