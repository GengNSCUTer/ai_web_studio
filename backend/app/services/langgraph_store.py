"""在当前业务数据库事务中读写 LangGraph Store。"""

from contextlib import contextmanager
from datetime import datetime, timezone
from weakref import WeakKeyDictionary

from langgraph.store.base import Item
from langgraph.store.memory import InMemoryStore
from langgraph.store.postgres import PostgresStore
from sqlalchemy import event


_test_stores = WeakKeyDictionary()


class _TestTransactionStore:
    """SQLite 测试使用原生内存 Store，在提交前保持写入隔离。"""

    def __init__(self, db, store):
        self.db = db
        self.store = store
        if "langgraph_store_writes" not in db.info:
            db.info["langgraph_store_writes"] = {}
            event.listen(db, "after_commit", self._commit)
            event.listen(db, "after_transaction_end", self._end)
        self.writes = db.info["langgraph_store_writes"]

    def _commit(self, db):
        if not db.in_nested_transaction():
            for (namespace, key), value in self.writes.items():
                self.store.put(namespace, key, value, index=False)

    @staticmethod
    def _end(db, transaction):
        if transaction.parent is None:
            db.info["langgraph_store_writes"].clear()

    def put(self, namespace, key, value, *, index=False):
        self.writes[namespace, key] = value

    def get(self, namespace, key):
        value = self.writes.get((namespace, key))
        if value is None:
            return self.store.get(namespace, key)
        now = datetime.now(timezone.utc)
        return Item(value=value, key=key, namespace=namespace, created_at=now, updated_at=now)

    def search(self, *args, **kwargs):
        return self.store.search(*args, **kwargs)


@contextmanager
def transaction_store(db):
    connection = db.connection()
    if connection.dialect.name == "sqlite":
        yield _TestTransactionStore(db, _test_stores.setdefault(connection.engine, InMemoryStore()))
        return
    connection.exec_driver_sql("SET LOCAL search_path TO aiws_graph, public")
    yield PostgresStore(connection.connection.driver_connection)
