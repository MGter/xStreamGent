// @ts-check
// 协议类型正/反样本（供 tsc -p tsconfig.web.json --noEmit 校验，不运行于生产）

import { parseWireFrame } from "../../src/xsgent/web/static/js/api_state.js";
import { buildAskPayload } from "../../src/xsgent/web/static/js/prompt_state.js";

/** @type {import('../../src/xsgent/web/static/js/protocol.d.ts').ApproveRequest} */
export const validApprove = {
  session: "s1",
  approval: "ap-1",
  outcome: "allow",
};

/** @type {import('../../src/xsgent/web/static/js/protocol.d.ts').AskRespondRequest} */
export const validAsk = {
  session: "s1",
  ask: "ask-1",
  outcome: "answer",
  option: "opt-a",
};

/** @type {import('../../src/xsgent/web/static/js/protocol.d.ts').AskRespondRequest | null} */
export const builtAsk = buildAskPayload("s1", { id: "ask-1", options: [{ id: "opt-a" }] }, { mode: "option", optionId: "opt-a" });

/** @type {import('../../src/xsgent/web/static/js/protocol.d.ts').ApproveRequest} */
export const invalidApproveType = {
  session: "s1",
  // @ts-expect-error approval must be string, not number
  approval: 123,
  outcome: "allow",
};

/** @type {import('../../src/xsgent/web/static/js/protocol.d.ts').AskRespondRequest} */
export const invalidAskExtraField = {
  session: "s1",
  ask: "ask-1",
  // @ts-expect-error unknown excess property must be rejected
  nonexistentField: true,
};

const rawFrame = parseWireFrame('{"re": 1, "data": {"ok": true}}');
if (rawFrame.kind === "reply") {
  // @ts-expect-error reply.data is unknown and must be narrowed before property access
  void rawFrame.data.ok;
}
