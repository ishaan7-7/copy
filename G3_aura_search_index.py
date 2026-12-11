# Databricks notebook source
# MAGIC %md
# MAGIC # Genie preparation - G3: Aura name-search index `entity_search`
# MAGIC
# MAGIC Creates the one full-text index the Genie design's entity linker uses to find nodes by name
# MAGIC (for example a vendor or customer named in a question). Same statement as the design's notebook 04:
# MAGIC `CREATE FULLTEXT INDEX entity_search IF NOT EXISTS FOR (n:<every label>) ON EACH [n.key, n.name]`.
# MAGIC
# MAGIC **What it writes:** only that index. It adds no nodes and no relationships, so Aura's size limits are not affected.
# MAGIC **What it never does:** drop or change anything. If an index named `entity_search` already exists with a different
# MAGIC definition, it stops and reports it. The serial links stay out of Aura (decided in Phase 0).
# MAGIC
# MAGIC **How to run:** make sure Aura is running (resume it at console.aura.neo4j.io if paused), attach **Serverless**,
# MAGIC **Run all**, send back the output of the last cell. Nothing secret is printed.

# COMMAND ----------

# MAGIC %pip install neo4j

# COMMAND ----------

dbutils.widgets.text("neo4j_scope", "nexus_neo4j")
NEO4J_SCOPE = dbutils.widgets.get("neo4j_scope")
INDEX_NAME = "entity_search"
INDEX_PROPERTIES = ["key", "name"]
LINKING_LABELS = ["Vendor", "Customer", "Material", "Resource", "Employee"]

# COMMAND ----------

import re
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


def fulltext_indexes():
    return read("SHOW INDEXES YIELD name, type, state, labelsOrTypes, properties, populationPercent "
                "WHERE type = 'FULLTEXT' RETURN name, state, labelsOrTypes, properties, populationPercent")


def graph_size():
    return (read("MATCH (n) RETURN count(n) AS c")[0]["c"], read("MATCH ()-[r]->() RETURN count(r) AS c")[0]["c"])


try:
    DRIVER = GraphDatabase.driver(URI, auth=(USER, PASSWORD))
    DRIVER.verify_connectivity()
except Exception as e:
    raise RuntimeError(f"cannot reach Aura: {safe(e)}") from None
print("connected to Aura")

# COMMAND ----------

# MAGIC %md ## 1. Before: size, labels and existing full-text indexes (read-only)

# COMMAND ----------

try:
    NODES_BEFORE, RELS_BEFORE = graph_size()
    LABELS = sorted(r["label"] for r in read("CALL db.labels() YIELD label RETURN label"))
    linking_counts = {l: read(f"MATCH (n:`{l}`) RETURN count(n) AS c")[0]["c"] if l in LABELS else 0 for l in LINKING_LABELS}
    existing = [ix for ix in fulltext_indexes() if ix["name"] == INDEX_NAME]
except Exception as e:
    raise RuntimeError(safe(e)) from None

note(f"before: nodes {NODES_BEFORE}, relationships {RELS_BEFORE}, labels {len(LABELS)}")
note(f"linking label counts: {linking_counts}")
bad_labels = [l for l in LABELS if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", l)]
if bad_labels:
    raise RuntimeError(f"stopping before any write: unexpected label names {bad_labels}")
if [l for l, c in linking_counts.items() if c == 0]:
    raise RuntimeError(f"stopping before any write: linking labels without nodes {linking_counts}")
ALREADY_DONE = False
if existing:
    ix = existing[0]
    same = sorted(ix["labelsOrTypes"]) == LABELS and sorted(ix["properties"]) == sorted(INDEX_PROPERTIES)
    if not same:
        raise RuntimeError(f"stopping before any write: {INDEX_NAME} already exists with a different definition: {ix}")
    ALREADY_DONE = True
note(f"guard passed; {INDEX_NAME} already exists with the same definition: {ALREADY_DONE}")

# COMMAND ----------

# MAGIC %md ## 2. Create the index (the only write) and wait until it is ONLINE

# COMMAND ----------

label_expr = "|".join(f"`{l}`" for l in LABELS)
prop_expr = ", ".join(f"n.`{p}`" for p in INDEX_PROPERTIES)
CREATE_STATEMENT = f"CREATE FULLTEXT INDEX {INDEX_NAME} IF NOT EXISTS FOR (n:{label_expr}) ON EACH [{prop_expr}]"
try:
    if not ALREADY_DONE:
        with DRIVER.session(default_access_mode=WRITE_ACCESS) as s:
            s.run(CREATE_STATEMENT).consume()
        note(f"created {INDEX_NAME} over {len(LABELS)} labels on {INDEX_PROPERTIES}")
    with DRIVER.session(default_access_mode=READ_ACCESS) as s:
        s.run("CALL db.awaitIndex($name, 600)", name=INDEX_NAME).consume()
except Exception as e:
    raise RuntimeError(safe(e)) from None

# COMMAND ----------

# MAGIC %md ## 3. After: index state, unchanged graph size, one test search (read-only)

# COMMAND ----------

try:
    ix = [i for i in fulltext_indexes() if i["name"] == INDEX_NAME]
    NODES_AFTER, RELS_AFTER = graph_size()
    sample = read("MATCH (v:Vendor) WHERE v.name IS NOT NULL RETURN v.name AS name ORDER BY v.key LIMIT 1")
    word = re.findall(r"[A-Za-z]{4,}", sample[0]["name"])[0] if sample and re.findall(r"[A-Za-z]{4,}", sample[0]["name"]) else None
    hits = read("CALL db.index.fulltext.queryNodes($index, $q) YIELD node, score "
                "RETURN labels(node)[0] AS label, node.key AS key, round(score, 2) AS score ORDER BY score DESC LIMIT 5",
                index=INDEX_NAME, q=f"{word}*") if word else []
except Exception as e:
    raise RuntimeError(safe(e)) from None

if ix:
    note(f"index: {ix[0]['name']} state {ix[0]['state']} population {ix[0]['populationPercent']}% "
         f"labels {len(ix[0]['labelsOrTypes'])} properties {ix[0]['properties']}")
else:
    note(f"index: {INDEX_NAME} NOT FOUND")
note(f"after: nodes {NODES_AFTER}, relationships {RELS_AFTER}, unchanged: {(NODES_AFTER, RELS_AFTER) == (NODES_BEFORE, RELS_BEFORE)}")
note(f"test search for the first word of a vendor name: {len(hits)} hits, top labels {[h['label'] for h in hits]}")
DRIVER.close()

# COMMAND ----------

# MAGIC %md ## Result - send this cell's output back

# COMMAND ----------

print("=" * 20, "COPY FROM HERE", "=" * 20)
for line in REPORT:
    print(line)
print("=" * 20, "COPY TO HERE", "=" * 20)
