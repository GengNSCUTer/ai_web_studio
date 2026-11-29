"""PG图检查点：独立连接池、明确命名范围，并在同一事务中检查租约后写入。"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from weakref import WeakKeyDictionary

from langgraph.checkpoint.postgres.base import MIGRATIONS
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool
from sqlalchemy.engine import make_url

from app.core.database import database_pool_budget

_pools: WeakKeyDictionary = WeakKeyDictionary()


def checkpoint_conninfo(url) -> str:
    return make_url(url).set(drivername="postgresql").render_as_string(hide_password=False)


async def _new_pool(conninfo):
    pool = AsyncConnectionPool(conninfo, open=False, min_size=0, max_size=database_pool_budget.graph_size,
        timeout=database_pool_budget.timeout,
        kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row,
                "application_name": f"aiws-{database_pool_budget.role}-graph",
                "options": "-c search_path=aiws_graph,public"})
    await pool.open()
    try:
        async with pool.connection() as conn:
            row = await (await conn.execute("SELECT max(v) AS version FROM aiws_graph.checkpoint_migrations")).fetchone()
            if row["version"] != len(MIGRATIONS) - 1:
                raise RuntimeError("图检查点版本未就绪，请先执行显式数据库迁移")
    except BaseException:
        await pool.close()
        raise
    return pool


@asynccontextmanager
async def checkpoint_pool_lifespan(url):
    """长期Worker/Web生命周期复用连接池；不跨事件循环共享连接。"""
    parsed = make_url(url)
    if parsed.get_backend_name() != "postgresql":
        yield
        return
    loop = asyncio.get_running_loop()
    key = checkpoint_conninfo(url)
    pools = _pools.setdefault(loop, {})
    if key in pools:
        yield
        return
    pool = await _new_pool(key)
    pools[key] = pool
    try:
        yield
    finally:
        pools.pop(key, None)
        await pool.close()


@asynccontextmanager
async def checkpoint_connection(url):
    """托管进程共用连接池，脚本在结束时释放短生命周期的池。"""
    conninfo = checkpoint_conninfo(url)
    pool = _pools.get(asyncio.get_running_loop(), {}).get(conninfo)
    own_pool = pool is None
    if own_pool:
        pool = await _new_pool(conninfo)
    try:
        async with pool.connection() as conn:
            yield conn
    finally:
        if own_pool:
            await pool.close()
