import test from "node:test";
import assert from "node:assert/strict";
import {
  evaluationBudgetIssue,
  evaluationBudgetValid,
  evaluationReason,
  evaluationStatus,
  evaluationStatusTone,
  evaluationUsage,
  formatEvalDate,
  formatEvalVersion,
  formatTokenCount,
} from "../../src/xsgent/web/static/js/evaluation_state.js";

test("synthetic and missing accounting never display real spend", () => {
  assert.match(evaluationUsage({ mode: "fake", known_cost_usd: 123 }), /\$0/);
  assert.doesNotMatch(evaluationUsage({ mode: "fake", known_cost_usd: 123 }), /123/);
  assert.match(evaluationUsage({ mode: "live", completed: 0 }), /未完整/);
  assert.match(
    evaluationUsage({
      mode: "live",
      completed: 2,
      known_cost_usd: 0.2,
      known_tokens: 100,
      cost_samples_known: 1,
      token_samples_known: 1,
    }),
    /未完整/,
  );
  assert.equal(evaluationStatus("interrupted"), "中断·待核对");
});

test("phase and per-attempt budgets must be nested and finite", () => {
  const valid = {
    attempt_usd: 0.5,
    pilot_usd: 6,
    total_usd: 30,
    pilot_tokens: 12000000,
    total_tokens: 60000000,
  };
  assert.equal(evaluationBudgetValid(valid), true);
  assert.equal(evaluationBudgetIssue(valid), "");
  assert.equal(evaluationBudgetValid({ ...valid, attempt_usd: 8 }), false);
  assert.match(evaluationBudgetIssue({ ...valid, attempt_usd: 8 }), /单次预算/);
  assert.match(evaluationBudgetIssue({ ...valid, pilot_usd: 40 }), /试点预算/);
  assert.equal(evaluationBudgetValid({ ...valid, pilot_tokens: 1.2 }), false);
  assert.match(evaluationBudgetIssue({ ...valid, pilot_tokens: 1.2 }), /正整数/);
  assert.equal(evaluationBudgetValid({ ...valid, total_usd: Infinity }), false);
  assert.match(evaluationBudgetIssue({ ...valid, pilot_tokens: 70000000 }), /试点 Token/);
});

test("status tone and token formatter return clear UI metadata", () => {
  assert.equal(evaluationStatusTone("running"), "running");
  assert.equal(evaluationStatusTone("pausing"), "warn");
  assert.equal(evaluationStatusTone("complete"), "ok");
  assert.equal(evaluationStatusTone("interrupted"), "danger");
  assert.equal(evaluationStatusTone("unknown"), "muted");
  assert.equal(formatTokenCount(12000000), "12M");
  assert.equal(formatTokenCount(60000000), "60M");
  assert.equal(formatTokenCount(500000), "500K");
  assert.equal(formatTokenCount(0), "");
});

test("unknown status and invalid billing samples remain unknown", () => {
  assert.equal(evaluationStatus("toString"), "未知");
  assert.equal(evaluationReason("constructor"), "评测停止，请核对结果与计量");
  assert.match(evaluationUsage({mode: "live", completed: 1, cost_samples_known: 1,
    token_samples_known: 1, known_cost_usd: -1, known_tokens: null}), /费用 —.*计量未完整/);
});

test("date and version labels clearly identify historical runs", () => {
  assert.match(formatEvalDate(1767140000), /^\d{4}-\d{2}-\d{2} \d{2}:\d{2}$/);
  assert.equal(formatEvalDate(null), "未知日期");
  assert.equal(formatEvalVersion({ version: "0.39.2" }), "v0.39.2");
  assert.equal(formatEvalVersion({ version: "v0.39.2" }), "v0.39.2");
  assert.equal(formatEvalVersion({}), "历史版本");
});
