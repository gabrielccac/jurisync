"""Hosted activity logs, reports, and portal throttling."""

import json
import time
from collections.abc import Sequence
from typing import Any

from jurisync.hosted.store_db import StoreDatabase

# Tool calls and logins are kept this long, then dropped by ``purge``.
CALLS_KEPT = 90 * 24 * 3600


def client_name(info: str | None) -> str:
    """The name an OAuth client registered with ("Claude", "ChatGPT"); empty when it gave none."""
    try:
        return str(json.loads(info or "{}").get("client_name") or "")
    except ValueError:
        return ""


class MonitoringStore(StoreDatabase):
    def log(self, tenant: str, actor: str, action: str, detail: str = "") -> None:
        self._run(
            "insert into audit (at, tenant, actor, action, detail) values (?, ?, ?, ?, ?)",
            int(time.time()),
            tenant,
            actor,
            action,
            detail,
        )

    def history(self, tenant: str, limit: int = 30) -> list[dict[str, Any]]:
        rows = self._report("select * from audit where tenant = ? order by id desc limit ?", tenant, limit)
        return [dict(row) for row in rows]

    def log_call(
        self,
        tenant: str,
        user: str,
        connector: str,
        tool: str,
        error: str,
        duration_ms: int,
        portal: str = "",
        reason: str = "",
        error_code: str = "",
    ) -> None:
        """One line per tool call: who, which tool and portal, how it ended (``reason``: why a login failed;
        ``error_code``: the code of the error the agent got, as in docs/padroes.md, section 5).

        Arguments and results are never stored; ``portal`` is only ever a portal key.
        """
        self._run(
            "insert into calls (at, tenant, user, connector, tool, ok, error, duration_ms, portal, reason, error_code) "
            "values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            int(time.time()),
            tenant,
            user,
            connector,
            tool,
            int(not error),
            error,
            duration_ms,
            portal,
            reason,
            error_code,
        )

    def calls(self, tenant: str, limit: int = 30) -> list[dict[str, Any]]:
        rows = self._report("select * from calls where tenant = ? order by id desc limit ?", tenant, limit)
        return [dict(row) for row in rows]

    def recent_calls(
        self, *, tenant: str = "", connector: str = "", portal: str = "", errors: bool = False, limit: int = 100
    ) -> list[dict[str, Any]]:
        """The latest calls of every office, narrowed by the filters given."""
        where, args = [], []
        for column, value in (("tenant", tenant), ("connector", connector), ("portal", portal)):
            if value:
                where.append(f"{column} = ?")
                args.append(value)
        if errors:
            where.append("ok = 0")
        clause = f" where {' and '.join(where)}" if where else ""
        rows = self._report(f"select * from calls{clause} order by id desc limit ?", *args, limit)
        return [dict(row) for row in rows]

    def call_groups(self, since: float, tenant: str = "") -> list[dict[str, Any]]:
        """The calls since ``since`` (of one office with ``tenant``) counted by SQLite, one row per office, system,
        portal, tool and user: ``chamadas``, ``erros``, ``ultima`` and ``durations``, each call's milliseconds.

        A call refused because the office already had its share running (``error_code = 'busy'``) never reached the
        portal: it is counted apart (``ocupadas``), never as a call, an error or a duration of the portal.

        The operator's reports add these rows up however they group them; a call's own row never leaves SQLite.
        """
        where, args = ["at >= ?"], list[int | str]([int(since)])
        if tenant:
            where.append("tenant = ?")
            args.append(tenant)
        rows = self._report(
            "select tenant, connector, portal, tool, user, sum(error_code != 'busy') as chamadas, "
            "sum(ok = 0 and error_code != 'busy') as erros, sum(error_code = 'busy') as ocupadas, max(at) as ultima, "
            "group_concat(case when error_code != 'busy' then duration_ms end) as durations "
            f"from calls where {' and '.join(where)} group by tenant, connector, portal, tool, user",
            *args,
        )
        return [
            {**dict(row), "durations": [int(spent) for spent in (row["durations"] or "").split(",") if spent]}
            for row in rows
        ]

    def call_errors(self, since: float, tenant: str = "") -> dict[str, int]:
        """How many calls since ``since`` failed for each cause (the login reason, else the error type), most first. A
        call refused as busy is not a failure of anything it would have called (``call_groups`` counts it)."""
        return self._counted(
            "calls",
            "case when reason != '' then reason else error end",
            since,
            tenant,
            "ok = 0 and error_code != 'busy'",
        )

    def login_results(self, since: float, tenant: str = "") -> dict[str, int]:
        """How many portal logins since ``since`` ended each way: ``ok`` or the reason they failed, most first."""
        return self._counted("logins", "case when reason = '' then 'ok' else reason end", since, tenant)

    def _counted(self, table, what, since, tenant, condition=""):
        where, args = ["at >= ?"], list[int | str]([int(since)])
        if tenant:
            where.append("tenant = ?")
            args.append(tenant)
        if condition:
            where.append(condition)
        rows = self._report(
            f"select {what} as name, count(*) as total from {table} where {' and '.join(where)} "
            "group by name order by total desc, name",
            *args,
        )
        return {row["name"]: row["total"] for row in rows}

    def last_portal_calls(self) -> list[dict[str, Any]]:
        """The latest call of each office on each portal that reached it (a call refused as busy did not)."""
        rows = self._report(
            "select * from calls where id in (select max(id) from calls where portal != '' and error_code != 'busy' "
            "group by tenant, portal)"
        )
        return [dict(row) for row in rows]

    def log_login(self, tenant: str, portal: str, reason: str, duration_ms: int) -> None:
        """One line per portal login tried; ``reason`` is empty when it got in."""
        self._run(
            "insert into logins (at, tenant, portal, reason, duration_ms) values (?, ?, ?, ?, ?)",
            int(time.time()),
            tenant,
            portal,
            reason,
            duration_ms,
        )

    def logins_since(self, at: float) -> list[dict[str, Any]]:
        return [dict(row) for row in self._report("select * from logins where at >= ?", int(at))]

    def signed_in(self) -> list[dict[str, Any]]:
        """Users with a live sign-in, per client (Claude, ChatGPT) and address; never the tokens."""
        rows = self._report(
            "select tenant, subject, tokens.client_id, resource, clients.info, max(expires) as until, "
            "(select max(at) from calls where calls.tenant = tokens.tenant and user = subject) as last_call "
            "from tokens left join clients on clients.client_id = tokens.client_id "
            "where expires >= ? and kind in ('access', 'refresh') "
            "group by tenant, subject, tokens.client_id, resource order by tenant, subject",
            int(time.time()),
        )
        return [
            {
                "escritorio": row["tenant"],
                "usuario": row["subject"],
                "cliente": client_name(row["info"]),
                "conector": row["resource"] or "",
                "valido_ate": row["until"],
                "ultima_chamada": row["last_call"],
            }
            for row in rows
        ]

    def save_check(self, tenant: str, portal: str, ok: bool, message: str) -> None:
        self._run(
            "insert into portal_checks (tenant, portal, ok, message, at) values (?, ?, ?, ?, ?) "
            "on conflict(tenant, portal) do update set ok = excluded.ok, message = excluded.message, at = excluded.at",
            tenant,
            portal,
            int(bool(ok)),
            message,
            int(time.time()),
        )

    def checks(self, tenant: str) -> dict[str, dict[str, Any]]:
        rows = self._read("select portal, ok, message, at from portal_checks where tenant = ?", tenant)
        return {row["portal"]: dict(row) for row in rows}

    # What follows a login a portal refused (core.login_refusals), kept here so that it survives a restart

    def refusal(self, tenant: str, portal: str) -> dict[str, Any] | None:
        """The row kept for the office's portal, or None. ``signature`` is a sealed mark, never the credentials'."""
        rows = self._read("select * from login_refusals where tenant = ? and portal = ?", tenant, portal)
        return {**dict(rows[0]), "counted": json.loads(rows[0]["counted"])} if rows else None

    def save_refusal(
        self,
        tenant: str,
        portal: str,
        signature: str,
        reason: str,
        refusals: int,
        refused_at: float,
        counted: Sequence[float],
    ) -> None:
        self._run(
            "insert into login_refusals (tenant, portal, signature, reason, refusals, refused_at, next_at, counted) "
            "values (?, ?, ?, ?, ?, ?, ?, ?) on conflict(tenant, portal) do update set signature = excluded.signature, "
            "reason = excluded.reason, refusals = excluded.refusals, refused_at = excluded.refused_at, "
            "next_at = excluded.next_at, counted = excluded.counted",
            tenant,
            portal,
            signature,
            reason,
            refusals,
            refused_at,
            0,
            json.dumps(list(counted)),
        )

    def clear_refusal(self, tenant: str, portal: str) -> None:
        self._run("delete from login_refusals where tenant = ? and portal = ?", tenant, portal)

    def reseal_refusal(self, tenant: str, portal: str, previous: str, current: str) -> None:
        self._run(
            "update login_refusals set signature = ? where tenant = ? and portal = ? and signature = ?",
            current,
            tenant,
            portal,
            previous,
        )

    def refusals(self, tenant: str | None = None) -> list[dict[str, Any]]:
        if tenant is None:
            rows = self._report("select * from login_refusals order by tenant, portal")
        else:
            rows = self._read("select * from login_refusals where tenant = ? order by portal", tenant)
        return [{**dict(row), "counted": json.loads(row["counted"])} for row in rows]

    def refusal_accounts(self, tenant: str | None = None) -> list[dict[str, Any]]:
        """The SSO accounts' states, of one office or of all. ``account`` and ``secrets`` are sealed marks."""
        if tenant is None:
            rows = self._report("select * from login_refusal_accounts order by tenant, sso")
        else:
            rows = self._read("select * from login_refusal_accounts where tenant = ? order by sso", tenant)
        return [
            {**dict(row), "counted": json.loads(row["counted"]), "secrets": json.loads(row["secrets"])} for row in rows
        ]

    def save_refusal_account(
        self,
        tenant: str,
        account: str,
        sso: str,
        reason: str,
        refusals: int,
        refused_at: float,
        counted: Sequence[float],
        secrets: Sequence[str],
    ) -> None:
        self._run(
            "insert into login_refusal_accounts (tenant, account, sso, reason, refusals, refused_at, counted, secrets) "
            "values (?, ?, ?, ?, ?, ?, ?, ?) on conflict(tenant, account) do update set sso = excluded.sso, "
            "reason = excluded.reason, refusals = excluded.refusals, refused_at = excluded.refused_at, "
            "counted = excluded.counted, secrets = excluded.secrets",
            tenant,
            account,
            sso,
            reason,
            refusals,
            refused_at,
            json.dumps(list(counted)),
            json.dumps(list(secrets)),
        )

    def clear_refusal_account(self, tenant: str, account: str) -> None:
        self._run("delete from login_refusal_accounts where tenant = ? and account = ?", tenant, account)

    def reseal_refusal_account(self, tenant: str, previous: str, current: str) -> None:
        self._run(
            "update login_refusal_accounts set account = ? where tenant = ? and account = ?", current, tenant, previous
        )

    # Paced court hosts (``core.throttle``; ``access.StoredThrottle``)

    def portal_cooldown(self, host: str) -> dict[str, Any] | None:
        rows = self._read("select * from portal_cooldowns where host = ?", host)
        return dict(rows[0]) if rows else None

    def save_portal_cooldown(self, host: str, until: float, since: float, status: int) -> None:
        self._run(
            "insert into portal_cooldowns (host, until, since, status) values (?, ?, ?, ?) on conflict(host) do update "
            "set until = excluded.until, since = excluded.since, status = excluded.status",
            host,
            until,
            since,
            status,
        )

    def clear_portal_cooldown(self, host: str) -> None:
        self._run("delete from portal_cooldowns where host = ?", host)

    def record_portal_request(self, host: str, at: float) -> None:
        with self.transaction():
            self._db.execute("insert into portal_requests (host, at) values (?, ?)", (host, at))
            self._db.execute("delete from portal_requests where host = ? and at < ?", (host, at - 2 * 3600))

    def portal_requests(self, host: str, since: float) -> list[float]:
        rows = self._read("select at from portal_requests where host = ? and at > ? order by at", host, since)
        return [row["at"] for row in rows]

    def forget_check(self, tenant: str, portal: str) -> None:
        self._run("delete from portal_checks where tenant = ? and portal = ?", tenant, portal)
