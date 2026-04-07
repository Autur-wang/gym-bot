"""
深大体育馆自动预约

用法：
  export GYM_USERNAME=学号 GYM_PASSWORD=密码
  export GYM_USER_REAL_NAME=姓名 GYM_PHONE=手机号
  python main.py              # 等到 12:30 自动抢
  python main.py --now        # 立即抢（不等 12:30）
  python main.py --debug      # 只查询不预约
  python main.py --agent      # Agent 模式（全自动每日循环）

第一次跑会弹浏览器让你登录，之后 2 小时内直接用缓存 Cookie。
"""

import logging
import sys

from auth import AuthClient, AuthError
from booking import BookingClient
from config import AppConfig
from scheduler import wait_until
import notify

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s - %(message)s",
)
logger = logging.getLogger("gym_bot")


def main():
    # Agent 模式
    if "--agent" in sys.argv:
        cfg = AppConfig.load("config.yaml")
        from agent import AgentDaemon
        daemon = AgentDaemon(cfg)
        daemon.run(oneshot="--oneshot" in sys.argv)
        return

    debug_mode = "--debug" in sys.argv
    skip_wait = "--now" in sys.argv
    post_debug = "--post-debug" in sys.argv

    # 1. 加载配置
    cfg = AppConfig.load("config.yaml")

    if not cfg.user.username or not cfg.user.password:
        logger.error("请设置账号密码（环境变量或 config.yaml）")
        sys.exit(1)

    campus_name = "粤海" if cfg.booking.campus_code == "1" else "丽湖"
    logger.info(f"用户: {cfg.user.username} | 校区: {campus_name}")

    # 2. 登录（缓存优先，失败弹浏览器）
    try:
        auth = AuthClient(service_url=cfg.booking.service_url)
        session = auth.login(cfg.user.username, cfg.user.password)
    except AuthError as e:
        logger.error(f"登录失败: {e}")
        notify.send(cfg.notify.webhook_url, f"❌ 登录失败: {e}")
        sys.exit(1)

    # 3. 验证 session
    client = BookingClient(
        session=session,
        username=cfg.user.username,
        real_name=cfg.user.real_name,
        phone=cfg.user.phone,
    )
    if not client.validate_session():
        logger.error("Session 无效，请检查登录状态")
        sys.exit(1)

    # 4. 目标日期
    date = cfg.booking.target_date
    if date == "auto":
        from datetime import datetime, timedelta
        date = (datetime.now() + timedelta(days=1)).strftime("%Y-%m-%d")
    logger.info(f"目标日期: {date} | 放票: {cfg.booking.open_time}")

    # 5. 调试模式
    if debug_mode:
        logger.info("=== 调试模式：只查询 ===")
        import json
        for hr in cfg.booking.preferred_hours:
            parts = hr.split("-")
            if len(parts) == 2:
                raw = client.debug_query_raw(date, parts[0], parts[1])
                print(json.dumps(raw, ensure_ascii=False, indent=2)[:3000])
        return

    # 6. 测速（算出提前多少毫秒发请求）
    from scheduler import measure_latency
    latency = measure_latency(
        session,
        "https://ehall.szu.edu.cn/qljfwapp/sys/lwSzuCgyy/index.do",
    )
    # 提前量 = 网络延迟 + 10ms 余量
    advance_ms = latency + 10

    # 7. 提前查询场地（12:30 前就能查到明天有哪些场地）
    venues = client.query_all_hours(
        date=date,
        hours=cfg.booking.preferred_hours,
        sport_code=cfg.booking.sport_code,
        campus_code=cfg.booking.campus_code,
    )
    if cfg.booking.preferred_venue_names:
        venues = BookingClient.filter_by_venue_names(
            venues, cfg.booking.preferred_venue_names
        )
    if not venues:
        msg = f"❌ {date} 没有可用场地"
        logger.warning(msg)
        notify.send(cfg.notify.webhook_url, msg)
        sys.exit(1)

    logger.info(f"找到 {len(venues)} 个可用场地")
    for v in venues[:10]:
        logger.info(f"  → {v.display}")

    # 8. 抢票
    if skip_wait:
        # --now 模式：直接并发抢
        logger.info("跳过等待，直接抢（--now）")
        result = client.book_concurrent(
            venues,
            max_workers=cfg.booking.concurrent_attempts,
            max_retries=cfg.booking.max_retries,
        )
    else:
        # 正常模式：预发抢票（提前 advance_ms 毫秒开始发）
        result = client.book_prefire(
            venues,
            open_time_str=cfg.booking.open_time,
            advance_ms=advance_ms,
            burst_count=10,
            burst_interval_ms=20,
        )
    if not result:
        msg = f"❌ {date} 预约失败"
        logger.warning(msg)
        notify.send(cfg.notify.webhook_url, msg)
        sys.exit(1)

    msg = f"✅ 预约成功！{result.display} ({date})"
    logger.info(msg)

    # 9. 后处理（同行人 + 支付）
    need_post = cfg.companions.ids or (cfg.payment.auto_pay and cfg.payment.password)
    if need_post:
        from post_booking import run_post_booking
        pb = run_post_booking(
            session=session,
            companion_ids=cfg.companions.ids or [],
            payment_password=cfg.payment.password if cfg.payment.auto_pay else "",
            headless=not post_debug,
            debug_pause=post_debug,
        )
        if pb.companions_detail:
            msg += f"\n同行人: {pb.companions_detail}"
        if pb.payment_detail:
            msg += f"\n支付: {pb.payment_detail}"
    else:
        msg += "\n⚠️ 请及时前往支付"

    notify.send(cfg.notify.webhook_url, msg)


if __name__ == "__main__":
    main()
