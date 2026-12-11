# Databricks notebook source
# MAGIC %md
# MAGIC # Genie preparation - G2: the 17 Genie views and the context-keys table
# MAGIC
# MAGIC Creates the Genie-ready views the design calls `gold.g_*` as `gold_g_*` in this schema, each with the
# MAGIC design's description as its comment, plus the empty table `gold_genie_context_keys` that the question flow
# MAGIC fills later. View SQL is copied from the design's `config/genie_space.yaml` (`views`), with only these changes:
# MAGIC
# MAGIC | Change | Why |
# MAGIC |---|---|
# MAGIC | `{silver}.x__y` -> `silver_x__y`, `{gold}.x` -> `gold_x`, `{silver}.normalize_resource` -> `normalize_resource` | our schema's naming |
# MAGIC | `g_quality_records`: `linked_capas` -> `linked_cap_as` | our silver table names that column `linked_cap_as` |
# MAGIC | `g_spec_limits`: `c.*`, `ch.*`, `SELECT *`, `sp.*` written out as explicit columns | no `SELECT *`; same output columns |
# MAGIC
# MAGIC **Run G1 first** (`gold_change_events` must exist).
# MAGIC **What it writes:** the 18 names in `TARGETS`, nothing else. The guard cell stops before any write if a
# MAGIC source is missing or a target exists and is owned by someone else. The last cell proves the schema
# MAGIC differs from the Phase 0 baseline by exactly the new names.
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


dbutils.widgets.text("baseline_fingerprint", "6e9df47565777f87")
BASELINE_FINGERPRINT = dbutils.widgets.get("baseline_fingerprint")

# COMMAND ----------

TARGETS = [
    "gold_g_container_processing",
    "gold_g_process_data",
    "gold_g_defects",
    "gold_g_serial_results",
    "gold_g_genealogy",
    "gold_g_batches",
    "gold_g_resource_status",
    "gold_g_tool_life",
    "gold_g_work_orders",
    "gold_g_wo_status",
    "gold_g_measurements",
    "gold_g_calibrations",
    "gold_g_change_events",
    "gold_g_quality_records",
    "gold_g_deliveries",
    "gold_g_spec_limits",
    "gold_g_employees",
    "gold_genie_context_keys",
]
SOURCES = [
    "gold_v_batch",
    "gold_v_employee",
    "gold_v_tool_instance",
    "gold_v_work_order",
    "silver_cmms__asset",
    "silver_cmms__assetspec",
    "silver_cmms__measurement",
    "silver_cmms__measurepoint",
    "silver_cmms__workorder",
    "silver_cmms__wostatus",
    "silver_erp__kna1",
    "silver_erp__likp",
    "silver_erp__lips",
    "silver_erp__makt",
    "silver_mes__component_issue",
    "silver_mes__container",
    "silver_mes__data_collection",
    "silver_mes__defect",
    "silver_mes__history_mainline",
    "silver_mes__product",
    "silver_mes__resource_status_history",
    "silver_mes__serial_test_result",
    "silver_mes__spec",
    "silver_mes__spec_parameter",
    "silver_plm__tc_characteristic",
    "silver_plm__tc_item_revision",
    "silver_qms__calibration",
    "silver_qms__capa",
    "silver_qms__customer_complaint",
    "silver_qms__eight_d",
    "silver_qms__gauge",
    "silver_qms__ncr",
    "silver_qms__scar",
    "gold_change_events",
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

# MAGIC %md ## The 17 views (copied from the design, changes listed above)

# COMMAND ----------

VIEWS = {
    "g_container_processing": r"""
SELECT h.container_name, c.product, p.description AS product_description, c.mfg_order_name AS production_order,
       c.erp_batch AS output_batch, h.step_name, h.resource_name, max(h.spec_revision) AS spec_revision,
       min(CASE WHEN h.txn_type = 'MoveIn' THEN h.txn_date END) AS started_at,
       max(CASE WHEN h.txn_type = 'MoveStd' THEN h.txn_date END) AS finished_at,
       max(CASE WHEN h.txn_type = 'MoveIn' THEN try_cast(h.qty AS INT) END) AS qty_in,
       max(CASE WHEN h.txn_type = 'MoveStd' THEN try_cast(h.qty AS INT) END) AS qty_out,
       max(CASE WHEN h.txn_type = 'MoveStd' THEN lower(h.employee) END) AS employee,
       max(CASE WHEN h.txn_type = 'MoveIn' THEN h.shift END) AS shift
FROM {silver}.mes__history_mainline h
JOIN {silver}.mes__container c ON c.container_name = h.container_name
LEFT JOIN {silver}.mes__product p ON p.product_name = c.product
WHERE h.txn_type IN ('MoveIn', 'MoveStd') AND h.resource_name IS NOT NULL
GROUP BY h.container_name, c.product, p.description, c.mfg_order_name, c.erp_batch, h.step_name, h.resource_name
""",
    "g_process_data": r"""
SELECT container_name, product, step_name, spec_revision, resource_name, data_point_name, try_cast(sample_no AS INT) AS sample_no,
       try_cast(value AS DOUBLE) AS value, unit, try_cast(lower_limit AS DOUBLE) AS lower_limit, try_cast(upper_limit AS DOUBLE) AS upper_limit,
       (is_out_of_spec = 'Y') AS is_out_of_spec, txn_date AS measured_at, lower(employee) AS employee,
       (container_name IS NULL) AS is_daily_equipment_check
FROM {silver}.mes__data_collection
""",
    "g_defects": r"""
SELECT defect_id, txn_date AS detected_at, container_name, serial_number, product, mfg_order_name AS production_order, step_name,
       resource_name, defect_code, defect_description, defect_category, try_cast(qty AS INT) AS qty, disposition, lower(employee) AS employee, comments
FROM {silver}.mes__defect
""",
    "g_serial_results": r"""
SELECT s.serial_number, s.product, s.container_name AS pack_container, s.housing_container, s.bracket_container,
       s.mfg_order_name AS production_order, s.st10_timestamp AS assembled_at, s.eol_timestamp AS tested_at, s.eol_resource,
       s.test_program_version, s.bleeder_spec_revision,
       try_cast(s.press_force_kn AS DOUBLE) AS press_force_kn, try_cast(s.piston_depth_mm AS DOUBLE) AS piston_depth_mm,
       try_cast(s.bleeder_torque_nm AS DOUBLE) AS bleeder_torque_nm, try_cast(s.guide_bolt_torque1_nm AS DOUBLE) AS guide_bolt_torque1_nm,
       try_cast(s.guide_bolt_torque2_nm AS DOUBLE) AS guide_bolt_torque2_nm, try_cast(s.eol_hp_drop_bar AS DOUBLE) AS eol_hp_drop_bar,
       try_cast(s.eol_lp_leak_sccm AS DOUBLE) AS eol_lp_leak_sccm, try_cast(s.drag_torque_nm AS DOUBLE) AS drag_torque_nm,
       try_cast(s.piston_rollback_mm AS DOUBLE) AS piston_rollback_mm, s.first_pass_result, s.fail_code, s.retest_result, s.final_status,
       c.shipped_delivery AS delivery, l.kunnr AS customer, c.ship_date AS shipped_at
FROM {silver}.mes__serial_test_result s
LEFT JOIN {silver}.mes__container c ON c.container_name = s.container_name
LEFT JOIN {silver}.erp__likp l ON l.vbeln = c.shipped_delivery
""",
    "g_genealogy": r"""
SELECT ci.container_name, ci.product AS container_product, ci.step_name, ci.component_product AS component_material,
       m.maktx AS component_description,
       CASE WHEN ci.from_container_name IS NULL THEN concat(ci.component_product, '|', ci.component_lot) END AS batch_key,
       ci.component_lot AS sap_batch, ci.vendor_lot_number AS vendor_lot, ci.vendor, ci.from_container_name AS source_container,
       try_cast(ci.issue_qty AS DOUBLE) AS qty, ci.txn_date AS issued_at
FROM {silver}.mes__component_issue ci LEFT JOIN {silver}.erp__makt m ON m.matnr = ci.component_product
""",
    "g_batches": r"""
SELECT b.key AS batch_key, b.material, t.maktx AS material_description, b.batch AS sap_batch, b.vendor, b.vendor_name, b.vendor_batch,
       b.manufactured_on, b.goods_receipt_date, b.restricted, b.origin, b.inspection_lot, b.lot_qty, b.usage_decision,
       b.usage_decision_date, b.ud_remark
FROM {gold}.v_batch b LEFT JOIN {silver}.erp__makt t ON t.matnr = b.material
""",
    "g_resource_status": r"""
SELECT resource_name, status_code, status_reason, start_time, end_time, try_cast(duration_min AS DOUBLE) AS duration_min, comments,
       maintenance_ref
FROM {silver}.mes__resource_status_history
""",
    "g_tool_life": r"""
SELECT tool_instance_id, resource_name, tool_pocket, tool_description, tool_material, mounted_date, removed_date,
       try_cast(parts_produced AS INT) AS parts_produced, try_cast(life_limit_qty AS INT) AS life_limit_qty,
       try_cast(standard_life_qty AS INT) AS standard_life_qty, life_limit_deviates_from_standard, ran_beyond_standard_life,
       removal_reason, mounted_by
FROM {gold}.v_tool_instance
""",
    "g_work_orders": r"""
WITH m AS (SELECT assetnum, {silver}.normalize_resource(alnvalue) AS mes_resource
           FROM {silver}.cmms__assetspec WHERE assetattrid = 'MES_RESOURCE')
SELECT w.wonum, w.assetnum, a.description AS asset_description, a.parent AS parent_asset,
       coalesce(m1.mes_resource, m2.mes_resource) AS mes_resource, w.worktype, w.description, w.status, w.reportdate, w.actstart,
       w.actfinish, w.pmnum, try_cast(w.downtime AS DOUBLE) AS downtime_hours, w.problem, w.cause, w.remedy, w.reportedby, w.lead
FROM {gold}.v_work_order w
LEFT JOIN {silver}.cmms__asset a ON a.assetnum = w.assetnum
LEFT JOIN m m1 ON m1.assetnum = w.assetnum
LEFT JOIN m m2 ON m2.assetnum = a.parent
""",
    "g_wo_status": r"""
SELECT s.wonum, w.assetnum, w.worktype, s.status, s.changedate, s.changeby, s.memo
FROM {silver}.cmms__wostatus s JOIN {silver}.cmms__workorder w ON w.wonum = s.wonum
""",
    "g_measurements": r"""
WITH m AS (SELECT assetnum, {silver}.normalize_resource(alnvalue) AS mes_resource
           FROM {silver}.cmms__assetspec WHERE assetattrid = 'MES_RESOURCE')
SELECT x.pointnum, x.assetnum, p.description AS point_description, coalesce(m1.mes_resource, m2.mes_resource) AS mes_resource,
       x.measuredate AS measured_at, try_cast(x.measurementvalue AS DOUBLE) AS value,
       try_cast(p.lowerwarnlimit AS DOUBLE) AS lower_warning, try_cast(p.upperwarnlimit AS DOUBLE) AS upper_warning,
       try_cast(p.loweractionlimit AS DOUBLE) AS lower_action, try_cast(p.upperactionlimit AS DOUBLE) AS upper_action,
       x.inspector, x.wonum
FROM {silver}.cmms__measurement x
JOIN {silver}.cmms__measurepoint p ON p.pointnum = x.pointnum
LEFT JOIN {silver}.cmms__asset a ON a.assetnum = x.assetnum
LEFT JOIN m m1 ON m1.assetnum = x.assetnum
LEFT JOIN m m2 ON m2.assetnum = a.parent
""",
    "g_calibrations": r"""
SELECT c.calibration_id, c.gauge_id, g.description AS gauge_description, g.gauge_type, g.assigned_resource, c.cal_date, c.due_date,
       c.as_found_result, try_cast(c.as_found_error_pct AS DOUBLE) AS as_found_error_pct, try_cast(c.days_overdue AS INT) AS days_overdue,
       c.adjusted, c.next_due_date, c.impact_assessment_ncr, c.performed_by
FROM {silver}.qms__calibration c JOIN {silver}.qms__gauge g ON g.gauge_id = c.gauge_id
""",
    "g_change_events": r"""
SELECT event_ts, entity_ref, split(entity_ref, ':')[0] AS entity_label, substr(entity_ref, instr(entity_ref, ':') + 1) AS entity_key,
       event_type, summary, source_system, source_ref
FROM {gold}.change_events
""",
    "g_quality_records": r"""
SELECT 'NCR' AS record_type, ncr_id AS record_id, title, date_opened AS opened_at, date_closed AS closed_at, status,
       sap_material AS material, CAST(NULL AS STRING) AS customer_id, vendor, defect_code, description,
       root_cause_summary AS root_cause_text, concat_ws('; ', linked_8d, linked_capa, linked_scar) AS linked_records, mes_resource AS resources
FROM {silver}.qms__ncr
UNION ALL
SELECT 'Complaint', complaint_id, symptom, date_received, date_closed, status, sap_material, customer_id, NULL, NULL,
       problem_description, NULL, eight_d_id, NULL FROM {silver}.qms__customer_complaint
UNION ALL
SELECT '8D', eight_d_id, title, date_opened, date_closed, status, sap_material, NULL, NULL, NULL, d2_problem_description,
       concat_ws(' | ', d4_root_cause_occurrence, d4_root_cause_escape), linked_cap_as, NULL FROM {silver}.qms__eight_d
UNION ALL
SELECT 'CAPA', capa_id, description, date_opened, date_completed, status, NULL, NULL, NULL, NULL, description, NULL, source_id, NULL
FROM {silver}.qms__capa
UNION ALL
SELECT 'SCAR', scar_id, problem_description, date_issued, date_closed, status, sap_material, NULL, vendor_id, NULL,
       problem_description, supplier_root_cause, ncr_id, NULL FROM {silver}.qms__scar
""",
    "g_deliveries": r"""
SELECT l.vbeln AS delivery, l.kunnr AS customer, k.name1 AS customer_name, i.matnr AS material, i.charg AS sap_batch,
       try_cast(i.lfimg AS DOUBLE) AS qty, l.wadat AS planned_goods_issue, l.wadat_ist AS actual_goods_issue,
       datediff(l.wadat_ist, l.wadat) AS days_late
FROM {silver}.erp__likp l JOIN {silver}.erp__lips i ON i.vbeln = l.vbeln LEFT JOIN {silver}.erp__kna1 k ON k.kunnr = l.kunnr
""",
    "g_spec_limits": r"""
WITH sp AS (
  SELECT p.spec_name, p.spec_revision, s.effective_from, s.effective_to, p.data_point_name,
         try_cast(p.lower_limit AS DOUBLE) AS mes_lower_limit, try_cast(p.target AS DOUBLE) AS mes_target,
         try_cast(p.upper_limit AS DOUBLE) AS mes_upper_limit, p.limit_action, p.characteristic_ref
  FROM {silver}.mes__spec_parameter p JOIN {silver}.mes__spec s ON s.spec_name = p.spec_name AND s.spec_revision = p.spec_revision),
ch AS (
  SELECT c.char_id, c.item_id, c.item_revision_id, c.characteristic, c.nominal, c.lsl, c.usl,
             r.effectivity_date, r.release_status FROM {silver}.plm__tc_characteristic c
  JOIN {silver}.plm__tc_item_revision r ON r.item_id = c.item_id AND r.item_revision_id = c.item_revision_id),
latest AS (
  SELECT item_id, item_revision_id, characteristic, nominal, lsl, usl, effectivity_date FROM (SELECT ch.char_id, ch.item_id,
                     ch.item_revision_id, ch.characteristic, ch.nominal, ch.lsl, ch.usl, ch.effectivity_date, ch.release_status, row_number() OVER (PARTITION BY item_id, characteristic ORDER BY item_revision_id DESC) AS rn
                 FROM ch WHERE release_status = 'Released') WHERE rn = 1)
SELECT sp.spec_name, sp.spec_revision, sp.effective_from, sp.effective_to, sp.data_point_name, sp.mes_lower_limit, sp.mes_target,
           sp.mes_upper_limit, sp.limit_action, sp.characteristic_ref, linked.item_id AS plm_item, linked.characteristic AS plm_characteristic, linked.item_revision_id AS plm_linked_revision,
       try_cast(linked.lsl AS DOUBLE) AS plm_linked_lsl, try_cast(linked.usl AS DOUBLE) AS plm_linked_usl,
       latest.item_revision_id AS plm_latest_revision, latest.effectivity_date AS plm_latest_effective,
       try_cast(latest.lsl AS DOUBLE) AS plm_latest_lsl, try_cast(latest.nominal AS DOUBLE) AS plm_latest_nominal,
       try_cast(latest.usl AS DOUBLE) AS plm_latest_usl
FROM sp
LEFT JOIN ch linked ON linked.char_id = sp.characteristic_ref
LEFT JOIN latest ON latest.item_id = linked.item_id AND latest.characteristic = linked.characteristic
""",
    "g_employees": r"""
SELECT key AS employee_key, full_name, employee_number, role, shift, area, hire_date, agency_name, not_in_sap_hr,
       certified_resources, in_training_resources
FROM {gold}.v_employee
""",
}

DESCRIPTIONS = {
    "g_container_processing": 'One row per container x process step x machine: when it ran, quantities in/out, operator, spec revision used (as-built). Key for genealogy and machine attribution.',
    "g_process_data": 'Process / quality measurements sampled per container and step (bore diameter, roughness, leak rate, cure temperature, DTV...). is_daily_equipment_check = true rows are master/verification checks of the machine, not product.',
    "g_defects": 'Defects recorded in MES (container- or serial-level) with code, quantity and disposition.',
    "g_serial_results": 'Serial-level assembly rundown and end-of-line test results for calipers, with the housing/bracket containers each serial was built from and where it was shipped.',
    "g_genealogy": 'Component consumption: which supplier batch (batch_key = material|sap_batch) or upstream container went into each container.',
    "g_batches": 'Purchased and produced SAP batches with vendor, vendor lot and incoming inspection usage decision.',
    "g_resource_status": 'Machine state intervals (unscheduled down, scheduled down/PM, non-scheduled) with reasons and maintenance references.',
    "g_tool_life": 'Cutting tool instances per machine: mounted/removed, parts produced, life limit entered vs standard life.',
    "g_work_orders": 'Maintenance work orders (Maximo) with failure codes, mapped to the MES machine (mes_resource).',
    "g_wo_status": 'Status history of maintenance work orders including free-text memos (postponements, waiting for material...).',
    "g_measurements": 'Condition-monitoring readings (spindle vibration, coolant concentration/pH) with warning and action limits.',
    "g_calibrations": 'Gauge calibration events with as-found result, error % and days overdue, per machine (assigned_resource).',
    "g_change_events": "Unified 'what changed' timeline across MES, Maximo, Teamcenter, QMS and SAP. entity_ref = '<Label>:<key>'.",
    "g_quality_records": 'NCRs, customer complaints, 8D reports, CAPAs and SCARs. Text fields are human statements, not verified facts.',
    "g_deliveries": 'Outbound deliveries per batch with planned vs actual goods issue (days_late).',
    "g_spec_limits": 'MES spec limits per revision vs the PLM characteristic they implement and vs the latest released PLM revision (configuration drift).',
    "g_employees": 'People with role, shift, agency flag and certification status per machine.',
}

CONTEXT_TABLE_DDL = r"""
CREATE TABLE IF NOT EXISTS {gold}.genie_context_keys (
  context_id STRING NOT NULL, created_at TIMESTAMP, label STRING, key STRING, role STRING, ts_from STRING, ts_to STRING)
CLUSTER BY (context_id)
COMMENT 'Graph context handed to Genie: keys resolved in the Neo4j knowledge graph for one question (context_id).'
"""

# COMMAND ----------

for name, sql in VIEWS.items():
    comment = DESCRIPTIONS[name].replace("'", "")
    spark.sql(f"CREATE OR REPLACE VIEW {FQN}.gold_{name} COMMENT '{comment}' AS {render(sql)}")
    print("created view", f"gold_{name}")
spark.sql(render(CONTEXT_TABLE_DDL))
print("context table ready: gold_genie_context_keys")

# COMMAND ----------

# MAGIC %md ## Result - send this cell's output back

# COMMAND ----------

import hashlib

for name in VIEWS:
    n = spark.sql(f"SELECT count(*) AS n FROM {FQN}.gold_{name}").collect()[0]["n"]
    print(f"gold_{name}: {n} rows")
print("gold_genie_context_keys:", spark.sql(f"SELECT count(*) AS n FROM {FQN}.gold_genie_context_keys").collect()[0]["n"], "rows")
NEW_NAMES = set(TARGETS) | {"gold_change_events"}
after = {r.tableName for r in spark.sql(f"SHOW TABLES IN {FQN}").collect() if not r.isTemporary}
print("objects now:", len(after), "| new names present:", len(NEW_NAMES & after), "of", len(NEW_NAMES))
rest = sorted(after - NEW_NAMES)
fp = hashlib.sha256("|".join(rest).encode()).hexdigest()[:16]
print("everything else:", len(rest), "objects, fingerprint", fp, "| matches Phase 0 baseline:", fp == BASELINE_FINGERPRINT)
