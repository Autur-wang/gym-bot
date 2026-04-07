"""Agent 模式 — 全自动每日预约

状态机：
  IDLE → COOKIE_CHECK → COOKIE_REFRESH → PRE_BOOK_WAIT → BOOKING → POST_BOOKING → NOTIFY → IDLE

时间线（以 11:00 唤醒为例）：
  11:00  检查/刷新 Cookie（headless 自动登录）
  11:00  如需验证码 → 通知用户（Electron 弹窗 / webhook）
  12:15  再次验证 Cookie 有效性
  12:29  测速 + 查询场地 + 构造请求
  12:30  预发抢票
  12:30  后处理（同行人 + 支付）
  12:31  通知结果
  次日循环

用法：
  python3 agent.py           # 前台运行
  python3 agent.py --oneshot  # 跑一次就退出（适合 cron）

Electron 集成：
  Electron spawn 这个进程，读 .agent_state.json 显示状态
  当 needs_human_login=true 时，Electron 自动弹登录窗口
"""

import logging
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta

from agent_state import AgentState
from auth import AuthClient, AuthError
from booking import BookingClient
from config import AppConfig
from scheduler import wait_until, measure_latency
import notify

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s - %(message)s",
)
logger = logging.getLogger("agent")


class AgentDaemon:
    def __init__(self, cfg: AppConfig):
        self.cfg = cfg
        self.state = AgentState.load()
        self.session = None
        self.auth = AuthClient(service_url=cfg.booking.service_url)

    # ─── 主循环 ─────────────────────────────────────────

    def run(self, oneshot: bool = False):
        logger.info("Agent 启动")

        # macOS 防休眠：caffeinate 绑定当前 PID，进程退出自动解除
        caffeinate = None
        if not oneshot and sys.platform == "darwin":
            try:
                caffeinate = subprocess.Popen(
                    ["caffeinate", "-i", "-s", "-w", str(os.getpid())]
                )
                logger.info(f"防休眠已启用 (caffeinate pid={caffeinate.pid})")
            except FileNotFoundError:
                logger.warning("caffeinate 不可用，跳过防休眠")

        try:
            while True:
                try:
                    self._daily_cycle()
                except Exception as e:
                    logger.error(f"Agent 异常: {e}")
                    self.state.add_error(str(e))
                    self.state.consecutive_failures += 1
                    self.state.save()

                if oneshot:
                    logger.info("单次模式，退出")
                    break

                self._sleep_until_tomorrow()
        finally:
            if caffeinate:
                caffeinate.terminate()
                logger.info("防休眠已释放")

    def _daily_cycle(self):
        today = datetime.now().strftime("%Y-%m-%d")
        booking_date = (datetime.now() + timedelta(days=1)).strftime("%Y-%m-%d")

        # 防止重复预约
        if self.state.last_booking_date == booking_date:
            logger.info(f"今天已预约过 {booking_date}，跳过")
            return

        self.state.reset_today(today)
        self.state.phase = "cookie_check"
        self.state.save()
        logger.info(f"开始今日周期: 预约 {booking_date}")

        # ── Phase 1: Cookie ──
        if not self._ensure_cookie():
            self.state.today_status = "failed"
            self.state.phase = "failed"
            self.state.consecutive_failures += 1
            self.state.save()
            notify.send(self.cfg.notify.webhook_url, f"❌ Cookie 获取失败，今日无法预约")
            return

        self.state.today_status = "cookie_ok"
        self.state.phase = "waiting"
        self.state.save()

        # ── Phase 2: 等到 12:15 再验证 ──
        self._wait_for_time(self.cfg.agent.cookie_check_time)

        if not self._verify_cookie():
            logger.warning("12:15 Cookie 失效，紧急刷新...")
            if not self._ensure_cookie():
                self.state.today_status = "failed"
                self.state.phase = "failed"
                self.state.save()
                notify.send(self.cfg.notify.webhook_url, "❌ Cookie 紧急刷新失败")
                return

        # ── Phase 3: 预备 ──
        client = BookingClient(
            session=self.session,
            username=self.cfg.user.username,
            real_name=self.cfg.user.real_name,
            phone=self.cfg.user.phone,
        )

        # 测速
        latency = measure_latency(
            self.session,
            "https://ehall.szu.edu.cn/qljfwapp/sys/lwSzuCgyy/index.do",
        )
        advance_ms = latency + 10

        # 查场地
        venues = client.query_all_hours(
            date=booking_date,
            hours=self.cfg.booking.preferred_hours,
            sport_code=self.cfg.booking.sport_code,
            campus_code=self.cfg.booking.campus_code,
        )
        if self.cfg.booking.preferred_venue_names:
            venues = BookingClient.filter_by_venue_names(
                venues, self.cfg.booking.preferred_venue_names
            )

        if not venues:
            self.state.today_status = "failed"
            self.state.phase = "failed"
            self.state.add_error("没有可用场地")
            self.state.save()
            notify.send(self.cfg.notify.webhook_url, f"❌ {booking_date} 没有可用场地")
            return

        logger.info(f"找到 {len(venues)} 个可用场地")

        # ── Phase 4: 抢票 ──
        self.state.phase = "booking"
        self.state.save()

        result = client.book_prefire(
            venues,
            open_time_str=self.cfg.booking.open_time,
            advance_ms=advance_ms,
            burst_count=10,
            burst_interval_ms=20,
        )

        if not result:
            self.state.today_status = "failed"
            self.state.phase = "failed"
            self.state.consecutive_failures += 1
            self.state.save()
            notify.send(self.cfg.notify.webhook_url, f"❌ {booking_date} 预约失败")
            return

        msg = f"✅ 预约成功！{result.display} ({booking_date})"
        logger.info(msg)

        self.state.today_status = "booked"
        self.state.last_booking_date = booking_date
        self.state.last_booking_result = result.display
        self.state.consecutive_failures = 0

        # ── Phase 5: 后处理 ──
        self.state.phase = "post_booking"
        self.state.save()

        need_post = self.cfg.companions.ids or (
            self.cfg.payment.auto_pay and self.cfg.payment.password
        )
        if need_post:
            try:
                from post_booking import run_post_booking
                pb = run_post_booking(
                    session=self.session,
                    companion_ids=self.cfg.companions.ids or [],
                    payment_password=(
                        self.cfg.payment.password if self.cfg.payment.auto_pay else ""
                    ),
                    headless=True,
                )
                if pb.companions_detail:
                    msg += f"\n同行人: {pb.companions_detail}"
                if pb.payment_detail:
                    msg += f"\n支付: {pb.payment_detail}"
            except Exception as e:
                logger.error(f"后处理异常: {e}")
                msg += f"\n⚠️ 后处理失败: {e}"

        # ── Phase 6: 通知 ──
        self.state.phase = "idle"
        self.state.save()
        notify.send(self.cfg.notify.webhook_url, msg)
        logger.info("今日周期完成")

    # ─── Cookie 管理（分层策略）────────────────────────

    def _ensure_cookie(self) -> bool:
        """
        分层获取 Cookie：
          Tier 1: 缓存有效 → 直接用
          Tier 2: Headless 自动登录（无验证码时能过）
          Tier 3: 通知用户手动登录，轮询等待
        """
        # Tier 1: 缓存
        if self._verify_cookie():
            logger.info("Cookie 缓存有效")
            return True

        # Tier 2: Headless 自动登录
        logger.info("尝试 headless 自动登录...")
        if self._headless_login():
            return True

        # Tier 3: 请求人工介入
        logger.warning("需要人工登录（验证码）")
        self.state.needs_human_login = True
        self.state.save()
        notify.send(
            self.cfg.notify.webhook_url,
            "⚠️ 需要手动登录！请打开 App 或访问 Cookie 服务完成登录"
        )

        # 轮询等 Cookie 到达（最多等到 12:25）
        deadline = self._today_time(self.cfg.booking.open_time) - timedelta(minutes=5)
        while datetime.now() < deadline:
            time.sleep(10)
            self.state.save()  # heartbeat
            if self._verify_cookie():
                logger.info("收到有效 Cookie！")
                self.state.needs_human_login = False
                self.state.save()
                return True

        logger.error("等待超时，未收到有效 Cookie")
        self.state.needs_human_login = False
        self.state.save()
        return False

    def _headless_login(self) -> bool:
        """Headless Playwright 登录，遇到验证码返回 False"""
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            logger.warning("Playwright 未安装，跳过 headless 登录")
            return False

        login_url = (
            f"{self.auth.CAS_BASE}/login?service={self.auth.service_url}"
        )

        try:
            with sync_playwright() as p:
                browser = p.chromium.launch(
                    headless=True,
                    args=["--disable-blink-features=AutomationControlled"],
                )
                context = browser.new_context(locale="zh-CN")
                context.add_init_script(
                    "Object.defineProperty(navigator,'webdriver',{get:()=>undefined})"
                )
                page = context.new_page()

                page.goto(login_url, wait_until="networkidle", timeout=15000)
                page.fill("#username", self.cfg.user.username)
                page.fill("#password", self.cfg.user.password)

                # 检测验证码
                time.sleep(1)
                for sel in ["#sliderCaptchaDiv", ".slide-verify", ".captcha"]:
                    try:
                        el = page.query_selector(sel)
                        if el and el.is_visible():
                            logger.info("检测到验证码，headless 无法处理")
                            browser.close()
                            return False
                    except Exception:
                        continue

                # 自动点登录
                page.keyboard.press("Enter")

                # 等跳转
                try:
                    page.wait_for_url(
                        lambda url: "authserver" not in url, timeout=15000
                    )
                except Exception:
                    browser.close()
                    return False

                # 提取 Cookie
                for c in context.cookies():
                    self.auth.session.cookies.set(
                        c["name"], c["value"],
                        domain=c.get("domain", ""),
                        path=c.get("path", "/"),
                    )
                self.auth._save_cookies()
                self.session = self.auth.session
                self.state.last_cookie_refresh = time.time()

                browser.close()
                logger.info("Headless 登录成功")
                return True

        except Exception as e:
            logger.warning(f"Headless 登录异常: {e}")
            return False

    def _verify_cookie(self) -> bool:
        """验证当前 Cookie 是否有效"""
        if self.auth._load_cookies() and self.auth._verify_session():
            self.session = self.auth.session
            return True
        return False

    # ─── 时间工具 ───────────────────────────────────────

    def _today_time(self, time_str: str) -> datetime:
        today = datetime.now().strftime("%Y-%m-%d")
        return datetime.strptime(f"{today} {time_str}", "%Y-%m-%d %H:%M:%S")

    def _wait_for_time(self, time_str: str):
        target = self._today_time(time_str)
        now = datetime.now()
        if now >= target:
            return
        secs = (target - now).total_seconds()
        logger.info(f"等待到 {time_str}（{secs:.0f} 秒）")
        # 每 60 秒发一次 heartbeat
        while datetime.now() < target:
            self.state.save()
            remaining = (target - datetime.now()).total_seconds()
            time.sleep(min(remaining, 60))

    def _sleep_until_tomorrow(self):
        """睡到明天的 wake_time"""
        tomorrow = datetime.now() + timedelta(days=1)
        wake = datetime.strptime(
            f"{tomorrow.strftime('%Y-%m-%d')} {self.cfg.agent.wake_time}",
            "%Y-%m-%d %H:%M:%S",
        )
        secs = (wake - datetime.now()).total_seconds()
        if secs < 0:
            secs = 0
        logger.info(f"下次唤醒: {wake}（{secs / 3600:.1f} 小时后）")
        self.state.phase = "idle"
        self.state.save()

        while datetime.now() < wake:
            self.state.save()
            remaining = (wake - datetime.now()).total_seconds()
            time.sleep(min(remaining, 300))  # 每 5 分钟 heartbeat


# ─── 入口 ──────────────────────────────────────────────

if __name__ == "__main__":
    cfg = AppConfig.load("config.yaml")

    if not cfg.user.username or not cfg.user.password:
        logger.error("请先配置账号密码")
        sys.exit(1)

    daemon = AgentDaemon(cfg)
    daemon.run(oneshot="--oneshot" in sys.argv)
