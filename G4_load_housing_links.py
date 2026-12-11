# Databricks notebook source
# MAGIC %md
# MAGIC # Genie preparation - G4: load `HAS_HOUSING_FROM` into Aura
# MAGIC
# MAGIC Loads the one serial link chosen to go into the graph: `(Serial)-[:HAS_HOUSING_FROM]->(Container)`, 85,152 rows from
# MAGIC `gold_graph_edges`, with the same properties v1's sync writes (`edge_id`, `step`, `ts_from`, `ts_to`, `qty`).
# MAGIC `HAS_BRACKET_FROM` and `PACKED_IN` stay out of the graph.
# MAGIC
# MAGIC **What it writes:** only `HAS_HOUSING_FROM` relationships. Both ends are looked up with `MATCH`, never created,
# MAGIC so no node can be added; a row whose Serial or Container is missing is skipped and counted.
# MAGIC Re-running is safe: `MERGE` on `edge_id` creates nothing that already exists.
# MAGIC
# MAGIC **Guards (stop before any write):** the source rows must all be Serial -> Container; Aura must stay at or below
# MAGIC `MAX_SHARE` of its relationship limit after the load.
# MAGIC **Checks after the load:** node count unchanged, every other relationship type unchanged, `HAS_HOUSING_FROM` count
# MAGIC equals the source row count.
# MAGIC
# MAGIC **How to run:** resume Aura if paused, attach **Serverless**, **Run all**, send back the output of the last cell.
# MAGIC Note: v1's `04_neo4j_sync` still lists this type as excluded. Re-running 04 does not remove these links, but if
# MAGIC Aura is ever wiped and reloaded with 04, run this notebook again afterwards.

# COMMAND ----------

# MAGIC %pip install neo4j

# COMMAND ----------

dbutils.widgets.text("catalog", "cmegtmdev")
dbutils.widgets.text("schema", "manufacturing_coe")
dbutils.widgets.text("neo4j_scope", "nexus_neo4j")
CATALOG = dbutils.widgets.get("catalog")
SCHEMA = dbutils.widgets.get("schema")
FQN = f"{CATALOG}.{SCHEMA}"
NEO4J_SCOPE = dbutils.widgets.get("neo4j_scope")
EDGE_TYPE = "HAS_HOUSING_FROM"
SRC_LABEL = "Serial"
DST_LABEL = "Container"
AURA_REL_LIMIT = 400000
MAX_SHARE = 0.90
BATCH = 2000

# COMMAND ----------

from urllib.parse import urlparse

from neo4j import GraphDatabase, READ_ACCESS, WRITE_ACCESS

URI = dbutils.secrets.get(NEO4J_SCOPE, "aura_uri")
USER = dbutils.secrets.get(NEO4J_SCOPE, "aura_user")
PASSWORD = dbutils.secrets.get(NEO4J_SCOPE, "aura_password")
HIDE = [v for v in (URI, urlparse(URI).hostname, USER, PASSWORD) if v]
REPORT = []


def note(text):
    REPORT.append(text)
    print(text)


def safe(err):
    msg = str(err)
    for value in HIDE:
        msg = msg.replace(value, "<hidden>")
    return f"{type(err).__name__}: {msg[:400]}"


def read(cypher, **params):
    with DRIVER.session(default_access_mode=READ_ACCESS) as s:
        return s.run(cypher, **params).data()


def snapshot():
    nodes = read("MATCH (n) RETURN count(n) AS c")[0]["c"]
    per_type = {r["t"]: r["c"] for r in read("MATCH ()-[r]->() RETURN type(r) AS t, count(*) AS c")}
    return nodes, per_type


try:
    DRIVER = GraphDatabase.driver(URI, auth=(USER, PASSWORD))
    DRIVER.verify_connectivity()
except Exception as e:
    raise RuntimeError(f"cannot reach Aura: {safe(e)}") from None
print("connected to Aura")

# COMMAND ----------

# MAGIC %md ## 1. Source rows and guards (read-only)

# COMMAND ----------

from pyspark.sql import functions as F

source = (spark.table(f"{FQN}.gold_graph_edges").where(F.col("type") == EDGE_TYPE)
          .select("src_label", "src_key", "dst_label", "dst_key", "edge_id", "step", "ts_from", "ts_to", "qty"))
SOURCE_ROWS = source.count()
shapes = [(r.src_label, r.dst_label) for r in source.select("src_label", "dst_label").distinct().collect()]
note(f"source: {SOURCE_ROWS} {EDGE_TYPE} rows in gold_graph_edges, shapes {shapes}")
if shapes != [(SRC_LABEL, DST_LABEL)]:
    raise RuntimeError(f"stopping before any write: unexpected source shape {shapes}")

try:
    NODES_BEFORE, TYPES_BEFORE = snapshot()
except Exception as e:
    raise RuntimeError(safe(e)) from None
RELS_BEFORE = sum(TYPES_BEFORE.values())
EXISTING = TYPES_BEFORE.get(EDGE_TYPE, 0)
PROJECTED = RELS_BEFORE - EXISTING + SOURCE_ROWS
note(f"before: nodes {NODES_BEFORE}, relationships {RELS_BEFORE} in {len(TYPES_BEFORE)} types, {EDGE_TYPE} already present {EXISTING}")
note(f"projected after load: {PROJECTED} relationships = {100 * PROJECTED / AURA_REL_LIMIT:.1f}% of {AURA_REL_LIMIT}")
if PROJECTED > MAX_SHARE * AURA_REL_LIMIT:
    raise RuntimeError(f"stopping before any write: projected {PROJECTED} exceeds {MAX_SHARE:.0%} of the limit")
note("guards passed")

# COMMAND ----------

# MAGIC %md ## 2. Load (the only write): MATCH both ends, MERGE the relationship

# COMMAND ----------

LOAD = f"""
UNWIND $rows AS row
MATCH (s:`{SRC_LABEL}` {{key: row.src_key}})
MATCH (c:`{DST_LABEL}` {{key: row.dst_key}})
MERGE (s)-[r:`{EDGE_TYPE}` {{edge_id: row.edge_id}}]->(c)
SET r.step = row.step, r.ts_from = row.ts_from, r.ts_to = row.ts_to, r.qty = row.qty
RETURN count(r) AS n
"""

pdf = source.orderBy("edge_id").toPandas()
records = pdf.astype(object).where(pdf.notnull(), None).to_dict("records")
matched = 0
try:
    with DRIVER.session(default_access_mode=WRITE_ACCESS) as s:
        for i in range(0, len(records), BATCH):
            chunk = records[i:i + BATCH]
            matched += s.execute_write(lambda tx: tx.run(LOAD, rows=chunk).single()["n"])
            if (i // BATCH) % 10 == 0:
                print(f"{min(i + BATCH, len(records))}/{len(records)} rows sent")
except Exception as e:
    raise RuntimeError(f"load failed after {matched} rows: {safe(e)}") from None
note(f"load: {len(records)} rows sent, {matched} matched both ends, {len(records) - matched} skipped (missing Serial or Container)")

# COMMAND ----------

# MAGIC %md ## 3. Checks after the load (read-only)

# COMMAND ----------

try:
    NODES_AFTER, TYPES_AFTER = snapshot()
    sample = read(f"MATCH (s:`{SRC_LABEL}`)-[:`{EDGE_TYPE}`]->(c:`{DST_LABEL}`) RETURN s.key AS serial, c.key AS container "
                  "ORDER BY serial LIMIT 1")
except Exception as e:
    raise RuntimeError(safe(e)) from None
RELS_AFTER = sum(TYPES_AFTER.values())
others_same = {t: c for t, c in TYPES_AFTER.items() if t != EDGE_TYPE} == {t: c for t, c in TYPES_BEFORE.items() if t != EDGE_TYPE}
note(f"after: nodes {NODES_AFTER} (unchanged: {NODES_AFTER == NODES_BEFORE}), relationships {RELS_AFTER} in {len(TYPES_AFTER)} types "
     f"= {100 * RELS_AFTER / AURA_REL_LIMIT:.1f}% of {AURA_REL_LIMIT}")
note(f"{EDGE_TYPE} in Aura: {TYPES_AFTER.get(EDGE_TYPE, 0)} (equals source rows: {TYPES_AFTER.get(EDGE_TYPE, 0) == SOURCE_ROWS})")
note(f"all other relationship types unchanged: {others_same}")
note(f"sample traversal returns a row: {bool(sample)}")
DRIVER.close()

# COMMAND ----------

# MAGIC %md ## Result - send this cell's output back

# COMMAND ----------

print("=" * 20, "COPY FROM HERE", "=" * 20)
for line in REPORT:
    print(line)
print("=" * 20, "COPY TO HERE", "=" * 20)
