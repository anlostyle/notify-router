"""通知投递队列（outbox/deliveries）与发送台账（notify_records/notify_daily_summary）仓储。"""

import time
import uuid

from .common import _name_list, enabled, localnow, redact_secret_text


class DeliveryRepo:
    """负责通知入队、原子抢占、状态推进、统计查询与失败重推。"""

    def __init__(self, connect, get_route, get_channel, get_on_enqueue=None):
        self._connect = connect
        self._get_route = get_route
        self._get_channel = get_channel
        self._get_on_enqueue = get_on_enqueue

    def _notify_enqueue(self):
        callback = self._get_on_enqueue() if self._get_on_enqueue else None
        if callback:
            callback()

    def enqueue_router(self, route_id, title, content, push_img_url=None, push_link_url=None):
        """按路由规则展开目标通道并写入持久化投递队列。"""
        route = self._get_route(route_id)
        if not route:
            raise KeyError(f"route not found: {route_id}")
        if not enabled(route.get("active", True)):
            raise ValueError(f"route disabled: {route_id}")
        channel_names = list(dict.fromkeys(_name_list(route.get("channel_name"))))
        if not channel_names:
            raise ValueError(f"route has no channels: {route_id}")
        return self._enqueue(
            route_id,
            str(route.get("route_name") or route_id),
            channel_names,
            title,
            content,
            route.get("push_img") if push_img_url is None else (push_img_url or None),
            push_link_url,
        )

    def enqueue_channel(self, channel_name, title, content, push_img_url=None, push_link_url=None):
        """直连指定通知通道写入持久化投递队列。"""
        if not self._get_channel(channel_name):
            raise KeyError(f"channel not found: {channel_name}")
        return self._enqueue(
            f"@channel:{channel_name}",
            channel_name,
            [channel_name],
            title,
            content,
            push_img_url,
            push_link_url,
        )

    def _enqueue(self, route_id, route_name, channel_names, title, content, push_img_url, push_link_url):
        outbox_id = uuid.uuid4().hex
        now = localnow()
        with self._connect() as db:
            db.execute(
                """INSERT INTO outbox
                   (id, route_id, route_name, title, content, push_img_url, push_link_url, status, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)""",
                (outbox_id, route_id, route_name, str(title), str(content), push_img_url, push_link_url, now, now),
            )
            db.executemany(
                """INSERT INTO deliveries
                   (outbox_id, channel_name, status, attempts, next_attempt_at, created_at, updated_at)
                   VALUES (?, ?, 'pending', 0, ?, ?, ?)""",
                [(outbox_id, name, time.time(), now, now) for name in channel_names],
            )
        self._notify_enqueue()
        return outbox_id

    def claim_delivery(self):
        """使用 `BEGIN IMMEDIATE` 原子抢占一条待投递或到点重试任务。"""
        db = self._connect()
        try:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                """SELECT d.id delivery_id, d.channel_name, d.attempts,
                          o.id outbox_id, o.route_id, o.route_name, o.title, o.content,
                          o.push_img_url, o.push_link_url
                   FROM deliveries d JOIN outbox o ON o.id=d.outbox_id
                   WHERE d.status IN ('pending','retry') AND d.next_attempt_at<=?
                   ORDER BY d.id LIMIT 1""",
                (time.time(),),
            ).fetchone()
            if not row:
                db.commit()
                return None
            db.execute(
                "UPDATE deliveries SET status='processing', updated_at=? WHERE id=?",
                (localnow(), row["delivery_id"]),
            )
            db.commit()
            return dict(row)
        finally:
            db.close()

    def complete_delivery(self, item):
        """标记投递成功、写入台账汇总并推进 outbox 状态。"""
        now = localnow()
        with self._connect() as db:
            db.execute(
                "UPDATE deliveries SET status='sent', attempts=attempts+1, last_error='', updated_at=? WHERE id=?",
                (now, item["delivery_id"]),
            )
            self._record(db, item, 1, now)
            self._finish_outbox(db, item["outbox_id"], now)

    def fail_delivery(self, item, error):
        """按退避阶梯调度重试，耗尽重试后记录失败台账并收口 outbox。"""
        attempts = int(item["attempts"]) + 1
        now = localnow()
        retry_delays = (10, 60, 300, 1800)
        final = attempts > len(retry_delays)
        with self._connect() as db:
            db.execute(
                """UPDATE deliveries
                   SET status=?, attempts=?, next_attempt_at=?, last_error=?, updated_at=?
                   WHERE id=?""",
                (
                    "failed" if final else "retry",
                    attempts,
                    time.time() if final else time.time() + retry_delays[attempts - 1],
                    redact_secret_text(error)[:2000],
                    now,
                    item["delivery_id"],
                ),
            )
            if final:
                self._record(db, item, 0, now)
                self._finish_outbox(db, item["outbox_id"], now)

    def _record(self, db, item, status, now):
        db.execute(
            """INSERT INTO notify_records
               (route_id, route_name, channel_name, msg_title, msg_content, push_time, status, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                item["route_id"],
                item["route_name"],
                item["channel_name"],
                item["title"],
                item["content"],
                now,
                status,
                now,
                now,
            ),
        )
        day = now[:10]
        db.execute(
            """INSERT INTO notify_daily_summary
               (date, route_id, route_name, channel_name, success_count, fail_count, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(date, route_id, channel_name) DO UPDATE SET
                 success_count=success_count+excluded.success_count,
                 fail_count=fail_count+excluded.fail_count,
                 updated_at=excluded.updated_at""",
            (
                day,
                item["route_id"],
                item["route_name"],
                item["channel_name"],
                1 if status else 0,
                0 if status else 1,
                now,
                now,
            ),
        )

    def _finish_outbox(self, db, outbox_id, now):
        states = [x[0] for x in db.execute("SELECT status FROM deliveries WHERE outbox_id=?", (outbox_id,))]
        if any(x in {"pending", "retry", "processing"} for x in states):
            return
        status = "sent" if all(x == "sent" for x in states) else "failed"
        db.execute("UPDATE outbox SET status=?, updated_at=? WHERE id=?", (status, now, outbox_id))

    def recent_records(self, limit=100):
        with self._connect() as db:
            return [
                dict(x)
                for x in db.execute("SELECT * FROM notify_records ORDER BY id DESC LIMIT ?", (limit,))
            ]

    def dashboard_stats(self, days=14):
        with self._connect() as db:
            totals = db.execute(
                "SELECT COALESCE(SUM(success_count), 0), COALESCE(SUM(fail_count), 0) FROM notify_daily_summary"
            ).fetchone()
            today = db.execute(
                "SELECT COALESCE(SUM(success_count), 0), COALESCE(SUM(fail_count), 0) FROM notify_daily_summary WHERE date=?",
                (localnow()[:10],),
            ).fetchone()
            queue = {
                row["status"]: row["count"]
                for row in db.execute("SELECT status, COUNT(*) count FROM deliveries GROUP BY status")
            }
            trend = [
                dict(row)
                for row in db.execute(
                    """SELECT date, SUM(success_count) success, SUM(fail_count) failed
                       FROM notify_daily_summary GROUP BY date ORDER BY date DESC LIMIT ?""",
                    (days,),
                )
            ][::-1]
            latest_channels = [
                dict(row)
                for row in db.execute(
                    """SELECT d.channel_name, d.status, d.last_error, d.updated_at
                       FROM deliveries d
                       JOIN (SELECT channel_name, MAX(id) id FROM deliveries GROUP BY channel_name) latest
                         ON latest.id=d.id
                       ORDER BY d.channel_name"""
                )
            ]
        success, failed = int(totals[0]), int(totals[1])
        return {
            "total": success + failed,
            "success": success,
            "failed": failed,
            "success_rate": round(success * 100 / (success + failed), 1) if success + failed else None,
            "today": {"success": int(today[0]), "failed": int(today[1])},
            "queue": queue,
            "trend": trend,
            "channel_states": latest_channels,
        }

    def delivery_status(
        self,
        limit=100,
        status=None,
        route_id=None,
        channel_name=None,
        error=None,
        date_from=None,
        date_to=None,
    ):
        clauses, params = [], []
        if status:
            clauses.append("d.status=?")
            params.append(status)
        if route_id:
            clauses.append("o.route_id=?")
            params.append(route_id)
        if channel_name:
            clauses.append("d.channel_name=?")
            params.append(channel_name)
        if error:
            clauses.append("COALESCE(d.last_error, '') LIKE ?")
            params.append(f"%{error}%")
        if date_from:
            clauses.append("substr(o.created_at, 1, 10)>=?")
            params.append(date_from)
        if date_to:
            clauses.append("substr(o.created_at, 1, 10)<=?")
            params.append(date_to)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)
        with self._connect() as db:
            return [
                {**dict(x), "last_error": redact_secret_text(x["last_error"])}
                for x in db.execute(
                    f"""SELECT d.*, o.route_id, o.route_name, o.title, o.content,
                               o.push_img_url, o.push_link_url, o.created_at outbox_created_at
                       FROM deliveries d JOIN outbox o ON o.id=d.outbox_id
                       {where} ORDER BY d.id DESC LIMIT ?""",
                    params,
                )
            ]

    def retry_failed(self, delivery_id):
        with self._connect() as db:
            result = db.execute(
                # 手动重推重新开启完整重试周期，而不是仅执行最后一次尝试。
                "UPDATE deliveries SET status='retry', attempts=0, next_attempt_at=?, updated_at=? WHERE id=? AND status='failed'",
                (time.time(), localnow(), delivery_id),
            )
        if result.rowcount == 1:
            self._notify_enqueue()
        return result.rowcount == 1
