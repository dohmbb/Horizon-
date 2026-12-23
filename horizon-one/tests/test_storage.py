import unittest
import os
import sqlite3
import tempfile
from horizon.storage import translate,Row,Postgres
from unittest.mock import Mock
from horizon.engine import Engine
class StorageTests(unittest.TestCase):
    def test_postgres_sql(self):
        self.assertEqual(translate("BEGIN IMMEDIATE"),"BEGIN")
        self.assertEqual(translate("INSERT OR IGNORE INTO state VALUES(1,?)"),"INSERT INTO state VALUES(1,%s) ON CONFLICT DO NOTHING")
        self.assertIn("ON CONFLICT(slug)",translate("INSERT OR REPLACE INTO contracts VALUES(?,?,?)"))
        self.assertIn("DISTINCT ON",translate("SELECT max(ts),value FROM equity ORDER BY max(ts)"))
        self.assertEqual(dict(Row(["a","b"],[1,2])),{"a":1,"b":2})
        self.assertEqual(Row(["x"],[3])[0],3)
    def test_parameterless_queries_do_not_parse_literal_percent_as_placeholder(self):
        pg=Postgres.__new__(Postgres)
        pg.conn=Mock()
        pg.execute("SELECT 'Swing:%'")
        pg.conn.execute.assert_called_once_with("SELECT 'Swing:%'")
        pg.conn.reset_mock()
        pg.execute("SELECT ? WHERE 1=1",(3,))
        pg.conn.execute.assert_called_once_with("SELECT %s WHERE 1=1",(3,))
    def test_postgres_equity_epoch_parameter_preserved(self):
        pg=Postgres.__new__(Postgres);pg.conn=Mock()
        pg.execute("SELECT max(ts),value FROM equity WHERE ts>=? GROUP BY CAST(ts/60 AS INTEGER) ORDER BY max(ts) DESC LIMIT 10080",(180,))
        sql,params=pg.conn.execute.call_args.args
        self.assertIn("WHERE ts>=%s",sql);self.assertEqual(params,(180,))
        self.assertEqual(sql.count("%s"),1)
    def test_dashboard_equity_query_is_epoch_filtered_and_portable(self):
        e=Engine(":memory:")
        s=e.state();s["paper_epoch_start"]=180.;e.save(s)
        for t,v in [(60.,950.),(179.,940.),(180.,1000.),(181.,1001.),(240.,1002.)]:
            e.db.execute("INSERT INTO equity VALUES(?,?)",(t,v))
        captured=[]
        e.db.set_trace_callback(captured.append)
        self.assertEqual(e.dashboard()["equity_history"],[[181.,1001.],[240.,1002.]])
        e.db.close()
        query=next(q for q in captured if "SELECT e.ts,e.value FROM equity e JOIN" in q and "LIMIT 10080" in q)
        self.assertIn("WHERE ts>=180.0",query)
        self.assertIn("GROUP BY FLOOR",query)
        pg=Postgres.__new__(Postgres);pg.conn=Mock()
        pg.execute(query.replace("ts>=180.0","ts>=?"),(180.,))
        sql,params=pg.conn.execute.call_args.args
        self.assertEqual(sql.count("%s"),1);self.assertEqual(params,(180.,))
    def test_existing_sqlite_forecasts_get_legacy_version(self):
        with tempfile.TemporaryDirectory() as directory:
            path=os.path.join(directory,"legacy.sqlite")
            con=sqlite3.connect(path)
            con.execute("CREATE TABLE forecasts(slug TEXT,bucket INTEGER,ts REAL,p REAL,market REAL,raw REAL,outcome INTEGER,PRIMARY KEY(slug,bucket))")
            con.execute("INSERT INTO forecasts VALUES('old',1,1,.5,.5,.5,NULL)")
            con.commit();con.close()
            engine=Engine(path)
            row=engine.db.execute("SELECT model_version FROM forecasts WHERE slug='old'").fetchone()
            self.assertEqual(row[0],"legacy")
            engine.db.close()

