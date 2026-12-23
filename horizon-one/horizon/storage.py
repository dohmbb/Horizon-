"""Postgres storage for deployed paper engine, SQLite locally.
All production data lives in a new isolated schema, never in the old bot tables.
"""
import re
from collections.abc import Mapping

class Row(Mapping):
    def __init__(self, names, values):
        self.names, self.values = names, values
    def __getitem__(self, key):
        return self.values[key] if isinstance(key, int) else self.values[self.names.index(key)]
    def __iter__(self): return iter(self.names)
    def __len__(self): return len(self.names)

def row_factory(cursor):
    names=[d.name for d in cursor.description] if cursor.description else []
    return lambda values: Row(names,values)

def translate(sql):
    sql=sql.strip()
    if sql=="BEGIN IMMEDIATE": return "BEGIN"
    if sql.startswith("INSERT OR IGNORE INTO "):
        sql=sql.replace("INSERT OR IGNORE INTO ","INSERT INTO ",1)+" ON CONFLICT DO NOTHING"
    elif sql.startswith("INSERT OR REPLACE INTO contracts"):
        sql=sql.replace("INSERT OR REPLACE","INSERT",1)+" ON CONFLICT(slug) DO UPDATE SET data=excluded.data,outcome=excluded.outcome"
    elif sql.startswith("INSERT OR REPLACE INTO equity"):
        sql=sql.replace("INSERT OR REPLACE","INSERT",1)+" ON CONFLICT(ts) DO UPDATE SET value=excluded.value"
    elif sql.startswith("INSERT OR REPLACE"): raise ValueError("Unknown replacement")
    if sql.startswith("SELECT max(ts),value FROM equity"):
        # Legacy unfiltered query; never drop supplied filter placeholders.
        where=" WHERE ts>=?" if "WHERE ts>=?" in sql else ""
        if "?" in sql and not where:raise ValueError("Unsupported parameterized legacy equity query")
        sql="SELECT ts,value FROM (SELECT DISTINCT ON (floor(ts/60)) ts,value FROM equity"+where+" ORDER BY floor(ts/60),ts DESC) q ORDER BY ts DESC LIMIT 10080"
    return sql.replace("?", "%s")

class Postgres:
    def __init__(self,url,initialize=True,schema="horizon_one",connect_timeout=8):
        if schema not in ("horizon_one","horizon_six"):raise ValueError("Unsupported ledger schema")
        import psycopg
        self.conn=psycopg.connect(url, autocommit=True, row_factory=row_factory, connect_timeout=connect_timeout)
        if initialize:self.conn.execute("CREATE SCHEMA IF NOT EXISTS "+schema)
        self.conn.execute("SET search_path TO "+schema)
        self.schema=schema
        self.tx=None
    def execute(self,sql,params=()):
        query=translate(sql)
        # Psycopg parses % placeholders when even an empty parameter tuple
        # is supplied. Use its non-parameterized path for static SQL.
        return self.conn.execute(query,params) if params else self.conn.execute(query)
    def executescript(self,script):
        for sql in script.split(";"):
            if not sql.strip():continue
            sql=re.sub(r"id INTEGER PRIMARY KEY,","id BIGSERIAL PRIMARY KEY,",sql)
            sql=re.sub(r"\bREAL\b","DOUBLE PRECISION",sql)
            self.conn.execute(sql)
    def __enter__(self): return self
    def __exit__(self,typ,value,tb):
        self.conn.execute("ROLLBACK" if typ else "COMMIT")
    def commit(self): pass
    def close(self): self.conn.close()
    def leader(self): return self.conn.execute("SELECT pg_try_advisory_lock(1435521119,%s)",(6 if self.schema=="horizon_six" else 1,)).fetchone()[0]
    def check_leader(self):
        # A lost session cannot silently regain ownership; reconnect means restart.
        self.conn.execute("SELECT 1")


