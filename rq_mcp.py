#!/usr/bin/env python3
"""RQrun MCP Server —— 让 AI 直接读取你的 RQrun 训练数据。

用法:
    python3 rq_mcp.py login      # 弹出浏览器窗口，登录一次（30 天免登）
    python3 rq_mcp.py status     # 查看登录状态 / 账号概览
    python3 rq_mcp.py logout     # 退出并清除本地凭据
    python3 rq_mcp.py update     # 拉取最新代码并同步依赖（git 克隆安装）
    python3 rq_mcp.py version    # 查看版本
    python3 rq_mcp.py call <tool> [--args '{"k":"v"}']
    python3 rq_mcp.py            # 以 MCP stdio server 模式运行（默认）

设计要点:
  * 全站只有一个网关 /dc/api?_=模块/控制器/动作，认证仅靠 Cookie RQWEBSESSID
  * 该 Cookie 非 HttpOnly，因此登录窗口里可直接用 document.cookie 读取
  * 站点有 disable-devtool.js 反调试，登录时通过 CDP 阻断该脚本，且全程不开 DevTools
  * 只封装只读接口；发短信验证码、删除记录等写操作一律不暴露
"""

from __future__ import annotations

import contextlib
import json
import ntpath
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path
from typing import Annotated, Any, NamedTuple

from pydantic import Field

BASE = "https://rq.run"
API = BASE + "/dc/api"
HOME = Path(os.environ.get("RQ_MCP_HOME", Path.home() / ".rq-mcp"))
SESSION = HOME / "session.json"
PROFILE = HOME / "chrome-profile"
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

SPORT = {"1": "跑步", "2": "游泳", "3": "骑行", "5": "力量", "9": "徒步", "99": "其它"}
SPORT_ID = {"run": "1", "swim": "2", "ride": "3", "strength": "5", "hike": "9",
            "running": "1", "swimming": "2", "cycling": "3", "biking": "3", "hiking": "9"}
# 低于这个速度（km/h）视为停顿/无效点，配速与流数据统计都跳过
MIN_SPEED_KMH = 0.3


# --------------------------------------------------------------------------
# 异常
# --------------------------------------------------------------------------
class AuthRequiredError(RuntimeError):
    def __init__(self, msg="尚未登录或登录已过期"):
        script = Path(__file__).resolve()
        super().__init__(f"{msg}。请调用 login 工具登录，或在终端运行: python3 {script} login")


class RQError(RuntimeError):
    pass


# --------------------------------------------------------------------------
# 凭据
# --------------------------------------------------------------------------
def load_cookie() -> str | None:
    try:
        d = json.loads(SESSION.read_text())
        ck = d.get("cookie") or ""
        return ck if "RQWEBSESSID=" in ck else None
    except Exception:
        return None


def save_cookie(cookie: str) -> None:
    clear_cache()
    HOME.mkdir(parents=True, exist_ok=True)
    exp = (datetime.now() + timedelta(days=30)).strftime("%Y-%m-%d")
    payload = json.dumps({
        "cookie": cookie,
        "saved_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "approx_expires": exp,
    }, ensure_ascii=False, indent=1)
    # 先以 0600 写临时文件再原子替换，避免凭据短暂以默认权限暴露或写坏原文件
    tmp = SESSION.with_name(f".{SESSION.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(payload)
        os.chmod(tmp, 0o600)
        tmp.replace(SESSION)
    finally:
        with contextlib.suppress(FileNotFoundError):
            tmp.unlink()


def clear_cookie() -> None:
    clear_cache()
    for p in (SESSION,):
        with contextlib.suppress(FileNotFoundError):
            p.unlink()


# --------------------------------------------------------------------------
# HTTP 客户端
# --------------------------------------------------------------------------
# 进程内 TTL 缓存：同一次对话里反复问「我今年跑了多少」不必重复打接口。
# RQ_MCP_CACHE_TTL=0 关闭；缓存只活在本进程内存里，退出即失效。
CACHE_TTL = 300.0
CACHE_MAX_ENTRIES = 100
HISTORICAL_PERIOD_TTL = 6 * 3600.0  # 已结束的自然周/月/年基本不可变，避免 PB/周期对比反复慢查
MAX_LIST_LIMIT = 200                 # 防止一次把过多记录塞进模型上下文
MAX_STREAM_POINTS = 2000             # 时序数据超过该点数时报错并给出建议采样间隔
RQ_LOCAL_TZ = timezone(timedelta(hours=8))  # RQ training_at 是东八区本地时间，与宿主机时区无关
# 时效性强的接口（今日条件/训练趋势/最新记录列表）默认缓存最多 30 秒，避免常驻进程间数据滞后
SHORT_TTL_ACTIONS = frozenset({
    "User/Analytics/module_condition", "User/Analytics/module_training_trend",
    "User/Record/get_list", "User/Calendar/calendar_summary",
    "User/Mydata/record_data_period_total",
})
_CACHE: dict[str, tuple[float, object]] = {}
_CACHE_MISS = object()
_CACHE_LOCK = threading.RLock()
_SESSION_STAMP: object = None


def _session_stamp():
    try:
        st = SESSION.stat()
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def _check_session_epoch() -> None:
    """凭据文件变化（如另一个进程登录/退出）时清空本进程缓存。"""
    global _SESSION_STAMP
    mark = _session_stamp()
    with _CACHE_LOCK:
        if mark != _SESSION_STAMP:
            _CACHE.clear()
            _SESSION_STAMP = mark


def _is_historical_period(params: dict) -> bool:
    """record_data_period_total 查询的是否为已经结束的自然周/月/年。"""
    raw = str(params.get("date") or "")
    try:
        ttype = int(params.get("ttype") or 0)
        today = date.today()
        if ttype == 1 and raw[:4].isdigit():
            return int(raw[:4]) < today.year
        if ttype == 2 and re.match(r"^\d{4}-\d{2}", raw):
            y, m = int(raw[:4]), int(raw[5:7])
            return (y, m) < (today.year, today.month)
        if ttype == 3:
            d = datetime.strptime(raw[:10], "%Y-%m-%d").date()
            week = d - timedelta(days=d.weekday())
            current = today - timedelta(days=today.weekday())
            return week < current
    except (TypeError, ValueError):
        pass
    return False


def _cache_ttl(action: str | None = None, params: dict | None = None) -> float:
    raw = os.environ.get("RQ_MCP_CACHE_TTL")
    if raw is None:
        ttl = CACHE_TTL
        if action == "User/Mydata/record_data_period_total" and _is_historical_period(params or {}):
            return HISTORICAL_PERIOD_TTL
        if action in SHORT_TTL_ACTIONS:
            return min(ttl, 30.0)
        return ttl
    try:
        return max(0.0, float(raw))
    except ValueError:
        return CACHE_TTL


def clear_cache() -> None:
    with _CACHE_LOCK:
        _CACHE.clear()


def _prune_cache(now: float) -> None:
    with _CACHE_LOCK:
        for k, (exp, _) in list(_CACHE.items()):
            if exp <= now:
                _CACHE.pop(k, None)
        while len(_CACHE) >= CACHE_MAX_ENTRIES:
            oldest = min(_CACHE, key=lambda k: _CACHE[k][0])
            _CACHE.pop(oldest, None)


def _read_url(req: urllib.request.Request, timeout: int = 30) -> tuple[bytes, str]:
    """读取 HTTP 响应；网络层瞬断只重试一次，HTTP 错误不盲目重试。"""
    for attempt in range(2):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read(), r.geturl()
        except urllib.error.HTTPError as e:
            raise RQError(f"网络请求失败: {e}") from e
        except (urllib.error.URLError, TimeoutError) as e:
            if attempt == 0:
                time.sleep(0.4)
                continue
            raise RQError(f"网络请求失败: {e}") from e
    raise RQError("网络请求失败")


def api(action: str, **params):
    """调用 RQrun 网关。action 形如 'User/Record/get_list'。refresh=True 跳过读缓存。"""
    refresh = bool(params.pop("refresh", False))
    _check_session_epoch()
    ck = load_cookie()
    if not ck:
        raise AuthRequiredError()
    q = {"_": action}
    for k, v in params.items():
        if v is None or v == "":
            continue
        q[k] = v
    ttl = _cache_ttl(action, q)
    key = action + "|" + json.dumps(q, sort_keys=True, default=str)
    if ttl > 0 and not refresh:
        now = time.time()
        with _CACHE_LOCK:
            hit = _CACHE.get(key)
            if hit is not None and now < hit[0]:
                return hit[1]
            if hit is not None:
                _CACHE.pop(key, None)
    url = API + "?" + urllib.parse.urlencode(q, doseq=True)
    req = urllib.request.Request(url, headers={
        "Cookie": ck, "User-Agent": UA,
        "X-Requested-With": "XMLHttpRequest", "Accept": "application/json",
    })
    raw, _ = _read_url(req)
    body = json.loads(raw.decode("utf-8", "replace"))
    st = body.get("status")
    if st in (401, 403):
        raise AuthRequiredError("登录已过期")
    if st != 0:
        raise RQError(body.get("error") or f"接口返回 status={st}")
    data = body.get("data")
    if ttl > 0:
        with _CACHE_LOCK:
            _prune_cache(time.time())
            _CACHE[key] = (time.time() + ttl, data)
    return data


def api_html(path: str) -> str:
    """抓取服务端渲染的页面（RQ币余额等只在 HTML 里）。"""
    ck = load_cookie()
    if not ck:
        raise AuthRequiredError()
    req = urllib.request.Request(BASE + path, headers={"Cookie": ck, "User-Agent": UA})
    raw, final_url = _read_url(req)
    html = raw.decode("utf-8", "replace")
    if "login.html" in final_url or "登录/注册" in html[:4000]:
        raise AuthRequiredError("登录已过期")
    return html


# --------------------------------------------------------------------------
# 数据整形
# --------------------------------------------------------------------------
def pace_str(speed_kmh) -> str | None:
    """km/h -> 分'秒\"（配速）。实测 RQrun 的 speed 字段单位是 km/h。"""
    try:
        s = float(speed_kmh)
    except (TypeError, ValueError):
        return None
    if s <= MIN_SPEED_KMH:
        return None
    sec = int(round(3600 / s))
    return f"{sec // 60}'{sec % 60:02d}\""


def hms(seconds) -> str | None:
    try:
        t = int(float(seconds))
    except (TypeError, ValueError):
        return None
    h, m, s = t // 3600, t % 3600 // 60, t % 60
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def km(meters) -> float | None:
    try:
        return round(float(meters) / 1000, 2)
    except (TypeError, ValueError):
        return None


def num(v, nd=1):
    try:
        f = float(v)
        return int(f) if f == int(f) else round(f, nd)
    except (TypeError, ValueError):
        return None



_SPORT_CANON = ("run", "swim", "ride", "strength", "hike")


def _sport_id(sport, default: str = "1") -> str:
    """把 run/swim/ride/strength/hike、或数字 sport_id 统一成接口需要的字符串。

    非法值直接报错，避免"查骑行却返回跑步"这类静默错误。
    "all"/"*" 返回空串，表示不过滤（仅 list_activities 支持）。
    """
    if sport is None or str(sport).strip() == "":
        return default
    s = str(sport).strip().lower()
    if s in ("all", "*"):
        return ""
    if s in SPORT_ID:
        return SPORT_ID[s]
    if s.isdigit() and s in SPORT:
        return s
    raise RQError(f"未知运动类型: {sport}（可用 {'/'.join(_SPORT_CANON)} 或 sport_id "
                  f"{'/'.join(sorted(SPORT, key=int))}）")


def _sport_pace(speed_kmh, sport_id) -> str | None:
    """跑步/骑行配速为每公里；游泳按惯例换算成每 100 米。"""
    if str(sport_id) == SPORT_ID["swim"]:
        try:
            return pace_str(float(speed_kmh) * 10)
        except (TypeError, ValueError):
            return None
    return pace_str(speed_kmh)


def _step_sport(sport_id) -> bool:
    """有步频/步幅/触地等跑步动态指标的运动（跑步、徒步）。"""
    return str(sport_id) in (SPORT_ID["run"], SPORT_ID["hike"])


def compact(obj):
    """去掉 None 字段，压缩体积。"""
    if isinstance(obj, dict):
        return {k: compact(v) for k, v in obj.items() if v is not None}
    if isinstance(obj, list):
        return [compact(v) for v in obj]
    return obj


def downsample(points: list, step: int) -> list:
    """按时间重采样：首点之后每满 step 秒取下一个可用点（不按数组下标跳点）。"""
    if step <= 1 or len(points) <= 2:
        return points
    out = []
    last = None
    for p in points:
        try:
            sec = float(p.get("sec"))
        except (TypeError, ValueError):
            continue
        if last is None or sec - last >= step:
            out.append(p)
            last = sec
    return out


# --------------------------------------------------------------------------
# 登录：拉起 Chrome + CDP
# --------------------------------------------------------------------------
def _chrome_candidates() -> list[str]:
    """按平台列出候选浏览器路径（Chrome 优先，其次 Edge / Chromium / Brave）。"""
    if sys.platform == "darwin":
        names = ["Google Chrome", "Microsoft Edge", "Chromium", "Brave Browser"]
        return [f"/Applications/{n}.app/Contents/MacOS/{n}" for n in names]
    if sys.platform.startswith("win") or os.name == "nt":
        roots = [os.environ.get("PROGRAMFILES", r"C:\Program Files"),
                 os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"),
                 os.environ.get("LOCALAPPDATA", "")]
        rels = [("Google", "Chrome", "Application", "chrome.exe"),
                ("Microsoft", "Edge", "Application", "msedge.exe"),
                ("Chromium", "Application", "chrome.exe"),
                ("BraveSoftware", "Brave-Browser", "Application", "brave.exe")]
        out: list[str] = []
        for root in roots:
            if root:
                out.extend(ntpath.join(root, *rel) for rel in rels)
        return out
    names = ["google-chrome", "google-chrome-stable", "chromium", "chromium-browser",
             "microsoft-edge", "microsoft-edge-stable", "brave-browser"]
    return [p for p in (shutil.which(n) for n in names) if p]


def _chrome_path() -> str:
    override = os.environ.get("RQ_CHROME_PATH", "").strip()
    if override:
        if os.path.exists(override):
            return override
        raise RQError(f"RQ_CHROME_PATH 指向的浏览器不存在: {override}")
    for path in _chrome_candidates():
        if os.path.exists(path):
            return path
    raise RQError(
        "未找到 Chrome / Edge / Chromium 等 Chromium 内核浏览器，请先安装其中一个；"
        "也可以设置环境变量 RQ_CHROME_PATH 指定路径，或运行 login --manual 手动粘贴 Cookie。")


def _read_devtools_port(profile: Path, timeout=25.0) -> tuple[int, str]:
    f = profile / "DevToolsActivePort"
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            lines = f.read_text().splitlines()
            if len(lines) >= 2:
                return int(lines[0]), lines[1].strip()
        except Exception:
            pass
        time.sleep(0.2)
    raise RQError("Chrome 调试端口未就绪（可能已有同名用户目录的 Chrome 在运行）")


class CDP:
    """极简 CDP 客户端：只用 websockets 同步客户端，够登录场景使用。"""

    def __init__(self, ws_url: str):
        from websockets.sync.client import connect
        self.ws = connect(ws_url, max_size=64 * 1024 * 1024, open_timeout=20)
        self._id = 0
        self.session_id = None
        self._target_id = None

    def send(self, method: str, params: dict | None = None, sid: str | None = None):
        self._id += 1
        mid = self._id
        msg = {"id": mid, "method": method, "params": params or {}}
        if sid or self.session_id:
            msg["sessionId"] = sid or self.session_id
        self.ws.send(json.dumps(msg))
        while True:
            raw = self.ws.recv(timeout=25)
            data = json.loads(raw)
            if data.get("id") == mid:
                if "error" in data:
                    raise RQError(f"CDP {method} 失败: {data['error']}")
                return data.get("result", {})

    def attach_first_page(self):
        targets = self.send("Target.getTargets")["targetInfos"]
        pages = [t for t in targets if t["type"] == "page"]
        if not pages:
            self._target_id = self.send("Target.createTarget", {"url": "about:blank"})["targetId"]
        else:
            self._target_id = pages[0]["targetId"]
        self.session_id = self.send("Target.attachToTarget",
                                    {"targetId": self._target_id, "flatten": True})["sessionId"]
        return self.session_id

    def eval(self, expr: str):
        r = self.send("Runtime.evaluate",
                      {"expression": expr, "returnByValue": True, "awaitPromise": True})
        return r.get("result", {}).get("value")

    def close(self):
        with contextlib.suppress(Exception):
            self.ws.close()


def _cookie_valid(cookie: str) -> bool:
    """校验 Cookie；明确的拒绝返回 False，网络失败抛错，避免误触发重新登录。"""
    req = urllib.request.Request(
        API + "?_=" + urllib.parse.quote("User/Analytics/is_opened"),
        headers={"Cookie": cookie, "User-Agent": UA})
    raw, _ = _read_url(req, timeout=15)
    try:
        return json.loads(raw.decode()).get("status") == 0
    except (ValueError, AttributeError) as e:
        raise RQError("登录状态校验返回了无法识别的响应") from e


def do_login_manual() -> int:
    """非 macOS 或自动登录失败时的兜底：手动粘贴 Cookie。"""
    print("请按下面步骤取一次 Cookie：")
    print("  1. 用浏览器登录 https://rq.run")
    print("  2. 登录完成后打开开发者工具 → Application(应用) → Cookies → https://rq.run")
    print("     （页面可能因反调试自动刷新，不影响已写入的 Cookie）")
    print("  3. 找到 RQWEBSESSID，复制它的值")
    print("")
    try:
        val = input("粘贴 RQWEBSESSID（直接回车取消）: ").strip()
    except (EOFError, KeyboardInterrupt):
        print("\n已取消")
        return 1
    if not val:
        print("已取消")
        return 1
    if val.lower().startswith("rqwebsessid="):
        val = val.split("=", 1)[1]
    val = val.strip().strip('"').strip("'")
    ck = f"RQWEBSESSID={val}"
    if _cookie_valid(ck):
        save_cookie(ck)
        print("✅ 登录成功，凭据已保存（约 30 天有效）")
        return 0
    print("❌ 这个 Cookie 校验没通过，可能复制不完整或已过期")
    return 2


def do_login(timeout_sec: int = 300, force: bool = False) -> int:
    """拉起独立 Chrome 窗口，等用户登录完成后自动保存 Cookie。"""
    chrome = _chrome_path()
    HOME.mkdir(parents=True, exist_ok=True)
    PROFILE.mkdir(parents=True, exist_ok=True)

    # 已有有效会话则直接返回
    old = load_cookie()
    if old and not force and _cookie_valid(old):
        print(f"✅ 已登录（本地凭据有效，约可用至 {json.loads(SESSION.read_text()).get('approx_expires')}）")
        print("   如需切换账号: python3 rq_mcp.py logout 后再 login")
        return 0

    with contextlib.suppress(FileNotFoundError):
        (PROFILE / "DevToolsActivePort").unlink()

    args = [
        chrome,
        f"--user-data-dir={PROFILE}",
        "--remote-debugging-port=0",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-blink-features=AutomationControlled",
        "--disable-features=Translate,MediaRouter",
        "--window-size=1020,780",
        "about:blank",
    ]
    proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    cdp = None
    try:
        port, path = _read_devtools_port(PROFILE)
        cdp = CDP(f"ws://127.0.0.1:{port}{path}")
        cdp.attach_first_page()

        # 关键：先阻断反调试脚本，再打开登录页
        cdp.send("Network.enable")
        cdp.send("Network.setBlockedURLs", {"urls": ["*disable-devtool*"]})
        cdp.send("Page.enable")
        cdp.send("Page.navigate", {"url": f"{BASE}/home/login/login"})

        print("🌐 已打开登录窗口，请在窗口里完成登录（账号密码 / 短信 / 微信扫码均可）")
        print("   登录成功后窗口会自动关闭，无需手动操作…")

        t0 = time.time()
        last = ""
        while time.time() - t0 < timeout_sec:
            if proc.poll() is not None:
                raise RQError("登录窗口被关闭了，请重新运行 login")
            try:
                raw = cdp.eval("document.cookie") or ""
            except Exception:
                raw = ""
            m = re.search(r"(?:^|;\s*)RQWEBSESSID=([^;]+)", raw)
            if m:
                cookie = f"RQWEBSESSID={m.group(1)}"
                try:
                    valid = _cookie_valid(cookie)
                except RQError as e:
                    valid = False
                    last = f"Cookie 校验网络失败，继续等待…（{e}）"
                if valid:
                    save_cookie(cookie)
                    print("✅ 登录成功，凭据已保存（仅存本机，权限 600，约 30 天有效）")
                    return 0
                if not last:
                    last = "已获取 Cookie 但校验未通过，继续等待…"
            time.sleep(0.5)
        raise RQError(f"等待登录超时（{timeout_sec} 秒）" + (f"：{last}" if last else ""))
    finally:
        if cdp:
            cdp.close()
        try:
            proc.terminate()
            proc.wait(timeout=5)
        except Exception:
            with contextlib.suppress(Exception):
                proc.kill()


# ==========================================================================
# 工具实现（只读）
# ==========================================================================
def _today() -> str:
    return date.today().isoformat()


def _range1(days: int) -> str:
    """最近 N 天（含今天）的日期区间。"""
    try:
        n = int(days)
    except (TypeError, ValueError):
        raise RQError("days 需要 >= 1 的整数") from None
    if n < 1:
        raise RQError("days 需要 >= 1 的整数")
    end = date.today()
    start = end - timedelta(days=n - 1)
    return f"{start.isoformat()} ~ {end.isoformat()}"


def _valid_ymd(s) -> bool:
    try:
        datetime.strptime(str(s), "%Y-%m-%d")
        return True
    except ValueError:
        return False


def _valid_ym(s) -> bool:
    s = str(s)
    return (len(s) == 7 and s[4] == "-" and s[:4].isdigit() and s[5:].isdigit()
            and 1 <= int(s[5:]) <= 12)


def _norm_hms(v):
    """把 'HH:MM:SS' / 'MM:SS' 统一成 hms() 风格（不带前导零）。"""
    if not isinstance(v, str) or ":" not in v:
        return v
    parts = v.split(":")
    try:
        nums = [int(p) for p in parts]
    except ValueError:
        return v
    if len(nums) == 3:
        secs = nums[0] * 3600 + nums[1] * 60 + nums[2]
    elif len(nums) == 2:
        secs = nums[0] * 60 + nums[1]
    else:
        return v
    return hms(secs)


def _calendar_probe_dates(first: date, last: date) -> list:
    """calendar_summary 一次只返回"包含指定日期的那一周"。

    从 first 所在周的周一开始，每 7 天探测一次，保证覆盖 last 所在周的整段。
    （此前从 first 本身开始累加，跨月时会漏掉月末那几天。）
    """
    cur = first - timedelta(days=first.weekday())
    out = []
    while cur <= last:
        out.append(cur)
        cur += timedelta(days=7)
    return out


def _weekly_series(rows, weeks: int, today: date | None = None) -> list:
    """把 [(date, km)] 聚合成最近 weeks 个自然周，**包含休息周**。

    返回按时间正序的列表，current 标记本周（可能是部分周）。
    """
    if int(weeks) < 1:
        raise RQError("weeks 必须 >= 1")
    weeks = int(weeks)
    today = today or date.today()
    curw = today - timedelta(days=today.weekday())
    keys = [curw - timedelta(weeks=i) for i in range(weeks - 1, -1, -1)]
    buckets: dict = {}
    for d, km in rows:
        buckets.setdefault(d - timedelta(days=d.weekday()), []).append(km)
    return [{
        "start": k,
        "km": round(sum(buckets.get(k, [])), 1),
        "n": len(buckets.get(k, [])),
        "current": k == curw,
    } for k in keys]


def t_get_profile() -> dict:
    hr = api("Api/Profile/get_user_hr_data", **{"data[sport_id]": 1})
    try:
        pb = api("Api/User/get_pb_contrast", sport_id=1)
    except RQError:
        pb = []
    coin = None
    try:
        html = api_html("/user/setting/account")
        m = re.search(r"RQ币余额</td>\s*<td>\s*(\d+)", html)
        coin = int(m.group(1)) if m else None
    except Exception:
        pass
    pbs = [{"项目": p.get("text"), "最新": p.get("new_grade"), "时间": p.get("new_at")}
           for p in (pb or []) if p.get("new_grade")]
    return compact({
        "最大心率": hr.get("run_max_hr"),
        "静息心率": hr.get("run_rest_hr"),
        "心率区间上限": {
            "1区下限": hr.get("e_min_hr"), "2区下限": hr.get("m_min_hr"),
            "3区下限": hr.get("t_min_hr"), "4区下限": hr.get("a_min_hr"),
            "5区下限": hr.get("i_min_hr"),
        },
        "RQ币余额": coin,
        "最好成绩": pbs,
    })


def t_list_activities(start_date: str | None = None, end_date: str | None = None,
                      sport: str | None = None, limit: int = 10, refresh: bool = False) -> dict:
    try:
        limit = int(limit)
    except (TypeError, ValueError):
        raise RQError("limit 需要 >= 1 的整数") from None
    if limit < 1:
        raise RQError("limit 需要 >= 1 的整数")
    if limit > MAX_LIST_LIMIT:
        raise RQError(f"limit 不能超过 {MAX_LIST_LIMIT}，请用日期范围缩小查询")
    if start_date is not None and not _valid_ymd(start_date):
        raise RQError("start_date 需要 YYYY-MM-DD 格式")
    if end_date is not None and not _valid_ymd(end_date):
        raise RQError("end_date 需要 YYYY-MM-DD 格式")
    if start_date and end_date and start_date > end_date:
        raise RQError("start_date 不能晚于 end_date")
    sid = _sport_id(sport, default="") or None

    def fetch_page(p: int) -> dict:
        return api("User/Record/get_list", page=p, limit=100,
                   period_type="all", refresh=refresh)

    first_page = fetch_page(1)
    rows: list[dict] = []
    page = 1
    truncated = False
    max_pages = 200          # 100 条/页 => 最多回看 2 万条

    def last_day(d: dict) -> str:
        lst = d.get("list") or []
        return (lst[-1].get("training_at") or "")[:10] if lst else ""

    # get_list 不支持服务端日期过滤：给了 end_date 且列表很长时，按页二分定位起点
    if (end_date and first_page.get("list") and first_page.get("total") is not None
            and last_day(first_page) and last_day(first_page) > end_date):
        try:
            total = int(first_page.get("total") or 0)
        except (TypeError, ValueError):
            total = 0
        last_page = min(max(1, (total + 99) // 100), max_pages)
        lo, hi = 1, last_page
        while lo < hi:
            mid = (lo + hi) // 2
            dm = fetch_page(mid)
            ld = last_day(dm)
            if not ld or ld <= end_date:
                hi = mid
            else:
                lo = mid + 1
        page = lo

    consumed = (page - 1) * 100
    while len(rows) < limit:
        if page > max_pages:
            truncated = True
            break
        d = first_page if (page == 1 and consumed == 0) else fetch_page(page)
        lst = d.get("list") or []
        if not lst:
            break
        consumed += len(lst)
        stop = False
        for r in lst:
            day = (r.get("training_at") or "")[:10]
            if end_date and day > end_date:
                continue
            if start_date and day < start_date:
                stop = True
                continue
            if sid and str(r.get("sport_id")) != sid:
                continue
            sport_id = str(r.get("sport_id") or "")
            pace = _sport_pace(r.get("avg_speed"), sport_id)
            row = {
                "id": str(r["id"]) if r.get("id") is not None else None,
                "日期": day,
                "标题": r.get("title") or r.get("name"),
                "运动": SPORT.get(sport_id, r.get("sport_id")),
                "距离_km": km(r.get("distance")),
                "时长": hms(r.get("total_time")),
                "配速": pace,
                "配速单位": "分/100米" if sport_id == SPORT_ID["swim"] and pace else None,
                "平均心率": num(_pos_float(r.get("avg_hr")), 0),
                "负荷": num(r.get("total_point"), 1),
                "跑力": (num(_pos_float(r.get("runlevel")), 1)
                         if sport_id == SPORT_ID["run"] else None),
                "步频": (num(_pos_float(r.get("avg_cadence")), 0)
                         if _step_sport(sport_id) else None),
                "踏频": (num(_pos_float(r.get("avg_cadence")), 0)
                         if sport_id == SPORT_ID["ride"] else None),
            }
            rows.append(row)
            if len(rows) >= limit:
                break
        tot = d.get("total")
        if stop or len(lst) < 100:
            break
        if isinstance(tot, int) and consumed >= tot:
            break
        page += 1
    out = {"数量": len(rows), "记录": rows}
    if truncated:
        out["不完整"] = True
        out["提示"] = "结果超出单次可回看的历史深度（最多 200 页 / 2 万条），结果可能不完整"
    return compact(out)


def _record_brief(r: dict) -> dict:
    """一条记录的身份信息，详情里的前后记录与两次对比共用。"""
    rid = r.get("id")
    return {"id": str(rid) if rid is not None else None, "标题": r.get("name"),
            "日期": (r.get("training_at") or "")[:16]}


def _pos_float(v) -> float | None:
    """转正浮点；0/负数/缺失视为没有值（RQ 接口用 0 表示未测到）。"""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f > 0 else None


def _lap_avg(laps: list, key: str) -> float | None:
    """按分段用时加权平均分段字段（lap_sum 里触地均值等字段常为 0）。"""
    vals = []
    for lp in laps or []:
        v = _pos_float(lp.get(key))
        if v is None:
            continue
        vals.append((v, _pos_float(lp.get("total_timer_time")) or 1.0))
    if not vals:
        return None
    total_w = sum(w for _, w in vals)
    return sum(v * w for v, w in vals) / total_w


def _motion_fields(d: dict) -> dict:
    """单次记录里 summary/motion/lap_sum 的原始字段，统一取一次供多处复用。

    真实接口字段位置/单位：步幅真值在 lap_sum.avg_step_length（毫米，motion 里常为 0）；
    垂直振幅 lap_sum.avg_vertical_oscillation 是毫米；触地均值 lap_sum.avg_stance_time
    常为 0，需从 lap[].avg_stance_time（毫秒）加权取。
    """
    sm, mo, ls = d.get("summary") or {}, d.get("motion") or {}, d.get("lap_sum") or {}
    laps = d.get("lap") or []
    sport_id = str(sm.get("sport_id") or "")
    step_m = vo_mm = stance = None
    if _step_sport(sport_id):
        step_mm = _pos_float(ls.get("avg_step_length")) or _pos_float(mo.get("avg_step_length"))
        step_m = step_mm / 1000 if step_mm else None
        if step_m is None:
            speed, cadence = _pos_float(mo.get("avg_speed")), _pos_float(mo.get("avg_cadence"))
            if speed and cadence:                  # 速度 m/s ÷ (步频/60) 反推
                step_m = speed / 3.6 / (cadence / 60)
        vo_mm = _pos_float(ls.get("avg_vertical_oscillation"))
        stance = _pos_float(ls.get("avg_stance_time")) or _lap_avg(laps, "avg_stance_time")
    rid = sm.get("id")
    return {
        "id": str(rid) if rid is not None else None, "标题": sm.get("name"),
        "日期": (sm.get("training_at") or "")[:10],
        "sport_id": sport_id,
        "用时_秒": sm.get("total_time"), "气温": sm.get("start_temp_c"),
        "湿度": sm.get("start_humidity"),
        "距离": mo.get("distance"), "平均速度": mo.get("avg_speed"),
        "最快速度": mo.get("max_speed"), "平均心率": mo.get("avg_hr"),
        "最大心率": mo.get("max_hr"), "步频": mo.get("avg_cadence"),
        "步幅": step_m, "功率": mo.get("avg_power"),
        "爬升": _pos_float(mo.get("total_ascent")),
        "下降": _pos_float(mo.get("total_descent")), "卡路里": mo.get("calorie"),
        "负荷": mo.get("total_point"), "跑力": mo.get("runlevel"),
        "跑力变化": mo.get("runlevel_diff"), "跑步效率": mo.get("running_efficiency"),
        "触地": stance, "垂直振幅": vo_mm / 10 if vo_mm else None,
    }


def _best_segments(items: list) -> list:
    """best_time 列表 → 可读的各距离最佳段。"""
    return [{"项目": b.get("label"), "用时": hms(b.get("sec"))}
            for b in (items or []) if b.get("sec")]


def t_get_activity(activity_id: str, include_streams: bool = False,
                   resolution_sec: int = 30) -> dict:
    d = api("User/Record/get_record_info", record_id=activity_id,
            coordinate_id=3, student_user_id=0, group_id=0)
    sm = d.get("summary") or {}
    f = _motion_fields(d)
    sport_id = f["sport_id"]
    pace = _sport_pace(f["平均速度"], sport_id)
    out = {
        "id": f["id"],
        "标题": f["标题"],
        "日期": f["日期"],
        "运动": SPORT.get(f["sport_id"], f["sport_id"]),
        "距离_km": km(f["距离"]),
        "时长": hms(f["用时_秒"]),
        "平均配速": pace,
        "最快配速": _sport_pace(f["最快速度"], sport_id),
        "配速单位": "分/100米" if sport_id == SPORT_ID["swim"] and pace else None,
        "平均心率": num(_pos_float(f["平均心率"]), 0),
        "最大心率": num(_pos_float(f["最大心率"]), 0),
        "步频": num(_pos_float(f["步频"]), 0) if _step_sport(sport_id) else None,
        "踏频": (num(_pos_float(f["步频"]), 0)
                 if sport_id == SPORT_ID["ride"] else None),
        "步幅_米": num(f["步幅"], 2) if _step_sport(sport_id) else None,
        "功率": num(_pos_float(f["功率"]), 0),
        "爬升_米": num(f["爬升"], 0),
        "下降_米": num(f["下降"], 0),
        "卡路里": num(f["卡路里"], 0),
        "训练负荷": num(f["负荷"], 1),
        "跑力": (num(_pos_float(f["跑力"]), 1)
                 if sport_id == SPORT_ID["run"] else None),
        "跑力变化": (num(f["跑力变化"], 1)
                     if sport_id == SPORT_ID["run"] else None),
        "有GPS轨迹": (d.get("map") or {}).get("start_position_lat") not in (None, 360),
    }
    laps = []
    for i, lp in enumerate(d.get("lap") or [], 1):
        row = {
            "第": i, "距离_km": km(lp.get("total_distance")),
            "用时": hms(lp.get("total_timer_time")),
            "配速": _sport_pace(lp.get("avg_speed"), sport_id),
            "心率": num(_pos_float(lp.get("avg_hr")), 0),
            "最大心率": num(_pos_float(lp.get("max_hr")), 0),
            "步频": (num(_pos_float(lp.get("avg_cadence")), 0)
                     if _step_sport(sport_id) else None),
            "踏频": (num(_pos_float(lp.get("avg_cadence")), 0)
                     if sport_id == SPORT_ID["ride"] else None),
            "功率": num(_pos_float(lp.get("avg_power")), 0),
            "触地_ms": (num(_pos_float(lp.get("avg_stance_time")), 0)
                        if _step_sport(sport_id) else None),
        }
        laps.append(row)
    zones = []
    for z in d.get("hr_zone") or []:
        sec = num(z.get("value"), 0) or 0
        zones.append({"区": z.get("label"), "区间": z.get("hr_zone_content"),
                      "秒": sec, "时长": hms(sec)})
    if zones and sm.get("total_time"):
        tot = float(sm["total_time"]) or 1
        for z in zones:
            z["占比"] = f"{round(z['秒'] / tot * 100)}%"
    out["分段"] = laps
    if not laps:
        out["分段说明"] = "源记录无分段数据（lap 为空）"
    elif laps:
        out["分段用时说明"] = "分段用时为计时时间（不含停顿），总时长为记录总时间"
    if any(z["秒"] > 0 for z in zones):
        out["心率区间"] = zones
        out["心率区间说明"] = ("RQ 强度分区（边界与 Garmin Z1~Z5 不同）；"
                          "占比按逐秒时间统计，最大心率为瞬时峰值")
    sls = d.get("swim_length_sum") or {}
    prev, nxt = d.get("previous") or {}, d.get("next") or {}
    temp, hum = num(f["气温"], 0), num(f["湿度"], 0)
    tech = compact({
        "跑步效率": num(f["跑步效率"], 2) if _step_sport(sport_id) else None,
        "触地_ms": num(f["触地"], 0) if _step_sport(sport_id) else None,
        "垂直振幅_厘米": num(f["垂直振幅"], 1) if _step_sport(sport_id) else None,
        # RQ 用 -999 表示没测到
        "气温_C": temp if isinstance(temp, (int, float)) and -50 <= temp <= 60 else None,
        "湿度_%": hum if isinstance(hum, (int, float)) and 0 <= hum <= 100 else None,
    })
    if tech:
        out["技术"] = tech
    if f["爬升"] is None and f["下降"]:
        out["爬升_说明"] = "接口 total_ascent=0 但 total_descent>0，源数据异常，爬升已省略"
    out["停顿"] = _pause_stats(d.get("trkpt") or [])
    out["本次最佳段"] = _best_segments(d.get("best_time") or [])
    out["前后记录"] = {
        "上次": _record_brief(prev) if prev else None,
        "下次": _record_brief(nxt) if nxt else None,
    }
    if f["sport_id"] == SPORT_ID["swim"] or d.get("swim_length"):
        out["游泳"] = {
            "泳姿代码": sls.get("swim_stroke"),
            "SWOLF": num(sls.get("avg_swolf"), 1),
            "平均划频": num(sls.get("avg_stroke_rate"), 1),
            "平均划水距离_米": num(sls.get("avg_stroke_length"), 2),
            "趟数": len(d.get("swim_length") or []),
        }
    if include_streams:
        try:
            step = int(resolution_sec)
        except (TypeError, ValueError):
            raise RQError("resolution_sec 需要 >= 1 的整数") from None
        if step < 1:
            raise RQError("resolution_sec 需要 >= 1 的整数")
        pts = downsample(d.get("trkpt") or [], step)
        if len(pts) > MAX_STREAM_POINTS:
            secs = [float(p["sec"]) for p in pts if p.get("sec") is not None]
            span = max(secs) - min(secs) if secs else len(pts)
            suggested = max(step + 1, int(span / (MAX_STREAM_POINTS - 1)) + 1)
            raise RQError(
                f"时序数据有 {len(pts)} 点，超过单次上限 {MAX_STREAM_POINTS}；"
                f"请把 resolution_sec 调到 >= {suggested}，或用 export_activity 导出轨迹")
        def last(k):
            return [p.get(k) for p in pts]
        out["时序数据"] = {
            "采样间隔_秒": step,
            "说明": "按约 N 秒时间间隔重采样；"
                    "t=相对秒; pace=该点配速; hr=心率; cadence=步频; dist_km=累计公里",
            "t": [p.get("sec") for p in pts],
            "pace": [pace_str(p.get("speed")) for p in pts],
            "hr": last("heart_rate"),
            "cadence": last("cadence"),
            "power": last("power"),
            "dist_km": [km(p.get("distance")) for p in pts],
        }
    return compact(out)


def _series_total_seconds(items) -> float:
    """周期明细里逐条的 total_time 是秒，求和比接口顶层的小时字段精确。"""
    return sum(float(i.get("total_time") or 0) for i in (items or []))


def t_get_period_stats(period: str = "month", date_str: str | None = None,
                       sport: str | None = "run") -> dict:
    period = (period or "month").strip().lower()
    if sport is None or str(sport).strip().lower() in ("", "all", "*"):
        raise RQError("周期统计不支持全部运动汇总，请显式指定 sport（run/swim/ride/strength/hike）")
    sid = _sport_id(sport, "1")
    if period in ("all", "alltime", "total"):
        if sid != "1":
            raise RQError("生涯汇总接口仅统计跑步，不支持按运动类型过滤")
        d = api("User/Mydata/record_data_all_total", student_user_id=0, group_id=0)
        return compact({
            "范围": "生涯",
            "距离_km": num(d.get("total_distance"), 1),
            "时长": hms((float(d.get("total_time") or 0)) * 3600),
            "次数": d.get("total_count"),
            "负荷": num(d.get("total_point"), 1),
            "平均配速": d.get("pace"),
            "平均心率": num(d.get("avg_hr"), 0),
            "当前跑力": num(d.get("last_runlevel"), 1),
            "跑者等级": d.get("user_rq_level"),
            "加入天数": d.get("join_days"),
            "全马次数": d.get("total_marathon_count"),
            "分年": [{"年": p.get("period"), "距离_km": num(p.get("total_distance"), 1),
                      "配速": p.get("pace"), "负荷": num(p.get("total_point"), 1),
                      "跑力": num(p.get("last_runlevel"), 1)}
                     for p in (d.get("period_list") or [])],
        })
    today = date.today()
    if period == "year":
        raw = str(date_str or today.year).strip()
        if raw.isdigit() and len(raw) == 4:
            ds = f"{raw}-01-01"
        elif _valid_ymd(raw):
            ds = raw
        else:
            raise RQError("period='year' 的 date_str 需要 YYYY（如 '2025'）或 YYYY-MM-DD")
        ttype = 1
    elif period == "month":
        ds = str(date_str or today.strftime("%Y-%m")).strip()
        if not (_valid_ym(ds) or _valid_ymd(ds)):
            raise RQError("period='month' 的 date_str 需要 YYYY-MM（如 '2026-12'）")
        ttype = 2
    elif period == "week":
        ds = str(date_str or today.isoformat()).strip()
        if not _valid_ymd(ds):
            raise RQError("period='week' 的 date_str 需要 YYYY-MM-DD")
        ttype = 3
    elif period == "custom":
        raise RQError("period='custom' 暂不可用（RQ 接口不支持自定义日期区间），"
                      "请用 period=month/year/week 分次查询")
    else:
        raise RQError(f"未知 period: {period}（可用 year/month/week/all）")
    d = api("User/Mydata/record_data_period_total", date=ds, ttype=ttype,
            sport_id=sid, ver=1, student_user_id=0, group_id=0)
    start = str(d.get("start_date") or "")
    if start[:4].isdigit() and int(start[:4]) < 2000:
        raise RQError(f"接口返回了异常区间 {start} ~ {d.get('end_date')}，请检查 date_str 格式")
    # 注意：明细里 total_distance 已是 km，total_time 是秒（与顶层 km/小时 不同）
    items = d.get("period_list") or []
    exact_secs = _series_total_seconds(items)

    series = [{"期": p.get("day_str") or p.get("period"),
               "距离_km": num(p.get("total_distance"), 2),
               "时长": hms(p.get("total_time")),
               "负荷": num(p.get("total_point"), 1),
               "次数": p.get("count")}
              for p in items]
    series = [s for s in series if (s.get("距离_km") or 0) > 0]
    return compact({
        "范围": d.get("time_section") or ds,
        "起止": f"{d.get('start_date')} ~ {d.get('end_date')}",
        "距离_km": num(d.get("total_distance"), 1),
        "时长": hms(exact_secs) if exact_secs else hms((float(d.get("total_time") or 0)) * 3600),
        "次数": d.get("total_count"),
        "负荷": num(d.get("total_point"), 1),
        "平均配速": d.get("pace"),
        "平均心率": num(d.get("avg_hr"), 0),
        "平均步频": num(d.get("avg_cadence"), 0),
        "爬升_米": num(d.get("total_elev_gain"), 0),
        "当前跑力": num(d.get("last_runlevel"), 1),
        "明细": series,
        "最好成绩": [{"项目": b.get("best_name"), "成绩": b.get("best_time"),
                      "日期": b.get("best_day")}
                     for b in (d.get("best_record") or []) if b.get("best_time") not in (None, "-")],
    })


def t_get_training_status(days: int = 30, refresh: bool = False) -> dict:
    r1 = _range1(days)
    trend = api("User/Analytics/module_training_trend", student_user_id=0, refresh=refresh,
                group_id=0, range1=r1) or []
    cond = api("User/Analytics/module_condition", refresh=refresh,
               date=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
               student_user_id=0, group_id=0)
    series = [{"日期": t.get("date"),
               "体能": num(t.get("fitness"), 2),
               "疲劳": num(t.get("fatigue"), 2),
               "状态": num(t.get("condition"), 2),
               "负荷": num(t.get("point"), 1)}
              for t in trend]
    return compact({
        "今日": {
            "体能": num(cond.get("fitness"), 2),
            "疲劳": num(cond.get("fatigue"), 2),
            "状态": num(cond.get("condition"), 2),
            "评估": cond.get("condition_title"),
            "说明": cond.get("condition_description"),
        },
        "本周": {"负荷": num(cond.get("week_total_point"), 1),
                 "距离_km": km(cond.get("week_total_distance"))},
        "恢复时间": {
            "完全休息_小时": round((cond.get("recovery_time_full") or 0) / 3600, 1),
            "减量50%_小时": round((cond.get("recovery_time_50") or 0) / 3600, 1),
            "减量20%_小时": round((cond.get("recovery_time_80") or 0) / 3600, 1),
        },
        "逐日": series,
        "说明": "RQ 体能/疲劳评分为自有量纲（非 TrainingPeaks 的 CTL/ATL）；"
                "状态=体能−疲劳，状态为负说明疲劳累积。"
                "「今日」来自实时条件接口，「逐日」来自趋势接口，同一天数值可能略有差异。",
    })


def t_get_runlevel() -> dict:
    cur = api("User/Analytics/module_current_runlevel", student_user_id=0, group_id=0)
    pred = api("User/Analytics/module_prediction", student_user_id=0, group_id=0)
    try:
        trend = api("User/Analytics/module_runlevel_trend", student_user_id=0,
                    group_id=0, range1=_range1(90)) or {}
    except RQError:
        trend = {}
    try:
        analysis = api("User/Analytics/module_runlevel_analysis", student_user_id=0,
                       group_id=0) or {}
    except RQError:
        analysis = {}
    rl = trend.get("rlArr") or []
    pts = [{"日期": datetime.fromtimestamp(int(p["ts"])).strftime("%Y-%m-%d"),
            "跑力": num(p.get("crl"), 1)} for p in reversed(rl) if p.get("crl")]
    raw = [i for i in (analysis.get("items") or []) if i.get("lv")]
    raw.sort(key=lambda i: int(i.get("index") or 0))
    distances = [{"距离": i.get("text"), "跑力": num(i.get("lv"), 1), "成绩": i.get("grade"),
                  "日期": i.get("at"),
                  "记录id": str(i["record_id"]) if i.get("record_id") is not None else None}
                 for i in raw]
    return compact({
        "当前跑力": num(cur.get("runlevel"), 1),
        "超越跑者": cur.get("overtake_rate"),
        "排名": f"{cur.get('rownum')} / {cur.get('self_user_count')}",
        "分组": cur.get("title"),
        "等级": cur.get("level"),
        "完赛预测": [{"项目": i.get("name"), "成绩": _norm_hms(i.get("score")),
                      "配速": i.get("pace")}
                     for i in (pred.get("items") or [])],
        "各距离跑力": distances,
        "近90天跑力": pts,
    })


def t_get_intensity(days: int = 30, sport: str = "run") -> dict:
    r1 = _range1(days)
    sid = _sport_id(sport, "1")
    secs = api("User/Analytics/module_intensity_secs", student_user_id=0, group_id=0,
               range1=r1, sport_id=sid)
    point = api("User/Analytics/module_intensity_point", student_user_id=0, group_id=0,
                range1=r1, sport_id=sid)
    p_items = point.get("items") or []
    key_label = {i.get("key"): i.get("name") for i in p_items
                 if i.get("key") and i.get("name")}

    def zone_name(i: dict):
        if key_label.get(i.get("key")):
            return key_label[i.get("key")]
        z = i.get("zone")
        return f"强度{z}区" if str(z).isdigit() else z

    def time_txt(i: dict, sec_key: str, txt_key: str):
        if i.get(sec_key) is not None:
            return hms(i.get(sec_key))
        return _norm_hms(i.get(txt_key))

    out: dict[str, object] = {
        "区间": r1,
        "按时间": [{"区": i.get("name"),
                    "配速口径": time_txt(i, "pace_sec", "pace_time"),
                    "心率口径": time_txt(i, "hr_sec", "hr_time")}
                   for i in (secs.get("items") or [])],
        "按负荷": [{"区": i.get("name"), "负荷": num(i.get("point"), 1),
                    "占比": f"{num(i.get('point_ratio'), 0)}%"}
                   for i in p_items],
    }
    tech: dict[str, list] = {}
    for key, label in (("cadence", "步频"), ("step_length", "步幅_米"), ("gc_time", "触地_ms")):
        try:
            r = api("User/Analytics/module_skill", student_user_id=0, group_id=0,
                    sport_id=sid, skill_type=key, range1=r1)
            rows = []
            for i in (r.get("items") or []):
                val = num(i.get("value"), 2)
                if not val:
                    continue
                rows.append({"区": zone_name(i), "值": val})
            if rows:
                tech[label] = rows
        except RQError:
            pass
    if tech:
        out["技术"] = tech
    return compact(out)


def t_get_calendar(month: str | None = None) -> dict:
    """按月返回每天的训练摘要。

    注意：calendar_summary 一次只返回「包含指定日期的那一周」7 天（type 不控制跨度），
    所以这里按周循环、拼出整月。
    """
    import calendar as _cal
    ym = str(month or date.today().strftime("%Y-%m")).strip()
    if not _valid_ym(ym):
        raise RQError(f"月份格式错误：{ym!r}，应为 'YYYY-MM'（月份 1~12，如 '2026-12'）")
    y, m = int(ym[:4]), int(ym[5:7])
    first = date(y, m, 1)
    last = date(y, m, _cal.monthrange(y, m)[1])
    days: dict[str, dict] = {}
    for probe in _calendar_probe_dates(first, last):
        d = api("User/Calendar/calendar_summary", type=1, date=probe.isoformat(),
                sport_id=0, student_user_id=0, group_id=0)
        for row in d.get("day_list") or []:
            for day in row.values():
                ds = day.get("date")
                if ds and first.isoformat() <= ds <= last.isoformat():
                    days[ds] = day
    out_days = []
    for ds in sorted(days):
        day = days[ds]
        if not day.get("record_count"):
            continue
        out_days.append({
            "日期": ds,
            "距离_km": km(day.get("distance")),
            "时长": hms(day.get("total_time")),
            "负荷": num(day.get("total_point"), 1),
            "记录": [{"id": str(r["id"]) if r.get("id") is not None else None, "标题": r.get("title"),
                      "距离_km": km(r.get("distance")),
                      "配速": pace_str(r.get("avg_speed")),
                      "负荷": num(r.get("total_point"), 1)}
                     for r in (day.get("records") or [])],
        })
    return compact({
        "月份": ym,
        "训练天数": len(out_days),
        "距离_km": num(sum((d.get("distance") or 0) for d in days.values()) / 1000, 1),
        "负荷": num(sum((d.get("total_point") or 0) for d in days.values()), 1),
        "每天": out_days,
    })


# ==========================================================================
# 对比与分析（纯计算，全部基于已有的只读接口）
# ==========================================================================
# RQ 强度区口径：e/m/t/a/i 与心率区间 1~5 区一一对应（见 get_profile），d/r 是两端
INTENSITY_LABEL = {"d": "恢复", "e": "强度1区", "m": "强度2区", "t": "强度3区",
                   "a": "强度4区", "i": "强度5区", "r": "冲刺"}


def _pace_sec(pace: str | float | None) -> float | None:
    """配速文本（5'22" / 5:22）或数值 → 秒/公里。"""
    if pace is None:
        return None
    if isinstance(pace, (int, float)):
        return float(pace) or None
    m = re.match(r"^\s*(\d+)\s*[':：]\s*(\d+(?:\.\d+)?)", str(pace))
    if not m:
        return None
    return int(m.group(1)) * 60 + float(m.group(2))


def _hms_sec(text: str | None) -> float | None:
    """'1:23:45' / '23:45' / '45' → 秒。"""
    if text is None:
        return None
    parts = str(text).strip().split(":")
    if not 1 <= len(parts) <= 3:
        return None
    try:
        nums = [float(p) for p in parts]
    except ValueError:
        return None
    sec = 0.0
    for n in nums:
        sec = sec * 60 + n
    return sec


class PeriodWindow(NamedTuple):
    """一个自然周/自然月的窗口。offset=0 是本周/本月，1 是上一期。"""
    start: date
    end: date
    label: str
    days: int


def _period_window(kind: str, offset: int, today: date | None = None) -> PeriodWindow:
    import calendar as _cal
    today = today or date.today()
    if kind == "week":
        start = today - timedelta(days=today.weekday()) - timedelta(weeks=offset)
        end = start + timedelta(days=6)
        return PeriodWindow(start, end, f"{start:%m/%d}~{end:%m/%d}", 7)
    total = today.year * 12 + today.month - 1 - offset
    y, m = divmod(total, 12)
    m += 1
    first = date(y, m, 1)
    last = date(y, m, _cal.monthrange(y, m)[1])
    return PeriodWindow(first, last, f"{y}年{m:02d}月", (last - first).days + 1)


def _period_summary(d: dict) -> dict:
    """把 record_data_period_total 的返回压成一行可对比的摘要。"""
    days = [p for p in (d.get("period_list") or []) if (p.get("count") or 0) > 0]
    stable = [float(p["speed_stable"]) for p in days if p.get("speed_stable")]
    decay = [float(p["avg_pd_ratio"]) for p in days if p.get("avg_pd_ratio")]
    intensity = {INTENSITY_LABEL.get(x.get("key"), x.get("key")): num(x.get("sec_rate"), 1)
                 for x in (d.get("duration_data") or []) if num(x.get("sec_rate"), 1)}
    secs = _series_total_seconds(d.get("period_list"))
    return {
        "距离_km": num(d.get("total_distance"), 1) or 0,
        "时长": hms(secs) if secs else hms((float(d.get("total_time") or 0)) * 3600),
        "次数": d.get("total_count") or 0,
        "负荷": num(d.get("total_point"), 1) or 0,
        "平均配速": d.get("pace"),
        "平均心率": num(d.get("avg_hr"), 0),
        "爬升_米": num(d.get("total_elev_gain"), 0),
        "训练天数": len(days),
        "强度结构": intensity,
        "配速波动_RQ": round(sum(stable) / len(stable), 2) if stable else None,
        "配速衰减": round(sum(decay) / len(decay), 2) if decay else None,
    }


def _parallel_map(fn: Callable, items: list, workers: int = 6) -> list:
    """小规模并发执行相互独立的只读请求，并保持输入顺序。"""
    if len(items) <= 1:
        return [fn(x) for x in items]
    with ThreadPoolExecutor(max_workers=min(workers, len(items))) as pool:
        return list(pool.map(fn, items))


def t_compare_periods(period: str = "week", count: int = 6, sport: str = "run") -> dict:
    kind = (period or "week").strip().lower()
    if kind not in ("week", "month"):
        raise RQError("period 只支持 week 或 month")
    try:
        count = max(2, min(int(count or 6), 52))
    except (TypeError, ValueError):
        raise RQError("count 需要整数") from None
    sid = _sport_id(sport, "1")
    ttype = 3 if kind == "week" else 2
    today = date.today()
    windows = [_period_window(kind, i, today) for i in range(count - 1, -1, -1)]

    def fetch(w: PeriodWindow):
        return api("User/Mydata/record_data_period_total", date=w.start.isoformat(), ttype=ttype,
                   sport_id=sid, ver=1, student_user_id=0, group_id=0)

    rows = []
    for w, d in zip(windows, _parallel_map(fetch, windows), strict=True):
        s = _period_summary(d)
        s["期"] = w.label
        elapsed = w.days if w.end < today else max(1, min(w.days, (today - w.start).days + 1))
        s["已过天数"] = elapsed
        s["日均_km"] = round((s["距离_km"] or 0) / elapsed, 2)
        rows.append(s)
    cur, prev = rows[-1], rows[-2]
    span_cur = _period_window(kind, 0, today).days
    done = (rows[:-1] if cur["已过天数"] < span_cur else rows) or rows

    def pct(a: float, b: float) -> float | None:
        return round((a - b) / b * 100, 1) if b else None

    pace_cur, pace_prev = _pace_sec(cur.get("平均配速")), _pace_sec(prev.get("平均配速"))
    zones = {}
    for z in set(cur.get("强度结构") or {}) | set(prev.get("强度结构") or {}):
        a = (cur.get("强度结构") or {}).get(z)
        b = (prev.get("强度结构") or {}).get(z)
        zones[z] = {"上期": b, "本期": a, "变化_pp": (a or 0) - (b or 0)}
    keep = ("期", "距离_km", "时长", "次数", "负荷", "平均配速", "平均心率",
            "训练天数", "强度结构", "配速波动_RQ", "配速衰减")
    return compact({
        "期": "周" if kind == "week" else "月",
        "对比": f"{prev['期']} → {cur['期']}",
        "本期进度": f"{cur['已过天数']}/{span_cur} 天" if cur["已过天数"] < span_cur else "已结束",
        "各期": [{k: r.get(k) for k in keep} for r in rows],
        "变化": {
            "距离_km": {"上期": prev["距离_km"], "本期": cur["距离_km"],
                        "差": round(cur["距离_km"] - prev["距离_km"], 1),
                        "变化率_%": pct(cur["距离_km"], prev["距离_km"])},
            "负荷": {"上期": prev["负荷"], "本期": cur["负荷"],
                     "变化率_%": pct(cur["负荷"], prev["负荷"])},
            "日均_km": {"上期": prev["日均_km"], "本期": cur["日均_km"],
                        "变化率_%": pct(cur["日均_km"], prev["日均_km"]),
                        "说明": "本期未完时按已过天数折算，比总量更公平"},
            "平均配速": {"上期": prev.get("平均配速"), "本期": cur.get("平均配速"),
                         "差_秒": round(pace_cur - pace_prev, 0) if pace_cur and pace_prev else None,
                         "说明": "差为正=变慢"},
            "平均心率": {"上期": prev.get("平均心率"), "本期": cur.get("平均心率"),
                         "差": round((cur["平均心率"] or 0) - (prev["平均心率"] or 0), 0)
                         if cur.get("平均心率") and prev.get("平均心率") else None},
            "训练天数": {"上期": prev["训练天数"], "本期": cur["训练天数"]},
            "强度结构": zones,
            "配速波动_RQ": {"上期": prev.get("配速波动_RQ"), "本期": cur.get("配速波动_RQ"),
                            "说明": "RQ 的 speed_stable 汇总，越小越稳"},
            "配速衰减": {"上期": prev.get("配速衰减"), "本期": cur.get("配速衰减"),
                         "说明": "越小越好"},
        },
        "均值": {
            "距离_km": round(sum(r["距离_km"] for r in done) / len(done), 1),
            "负荷": round(sum(r["负荷"] for r in done) / len(done), 1),
            "日均_km": round(sum(r["日均_km"] for r in done) / len(done), 2),
            "口径": f"已结束的 {len(done)} 期平均" + ("" if len(done) == len(rows) else "（不含进行中的本期）"),
        },
    })


def _activity_core(activity_id: str) -> dict:
    return api("User/Record/get_record_info", record_id=activity_id,
               coordinate_id=3, student_user_id=0, group_id=0)


def _pause_stats(trkpt: list | None) -> dict:
    pauses, pause_sec, in_pause, prev = 0, 0.0, False, None
    for p in trkpt or []:
        sec = p.get("sec")
        paused = bool(p.get("is_pause"))
        if paused and not in_pause:
            pauses += 1
        if paused and prev is not None and sec is not None:
            pause_sec += max(0.0, float(sec) - float(prev))
        in_pause = paused
        prev = sec
    return {"次数": pauses, "时长": hms(pause_sec) or "0:00"}


def _stream_metrics(trkpt: list | None) -> dict:
    """配速波动（速度变异系数）与心率漂移（有氧脱耦）。"""
    import statistics as st
    pts = [p for p in (trkpt or []) if not p.get("is_pause")]
    speeds = [float(p["speed"]) for p in pts
              if p.get("speed") and float(p["speed"]) > MIN_SPEED_KMH]
    out: dict = {}
    if speeds:
        mean = st.mean(speeds)
        out["配速波动_%"] = round(st.pstdev(speeds) / mean * 100, 1) if mean else None

    def eff(chunk: list) -> float | None:
        sp = [float(p["speed"]) for p in chunk
              if p.get("speed") and float(p["speed"]) > MIN_SPEED_KMH]
        hr = [float(p["heart_rate"]) for p in chunk if p.get("heart_rate")]
        if not sp or not hr:
            return None
        return (sum(sp) / len(sp)) / (sum(hr) / len(hr))

    def sec_of(p) -> float:
        try:
            return float(p.get("sec"))
        except (TypeError, ValueError):
            return float("nan")

    secs = [s for s in (sec_of(p) for p in pts) if s == s]
    if secs:
        mid = (min(secs) + max(secs)) / 2
        a_pts = [p for p in pts if sec_of(p) < mid]
        b_pts = [p for p in pts if sec_of(p) >= mid]
    else:
        half = len(pts) // 2
        a_pts, b_pts = pts[:half], pts[half:]
    a, b = eff(a_pts), eff(b_pts)
    out["心率漂移_%"] = round((1 - b / a) * 100, 1) if a and b else None
    out.update(_pause_stats(trkpt))
    return compact(out)


def _activity_metrics(d: dict) -> dict:
    f = _motion_fields(d)
    return {
        "距离_km": km(f["距离"]),
        "用时_秒": num(f["用时_秒"], 0),
        "平均配速_秒": _pace_sec(pace_str(f["平均速度"])),
        "平均心率": num(f["平均心率"], 0),
        "最大心率": num(f["最大心率"], 0),
        "步频": num(f["步频"], 0),
        "步幅_米": num(f["步幅"], 2),
        "触地_ms": num(f["触地"], 0),
        "垂直振幅_厘米": num(f["垂直振幅"], 1),
        "功率": num(f["功率"], 0),
        "负荷": num(f["负荷"], 1),
        "跑力": num(f["跑力"], 1),
        "爬升_米": num(f["爬升"], 0),
        "跑步效率": num(f["跑步效率"], 2),
        "卡路里": num(f["卡路里"], 0),
    }


def t_compare_activities(activity_id: str, activity_id_b: str | None = None) -> dict:
    if not activity_id:
        raise RQError("需要 activity_id，可先用 list_activities 查")
    da = _activity_core(str(activity_id))
    sa = da.get("summary") or {}
    if not activity_id_b:
        sid = str(sa.get("sport_id") or "")
        day = (sa.get("training_at") or "")[:10] or None
        # 以本次日期为终点往回翻，而不是只看最近 50 条，老记录也能找到上一条
        rows = t_list_activities(sport=sid or None, end_date=day, limit=30).get("记录") or []
        idx = next((i for i, r in enumerate(rows) if str(r.get("id")) == str(activity_id)), None)
        if idx is None or idx + 1 >= len(rows):
            raise RQError("没找到同类型的上一条记录，请显式传 activity_id_b")
        activity_id_b = str(rows[idx + 1]["id"])
    db = _activity_core(str(activity_id_b))
    sb = db.get("summary") or {}
    ma, mb = _activity_metrics(da), _activity_metrics(db)
    rows, missing = [], []
    for k, a in ma.items():
        b = mb.get(k)
        if a in (0, None) and b in (0, None):
            missing.append(k)
            continue  # 两边都没有的值不占版面，但在缺失指标里列出
        diff = round(a - b, 1) if isinstance(a, (int, float)) and isinstance(b, (int, float)) else None
        rows.append({"指标": k, "本次": a, "对比": b, "差": diff})
    laps_a, laps_b = da.get("lap") or [], db.get("lap") or []
    lap_cmp = []
    for i in range(min(len(laps_a), len(laps_b))):
        la, lb = laps_a[i], laps_b[i]
        lap_cmp.append({"第": i + 1,
                        "本次距离_km": km(la.get("total_distance")),
                        "对比距离_km": km(lb.get("total_distance")),
                        "本次配速": pace_str(la.get("avg_speed")),
                        "对比配速": pace_str(lb.get("avg_speed")),
                        "本次心率": num(la.get("avg_hr"), 0),
                        "对比心率": num(lb.get("avg_hr"), 0)})
    lap_truncated = len(lap_cmp) > 200
    if lap_truncated:
        lap_cmp = lap_cmp[:200]

    def info(s: dict) -> dict:
        out = _record_brief(s)
        out["运动"] = SPORT.get(str(s.get("sport_id")), s.get("sport_id"))
        return out

    out = {
        "本次": info(sa),
        "对比": info(sb),
        "指标对比": rows,
        "本次分析": _stream_metrics(da.get("trkpt")),
        "对比分析": _stream_metrics(db.get("trkpt")),
        "说明": ("差 = 本次 − 对比；平均配速_秒 差为正表示更慢。"
                 "心率漂移 = (1 − (后半程均速/后半程均心率)/(前半程均速/前半程均心率))×100，"
                 "正值表示后半程效率下降（有氧脱耦），一般 <5% 为好；配速波动是速度变异系数，越小越稳。"),
    }
    if missing:
        out["缺失指标"] = missing
    if lap_cmp:
        out["分段对比"] = lap_cmp
    if lap_truncated:
        out["分段说明"] = f"分段过多，仅比较前 200 段（本次 {len(laps_a)} 段 / 对比 {len(laps_b)} 段）"
    elif laps_a and laps_b and len(laps_a) != len(laps_b):
        out["分段说明"] = (f"分段数不同（本次 {len(laps_a)} 段 / 对比 {len(laps_b)} 段），"
                       f"按序号对齐比较前 {min(len(laps_a), len(laps_b))} 段")
    elif not laps_a or not laps_b:
        who = "、".join([w for w, ls in (("本次", laps_a), ("对比", laps_b)) if not ls])
        out["分段说明"] = f"{who}记录无分段数据（lap 为空），无法做分段对比"
    if str(sa.get("sport_id")) != str(sb.get("sport_id")):
        out["注意"] = "两次记录运动类型不同，部分指标不宜直接比较"
    return compact(out)


def t_get_pb_progress(months: int = 36, sport: str = "run") -> dict:
    try:
        months = max(1, min(int(months or 36), 120))
    except (TypeError, ValueError):
        raise RQError("months 需要整数") from None
    sid = _sport_id(sport, "1")
    today = date.today()
    best: dict[str, dict] = {}
    timeline: dict[str, list] = {}
    anchors = [_period_window("month", i, today).start for i in range(months - 1, -1, -1)]

    def fetch(anchor: date):
        return api("User/Mydata/record_data_period_total", date=anchor.strftime("%Y-%m"),
                   ttype=2, sport_id=sid, ver=1, student_user_id=0, group_id=0)

    for d in _parallel_map(fetch, anchors):
        for b in d.get("best_record") or []:
            name = (b.get("best_name") or "").replace("最佳成绩", "").strip()
            sec = _hms_sec(b.get("best_time"))
            if not name or sec is None or not re.search(r"公里|马拉松", name):
                continue  # 只要距离类 PB（排除「单次训练最长时间」这类越大越好的项）
            cur = best.get(name)
            if cur is None or sec < cur["_sec"]:
                gain = round(cur["_sec"] - sec, 0) if cur else None
                best[name] = {"_sec": sec, "最好成绩": b.get("best_time"),
                              "日期": b.get("best_day")}
                timeline.setdefault(name, []).append(
                    {"日期": b.get("best_day"), "成绩": b.get("best_time"), "提升_秒": gain})
    order = ["1公里", "1.6公里", "3公里", "5公里", "10公里", "半程马拉松", "全程马拉松"]

    def rank(name: str) -> int:
        return next((i for i, o in enumerate(order) if o in name), 99)

    items = [{"项目": name, "最好成绩": b["最好成绩"], "日期": b["日期"],
              "刷新次数": len(timeline.get(name) or []),
              "提升": (timeline.get(name) or [])[-12:]}
             for name, b in sorted(best.items(), key=lambda kv: rank(kv[0]))]
    return compact({
        "扫描月数": months,
        "起始月": _period_window("month", months - 1, today).label,
        "项目": items,
        "说明": "按月最佳成绩累计取最小值得到 PB 演进，粒度为月；提升_秒为该次刷新较上一个 PB 的秒数",
    })


# ==========================================================================
# 导出（GPX / TCX）
# ==========================================================================
_TCX_SPORT = {"1": "Running", "2": "Swimming", "3": "Biking", "5": "StrengthTraining",
              "9": "Hiking"}
_GPX_SPORT = {"1": "running", "2": "swimming", "3": "cycling", "5": "strength", "9": "hiking"}


def _iso_utc(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _start_epoch(sm: dict) -> int | None:
    raw = (sm.get("training_at") or "")[:19]
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return int(datetime.strptime(raw, fmt).replace(tzinfo=RQ_LOCAL_TZ).timestamp())
        except ValueError:
            continue
    return None


def _track_points(d: dict) -> list[dict]:
    """统一轨迹点字段；丢弃没有有效经纬度（如室内跑步机）的点。"""
    out: list[dict] = []
    for p in d.get("trkpt") or []:
        lat, lon = p.get("position_lat"), p.get("position_long")
        try:
            lat_f, lon_f = float(lat), float(lon)
        except (TypeError, ValueError):
            continue
        if (lat_f == 0 and lon_f == 0) or abs(lat_f) > 90 or abs(lon_f) > 180:
            continue
        out.append({
            "lat": lat_f, "lon": lon_f,
            "time": int(p["timestamp"]) if p.get("timestamp") else None,
            "sec": p.get("sec"), "alt": p.get("altitude"),
            "hr": p.get("heart_rate"), "cad": p.get("cadence"),
            "power": p.get("power"), "speed": p.get("speed"),
            "dist": p.get("distance"),
        })
    return out


def _point_time(p: dict, start: int | None) -> int | None:
    if p.get("time"):
        return int(p["time"])
    if start is not None and p.get("sec") is not None:
        return start + int(p["sec"])
    return None


def build_gpx(d: dict) -> str:
    from xml.sax.saxutils import escape

    sm = d.get("summary") or {}
    pts = _track_points(d)
    start = _start_epoch(sm)
    name = escape(str(sm.get("name") or "训练"))
    sport = str(sm.get("sport_id") or "")
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<gpx version="1.1" creator="rqrun_mcp" '
        'xmlns="http://www.topografix.com/GPX/1/1" '
        'xmlns:gpxtpx="http://www.garmin.com/xmlschemas/TrackPointExtension/v1">',
        '  <metadata>',
        f'    <name>{name}</name>',
    ]
    first_t = _point_time(pts[0], start) if pts else start
    if first_t is not None:
        lines.append(f'    <time>{_iso_utc(first_t)}</time>')
    lines += ['  </metadata>', '  <trk>', f'    <name>{name}</name>',
              f'    <type>{escape(_GPX_SPORT.get(sport, "other"))}</type>', '    <trkseg>']
    for p in pts:
        lines.append(f'      <trkpt lat="{p["lat"]:.6f}" lon="{p["lon"]:.6f}">')
        if p.get("alt") is not None:
            lines.append(f'        <ele>{float(p["alt"]):.1f}</ele>')
        t = _point_time(p, start)
        if t is not None:
            lines.append(f'        <time>{_iso_utc(t)}</time>')
        ext = []
        if p.get("hr"):
            ext.append(f'<gpxtpx:hr>{int(float(p["hr"]))}</gpxtpx:hr>')
        if p.get("cad"):
            ext.append(f'<gpxtpx:cad>{int(float(p["cad"]))}</gpxtpx:cad>')
        if ext:
            lines.append('        <extensions><gpxtpx:TrackPointExtension>'
                         + "".join(ext) + '</gpxtpx:TrackPointExtension></extensions>')
        lines.append('      </trkpt>')
    lines += ['    </trkseg>', '  </trk>', '</gpx>']
    return "\n".join(lines) + "\n"


def build_tcx(d: dict) -> str:
    sm, mo = d.get("summary") or {}, d.get("motion") or {}
    pts = _track_points(d)
    start = _start_epoch(sm)
    first_t = _point_time(pts[0], start) if pts else start
    first_t = first_t if first_t is not None else int(time.time())
    sport = _TCX_SPORT.get(str(sm.get("sport_id") or ""), "Other")
    total_time = float(sm.get("total_time") or 0)
    dist = float(mo.get("distance") or 0)
    calories = int(float(mo.get("calorie") or 0))
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<TrainingCenterDatabase '
        'xmlns="http://www.garmin.com/xmlschemas/TrainingCenterDatabase/v2" '
        'xmlns:ax="http://www.garmin.com/xmlschemas/ActivityExtension/v2">',
        '  <Activities>',
        f'    <Activity Sport="{sport}">',
        f'      <Id>{_iso_utc(first_t)}</Id>',
        f'      <Lap StartTime="{_iso_utc(start if start is not None else first_t)}">',
        f'        <TotalTimeSeconds>{total_time:.0f}</TotalTimeSeconds>',
        f'        <DistanceMeters>{dist:.1f}</DistanceMeters>',
        f'        <Calories>{calories}</Calories>',
        '        <Intensity>Active</Intensity>',
        '        <TriggerMethod>Manual</TriggerMethod>',
        '        <Track>',
    ]
    for p in pts:
        lines.append('          <Trackpoint>')
        t = _point_time(p, start)
        if t is not None:
            lines.append(f'            <Time>{_iso_utc(t)}</Time>')
        lines += [
            '            <Position>',
            f'              <LatitudeDegrees>{p["lat"]:.6f}</LatitudeDegrees>',
            f'              <LongitudeDegrees>{p["lon"]:.6f}</LongitudeDegrees>',
            '            </Position>',
        ]
        if p.get("alt") is not None:
            lines.append(f'            <AltitudeMeters>{float(p["alt"]):.1f}</AltitudeMeters>')
        if p.get("dist") is not None:
            lines.append(f'            <DistanceMeters>{float(p["dist"]):.1f}</DistanceMeters>')
        if p.get("hr"):
            lines.append('            <HeartRateBpm><Value>'
                         f'{int(float(p["hr"]))}</Value></HeartRateBpm>')
        if p.get("cad"):
            lines.append(f'            <Cadence>{int(float(p["cad"]))}</Cadence>')
        ext = []
        if p.get("speed") is not None:
            ext.append(f'<ax:Speed>{float(p["speed"]) * 1000 / 3600:.3f}</ax:Speed>')
        if p.get("power"):
            ext.append(f'<ax:Watts>{int(float(p["power"]))}</ax:Watts>')
        if ext:
            lines.append('            <Extensions><TPX '
                         'xmlns="http://www.garmin.com/xmlschemas/ActivityExtension/v2">'
                         + "".join(ext) + '</TPX></Extensions>')
        lines.append('          </Trackpoint>')
    lines += [
        '        </Track>',
        '      </Lap>',
        '    </Activity>',
        '  </Activities>',
        '</TrainingCenterDatabase>',
    ]
    return "\n".join(lines) + "\n"


def t_export_activity(activity_id: str, fmt: str = "gpx") -> dict:
    if not str(activity_id or "").strip():
        raise RQError("需要 activity_id，可先用 list_activities 查")
    kind = (fmt or "gpx").strip().lower()
    if kind not in ("gpx", "tcx"):
        raise RQError("fmt 只支持 gpx 或 tcx")
    d = _activity_core(str(activity_id))
    sm, mo = d.get("summary") or {}, d.get("motion") or {}
    pts = _track_points(d)
    if not pts:
        raise RQError("这条记录没有 GPS 轨迹点（如室内跑步机），无法导出 GPX/TCX")
    text = build_gpx(d) if kind == "gpx" else build_tcx(d)
    outdir = HOME / "exports"
    outdir.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(outdir, 0o700)
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", str(activity_id))
    path = outdir / f"activity_{safe}.{kind}"
    path.write_text(text, encoding="utf-8")
    with contextlib.suppress(OSError):
        os.chmod(path, 0o600)
    return compact({
        "文件": str(path),
        "格式": kind.upper(),
        "轨迹点": len(pts),
        "距离_km": km(mo.get("distance")),
        "时长": hms(sm.get("total_time")),
        "大小_KB": round(path.stat().st_size / 1024, 1),
    })


# ==========================================================================
# 图表渲染（Pillow，无浏览器依赖，可直接作为图片返回给 agent）
# ==========================================================================
BG = (255, 255, 255)
INK = (29, 29, 31)
MUTED = (110, 110, 115)
FAINT = (174, 174, 178)
GREEN = (35, 172, 56)
GREEN_DK = (15, 110, 34)
GREEN_LT = (99, 206, 114)
ORANGE = (245, 135, 31)
GRAYLN = (154, 154, 162)
CARD = (247, 248, 249)
HAIR = (239, 239, 242)

_FONTS: dict = {}
_FONT_LOCK = threading.RLock()


# 跨平台中文字体候选（按优先级）：macOS → Linux → Windows
_FONT_BOLD_PATHS = [
    "/System/Library/Fonts/STHeiti Medium.ttc",
    "/System/Library/Fonts/Hiragino Sans GB.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.ttc",
    "C:/Windows/Fonts/msyhbd.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
]
_FONT_REG_PATHS = [
    "/System/Library/Fonts/Hiragino Sans GB.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK.ttc",
    "C:/Windows/Fonts/msyh.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "/System/Library/Fonts/STHeiti Medium.ttc",
]
_RESOLVED_FONT: dict = {}


def _find_font(bold: bool):
    cache_key = bool(bold)
    with _FONT_LOCK:
        if cache_key in _RESOLVED_FONT:
            return _RESOLVED_FONT[cache_key]
        import os as _os
        for path in (_FONT_BOLD_PATHS if bold else _FONT_REG_PATHS):
            if _os.path.exists(path):
                _RESOLVED_FONT[cache_key] = path
                return path
        _RESOLVED_FONT[cache_key] = None
        return None


def _font(size: int, bold: bool = False):
    from PIL import ImageFont
    key = (size, bold)
    with _FONT_LOCK:
        if key in _FONTS:
            return _FONTS[key]
        path = _find_font(bold)
        f: ImageFont.FreeTypeFont | ImageFont.ImageFont | None = None
        if path:
            try:
                f = ImageFont.truetype(path, size)
            except Exception:
                f = None
        if f is None:
            try:
                f = ImageFont.load_default(size=size)
            except TypeError:
                f = ImageFont.load_default()
        _FONTS[key] = f
        return f


def _dashed(d, p1, p2, fill, width=3, dash=12, gap=9):
    import math
    x1, y1 = p1
    x2, y2 = p2
    total = math.hypot(x2 - x1, y2 - y1)
    if total == 0:
        return
    ux, uy = (x2 - x1) / total, (y2 - y1) / total
    pos = 0.0
    while pos < total:
        end = min(pos + dash, total)
        d.line([(x1 + ux * pos, y1 + uy * pos), (x1 + ux * end, y1 + uy * end)],
               fill=fill, width=width)
        pos = end + gap


def _pace_txt(sec: float) -> str:
    s = int(round(sec))
    return f"{s // 60}'{s % 60:02d}\""


def _hm(sec: float) -> str:
    s = int(round(sec))
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60}:{s % 60:02d}"


def _stat_cards(d, x0, x1, y, items, h=126):
    n = len(items)
    gap = 22
    w = (x1 - x0 - gap * (n - 1)) / n
    for i, (k, v, sub, color) in enumerate(items):
        cx0 = x0 + i * (w + gap)
        cx1 = cx0 + w
        d.rounded_rectangle([cx0, y, cx1, y + h], radius=18, fill=CARD)
        d.text((cx0 + 26, y + 26), k, font=_font(23), fill=MUTED, anchor="la")
        d.text((cx0 + 26, y + 62), v, font=_font(38, True), fill=color or INK, anchor="la")
        if sub:
            vw = d.textlength(v, font=_font(38, True))
            d.text((cx0 + 32 + vw, y + 74), sub, font=_font(21), fill=MUTED, anchor="la")


def _chart_activity(activity_id: str) -> bytes:
    import io

    from PIL import Image, ImageDraw

    d0 = api("User/Record/get_record_info", record_id=activity_id,
             coordinate_id=3, student_user_id=0, group_id=0)
    sm, mo = d0.get("summary") or {}, d0.get("motion") or {}
    laps: list[dict] = []
    for lp in d0.get("lap") or []:
        dist = float(lp.get("total_distance") or 0)
        t = float(lp.get("total_timer_time") or 0)
        if dist < 200:
            continue
        laps.append({"km": len(laps) + 1, "pace": t / (dist / 1000.0),
                     "hr": float(lp.get("avg_hr") or 0),
                     "cad": float(lp.get("avg_cadence") or 0)})
    if not laps:
        raise RQError("这条记录没有可用分段数据")

    img_w, img_h = 2000, 1220
    im = Image.new("RGB", (img_w, img_h), BG)
    d = ImageDraw.Draw(im)

    title = sm.get("name") or "训练"
    day = (sm.get("training_at") or "")[:10]
    dist_km = float(mo.get("distance") or 0) / 1000
    avg_speed = float(mo.get("avg_speed") or 0) or 1
    d.text((96, 74), f"{day}  {title}", font=_font(46, True), fill=INK, anchor="la")
    d.text((96, 138),
           f"{dist_km:.2f} km · {_hm(sm.get('total_time') or 0)} · 平均配速 {_pace_txt(3600/avg_speed)}"
           f" · 平均心率 {int(float(mo.get('avg_hr') or 0))} · 步频 {int(float(mo.get('avg_cadence') or 0))}",
           font=_font(25), fill=MUTED, anchor="la")
    d.text((96, 208), "每公里配速与心率", font=_font(30, True), fill=INK, anchor="la")

    x0, x1 = 236, 1904
    top, base = 296, 790
    ph = base - top
    mx_p = max(lap["pace"] for lap in laps)
    mn_p = min(lap["pace"] for lap in laps)
    plo, phi = mx_p + 45, mn_p - 25          # 慢 -> 快

    # 左侧配速刻度
    for i in range(5):
        y = base - ph * i / 4
        pace_at = plo - (i / 4) * (plo - phi)
        d.line([(x0, y), (x1, y)], fill=HAIR, width=2)
        d.text((x0 - 24, y), _pace_txt(pace_at), font=_font(22), fill=FAINT, anchor="rm")

    n = len(laps)
    slot = (x1 - x0) / n
    bw = min(88, slot * 0.52)
    for i, lap in enumerate(laps):
        cx = x0 + slot * i + slot / 2
        h = ph * (plo - lap["pace"]) / (plo - phi)
        y = base - h
        fast = lap["pace"] <= mn_p + 0.5
        d.rounded_rectangle([cx - bw / 2, y, cx + bw / 2, base], radius=14,
                            fill=GREEN_DK if fast else GREEN)
        d.text((cx, y - 18), _pace_txt(lap["pace"]), font=_font(27, True), fill=INK, anchor="ms")
        d.text((cx, base + 30), f"{lap['km']} km", font=_font(23), fill=MUTED, anchor="ma")

    # 心率曲线
    hpts = []
    for i, lap in enumerate(laps):
        cx = x0 + slot * i + slot / 2
        y = base - ph * (lap["hr"] - 105) / 82
        hpts.append((cx, max(top - 10, min(base, y)), lap["hr"]))
    d.line([(x, y) for x, y, _ in hpts], fill=ORANGE, width=5, joint="curve")
    for cx, y, _hr in hpts:
        d.ellipse([cx - 8, y - 8, cx + 8, y + 8], fill=BG, outline=ORANGE, width=4)
    # 右侧心率刻度
    for hr_t in (110, 130, 150, 170):
        y = base - ph * (hr_t - 105) / 82
        if top - 30 <= y <= base + 6:
            d.text((x1 + 20, y), str(hr_t), font=_font(21), fill=ORANGE, anchor="lm")

    # 步频虚线
    cpts = []
    for i, lap in enumerate(laps):
        cx = x0 + slot * i + slot / 2
        y = base - ph * (lap["cad"] - 150) / 64
        cpts.append((cx, max(top - 10, min(base, y))))
    for a, b in zip(cpts, cpts[1:], strict=False):
        _dashed(d, a, b, GRAYLN, width=3)
    for cx, y in cpts:
        d.ellipse([cx - 5, y - 5, cx + 5, y + 5], fill=GRAYLN)

    # 图例
    lx: float = 96
    for color, label in ((GREEN, "配速（柱）"), (ORANGE, "心率 bpm"), (GRAYLN, "步频 spm")):
        d.rounded_rectangle([lx, 856, lx + 26, 864], radius=4, fill=color)
        d.text((lx + 36, 860), label, font=_font(22), fill=MUTED, anchor="lm")
        lx += 36 + d.textlength(label, font=_font(22)) + 40

    # 心率区间条
    total_sec = float(sm.get("total_time") or 0) or 1
    zones = [(z.get("label"), float(z.get("value") or 0)) for z in (d0.get("hr_zone") or [])]
    fill_a = total_sec - sum(v for _, v in zones)
    segs = ([("恢复/热身", fill_a, (202, 202, 207))] if fill_a > 1 else []) + [
        (lab, v, GREEN if i == 0 else GREEN_LT) for i, (lab, v) in enumerate(zones) if v > 0]
    ty = 952
    d.text((96, ty - 46), "心率区间分布", font=_font(26, True), fill=INK, anchor="la")
    bx = 96
    for lab, v, color in segs:
        w = (x1 - 96) * v / total_sec
        d.rounded_rectangle([bx, ty, bx + max(3, w), ty + 44], radius=9, fill=color)
        if w > 170:
            d.text((bx + 18, ty + 22), f"{lab} {round(v / total_sec * 100)}%",
                   font=_font(21), fill=INK if color == (202, 202, 207) else (255, 255, 255),
                   anchor="lm")
        bx += w

    rl = mo.get("runlevel")
    _stat_cards(d, 96, x1, 1044, [
        ("训练负荷", f"{float(mo.get('total_point') or 0):.1f}", "", INK),
        ("即时跑力", f"{float(rl):.1f}" if rl else "—", "", INK),
        ("平均步频", f"{int(float(mo.get('avg_cadence') or 0))}", "spm", INK),
        ("平均心率", f"{int(float(mo.get('avg_hr') or 0))}", "bpm", INK),
    ])

    buf = io.BytesIO()
    im.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def _month_total_km(today, sid, rows, oldest, history_complete=False):
    """本月累计。

    正常走周期接口；接口失败时**只有确认分页已覆盖到月初**才用本地求和，
    否则返回 (None, 说明)，避免把部分数据当成整月展示。
    """
    month_start = today.replace(day=1)
    try:
        st = api("User/Mydata/record_data_period_total", date=today.strftime("%Y-%m"),
                 ttype=2, sport_id=sid, ver=1, student_user_id=0, group_id=0)
        return float(st.get("total_distance") or 0), ""
    except RQError:
        # 只有"确认月初当天的记录也全读完了"才能本地求和：
        #   history_complete    -> 历史已读完，天然覆盖整月
        #   oldest < month_start -> 严格更早，说明月初当天已翻页翻完
        if history_complete or (oldest is not None and oldest < month_start):
            return sum(km for d, km in rows if d >= month_start), ""
        return None, "暂不可用"


def _incomplete_note(hit_cap, oldest, target_start) -> str:
    """分页触顶且没能**严格**回溯到目标起始周时，提示数据不完整。

    oldest == target_start 不算覆盖：那一天可能还有记录没翻到。
    """
    if not hit_cap:
        return ""
    if oldest is None or oldest >= target_start:
        return f"※ 仅回溯到 {oldest}，更早的周未计入"
    return ""


def _chart_volume(weeks: int = 10, sport: str = "run") -> bytes:
    import io

    from PIL import Image, ImageDraw

    sid = _sport_id(sport, "1")
    weeks = int(weeks)
    if weeks < 1:
        raise RQError("weeks 必须 >= 1")
    weeks = min(weeks, 52)

    today = date.today()
    curw = today - timedelta(days=today.weekday())
    target_start = curw - timedelta(weeks=weeks - 1)

    rows, page, oldest, hit_cap, history_complete = [], 1, None, False, False
    max_pages = 200                      # 100 条/页 => 最多回看 2 万条
    while True:
        if page > max_pages:
            hit_cap = True
            break
        d = api("User/Record/get_list", page=page, limit=100, period_type="all")
        lst = d.get("list") or []
        if not lst:
            break
        for r in lst:
            day = date.fromisoformat((r.get("training_at") or "")[:10])
            if oldest is None or day < oldest:
                oldest = day
            if str(r.get("sport_id")) != sid:
                continue
            rows.append((day, float(r.get("distance") or 0) / 1000))
        if len(lst) < 100:
            history_complete = True
            break                        # 历史读完了
        if oldest and oldest < target_start:
            break                        # 严格更早，目标日当天的记录才不会被截断
        page += 1
    if not rows:
        raise RQError("没有可用的训练记录")

    # 只有"被页数上限截断"才算数据不完整；读完了历史则前面的周是真的没跑
    note = _incomplete_note(hit_cap, oldest, target_start)

    series = _weekly_series(rows, weeks, today=today)
    bars = [{"label": f"{w['start'].month}/{w['start'].day}",
             "km": w["km"], "n": w["n"], "cur": w["current"]} for w in series]

    # 本月累计单独走周期接口；失败时不会拿部分数据冒充整月
    month_km, month_note = _month_total_km(today, sid, rows, oldest, history_complete)

    img_w, img_h = 2000, 1180
    im = Image.new("RGB", (img_w, img_h), BG)
    d = ImageDraw.Draw(im)
    d.text((96, 76), f"{date.today().month} 月跑量", font=_font(48, True), fill=INK, anchor="la")
    d.text((96, 144), f"近 {len(bars)} 周 · 单位 km · 每周一起算", font=_font(25), fill=MUTED, anchor="la")

    x0, x1 = 190, 1904
    axis_base, top = 860, 300
    ph = axis_base - top
    mx = max(b["km"] for b in bars) or 1
    for i in range(5):
        y = axis_base - ph * i / 4
        d.line([(x0, y), (x1, y)], fill=HAIR, width=2)
        d.text((x0 - 22, y), f"{mx*i/4:.0f}", font=_font(22), fill=FAINT, anchor="rm")

    n = len(bars)
    slot = (x1 - x0) / n
    bw = min(96, slot * 0.52)
    for i, b in enumerate(bars):
        cx = x0 + slot * i + slot / 2
        h = max(6, ph * b["km"] / mx)
        y = axis_base - h
        d.rounded_rectangle([cx - bw / 2, y, cx + bw / 2, axis_base], radius=14,
                            fill=GREEN_DK if b["cur"] else GREEN)
        d.text((cx, y - 18), f"{b['km']:g}", font=_font(26, True), fill=INK, anchor="ms")
        d.text((cx, axis_base + 34), b["label"], font=_font(23, True) if b["cur"] else _font(23),
               fill=INK if b["cur"] else MUTED, anchor="ma")
        d.text((cx, axis_base + 66), "本周" if b["cur"] else f"{b['n']}次",
               font=_font(21), fill=GREEN if b["cur"] else FAINT, anchor="ma")

    if note:
        d.text((96, 946), note, font=_font(22), fill=(196, 96, 32), anchor="la")

    total_km = sum(b["km"] for b in bars)
    avg = total_km / max(1, len(bars))
    _stat_cards(d, 96, x1, 1000, [
        (f"近 {len(bars)} 周总量", f"{total_km:.0f}", "km", INK),
        ("周均", f"{avg:.1f}", "km", INK),
        ("本月累计", f"{month_km:.1f}" if month_km is not None else "—",
         "km" if month_km is not None else month_note,
         GREEN if month_km is not None else MUTED),
        ("完成周数", f"{sum(1 for b in bars if b['km'] > 0)}", f"/ {len(bars)}", INK),
    ])

    buf = io.BytesIO()
    im.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def _chart_route(activity_id: str) -> bytes:
    """把单次训练的 GPS 轨迹画成路线示意图（上北下南，经纬度按纬度等比校正）。"""
    import io
    import math

    from PIL import Image, ImageDraw

    data = _activity_core(activity_id)
    sm, mo = data.get("summary") or {}, data.get("motion") or {}
    pts: list[tuple[float, float]] = []
    for p in data.get("trkpt") or []:
        try:
            lat, lon = float(p.get("position_lat")), float(p.get("position_long"))
        except (TypeError, ValueError):
            continue
        if (lat == 0 and lon == 0) or abs(lat) > 90 or abs(lon) > 180:
            continue
        pts.append((lat, lon))
    if len(pts) < 2:
        raise RQError("这条记录没有足够的 GPS 轨迹点（如室内跑步机），无法绘制路线图")

    img_w, img_h = 1400, 1240
    im = Image.new("RGB", (img_w, img_h), BG)
    dr = ImageDraw.Draw(im)

    title = sm.get("name") or "训练"
    day = (sm.get("training_at") or "")[:10]
    dist_km = float(mo.get("distance") or 0) / 1000
    dr.text((72, 56), f"{day}  {title}", font=_font(42, True), fill=INK, anchor="la")
    dr.text((72, 112),
            f"{dist_km:.2f} km · {_hm(sm.get('total_time') or 0)} · "
            f"{len(pts)} 个轨迹点 · 路线示意（上北下南）",
            font=_font(24), fill=MUTED, anchor="la")

    x0, x1, y0, y1 = 84, img_w - 84, 190, 900
    mlat = sum(a for a, _ in pts) / len(pts)
    kx = math.cos(math.radians(mlat))
    xs = [b * kx for _, b in pts]
    ys = [a for a, _ in pts]
    mnx, mxx, mny, mxy = min(xs), max(xs), min(ys), max(ys)
    span_x, span_y = (mxx - mnx) or 1e-9, (mxy - mny) or 1e-9
    scale = min((x1 - x0) / span_x, (y1 - y0) / span_y)
    cx, cy = (mnx + mxx) / 2, (mny + mxy) / 2
    mid_x, mid_y = (x0 + x1) / 2, (y0 + y1) / 2

    def to_px(lat: float, lon: float) -> tuple[float, float]:
        return (mid_x + (lon * kx - cx) * scale, mid_y - (lat - cy) * scale)

    px = [to_px(a, b) for a, b in pts]
    dr.rounded_rectangle([x0, y0, x1, y1], radius=24, fill=CARD)
    dr.line(px, fill=GREEN, width=7, joint="curve")
    sx, sy = px[0]
    ex, ey = px[-1]
    dr.ellipse([sx - 13, sy - 13, sx + 13, sy + 13], fill=GREEN_DK, outline=BG, width=4)
    dr.ellipse([ex - 13, ey - 13, ex + 13, ey + 13], fill=ORANGE, outline=BG, width=4)
    dr.text((sx + 20, sy - 8), "起点", font=_font(24, True), fill=GREEN_DK, anchor="lm")
    dr.text((ex + 20, ey - 8), "终点", font=_font(24, True), fill=ORANGE, anchor="lm")

    # 比例尺：取不超过路线南北跨度 1/3 的最大整数刻度
    span_m = span_y * 111_320
    bar_m = 100.0
    for cand in (100, 200, 500, 1000, 2000, 5000, 10000, 20000):
        if cand <= span_m / 3:
            bar_m = float(cand)
    bar_px = bar_m / 111_320 * scale
    bx, by = x0 + 28, y1 - 34
    dr.line([(bx, by), (bx + bar_px, by)], fill=INK, width=5)
    label = f"{bar_m:.0f} 米" if bar_m < 1000 else f"{bar_m / 1000:g} 公里"
    dr.text((bx + bar_px + 14, by), label, font=_font(22), fill=MUTED, anchor="lm")

    _stat_cards(dr, 84, img_w - 84, 990, [
        ("距离", f"{dist_km:.2f}", "km", INK),
        ("时长", _hm(sm.get("total_time") or 0), "", INK),
        ("爬升", f"{int(float(mo.get('total_ascent') or 0))}", "m", INK),
        ("轨迹点", f"{len(pts)}", "", INK),
    ])
    buf = io.BytesIO()
    im.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


# ==========================================================================
# MCP Server
# ==========================================================================
def _guard(fn):
    """把内部异常翻译成对 agent 有意义的错误信息。"""
    import functools

    from mcp.server.mcpserver.tools.base import ToolError

    @functools.wraps(fn)
    def wrapper(*a, **kw):
        try:
            return fn(*a, **kw)
        except AuthRequiredError as e:
            raise ToolError(str(e)) from e
        except RQError as e:
            raise ToolError(f"RQrun 接口错误：{e}") from e
        except ToolError:
            raise
        except (ValueError, TypeError, KeyError, IndexError) as e:
            raise ToolError(f"参数或数据异常（{type(e).__name__}）：{e}") from e
    return wrapper


VERSION = "0.1.2"


def build_server():
    from mcp.server.mcpserver import MCPServer

    mcp = MCPServer(
        "rqrun_mcp",
        version=VERSION,
        instructions=(
            "RQrun（rq.run）训练数据分析。先用 list_activities 找记录 id，"
            "再用 get_activity 取单次详情；长期趋势用 get_training_status / get_runlevel / get_intensity。"
            "数据单位已统一为 公里/秒/配速字符串。"
            "注意：list_activities 不传 sport 时会返回所有运动（跑步/游泳/力量等），"
            "问跑步相关问题请传 sport='run'。"
        ),
    )

    @mcp.tool(description="账号概览：最大/静息心率、心率区间阈值、各项最好成绩、RQ币余额。",
              structured_output=True)
    @_guard
    def get_profile() -> dict[str, Any]:
        return compact(t_get_profile())

    @mcp.tool(description=(
        "训练记录列表（按时间倒序），sport 不传时返回全部运动（跑步/游泳/骑行/力量/徒步混在一起），"
        "问跑步请传 sport='run'，其它可传 swim/ride/hike/strength 或数字 sport_id。"
        "可按起止日期过滤，返回每次的距离/时长/配速/心率/负荷/跑力。用于先定位到具体某次训练。"),
        structured_output=True)
    @_guard
    def list_activities(
            start_date: Annotated[str | None, Field(description="开始日期 YYYY-MM-DD（含），可选")] = None,
            end_date: Annotated[str | None, Field(description="结束日期 YYYY-MM-DD（含），须 >= start_date，可选")] = None,
            sport: Annotated[str | None, Field(description="运动类型：run/swim/ride/strength/hike 或数字 sport_id；不传为全部运动")] = None,
            limit: Annotated[int, Field(description="返回条数，1~200，默认 10；更多记录请用日期范围分批")] = 10,
            refresh: Annotated[bool, Field(description="跳过缓存直查最新数据，默认 False")] = False,
    ) -> dict[str, Any]:
        return compact(t_list_activities(start_date, end_date, sport, limit, refresh))

    @mcp.tool(description=(
        "单次训练的完整数据：总览、每公里分段、心率区间分布；"
        "include_streams=true 时附带按约 N 秒时间间隔重采样的配速/心率/步频序列（默认 30 秒一个点）。"
        "id 参数名是 activity_id（记录 id 是字符串），先用 list_activities 查到。"),
        structured_output=True)
    @_guard
    def get_activity(
            activity_id: Annotated[str, Field(description="记录 id（字符串），先用 list_activities 查")],
            include_streams: Annotated[bool, Field(description="是否附带重采样的配速/心率/步频时序数据")] = False,
            resolution_sec: Annotated[int, Field(description="时序重采样间隔秒数，>=1，默认 30；单次最多 2000 点，超出会提示应调大的间隔")] = 30,
    ) -> dict[str, Any]:
        return compact(t_get_activity(activity_id, include_streams, resolution_sec))

    @mcp.tool(description=(
        "周期汇总统计。period 取 year/month/week/all（custom 暂不可用）；"
        "date_str 格式：year 传 YYYY（如 '2025'），month 传 YYYY-MM，week 传 YYYY-MM-DD。"
        "sport 取 run/swim/ride/strength/hike 或其 sport_id，必须指定单一运动（不支持跨运动汇总）。"
        "返回总量、均配速、均心率、分期明细与期间最好成绩。"),
        structured_output=True)
    @_guard
    def get_period_stats(
            period: Annotated[str, Field(description="year / month / week / all（custom 暂不可用）")] = "month",
            date_str: Annotated[str | None, Field(description="year 传 YYYY，month 传 YYYY-MM，week 传 YYYY-MM-DD；all 无需传")] = None,
            sport: Annotated[str | None, Field(description="单一运动 run/swim/ride/strength/hike 或其 sport_id，默认 run；不支持 all")] = "run",
    ) -> dict[str, Any]:
        return compact(t_get_period_stats(period, date_str, sport))

    @mcp.tool(description=(
        "训练状态：今日体能/疲劳/状态（RQ 自有评分，非 TrainingPeaks 的 CTL/ATL）、恢复所需时间、"
        "近 N 天逐日曲线（N 天含今天）。判断是否过度训练、是否需要减量时优先用它。"),
        structured_output=True)
    @_guard
    def get_training_status(
            days: Annotated[int, Field(description="最近 N 天（含今天），>=1，默认 30")] = 30,
            refresh: Annotated[bool, Field(description="跳过缓存直查最新数据，默认 False")] = False,
    ) -> dict[str, Any]:
        return compact(t_get_training_status(days, refresh))

    @mcp.tool(description=(
        "当前跑力、超越百分比与年龄组排名、各距离完赛成绩预测、"
        "各距离跑力构成（1.6公里~全马及对应成绩/日期）、近 90 天跑力走势。"),
        structured_output=True)
    @_guard
    def get_runlevel() -> dict[str, Any]:
        return compact(t_get_runlevel())

    @mcp.tool(description=(
        "强度分布：各强度区（强度0区~强度6区）的时间（配速口径与心率口径两套）与训练负荷占比，"
        "以及分强度区的步频/步幅/触地时间等技术指标。sport 取 run/swim/ride/strength/hike，默认 run。"),
        structured_output=True)
    @_guard
    def get_intensity(
            days: Annotated[int, Field(description="最近 N 天（含今天），>=1，默认 30")] = 30,
            sport: Annotated[str, Field(description="运动类型 run/swim/ride/strength/hike，默认 run")] = "run",
    ) -> dict[str, Any]:
        return compact(t_get_intensity(days, sport))

    @mcp.tool(description="日历视图：指定月份（YYYY-MM）有记录的日期与当天训练摘要。",
              structured_output=True)
    @_guard
    def get_calendar(month: Annotated[str | None, Field(description="月份 YYYY-MM（如 '2026-12'），缺省为当前月")] = None) -> dict[str, Any]:
        return compact(t_get_calendar(month))

    @mcp.tool(description=(
        "周/月对比：最近 N 期（period='week' 或 'month'）的距离、负荷、配速、心率、"
        "强度结构、配速稳定性逐期列出，并给出本期 vs 上期的变化率和日均折算。"
        "问「这周比上周怎么样」「最近几个月跑量趋势」时用它，一次拿到对比数据。"),
        structured_output=True)
    @_guard
    def compare_periods(
            period: Annotated[str, Field(description="对比周期：week（周对比）或 month（月对比）")] = "week",
            count: Annotated[int, Field(description="最近 N 期，>=1，默认 6")] = 6,
            sport: Annotated[str, Field(description="运动类型 run/swim/ride/strength/hike，默认 run")] = "run",
    ) -> dict[str, Any]:
        return compact(t_compare_periods(period, count, sport))

    @mcp.tool(description=(
        "两次训练对比：指标并排（距离/配速/心率/步频/步幅/触地/垂直振幅/功率/负荷/跑力）、"
        "逐公里分段对比，以及配速波动、心率漂移、停顿。"
        "activity_id_b 省略时自动找上一条同类型记录。"),
        structured_output=True)
    @_guard
    def compare_activities(
            activity_id: Annotated[str, Field(description="本次训练记录 id（字符串）")],
            activity_id_b: Annotated[str | None, Field(description="对比训练记录 id；省略时自动找上一条同类型记录")] = None,
    ) -> dict[str, Any]:
        return compact(t_compare_activities(activity_id, activity_id_b))

    @mcp.tool(description=(
        "PB 演进：按月最佳成绩累计取最小值，给出各距离当前 PB、达成日期和历次刷新。"
        "months 控制回扫月数（默认 36）。"),
        structured_output=True)
    @_guard
    def get_pb_progress(
            months: Annotated[int, Field(description="回扫月数（1~120），默认 36")] = 36,
            sport: Annotated[str, Field(description="运动类型 run/swim/ride/strength/hike，默认 run")] = "run",
    ) -> dict[str, Any]:
        return compact(t_get_pb_progress(months, sport))

    @mcp.tool(description=(
        "把单次训练导出为 GPX 或 TCX 文件（可导入 Strava / 佳明等），"
        "创建 ~/.rq-mcp/exports/activity_<id>.<fmt> 并返回文件路径与轨迹点数。"
        "纯室内/跑步机记录没有 GPS 时会报错。"),
        structured_output=True)
    @_guard
    def export_activity(
            activity_id: Annotated[str, Field(description="要导出的记录 id（字符串）")],
            fmt: Annotated[str, Field(description="导出格式：gpx 或 tcx，默认 gpx")] = "gpx",
    ) -> dict[str, Any]:
        return compact(t_export_activity(activity_id, fmt))

    @mcp.tool(name="login", description=(
        "打开 RQrun 登录窗口。用户说「登录 RQrun」，或任何工具返回未登录时调用。"
        "会弹出一个独立的浏览器窗口，用户在窗口里正常登录（密码/短信/微信扫码均可），"
        "登录成功后自动保存凭据，约 30 天免登。切换账号传 force=true。"),
        structured_output=True)
    @_guard
    def login(force: Annotated[bool, Field(description="强制重新登录（用于切换账号），默认 False")] = False,
              timeout_sec: Annotated[int, Field(description="等待登录的最长秒数（30~300），默认 120")] = 120) -> dict[str, Any]:
        ck = load_cookie()
        if ck and _cookie_valid(ck) and not force:
            exp = ""
            with contextlib.suppress(Exception):
                exp = json.loads(SESSION.read_text()).get("approx_expires") or ""
            return {"ok": True, "already": True,
                    "message": f"已是登录状态，无需重新登录（约可用至 {exp}）"}
        t = int(timeout_sec)
        if t < 30 or t > 300:
            raise RQError("timeout_sec 需在 30~300 之间")
        # 关键：MCP 的 stdio 用 stdout 传协议，do_login 的提示必须改走 stderr
        with contextlib.redirect_stdout(sys.stderr):
            rc = do_login(timeout_sec=t, force=force)
        return {"ok": rc == 0, "already": False,
                "message": "登录成功，凭据已保存（约 30 天有效）" if rc == 0 else "登录未完成，请重试（或延长 timeout_sec）"}

    @mcp.tool(name="render_chart", description=(
        "把训练数据画成图，直接以图片返回（不需要任何外部工具）。"
        "kind='activity' 画单次训练的每公里配速、心率、步频曲线（需 activity_id）；"
        "kind='route' 画单次训练的 GPS 路线示意图（需 activity_id，无 GPS 会报错）；"
        "kind='volume' 画近 N 周跑量柱状图（weeks 默认 10）。"))
    @_guard
    def render_chart(
            kind: Annotated[str, Field(description="图表类型：activity（分段曲线）/ route（GPS 路线）/ volume（周跑量）")] = "activity",
            activity_id: Annotated[str | None, Field(description="训练记录 id，kind 为 activity/route 时必填")] = None,
            weeks: Annotated[int, Field(description="kind='volume' 时统计的周数，默认 10")] = 10,
    ):
        from mcp.server.mcpserver import Image as MCPImage
        k = (kind or "activity").strip().lower()
        if k.startswith("route") or k in ("map", "路线", "轨迹"):
            if not activity_id:
                from mcp.server.mcpserver.tools.base import ToolError
                raise ToolError("kind='route' 需要 activity_id，请先用 list_activities 查到记录 id")
            png = _chart_route(str(activity_id))
        elif k.startswith("vol") or k in ("weeks", "跑量"):
            png = _chart_volume(int(weeks))
        else:
            if not activity_id:
                from mcp.server.mcpserver.tools.base import ToolError
                raise ToolError("kind='activity' 需要 activity_id，请先用 list_activities 查到记录 id")
            png = _chart_activity(str(activity_id))
        return MCPImage(data=png, format="png")

    return mcp


# ==========================================================================
# CLI
# ==========================================================================
def cmd_status() -> int:
    ck = load_cookie()
    if not ck:
        print("❌ 未登录。运行:  python3 rq_mcp.py login")
        return 1
    ok = _cookie_valid(ck)
    meta = {}
    with contextlib.suppress(Exception):
        meta = json.loads(SESSION.read_text())
    print("✅ 登录有效" if ok else "⚠️  凭据存在但已失效")
    print(f"   保存于: {meta.get('saved_at')}   预计到期: {meta.get('approx_expires')}")
    print(f"   凭据文件: {SESSION} (权限 {oct(SESSION.stat().st_mode)[-3:]})")
    if ok:
        try:
            d = t_get_profile()
            print(f"   最大心率 {d.get('最大心率')} / 静息 {d.get('静息心率')} / RQ币 {d.get('RQ币余额')}")
        except Exception as e:
            print(f"   (概览获取失败: {e})")
    return 0 if ok else 2


def cmd_update() -> int:
    """拉取最新代码并同步依赖（仅支持 git 克隆安装）。"""
    root = Path(__file__).resolve().parent
    if not (root / ".git").exists():
        print("❌ 当前目录不是 git 克隆，无法自动更新；请手动下载新版替换。")
        return 1
    print("⬇️  拉取最新代码…")
    r = subprocess.run(["git", "-C", str(root), "pull", "--ff-only"],
                       capture_output=True, text=True)
    if r.returncode != 0:
        print(f"❌ git pull 失败：{(r.stderr or r.stdout).strip()}")
        print("   如有本地未提交改动，请先处理后再试。")
        return 2
    print(r.stdout.strip() or "已是最新")
    print("📦 同步依赖…")
    deps = subprocess.run([sys.executable, "-m", "pip", "install", "-q", "-r",
                           str(root / "requirements.txt")])
    if deps.returncode != 0:
        print("❌ 依赖安装失败；可手动运行: ./.venv/bin/python -m pip install -r requirements.txt")
        return 3
    print("✅ 更新完成，请重启 AI 客户端使新版本生效")
    return 0


def _cli_render_chart(kind: str = "activity", activity_id: str | None = None,
                      weeks: int = 10) -> dict:
    """CLI 版 render_chart：把 PNG 存到当前目录 charts/ 下并返回路径。"""
    k = (kind or "activity").strip().lower()
    if k.startswith("route") or k in ("map", "路线", "轨迹"):
        if not activity_id:
            raise RQError("kind='route' 需要 activity_id")
        png, name = _chart_route(str(activity_id)), f"route_{activity_id}.png"
    elif k.startswith("vol") or k in ("weeks", "跑量"):
        png, name = _chart_volume(int(weeks)), f"volume_{weeks}.png"
    else:
        if not activity_id:
            raise RQError("kind='activity' 需要 activity_id")
        png, name = _chart_activity(str(activity_id)), f"activity_{activity_id}.png"
    out = Path.cwd() / "charts"
    out.mkdir(parents=True, exist_ok=True)
    path = out / name
    path.write_bytes(png)
    return {"ok": True, "文件": str(path)}


def _cli_login(force: bool = False, timeout_sec: int = 120) -> dict:
    ck = load_cookie()
    if ck and _cookie_valid(ck) and not force:
        return {"ok": True, "already": True, "message": "已是登录状态"}
    rc = do_login(timeout_sec=int(timeout_sec), force=force)
    return {"ok": rc == 0, "already": False}


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if not argv:
        build_server().run()
        return 0

    cmd = argv[0]
    try:
        if cmd in ("version", "--version", "-V"):
            print(f"rqrun_mcp {VERSION}")
            return 0
        if cmd == "update":
            return cmd_update()
        if cmd == "login":
            if "--manual" in argv:
                return do_login_manual()
            return do_login(force="--force" in argv)
        if cmd == "logout":
            clear_cookie()
            shutil.rmtree(PROFILE, ignore_errors=True)
            print("✅ 已清除本地凭据与登录配置")
            return 0
        if cmd == "status":
            return cmd_status()
        if cmd == "call":
            if len(argv) < 2:
                print("用法: python3 rq_mcp.py call <tool> [--args '{...}']")
                return 1
            tool = argv[1]
            args = {}
            if "--args" in argv:
                args = json.loads(argv[argv.index("--args") + 1])
            tools_map: dict[str, Callable[..., dict]] = {
                "get_profile": t_get_profile,
                "list_activities": t_list_activities,
                "get_activity": t_get_activity,
                "get_period_stats": t_get_period_stats,
                "get_training_status": t_get_training_status,
                "get_runlevel": t_get_runlevel,
                "get_intensity": t_get_intensity,
                "get_calendar": t_get_calendar,
                "compare_periods": t_compare_periods,
                "compare_activities": t_compare_activities,
                "get_pb_progress": t_get_pb_progress,
                "export_activity": t_export_activity,
                "render_chart": _cli_render_chart,
                "login": _cli_login,
            }
            fn = tools_map.get(tool)
            if not fn:
                print(f"未知工具: {tool}")
                return 1
            print(json.dumps(compact(fn(**args)), ensure_ascii=False, indent=1))
            return 0
        if cmd in ("serve", "mcp"):
            build_server().run()
            return 0
        print(__doc__)
        return 1
    except AuthRequiredError as e:
        print(f"❌ {e}")
        return 2
    except RQError as e:
        print(f"❌ {e}")
        return 3


if __name__ == "__main__":
    sys.exit(main())
