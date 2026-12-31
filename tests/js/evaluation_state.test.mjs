import test from "node:test";
import assert from "node:assert/strict";
import { evaluationUsage, evaluationBudgetValid, evaluationStatus } from "../../src/xsgent/web/static/js/evaluation_state.js";
test("synthetic and missing accounting never display real spend", () => {
  assert.match(evaluationUsage({ mode: "fake", known_cost_usd: 123 }), /\$0/);
  assert.doesNotMatch(evaluationUsage({mode:"fake",known_cost_usd:123}), /123/);
  assert.match(evaluationUsage({mode:"live",completed:0}), /未完整/);
  assert.match(evaluationUsage({mode:"live",completed:2,known_cost_usd:0.2,known_tokens:100,cost_samples_known:1,token_samples_known:1}), /未完整/);
  assert.equal(evaluationStatus("interrupted"), "中断·待核对");
});
test("phase and per-attempt budgets must be nested and finite", () => {
  const valid = {attempt_usd:.5,pilot_usd:6,total_usd:30,pilot_tokens:12000000,total_tokens:60000000};
  assert.equal(evaluationBudgetValid(valid),true);
  assert.equal(evaluationBudgetValid({...valid,attempt_usd:8}),false);
  assert.equal(evaluationBudgetValid({...valid,pilot_tokens:1.2}),false);
  assert.equal(evaluationBudgetValid({...valid,total_usd:Infinity}),false);
});
