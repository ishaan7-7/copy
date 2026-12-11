# Databricks notebook source
# MAGIC %md
# MAGIC # Genie preparation - G1: `gold_change_events`
# MAGIC
# MAGIC Builds the unified "what changed" timeline the Genie design calls `gold.change_events`, as the table
# MAGIC `gold_change_events` in this schema. The 14 feed queries are copied unchanged from the design's
# MAGIC `config/hydration.yaml` (`derived.change_events`); only the table addressing is translated
# MAGIC (`{silver}.x__y` -> `silver_x__y`). The build steps match the design's notebook 03.
# MAGIC
# MAGIC **What it writes:** exactly one object, `gold_change_events` (a table, replaced on every run).
# MAGIC **What it never does:** touch any other object. The guard cell stops before any write if a source is
# MAGIC missing or if `gold_change_events` already exists and is owned by someone else.
# MAGIC
# MAGIC **How to run:** attach **Serverless**, **Run all**, send back the output of the last cell.

# COMMAND ----------

dbutils.widgets.text("catalog", "cmegtmdev")
dbutils.widgets.text("schema", "manufacturing_coe")
CATALOG = dbutils.widgets.get("catalog")
SCHEMA = dbutils.widgets.get("schema")
FQN = f"{CATALOG}.{SCHEMA}"


def render(sql):
    return (sql.replace("{silver}.normalize_resource", f"{FQN}.normalize_resource")
               .replace("{silver}.", f"{FQN}.silver_")
               .replace("{gold}.", f"{FQN}.gold_"))

# COMMAND ----------

TARGETS = ["gold_change_events"]
SOURCES = [
    "silver_cmms__a_pm",
    "silver_cmms__measurement",
    "silver_cmms__measurepoint",
    "silver_cmms__workorder",
    "silver_cmms__wostatus",
    "silver_erp__eord",
    "silver_mes__audit_log",
    "silver_mes__employee",
    "silver_mes__resource_status_history",
    "silver_mes__spec",
    "silver_mes__tool_life",
    "silver_plm__tc_change_notice",
    "silver_plm__tc_change_relation",
    "silver_qms__calibration",
    "silver_qms__deviation",
    "silver_qms__gauge",
    "silver_qms__lpa_result",
]

# COMMAND ----------

ME = spark.sql("SELECT current_user() AS u").collect()[0]["u"]
LIVE = {r.tableName for r in spark.sql(f"SHOW TABLES IN {FQN}").collect() if not r.isTemporary}


def owner_of(name):
    for r in spark.sql(f"DESCRIBE TABLE EXTENDED {FQN}.{name}").collect():
        if r.col_name == "Owner":
            return r.data_type
    return None


missing = sorted(n for n in SOURCES if n not in LIVE)
if missing:
    raise RuntimeError(f"stopping before any write: source objects missing: {missing}")
not_mine = sorted(n for n in TARGETS if n in LIVE and owner_of(n) != ME)
if not_mine:
    raise RuntimeError(f"stopping before any write: these names exist and are not owned by you: {not_mine}")
print(f"guard passed: {len(SOURCES)} sources present; targets {TARGETS}")
print(f"already existing and owned by you (will be replaced): {sorted(n for n in TARGETS if n in LIVE)}")

# COMMAND ----------

# MAGIC %md ## The 14 feeds (copied from the design)

# COMMAND ----------

FEEDS = {
    "mes_audit_log": r"""
SELECT audit_timestamp AS event_ts,
       CASE object_type
         WHEN 'Resource' THEN concat('Resource:', object_name)
         WHEN 'Spec' THEN concat('Spec:', object_name)
         WHEN 'ToolInstance' THEN concat('ToolInstance:', object_name)
         WHEN 'Employee' THEN concat('Employee:', lower(object_name))
         WHEN 'EmployeeCertification' THEN concat('Employee:', lower(split(object_name, '/')[0]))
         WHEN 'DataCollectionDef' THEN concat('Resource:', regexp_replace(object_name, '^DC-DAILY-', ''))
         WHEN 'Product' THEN concat('Material:', object_name)
         ELSE concat(object_type, ':', object_name) END AS entity_ref,
       'MES_CONFIG_CHANGE' AS event_type,
       concat(object_type, ' ', object_name, ': ', field_name, ' ', coalesce(old_value, ''), ' -> ', coalesce(new_value, ''),
              CASE WHEN comment IS NOT NULL THEN concat(' (', comment, ')') ELSE '' END) AS summary,
       'MES' AS source_system, audit_id AS source_ref
FROM {silver}.mes__audit_log
""",
    "tool_mounts": r"""
SELECT mounted_date AS event_ts, concat('Resource:', resource_name) AS entity_ref, 'TOOL_MOUNTED' AS event_type,
       concat(tool_pocket, ' ', tool_description, ' mounted (', tool_instance_id, ') life limit ', life_limit_qty, ' by ', coalesce(mounted_by, '?')) AS summary,
       'MES' AS source_system, tool_instance_id AS source_ref
FROM {silver}.mes__tool_life
""",
    "spec_revisions": r"""
SELECT effective_from AS event_ts, concat('Spec:', spec_name) AS entity_ref, 'SPEC_REVISION_EFFECTIVE' AS event_type,
       concat(spec_name, ' revision ', spec_revision, ' effective', CASE WHEN change_note IS NOT NULL THEN concat(': ', change_note) ELSE '' END) AS summary,
       'MES' AS source_system, concat(spec_name, '/', spec_revision) AS source_ref
FROM {silver}.mes__spec
""",
    "unscheduled_downtime": r"""
SELECT start_time AS event_ts, concat('Resource:', resource_name) AS entity_ref, 'UNSCHEDULED_DOWNTIME' AS event_type,
       concat(status_reason, ' (', duration_min, ' min)', CASE WHEN comments IS NOT NULL THEN concat(' - ', comments) ELSE '' END) AS summary,
       'MES' AS source_system, maintenance_ref AS source_ref
FROM {silver}.mes__resource_status_history WHERE status_code = 'Unscheduled Down'
""",
    "pm_changes": r"""
SELECT eaudittimestamp AS event_ts, concat('PM:', pmnum) AS entity_ref, 'PM_DEFINITION_CHANGED' AS event_type,
       concat('PM ', pmnum, ' frequency now ', frequency, ' ', frequnit, ' by ', eauditusername, ' - ', coalesce(memo, '')) AS summary,
       'CMMS' AS source_system, eaudittransid AS source_ref
FROM {silver}.cmms__a_pm
""",
    "wo_status_changes": r"""
SELECT s.changedate AS event_ts, concat('Asset:', w.assetnum) AS entity_ref, concat('WO_', s.status) AS event_type,
       concat('WO ', w.wonum, ' (', w.worktype, ' ', w.description, ') -> ', s.status, CASE WHEN s.memo IS NOT NULL THEN concat(': ', s.memo) ELSE '' END) AS summary,
       'CMMS' AS source_system, w.wonum AS source_ref
FROM {silver}.cmms__wostatus s JOIN {silver}.cmms__workorder w ON w.wonum = s.wonum
WHERE w.worktype IN ('CM', 'EM') OR s.status IN ('CAN', 'WMATL') OR s.memo IS NOT NULL
""",
    "measurement_limit_breaches": r"""
SELECT m.measuredate AS event_ts, concat('Asset:', m.assetnum) AS entity_ref, 'CONDITION_LIMIT_EXCEEDED' AS event_type,
       concat(m.pointnum, ' = ', m.measurementvalue, ' (warn ', coalesce(p.upperwarnlimit, p.lowerwarnlimit), ', action ', coalesce(p.upperactionlimit, p.loweractionlimit), ')') AS summary,
       'CMMS' AS source_system, m.pointnum AS source_ref
FROM {silver}.cmms__measurement m JOIN {silver}.cmms__measurepoint p ON p.pointnum = m.pointnum
WHERE (try_cast(p.upperwarnlimit AS DOUBLE) IS NOT NULL AND try_cast(m.measurementvalue AS DOUBLE) > try_cast(p.upperwarnlimit AS DOUBLE))
   OR (try_cast(p.lowerwarnlimit AS DOUBLE) IS NOT NULL AND try_cast(m.measurementvalue AS DOUBLE) < try_cast(p.lowerwarnlimit AS DOUBLE))
""",
    "ecn_effectivity": r"""
SELECT try_cast(n.effectivity_date AS TIMESTAMP) AS event_ts, concat('ItemRevision:', r.secondary_object) AS entity_ref, 'ECN_EFFECTIVE' AS event_type,
       concat(n.item_id, ' effective: ', n.object_name, ' (workflow ', n.workflow_template, ')') AS summary,
       'PLM' AS source_system, n.item_id AS source_ref
FROM {silver}.plm__tc_change_notice n
JOIN {silver}.plm__tc_change_relation r ON r.primary_object = n.item_id AND r.relation_type = 'CMHasSolutionItem'
""",
    "calibrations": r"""
SELECT c.cal_date AS event_ts, concat('Resource:', g.assigned_resource) AS entity_ref,
       CASE WHEN c.as_found_result = 'Out of Tolerance' THEN 'CALIBRATION_OUT_OF_TOLERANCE' ELSE 'CALIBRATION_OK' END AS event_type,
       concat('Gauge ', g.gauge_id, ' calibrated, as-found ', c.as_found_result, ' (', c.as_found_error_pct, '%), days overdue ', c.days_overdue) AS summary,
       'QMS' AS source_system, c.calibration_id AS source_ref
FROM {silver}.qms__calibration c JOIN {silver}.qms__gauge g ON g.gauge_id = c.gauge_id
WHERE g.assigned_resource IS NOT NULL
""",
    "calibration_due": r"""
SELECT c.due_date AS event_ts, concat('Resource:', g.assigned_resource) AS entity_ref, 'CALIBRATION_DUE' AS event_type,
       concat('Gauge ', g.gauge_id, ' calibration due (performed ', date_format(c.cal_date, 'yyyy-MM-dd'), ')') AS summary,
       'QMS' AS source_system, c.calibration_id AS source_ref
FROM {silver}.qms__calibration c JOIN {silver}.qms__gauge g ON g.gauge_id = c.gauge_id
WHERE g.assigned_resource IS NOT NULL AND try_cast(c.days_overdue AS INT) > 0
""",
    "deviations": r"""
SELECT d.start_date AS event_ts, concat('Material:', trim(m)) AS entity_ref, 'DEVIATION_START' AS event_type,
       concat(d.deviation_id, ': ', d.deviating_condition, ' (', d.reason, ')') AS summary, 'QMS' AS source_system, d.deviation_id AS source_ref
FROM {silver}.qms__deviation d LATERAL VIEW explode(split(d.sap_material, ';')) e AS m
""",
    "new_sources": r"""
SELECT CAST(vdatu AS TIMESTAMP) AS event_ts, concat('Material:', matnr) AS entity_ref, 'SOURCE_LIST_CHANGE' AS event_type,
       concat('Vendor ', lifnr, ' approved source from ', CAST(vdatu AS STRING), ' to ', CAST(bdatu AS STRING)) AS summary, 'ERP' AS source_system, concat(matnr, '/', zeord) AS source_ref
FROM {silver}.erp__eord WHERE vdatu > DATE '2025-01-01'
""",
    "lpa_nonconformities": r"""
SELECT audit_date AS event_ts, concat('Resource:', mes_resource) AS entity_ref, 'LPA_NO' AS event_type,
       concat(question_id, ' ', question, ' -> No: ', coalesce(comment, '')) AS summary, 'QMS' AS source_system, lpa_id AS source_ref
FROM {silver}.qms__lpa_result WHERE answer = 'No'
""",
    "new_employees": r"""
SELECT hire_date AS event_ts, concat('Employee:', lower(employee_name)) AS entity_ref, 'EMPLOYEE_STARTED' AS event_type,
       concat(full_name, ' started as ', role, CASE WHEN agency_name IS NOT NULL THEN concat(' via ', agency_name) ELSE '' END) AS summary,
       'MES' AS source_system, employee_name AS source_ref
FROM {silver}.mes__employee WHERE hire_date >= TIMESTAMP '2026-01-01'
""",
}

# COMMAND ----------

from pyspark.sql import functions as F

parts = []
for name, sql in FEEDS.items():
    df = spark.sql(render(sql)).select(
        F.col("event_ts").cast("timestamp").alias("event_ts"), "entity_ref", "event_type", "summary", "source_system",
        F.col("source_ref").cast("string").alias("source_ref"))
    parts.append(df.withColumn("feed", F.lit(name)))
events = parts[0]
for p in parts[1:]:
    events = events.unionByName(p)
events = events.where("event_ts IS NOT NULL AND entity_ref IS NOT NULL")
events.createOrReplaceTempView("genie_g1_events")
spark.sql(f"""CREATE OR REPLACE TABLE {FQN}.gold_change_events CLUSTER BY (entity_ref, event_ts)
COMMENT 'Unified what-changed timeline across MES, Maximo, Teamcenter, QMS and SAP (Genie design derived.change_events).'
AS SELECT event_ts, entity_ref, event_type, summary, source_system, source_ref, feed FROM genie_g1_events""")
spark.sql(f"OPTIMIZE {FQN}.gold_change_events")
spark.catalog.dropTempView("genie_g1_events")

# COMMAND ----------

# MAGIC %md ## Result - send this cell's output back

# COMMAND ----------

counts = {r.feed: r.n for r in spark.sql(f"SELECT feed, count(*) AS n FROM {FQN}.gold_change_events GROUP BY feed").collect()}
for name in FEEDS:
    print(f"{name}: {counts.get(name, 0)}")
print("total rows:", sum(counts.values()))
print("feeds with 0 rows:", [n for n in FEEDS if counts.get(n, 0) == 0])
