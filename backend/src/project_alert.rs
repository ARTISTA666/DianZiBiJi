use axum::http::StatusCode;
use chrono::Utc;
use serde_json::{json, Value};
use sqlx::{Postgres, Transaction};

use crate::{
    error::ApiError,
    kg_blueprint::project_blueprint_nodes,
    models::{
        AlertEvaluationSummary, AlertMetricSnapshot, AlertThresholdRead,
        AlertThresholdUpsertRequest, ALERT_METRICS, ALERT_METRIC_BLUEPRINT_STAGNANT_DAYS,
        ALERT_METRIC_PROGRESS_DEVIATION, ALERT_METRIC_RETURN_RATE, ALERT_METRIC_REVIEW_STALL_HOURS,
    },
};

pub const ALERT_LEVELS: &[&str] = &["warn", "critical"];
/// 近 N 条审批用于计算退回率（与导师讨论的"提交质量"口径）。
pub const RETURN_RATE_WINDOW: i64 = 10;
const ALERT_RULE_VERSION: &str = "project-alerts-v2";

fn is_alert_metric(metric: &str) -> bool {
    ALERT_METRICS.contains(&metric)
}

/// 项目预警阈值行（缺省阈值在无行时生效）。
pub async fn project_alert_thresholds(
    transaction: &mut Transaction<'_, Postgres>,
    project_id: i32,
) -> Result<Vec<AlertThresholdRead>, ApiError> {
    let rows = sqlx::query_as(
        r#"
        SELECT id, project_id, metric, warn_threshold, critical_threshold, enabled, updated_by, updated_at
        FROM public.project_alert_thresholds
        WHERE project_id = $1
        ORDER BY metric
        "#,
    )
    .bind(project_id)
    .fetch_all(&mut **transaction)
    .await?;
    Ok(rows)
}

/// 指标计算与告警判定（Level = none/warn/critical）。
pub async fn evaluate_project_alerts(
    transaction: &mut Transaction<'_, Postgres>,
    project_id: i32,
) -> Result<AlertEvaluationSummary, ApiError> {
    Ok(evaluate_project_alerts_with_audit(transaction, project_id)
        .await?
        .0)
}

/// Keep the observed inputs beside the result, without changing the public response schema.
pub async fn evaluate_project_alerts_with_audit(
    transaction: &mut Transaction<'_, Postgres>,
    project_id: i32,
) -> Result<(AlertEvaluationSummary, Value), ApiError> {
    let thresholds = project_alert_thresholds(transaction, project_id).await?;
    // Compare database timestamps using the database clock (the Docker host may be skewed).
    let evaluated_at: chrono::DateTime<Utc> = sqlx::query_scalar("SELECT now()")
        .fetch_one(&mut **transaction)
        .await?;
    let mut metrics: Vec<AlertMetricSnapshot> = Vec::new();

    // ── 指标 1：最老待审笔记等待时长（小时）──
    let review_stall: Option<(i32, chrono::DateTime<Utc>, f64)> = sqlx::query_as(
        r#"
        SELECT n.id, n.updated_at, (EXTRACT(EPOCH FROM (now() - n.updated_at)) / 3600.0)::float8
        FROM public.experiment_notes n
        WHERE n.project_id = $1 AND n.status = 'SUBMITTED'::notestatus
        ORDER BY n.updated_at ASC LIMIT 1
        "#,
    )
    .bind(project_id)
    .fetch_optional(&mut **transaction)
    .await?;
    metrics.push(snapshot_metric(
        &thresholds,
        ALERT_METRIC_REVIEW_STALL_HOURS,
        review_stall.as_ref().map_or(0.0, |row| row.2),
    ));

    // ── 指标 2：近 RETURN_RATE_WINDOW 条审批的退回占比 ──
    let recent: Vec<(i32, i32, i32, String, chrono::DateTime<Utc>)> = sqlx::query_as(
        r#"
        SELECT a.id, a.note_id, a.version_id, lower(a.action), a.created_at
        FROM public.note_approvals a
        JOIN public.experiment_notes n ON n.id = a.note_id
        WHERE n.project_id = $1
        ORDER BY a.created_at DESC, a.id DESC
        LIMIT $2
        "#,
    )
    .bind(project_id)
    .bind(RETURN_RATE_WINDOW as i32)
    .fetch_all(&mut **transaction)
    .await?;
    let return_rate = if recent.is_empty() {
        0.0
    } else {
        recent
            .iter()
            .filter(|row| matches!(row.3.as_str(), "return" | "returned"))
            .count() as f64
            / recent.len() as f64
    };
    metrics.push(snapshot_metric(
        &thresholds,
        ALERT_METRIC_RETURN_RATE,
        return_rate,
    ));

    // Coverage, suggestions and alerts use the same canonical type / source-role contract.
    let blueprint_nodes = project_blueprint_nodes(transaction, project_id).await?;
    // 指标 3：匹配实体最近更新间隔；重抽可复位，无匹配取 0，不衡量新增覆盖。
    let blueprint_stagnant = blueprint_nodes
        .iter()
        .filter_map(|node| node.evidence.last_evidence_at)
        .max()
        .map_or(0.0, |latest| {
            (evaluated_at - latest).num_milliseconds() as f64 / 86_400_000.0
        });
    metrics.push(snapshot_metric(
        &thresholds,
        ALERT_METRIC_BLUEPRINT_STAGNANT_DAYS,
        blueprint_stagnant,
    ));

    // ── 指标 4：进展偏差率 = 未覆盖预期计划项占比（无计划项视为 0）──
    let deviation = if blueprint_nodes.is_empty() {
        0.0
    } else {
        blueprint_nodes
            .iter()
            .filter(|node| node.evidence.entity_count == 0)
            .count() as f64
            / blueprint_nodes.len() as f64
    };
    metrics.push(snapshot_metric(
        &thresholds,
        ALERT_METRIC_PROGRESS_DEVIATION,
        deviation,
    ));

    // ── 告警落库：有 warn/critical 才建；同一 (metric, status='open') 幂等去重，值刷新 ──
    for metric in &metrics {
        if metric.level == "none" {
            continue;
        }
        let detail = match metric.metric.as_str() {
            ALERT_METRIC_REVIEW_STALL_HOURS => format!(
                "最老待审笔记已等待 {:.1} 小时（阈值 warn {:.1} / critical {:.1}）",
                metric.value,
                warn_of(&thresholds, &metric.metric),
                critical_of(&thresholds, &metric.metric)
            ),
            ALERT_METRIC_RETURN_RATE => format!(
                "近 {} 条审批退回占比 {:.0}%（阈值 warn {:.0}% / critical {:.0}%）",
                RETURN_RATE_WINDOW,
                metric.value * 100.0,
                warn_of(&thresholds, &metric.metric) * 100.0,
                critical_of(&thresholds, &metric.metric) * 100.0
            ),
            ALERT_METRIC_BLUEPRINT_STAGNANT_DAYS => format!(
                "匹配实体最近更新间隔 {:.0} 天（阈值 warn {:.0} / critical {:.0}）",
                metric.value,
                warn_of(&thresholds, &metric.metric),
                critical_of(&thresholds, &metric.metric)
            ),
            ALERT_METRIC_PROGRESS_DEVIATION => format!(
                "未覆盖预期计划项占比 {:.0}%（阈值 warn {:.0}% / critical {:.0}%）",
                metric.value * 100.0,
                warn_of(&thresholds, &metric.metric) * 100.0,
                critical_of(&thresholds, &metric.metric) * 100.0
            ),
            _ => String::new(),
        };
        upsert_open_alert(
            transaction,
            project_id,
            &metric.metric,
            metric.value,
            &metric.level,
            &detail,
        )
        .await?;
    }

    let summary = AlertEvaluationSummary {
        evaluated_at,
        metrics,
    };
    let blueprint_support: Vec<Value> = blueprint_nodes
        .iter()
        .map(|node| {
            json!({
                "node_id": node.id, "entity_type": node.entity_type, "label": node.label,
                "evidence": node.evidence,
            })
        })
        .collect();
    let supports = json!({
        ALERT_METRIC_REVIEW_STALL_HOURS: {
            "oldest_submitted_note": review_stall.map(|(id, updated_at, hours)| json!({
                "note_id": id, "updated_at": updated_at, "hours": hours,
            })),
        },
        ALERT_METRIC_RETURN_RATE: {
            "window_limit": RETURN_RATE_WINDOW,
            "window_order": "created_at_desc,id_desc",
            "numerator": recent.iter().filter(|row| matches!(row.3.as_str(), "return" | "returned")).count(),
            "denominator": recent.len(),
            "approvals": recent.iter().map(|row| json!({
                "id": row.0, "note_id": row.1, "note_version_id": row.2,
                "action": row.3, "created_at": row.4,
            })).collect::<Vec<_>>(),
        },
        ALERT_METRIC_BLUEPRINT_STAGNANT_DAYS: {
            "latest_evidence_at": blueprint_nodes.iter().filter_map(|node| node.evidence.last_evidence_at).max(),
            "nodes": blueprint_support,
        },
        ALERT_METRIC_PROGRESS_DEVIATION: {
            "numerator": blueprint_nodes.iter().filter(|node| node.evidence.entity_count == 0).count(),
            "denominator": blueprint_nodes.len(),
            "nodes": blueprint_support,
        },
    });
    let mut detail = evaluation_audit_detail(&summary);
    for metric in detail["metrics"]
        .as_array_mut()
        .expect("audit metrics array")
    {
        let name = metric["metric"].as_str().expect("metric name").to_owned();
        metric["warn_threshold"] = json!(warn_of(&thresholds, &name));
        metric["critical_threshold"] = json!(critical_of(&thresholds, &name));
        metric["enabled"] = json!(!thresholds
            .iter()
            .any(|row| row.metric == name && !row.enabled));
        metric["threshold_id"] = json!(thresholds
            .iter()
            .find(|row| row.metric == name)
            .map(|row| row.id));
        metric["support"] = supports[&name].clone();
    }
    Ok((summary, detail))
}

fn warn_of(thresholds: &[AlertThresholdRead], metric: &str) -> f64 {
    thresholds
        .iter()
        .find(|row| row.metric == metric)
        .map(|row| row.warn_threshold)
        .unwrap_or_else(|| default_thresholds(metric).0)
}

fn critical_of(thresholds: &[AlertThresholdRead], metric: &str) -> f64 {
    thresholds
        .iter()
        .find(|row| row.metric == metric)
        .map(|row| row.critical_threshold)
        .unwrap_or_else(|| default_thresholds(metric).1)
}

/// 缺省阈值（导师面谈口径的保守起点，均可在前端调整）。
pub fn default_thresholds(metric: &str) -> (f64, f64) {
    match metric {
        ALERT_METRIC_REVIEW_STALL_HOURS => (72.0, 168.0),
        ALERT_METRIC_RETURN_RATE => (0.3, 0.5),
        ALERT_METRIC_BLUEPRINT_STAGNANT_DAYS => (14.0, 30.0),
        ALERT_METRIC_PROGRESS_DEVIATION => (0.7, 0.9),
        _ => (f64::MAX, f64::MAX),
    }
}

fn snapshot_metric(
    thresholds: &[AlertThresholdRead],
    metric: &str,
    value: f64,
) -> AlertMetricSnapshot {
    let (warn, critical) = default_thresholds(metric);
    let (warn, critical) = thresholds
        .iter()
        .find(|row| row.metric == metric && row.enabled)
        .map(|row| (row.warn_threshold, row.critical_threshold))
        .unwrap_or((warn, critical));
    let disabled = thresholds
        .iter()
        .any(|row| row.metric == metric && !row.enabled);
    let level = if disabled {
        "none"
    } else if value >= critical {
        "critical"
    } else if value >= warn {
        "warn"
    } else {
        "none"
    };
    AlertMetricSnapshot {
        metric: metric.to_owned(),
        value,
        level: level.to_owned(),
    }
}

/// 同指标已有 open 告警则刷新值/级别/明细，否则新建；acked 历史不复用。
pub async fn upsert_open_alert(
    transaction: &mut Transaction<'_, Postgres>,
    project_id: i32,
    metric: &str,
    metric_value: f64,
    level: &str,
    detail: &str,
) -> Result<(), ApiError> {
    sqlx::query(
        r#"
        INSERT INTO public.project_alerts
            (project_id, metric, metric_value, level, status, detail)
        VALUES ($1, $2, $3, $4, 'open', $5)
        ON CONFLICT (project_id, metric) WHERE status = 'open'
        DO UPDATE SET metric_value = EXCLUDED.metric_value, level = EXCLUDED.level,
                      detail = EXCLUDED.detail, updated_at = now()
        "#,
    )
    .bind(project_id)
    .bind(metric)
    .bind(metric_value)
    .bind(level)
    .bind(detail)
    .execute(&mut **transaction)
    .await?;
    Ok(())
}

/// 导师/负责人确认告警（闭环的"人工动作"侧）。
pub async fn acknowledge_alert(
    transaction: &mut Transaction<'_, Postgres>,
    project_id: i32,
    alert_id: i32,
    user_id: i32,
    note: Option<&str>,
) -> Result<(), ApiError> {
    let result = sqlx::query(
        r#"
        UPDATE public.project_alerts
        SET status = 'acknowledged', acknowledged_by = $3, acknowledged_at = now(),
            detail = detail || $4, updated_at = now()
        WHERE id = $1 AND project_id = $2 AND status = 'open'
        "#,
    )
    .bind(alert_id)
    .bind(project_id)
    .bind(user_id)
    .bind(note.map(|n| format!("；确认备注：{n}")).unwrap_or_default())
    .execute(&mut **transaction)
    .await?;
    if result.rows_affected() == 0 {
        return Err(ApiError::new(StatusCode::NOT_FOUND, "告警不存在或已确认"));
    }
    Ok(())
}

/// 指标读数强制可审计：open 告警在指标回落到 none 后自动关闭。
pub async fn close_resolved_alerts(
    transaction: &mut Transaction<'_, Postgres>,
    project_id: i32,
    summary: &AlertEvaluationSummary,
) -> Result<u64, ApiError> {
    let mut resolved = Vec::new();
    for metric in ALERT_METRICS {
        let snapshot = summary.metrics.iter().find(|m| m.metric == *metric);
        if snapshot.map(|m| m.level == "none").unwrap_or(true) {
            resolved.push(*metric);
        }
    }
    if resolved.is_empty() {
        return Ok(0);
    }
    let result = sqlx::query(
        r#"
        UPDATE public.project_alerts
        SET status = 'resolved', updated_at = now()
        WHERE project_id = $1 AND status = 'open' AND metric = ANY($2)
        "#,
    )
    .bind(project_id)
    .bind(&resolved)
    .execute(&mut **transaction)
    .await?;
    Ok(result.rows_affected())
}

/// 阈值更新（导师调整权限入口）：白名单校验 + warn ≤ critical。
pub async fn upsert_alert_threshold(
    transaction: &mut Transaction<'_, Postgres>,
    project_id: i32,
    user_id: i32,
    request: &AlertThresholdUpsertRequest,
) -> Result<AlertThresholdRead, ApiError> {
    if !is_alert_metric(&request.metric) {
        return Err(ApiError::new(
            StatusCode::BAD_REQUEST,
            format!(
                "未知指标 {}，可选：{}",
                request.metric,
                ALERT_METRICS.join(", ")
            ),
        ));
    }
    if !request.warn_threshold.is_finite()
        || !request.critical_threshold.is_finite()
        || request.warn_threshold < 0.0
        || request.critical_threshold < request.warn_threshold
    {
        return Err(ApiError::new(
            StatusCode::BAD_REQUEST,
            "阈值非法：要求 0 ≤ warn ≤ critical",
        ));
    }
    // 占比类指标阈值口径为 0-1 小数（与指标读数同单位）；百分数录入（>1）永不触发，
    // 告警会静默失效，故在写入端直接拒绝（Q-11 根修）。
    if crate::models::is_ratio_alert_metric(&request.metric)
        && (request.warn_threshold > 1.0 || request.critical_threshold > 1.0)
    {
        return Err(ApiError::new(
            StatusCode::BAD_REQUEST,
            format!(
                "指标 {} 的阈值口径为 0-1 占比小数（如 0.8 表示 80%），不接受百分数",
                request.metric
            ),
        ));
    }
    let row: AlertThresholdRead = sqlx::query_as(
        r#"
        INSERT INTO public.project_alert_thresholds
            (project_id, metric, warn_threshold, critical_threshold, enabled, updated_by)
        VALUES ($1, $2, $3, $4, $5, $6)
        ON CONFLICT (project_id, metric)
        DO UPDATE SET warn_threshold = $3, critical_threshold = $4, enabled = $5,
                      updated_by = $6, updated_at = now()
        RETURNING id, project_id, metric, warn_threshold, critical_threshold, enabled, updated_by, updated_at
        "#,
    )
    .bind(project_id)
    .bind(&request.metric)
    .bind(request.warn_threshold)
    .bind(request.critical_threshold)
    .bind(request.enabled)
    .bind(user_id)
    .fetch_one(&mut **transaction)
    .await?;
    Ok(row)
}

/// 评估 JSON 细节（审计 detail 用）。
pub fn evaluation_audit_detail(summary: &AlertEvaluationSummary) -> serde_json::Value {
    json!({
        "rule_version": ALERT_RULE_VERSION,
        "evaluated_at": summary.evaluated_at,
        "metrics": summary
            .metrics
            .iter()
            .map(|m| json!({"metric": m.metric, "value": m.value, "level": m.level}))
            .collect::<Vec<_>>(),
    })
}
