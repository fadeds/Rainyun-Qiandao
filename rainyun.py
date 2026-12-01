#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# name: 雨云自动签到
# cron: 44 8,21 * * *
"""
雨云（Rainyun）每日签到 / 积分管理脚本（新版）

2026-12 改版说明：
  雨云把腾讯点选验证码换成了 Cap（cap.rainyun.cn），一次验证由 4 道 hashwx
  计算题 + 1 道 instrumentation（浏览器行为采集）组成，且签名与真实浏览器环境
  绑定。纯 requests / 打码接口已经无法通过，因此本脚本改为用 DrissionPage 驱动
  **headless Chromium** 在真实页面里完成登录与签到，行为与真人浏览器一致。
  实测：headless + 正常 UA + window-size 可以通过校验并拿到 cap_token。

依赖：
  pip install DrissionPage
  系统需要 Chromium / Chrome（青龙请参考文件末尾的部署说明）

环境变量：
  RAINYUN=账号1#密码1@账号2#密码2      多账号用 @ 分隔，账号密码用 # 分隔
  RAINYUN_USER / RAINYUN_PASS         单账号方式
  CHECKIN_REWARD=point|ticket         签到领「积分(point, 500分)」或「抽奖券(ticket)」，默认 point
  HEADLESS=1                          1=headless 静默（默认），0=显示浏览器窗口调试
  CHROME_PATH=/usr/bin/chromium       浏览器路径，留空自动查找
  ACCOUNT_DELAY=10                    账号之间的等待秒数（默认 10 秒，带随机抖动）
  WITHDRAW_ENABLE=0                   是否顺带提现，默认关闭
  WITHDRAW_POINTS=60000               提现积分数
  WITHDRAW_MIN_POINTS=60000           积分余额达到多少才提现
  WITHDRAW_TARGET=alipay              提现方式（alipay / wechat ...）
"""

import os
import random
import sys
import tempfile
import time
import traceback

try:
    from DrissionPage import ChromiumPage, ChromiumOptions
except ImportError:
    print("[FATAL] 缺少依赖，请先执行：pip install DrissionPage")
    sys.exit(1)

# ----------------------------------------------------------------------------
# 常量
# ----------------------------------------------------------------------------
LOGIN_URL = "https://app.rainyun.com/auth/login"
EARN_URL = "https://app.rainyun.com/account/reward/earn"
DASHBOARD_URL = "https://app.rainyun.com/dashboard"
API_BASE = "https://api.v2.rainyun.com"
CAP_ENDPOINT = "https://cap.rainyun.cn/d70bd4ba88/"

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/147.0.0.0 Safari/537.36")

ERR_CAPTCHA = 10004          # 需要人机验证
ERR_LOGIN_FAIL = 30012       # 账号密码错误
ERR_NOT_LOGIN = 30002        # 未登录

REWARD_POINTS = 500


def env_int(key, default):
    try:
        return int(str(os.environ.get(key, default)).strip())
    except Exception:
        return default


def env_bool(key, default=False):
    v = str(os.environ.get(key, "1" if default else "0")).strip().lower()
    return v in ("1", "true", "yes", "on")


CHECKIN_REWARD = (os.environ.get("CHECKIN_REWARD", "point") or "point").strip().lower()
if CHECKIN_REWARD in ("券", "抽奖券", "coupon"):
    CHECKIN_REWARD = "ticket"
elif CHECKIN_REWARD in ("积分", "score", "points"):
    CHECKIN_REWARD = "point"
if CHECKIN_REWARD not in ("point", "ticket"):
    CHECKIN_REWARD = "point"

HEADLESS = env_bool("HEADLESS", True)
CHROME_PATH = (os.environ.get("CHROME_PATH", "") or "").strip()
ACCOUNT_DELAY = env_int("ACCOUNT_DELAY", 10)
WITHDRAW_ENABLE = env_bool("WITHDRAW_ENABLE", False)
WITHDRAW_POINTS = env_int("WITHDRAW_POINTS", 60000)
WITHDRAW_MIN_POINTS = env_int("WITHDRAW_MIN_POINTS", 60000)
WITHDRAW_TARGET = (os.environ.get("WITHDRAW_TARGET", "alipay") or "alipay").strip()

LOG_PREFIX = "[雨云]"


def log(msg, level="INFO"):
    print(f"{LOG_PREFIX} [{level}] {msg}", flush=True)


def find_chrome():
    if CHROME_PATH and os.path.exists(CHROME_PATH):
        return CHROME_PATH
    candidates = [
        "/usr/bin/chromium", "/usr/bin/chromium-browser", "/usr/bin/google-chrome",
        "/usr/bin/google-chrome-stable", "/opt/chrome/chrome", "/opt/google/chrome/chrome",
        "/snap/bin/chromium",
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    ]
    for p in candidates:
        if os.path.exists(p):
            return p
    return ""


# ----------------------------------------------------------------------------
# 浏览器封装
# ----------------------------------------------------------------------------
class RainyunBrowser:
    """一个浏览器实例复用到底，每个账号只清 cookie，省去反复启动的开销。"""

    def __init__(self):
        path = find_chrome()
        if not path:
            raise RuntimeError("未找到 Chromium/Chrome，请设置环境变量 CHROME_PATH")
        co = ChromiumOptions().set_browser_path(path)
        co.headless(HEADLESS)
        co.set_argument("--no-first-run")
        co.set_argument("--no-default-browser-check")
        co.set_argument("--lang=zh-CN")
        co.set_argument("--window-size=1280,900")
        co.set_argument("--no-sandbox")             # docker / CI 必须
        co.set_argument("--disable-dev-shm-usage")  # CI 内存小、/dev/shm 有限
        co.set_argument("--disable-gpu")
        co.set_argument("--disable-software-rasterizer")
        co.set_argument("--disable-blink-features=AutomationControlled")
        co.set_user_agent(UA)                       # 关键：避免 HeadlessChrome UA
        # 用临时目录当浏览器配置目录，避免无写权限
        user_dir = os.environ.get("BROWSER_DATA_DIR", "").strip()
        if not user_dir:
            user_dir = os.path.join(tempfile.gettempdir(), f"ry_{os.getpid()}")
        co.set_user_data_path(user_dir)
        self.page = ChromiumPage(co)

    # ---------------- 基础 ----------------
    def quit(self):
        try:
            self.page.quit()
        except Exception:
            pass

    def clear_cookies(self):
        try:
            self.page.run_cdp("Network.clearBrowserCookies")
        except Exception:
            pass

    def js(self, script, timeout=None):
        return self.page.run_js(script, timeout=timeout) if timeout else self.page.run_js(script)

    def api_get(self, path):
        """在页面上下文里调用接口，cookie / CSRF 天然正确。"""
        return self.js(f"""
            return (async () => {{
                try {{
                    const r = await fetch('{API_BASE}{path}', {{credentials:'include'}});
                    const t = await r.text();
                    try {{ return {{status: r.status, body: JSON.parse(t)}}; }}
                    catch(e) {{ return {{status: r.status, body: t}}; }}
                }} catch(e) {{ return {{status: -1, body: String(e)}}; }}
            }})();
        """)

    def api_post(self, path, payload):
        payload_js = "JSON.stringify(" + _py_to_js(payload) + ")"
        return self.js(f"""
            return (async () => {{
                try {{
                    const csrf = (document.cookie.match(/X-CSRF-Token=([^;]+)/)||[])[1] || '';
                    const r = await fetch('{API_BASE}{path}', {{
                        method:'POST', credentials:'include',
                        headers: {{'content-type':'application/json','X-CSRF-Token':csrf}},
                        body: {payload_js}
                    }});
                    const t = await r.text();
                    try {{ return {{status: r.status, body: JSON.parse(t)}}; }}
                    catch(e) {{ return {{status: r.status, body: t}}; }}
                }} catch(e) {{ return {{status: -1, body: String(e)}}; }}
            }})();
        """)

    # ---------------- 人机验证（Cap） ----------------
    def _widget_exists(self):
        try:
            return bool(self.page.run_js(
                "return document.querySelector('cap-widget') ? '1' : '';"))
        except Exception:
            return False

    def _click_widget(self, retries=3):
        """
        点击 Cap 验证控件的勾选框。
        注意：DrissionPage 的 mouse 坐标用的是「页面坐标」，需要加上 scrollY，
        否则会点到控件上方（这是之前点不动的原因）。
        """
        for attempt in range(retries):
            t = self.js("""
                const w = document.querySelector('cap-widget');
                const sr = w && w.shadowRoot;
                if (!sr) return null;
                const cb = sr.querySelector('.captcha-trigger') || sr.querySelector('.checkbox');
                if (!cb) return null;
                const r = cb.getBoundingClientRect();
                return [Math.round(r.x + r.width / 2), Math.round(r.y + r.height / 2), scrollY];
            """)
            if not t:
                time.sleep(0.5)
                continue
            x, y, sy = t
            try:
                self.page.actions.move_to((x, y + sy)).click()
            except Exception as e:
                log(f"点击验证控件异常：{e}", "WARN")
                time.sleep(0.5)
                continue
            # 等验证结果
            for _ in range(24):
                time.sleep(0.7)
                if not self._widget_exists():
                    return True                      # 控件关闭 = 已出结果
                state = self.js("""
                    const w=document.querySelector('cap-widget');
                    return w ? (w.getAttribute('data-state')||'') : 'gone';
                """)
                if state in ("error", "blocked"):
                    log(f"验证控件返回 {state}，重试", "WARN")
                    break
            if not self._widget_exists():
                return True
        return not self._widget_exists()

    def _solve_captcha_if_any(self, wait_seconds=12, label="验证"):
        """等控件出现 -> 点它。没有控件直接返回 True（说明没触发风控）。"""
        for _ in range(wait_seconds):
            time.sleep(0.8)
            if self._widget_exists():
                log(f"触发人机验证，正在自动通过（{label}）")
                return self._click_widget()
        return True

    # ---------------- 业务 ----------------
    def get_user(self):
        r = self.api_get("/user/")
        body = r.get("body") if isinstance(r, dict) else None
        if isinstance(body, dict) and body.get("code") == 200:
            return body.get("data") or {}
        return None

    def login(self, user, pwd):
        self.clear_cookies()
        self.page.get(LOGIN_URL)
        time.sleep(1.0)
        try:
            self.page.ele('css:input[name="login-field"]', timeout=8).input(user)
            self.page.ele('css:input[name="login-password"]', timeout=8).input(pwd)
        except Exception:
            return False, "登录表单未加载出来"
        time.sleep(0.3)
        btn = self.page.ele("xpath://button[contains(normalize-space(.),'登')]", timeout=5)
        if not btn:
            return False, "找不到登录按钮"
        btn.click()

        # 登录会先不带 cap_token 提交一次，返回 10004 才弹验证；这里两边都等：
        # 一旦出现验证控件就点，一旦已经登录成功就立刻返回（不用干等）
        solved = False
        deadline = time.time() + 15
        while time.time() < deadline:
            if self._widget_exists():
                log("触发人机验证，正在自动通过（登录）")
                solved = self._click_widget()
                break
            if self.get_user():
                solved = True
                break
            time.sleep(0.8)

        for _ in range(6):
            if self.get_user():
                break
            time.sleep(0.8)

        data = self.get_user()
        if not data:
            return False, "登录失败（账号密码错误或触发风控）"
        if str(data.get("Name", "")).lower() != str(user).lower():
            return False, f"登录到了其它账号：{data.get('Name')}"
        return True, f"登录成功（积分 {data.get('Points')}）"

    def task_status(self):
        """返回 (是否已签到, 任务信息)"""
        r = self.api_get("/user/reward/tasks")
        body = r.get("body") if isinstance(r, dict) else None
        if not isinstance(body, dict) or body.get("code") != 200:
            return None, None
        for t in (body.get("data") or []):
            if (t.get("Name") or "").strip() == "每日签到":
                return (t.get("Status") == 2), t
        return None, None

    def checkin(self, reward="point"):
        done, task = self.task_status()
        if done is None:
            return False, "读不到签到任务状态", None
        if done:
            return True, "今日已签到", None

        self.page.get(EARN_URL)
        time.sleep(2.0)
        badge = self.page.ele("css:button.daily-check-in-task", timeout=8)
        if not badge:
            # 页面没渲染出来时，退化为直接调接口（带 token 的情况很少见）
            return False, "签到入口未出现", None
        badge.click()
        time.sleep(1.2)

        icon_cls = "daily-check-in__icon--point" if reward == "point" else "daily-check-in__icon--ticket"
        btn = self.page.ele(
            f'xpath://button[contains(@class,"daily-check-in__reward")]'
            f'[.//span[contains(@class,"{icon_cls}")]]', timeout=8)
        if not btn:
            # 只有一种奖励时直接点第一个
            btn = self.page.ele('xpath://button[contains(@class,"daily-check-in__reward")]', timeout=5)
        if not btn:
            return False, "找不到奖励选择按钮", None

        try:
            self.page.listen.start("user/reward/tasks")
        except Exception:
            pass
        btn.click()
        # 等控件出现并点击；控件一出现就点，不等满
        widget_seen = False
        for _ in range(10):
            time.sleep(0.7)
            if self._widget_exists():
                widget_seen = True
                break
        if widget_seen:
            log("触发人机验证，正在自动通过（签到）")
            if not self._click_widget():
                log("人机验证未通过", "WARN")

        # 以接口状态为准，最多等 8 秒确认
        done2 = False
        for _ in range(10):
            done2, _ = self.task_status()
            if done2:
                break
            time.sleep(0.8)
        if done2:
            data = self.get_user() or {}
            return True, f"签到成功（{'积分' if reward == 'point' else '抽奖券'}），当前积分 {data.get('Points')}", data
        return False, "签到请求未成功（可能验证未通过）", None

    def withdraw(self, points, target):
        data = self.get_user() or {}
        cur = data.get("Points") or 0
        if cur < WITHDRAW_MIN_POINTS:
            return None, f"积分不足（{cur} < {WITHDRAW_MIN_POINTS}），跳过提现"
        r = self.api_post("/user/reward/withdraw", {"points": points, "target": target})
        body = r.get("body") if isinstance(r, dict) else None
        if isinstance(body, dict) and body.get("code") == 200:
            return True, f"提现申请已提交（{points} 积分 → {target}）"
        msg = body.get("message") if isinstance(body, dict) else body
        return False, f"提现失败：{msg}"


def _py_to_js(obj):
    """把 dict 转成 JS 字面量（避免 json.dumps 的转义问题）"""
    import json
    return json.dumps(obj, ensure_ascii=False)


# ----------------------------------------------------------------------------
# 账号解析
# ----------------------------------------------------------------------------
def parse_accounts():
    raw = (os.environ.get("RAINYUN", "") or "").strip()
    if raw:
        accounts = []
        for item in raw.split("@"):
            item = item.strip()
            if not item:
                continue
            if "#" in item:
                user, _, pwd = item.partition("#")
            elif ":" in item:
                user, _, pwd = item.partition(":")
            else:
                log(f"账号格式不对，已跳过：{item}", "WARN")
                continue
            accounts.append((user.strip(), pwd.strip()))
        return accounts
    if os.environ.get("RAINYUN_USER") and os.environ.get("RAINYUN_PASS"):
        return [(os.environ["RAINYUN_USER"].strip(), os.environ["RAINYUN_PASS"].strip())]
    return []


def mask(user):
    if len(user) <= 3:
        return user
    return user[:2] + "*" * (len(user) - 3) + user[-1]


# ----------------------------------------------------------------------------
# 主流程
# ----------------------------------------------------------------------------
def main():
    accounts = parse_accounts()
    if not accounts:
        log("没有读到账号，请设置环境变量 RAINYUN=账号#密码@账号#密码", "ERROR")
        return 1

    log(f"共 {len(accounts)} 个账号，签到奖励：{'积分' if CHECKIN_REWARD == 'point' else '抽奖券'}")
    log(f"浏览器模式：{'headless' if HEADLESS else '有窗口'}")

    try:
        browser = RainyunBrowser()
    except Exception as e:
        log(f"浏览器启动失败：{e}", "ERROR")
        return 1

    ok_count = 0
    fail_count = 0
    results = []
    try:
        for idx, (user, pwd) in enumerate(accounts, 1):
            log(f"—— [{idx}/{len(accounts)}] {mask(user)} ——")
            item = {"user": mask(user), "ok": False, "msg": ""}
            try:
                # 登录：失败自动重试一次（验证偶发失败、网络抖动都靠这个兜底）
                ok, msg = browser.login(user, pwd)
                if not ok:
                    log(f"{msg}，5 秒后重试一次", "WARN")
                    time.sleep(5)
                    ok, msg = browser.login(user, pwd)
                if not ok:
                    log(msg, "ERROR")
                    item["msg"] = msg
                    fail_count += 1
                    results.append(item)
                    continue
                log(msg)

                ok2, msg2, data = browser.checkin(CHECKIN_REWARD)
                if not ok2:
                    log(f"{msg2}，重试一次", "WARN")
                    time.sleep(3)
                    ok2, msg2, data = browser.checkin(CHECKIN_REWARD)
                if ok2:
                    log(msg2, "SUCCESS")
                    item["ok"] = True
                    item["msg"] = msg2
                    ok_count += 1
                else:
                    log(msg2, "ERROR")
                    item["msg"] = msg2
                    fail_count += 1

                if WITHDRAW_ENABLE and item["ok"]:
                    w_ok, w_msg = browser.withdraw(WITHDRAW_POINTS, WITHDRAW_TARGET)
                    if w_ok is not None:
                        log(w_msg, "SUCCESS" if w_ok else "WARN")
            except Exception:
                log("处理异常：\n" + traceback.format_exc(), "ERROR")
                item["msg"] = "运行异常"
                fail_count += 1
            results.append(item)

            if idx < len(accounts):
                delay = ACCOUNT_DELAY + random.randint(0, 5)
                log(f"等待 {delay} 秒后处理下一个账号")
                time.sleep(delay)
    finally:
        browser.quit()

    log("=" * 46)
    for r in results:
        flag = "✅" if r["ok"] else "❌"
        log(f"{flag} {r['user']}：{r['msg']}")
    log(f"合计：成功 {ok_count}，失败 {fail_count}")

    write_step_summary(results, ok_count, fail_count)
    return 0 if fail_count == 0 else 1


def write_step_summary(results, ok_count, fail_count):
    """GitHub Actions 运行结果写进 Job Summary，方便手机上看。"""
    path = os.environ.get("GITHUB_STEP_SUMMARY", "").strip()
    if not path:
        return
    try:
        lines = [
            "## 雨云每日签到",
            "",
            f"- 时间：{time.strftime('%Y-%m-%d %H:%M:%S')}",
            f"- 奖励：{'积分(500)' if CHECKIN_REWARD == 'point' else '抽奖券'}",
            f"- 结果：成功 **{ok_count}** / 失败 **{fail_count}**",
            "",
            "| 账号 | 结果 | 说明 |",
            "| --- | --- | --- |",
        ]
        for r in results:
            lines.append(f"| {r['user']} | {'✅' if r['ok'] else '❌'} | {r['msg']} |")
        with open(path, "a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
    except Exception as e:
        log(f"写 Job Summary 失败：{e}", "WARN")


if __name__ == "__main__":
    sys.exit(main())

# ============================================================================
# GitHub Actions 部署（推荐：不需要本地算力，跑在 GitHub 机器上）
# ----------------------------------------------------------------------------
# 仓库结构：
#   rainyun.py                       本脚本
#   .github/workflows/rainyun.yml    定时任务（另附）
#
# 1) 仓库 Settings → Secrets and variables → Actions → New repository secret
#      名称：RAINYUN
#      值  ：账号1#密码1@账号2#密码2      （多账号用 @ 分隔）
#      密码里如果含 # 或 @，改用 "账号:密码" 这种分隔写法
#
# 2) 可选：在 Variables（不是 Secrets）里加 CHECKIN_REWARD=ticket 领抽奖券
#
# 3) Actions 页签点 “Rainyun Checkin” → Run workflow 手动跑一次验证
#
# 4) 说明：
#   · 定时用 UTC，北京时间 08:44 / 21:44 = UTC 00:44 / 13:44，见 yml 里的 cron
#   · 脚本在 CI 里跑时 HEADLESS 必须为 1（yml 已设置）
#   · 全部逻辑在真实浏览器页面里完成，无需任何打码 / OCR / AI 接口
#   · 每个账号约 10 秒，20 个账号约 4~5 分钟，远低于 Actions 单 Job 6 小时上限
# ============================================================================
