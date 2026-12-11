# Databricks notebook source
# MAGIC %md
# MAGIC # Genie preparation - Phase 0 readiness check
# MAGIC
# MAGIC Answers what Phases 1-4 need to know before anything is created:
# MAGIC
# MAGIC | # | Question |
# MAGIC |---|---|
# MAGIC | 1 | Are any of the 19 planned new names already taken in the schema? |
# MAGIC | 2 | Do all 44 source objects the Genie views and `change_events` read from exist, plus `normalize_resource`? |
# MAGIC | 3 | Do you own the v1 objects and the schema (proof you can add views and tables)? |
# MAGIC | 4 | How large are the 3 serial links (`HAS_HOUSING_FROM`, `PACKED_IN`, `HAS_BRACKET_FROM`) left out of Aura? |
# MAGIC | 5 | Is Aura reachable, how full is it, which labels and links does it hold, and is there a full-text index? |
# MAGIC
# MAGIC **What it does not do:** it creates, changes and deletes nothing - in the schema or in Aura (Aura is opened in a read-only session). It reads no business rows, only names, counts and grants. It prints no password, user name or Aura host.
# MAGIC
# MAGIC **Before running:** if Aura was unused for a few days it is paused - resume it at console.aura.neo4j.io first. On the instance page, note the node and relationship limits of your plan; if they differ from `AURA_NODE_LIMIT` / `AURA_REL_LIMIT` in the settings cell, change those two numbers.
# MAGIC
# MAGIC **How to run:** attach **Serverless**, then **Run all**. Copy everything between the two `COPY` lines at the end and send it back.

# COMMAND ----------

# MAGIC %pip install neo4j

# COMMAND ----------

CATALOG = "cmegtmdev"
SCHEMA = "manufacturing_coe"
NEO4J_SCOPE = "nexus_neo4j"
AURA_NODE_LIMIT = 200000
AURA_REL_LIMIT = 400000

# COMMAND ----------

import hashlib
from urllib.parse import urlparse

FQN = f"{CATALOG}.{SCHEMA}"
REPORT = []


def note(section, text):
    line = f"[{section}] {text}"
    REPORT.append(line)
    print(line)


def failed(section, err, hide=()):
    msg = str(err)
    for value in hide:
        if value:
            msg = msg.replace(value, "<hidden>")
    note(section, f"ERROR {type(err).__name__}: {msg[:300]}")


ME = spark.sql("SELECT current_user() AS u").collect()[0]["u"]
LIVE = {r.tableName for r in spark.sql(f"SHOW TABLES IN {FQN}").collect() if not r.isTemporary}
FINGERPRINT = hashlib.sha256("|".join(sorted(LIVE)).encode()).hexdigest()[:16]
note("0 baseline", f"{len(LIVE)} objects in {FQN}, name fingerprint {FINGERPRINT}")

# COMMAND ----------

# MAGIC %md ## 1. Planned new names are free

# COMMAND ----------

G_VIEWS = ["container_processing", "process_data", "defects", "serial_results", "genealogy", "batches",
           "resource_status", "tool_life", "work_orders", "wo_status", "measurements", "calibrations",
           "change_events", "quality_records", "deliveries", "spec_limits", "employees"]
NEW_NAMES = ["gold_change_events", "gold_genie_context_keys", "ops_genie_space"] + [f"gold_g_{v}" for v in G_VIEWS]

note("1 names", f"{len(NEW_NAMES)} planned names, collisions: {sorted(set(NEW_NAMES) & LIVE)}")
similar = sorted(n for n in LIVE if "genie" in n or n.startswith("gold_g_") or "change_event" in n)
note("1 names", f"existing names containing genie / change_event or starting gold_g_: {similar}")

# COMMAND ----------

# MAGIC %md ## 2. Source objects exist

# COMMAND ----------

SILVER = """cmms__a_pm cmms__asset cmms__assetspec cmms__measurement cmms__measurepoint cmms__workorder cmms__wostatus
erp__eord erp__kna1 erp__likp erp__lips erp__makt mes__audit_log mes__component_issue mes__container mes__data_collection
mes__defect mes__employee mes__history_mainline mes__product mes__resource_status_history mes__serial_test_result
mes__spec mes__spec_parameter mes__tool_life plm__tc_change_notice plm__tc_change_relation plm__tc_characteristic
plm__tc_item_revision qms__calibration qms__capa qms__customer_complaint qms__deviation qms__eight_d qms__gauge
qms__lpa_result qms__ncr qms__scar""".split()
SOURCES = [f"silver_{s}" for s in SILVER] + ["gold_v_batch", "gold_v_employee", "gold_v_tool_instance",
                                              "gold_v_work_order", "gold_graph_nodes", "gold_graph_edges"]

note("2 sources", f"{len(SOURCES)} checked, missing: {sorted(n for n in SOURCES if n not in LIVE)}")
try:
    fns = [r[0] for r in spark.sql(f"SHOW USER FUNCTIONS IN {FQN} LIKE 'normalize_resource'").collect()]
    note("2 sources", f"normalize_resource found: {fns}")
except Exception as e:
    failed("2 sources", e)

# COMMAND ----------

# MAGIC %md ## 3. Ownership and grants

# COMMAND ----------

try:
    owner = spark.sql(f"SELECT schema_owner FROM {CATALOG}.information_schema.schemata WHERE schema_name = '{SCHEMA}'").collect()
    note("3 access", f"schema owned by: {'you' if owner and owner[0].schema_owner == ME else 'another principal'}")
    rows = spark.sql(f"""SELECT table_name, table_owner FROM {CATALOG}.information_schema.tables
WHERE table_schema = '{SCHEMA}' AND table_name IN ('gold_v_batch', 'gold_graph_edges', 'silver_mes__container')""").collect()
    for r in sorted(rows, key=lambda x: x.table_name):
        note("3 access", f"{r.table_name} owned by: {'you' if r.table_owner == ME else 'another principal'}")
    privs = spark.sql(f"""SELECT grantee, privilege_type FROM {CATALOG}.information_schema.schema_privileges
WHERE schema_name = '{SCHEMA}'""").collect()
    note("3 access", f"schema privileges granted directly to you: {sorted({p.privilege_type for p in privs if p.grantee == ME})}")
    note("3 access", f"schema privileges granted to others or groups: {sorted({p.privilege_type for p in privs if p.grantee != ME})}")
except Exception as e:
    failed("3 access", e)

# COMMAND ----------

# MAGIC %md ## 4. Size of the 3 serial links left out of Aura

# COMMAND ----------

SERIAL_LINKS = ["HAS_HOUSING_FROM", "PACKED_IN", "HAS_BRACKET_FROM"]
LINK_TOTAL = None
LAKE_LABEL_COUNTS = {}
try:
    in_list = ", ".join(f"'{t}'" for t in SERIAL_LINKS)
    rows = spark.sql(f"""SELECT type, src_label, dst_label, count(*) AS n FROM {FQN}.gold_graph_edges
WHERE type IN ({in_list}) GROUP BY type, src_label, dst_label ORDER BY type""").collect()
    for r in rows:
        note("4 links", f"{r.type}: {r.src_label} -> {r.dst_label}, {r.n} rows")
    LINK_TOTAL = sum(r.n for r in rows)
    note("4 links", f"total serial-link rows: {LINK_TOTAL}")
    labels = sorted({r.src_label for r in rows} | {r.dst_label for r in rows})
    if labels:
        label_list = ", ".join(f"'{l}'" for l in labels)
        LAKE_LABEL_COUNTS = {r.label: r.n for r in spark.sql(
            f"SELECT label, count(*) AS n FROM {FQN}.gold_graph_nodes WHERE label IN ({label_list}) GROUP BY label").collect()}
        note("4 links", f"lakehouse node counts for link endpoints: {LAKE_LABEL_COUNTS}")
except Exception as e:
    failed("4 links", e)

# COMMAND ----------

# MAGIC %md ## 5. Aura (read-only session)

# COMMAND ----------

from neo4j import GraphDatabase, READ_ACCESS

LINKING_LABELS = ["Vendor", "Customer", "Material", "Resource", "Employee"]
uri = user = pwd = host = None
try:
    uri = dbutils.secrets.get(NEO4J_SCOPE, "aura_uri")
    user = dbutils.secrets.get(NEO4J_SCOPE, "aura_user")
    pwd = dbutils.secrets.get(NEO4J_SCOPE, "aura_password")
    host = urlparse(uri).hostname
    with GraphDatabase.driver(uri, auth=(user, pwd)) as driver:
        driver.verify_connectivity()
        with driver.session(default_access_mode=READ_ACCESS) as s:
            comp = s.run("CALL dbms.components() YIELD name, versions, edition RETURN name, versions, edition").single()
            note("5 aura", f"{comp['name']} {comp['versions']} {comp['edition']}")
            nodes = s.run("MATCH (n) RETURN count(n) AS c").single()["c"]
            rels = s.run("MATCH ()-[r]->() RETURN count(r) AS c").single()["c"]
            note("5 aura", f"nodes {nodes} of {AURA_NODE_LIMIT} ({100 * nodes / AURA_NODE_LIMIT:.1f}%), "
                           f"relationships {rels} of {AURA_REL_LIMIT} ({100 * rels / AURA_REL_LIMIT:.1f}%)")
            aura_labels = {r["label"]: r["c"] for r in s.run("MATCH (n) RETURN labels(n)[0] AS label, count(*) AS c")}
            note("5 aura", f"{len(aura_labels)} labels: {dict(sorted(aura_labels.items(), key=lambda kv: -kv[1]))}")
            note("5 aura", f"linking labels: {({l: aura_labels.get(l, 0) for l in LINKING_LABELS})}")
            rel_types = sorted(r["relationshipType"] for r in s.run("CALL db.relationshipTypes() YIELD relationshipType RETURN relationshipType"))
            note("5 aura", f"{len(rel_types)} relationship types; serial links present: {[t for t in SERIAL_LINKS if t in rel_types]}")
            fulltext = s.run("SHOW INDEXES YIELD name, type, state, labelsOrTypes, properties WHERE type = 'FULLTEXT' "
                             "RETURN name, state, labelsOrTypes, properties").data()
            note("5 aura", f"full-text indexes: {fulltext}")
            if LINK_TOTAL is not None:
                extra_nodes = sum(max(0, n - aura_labels.get(l, 0)) for l, n in LAKE_LABEL_COUNTS.items())
                note("5 aura", f"endpoint labels lakehouse vs aura: {({l: (n, aura_labels.get(l, 0)) for l, n in LAKE_LABEL_COUNTS.items()})}")
                note("5 aura", f"if serial links were loaded: nodes {nodes + extra_nodes} ({100 * (nodes + extra_nodes) / AURA_NODE_LIMIT:.1f}%), "
                               f"relationships {rels + LINK_TOTAL} ({100 * (rels + LINK_TOTAL) / AURA_REL_LIMIT:.1f}%)")
except Exception as e:
    failed("5 aura", e, hide=(uri, host, user, pwd))

# COMMAND ----------

# MAGIC %md ## Result - copy everything between the two COPY lines and send it back

# COMMAND ----------

print("=" * 20, "COPY FROM HERE", "=" * 20)
for line in REPORT:
    print(line)
print("=" * 20, "COPY TO HERE", "=" * 20)
