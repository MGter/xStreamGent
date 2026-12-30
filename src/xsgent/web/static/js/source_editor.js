// Speech and search source settings cards. No vendor calls from the browser:
// all tests are explicit, revision-bound backend RPCs using frozen drafts.
import {
  canonicalStringify,
  normalizeSourceRow,
  sourceTestTarget,
} from "./settings_state.js";
import { h, toast } from "./util.js";

const button = (label, onclick, className = "", props = {}) =>
  h("button", { type: "button", onclick, className, ...props }, label);
const label = (title, control) => h("label", {}, h("span", {}, title), control);
const text = value => String(value ?? "");
const newId = () => "src-" + Array.from(crypto.getRandomValues(new Uint8Array(10)), n => n.toString(16).padStart(2, "0")).join("");

/** Create one persistent editor per settings dialog; results remain bound to the exact tested draft. */
export function sourceEditor(kind, store, presets, {
  currentProviders = () => [],
  savedProviders = () => [],
  currentRevision,
  isActive,
  isSaving,
  confirm,
  call,
  testState,
  effectiveSearch = null,
}) {
  const speech = kind === "speechSources";
  const title = speech ? "语音来源" : "搜索来源";
  const root = h("div.providers", { "data-source-kind": kind });
  const valid = store?.schemaVersion === (speech ? 1 : 2) && Array.isArray(store.sources);
  const readonly = !valid || Boolean(store.overrideSource);
  const rows = valid ? store.sources : [];
  let selectedPreset = presets[0]?.id ?? "";
  const results = new Map();
  /** An edit invalidates even a response that arrives after A→B→A. */
  const generations = new Map();
  let busy = false;
  let controls = [];
  const available = () => !readonly && !busy && !isSaving() && isActive();
  const providerRows = () => currentProviders().filter(item =>
    item.enabled !== false &&
      ["openai-chat", "openai-responses", "anthropic"].includes(item.api) &&
      /^https:\/\//i.test(String(item.baseUrl ?? ""))
  );
  const editable = node => { controls.push(node); node.disabled = !available(); return node; };
  const activeDefault = row => store.enabled && store.defaultSourceId === row.id;
  const presetFor = row => presets.find(p => p.protocol === row.protocol);
  const resultBox = row => root.querySelector(`[data-source-result="${CSS.escape(row.id)}"]`);
  const invalidate = row => {
    generations.set(row.id, (generations.get(row.id) ?? 0) + 1);
    results.delete(row.id);
    resultBox(row)?.replaceChildren();
  };
  const mutate = (row, key, value) => {
    if (!available()) return;
    if (row[key] === value) return;
    row[key] = value;
    invalidate(row);
  };
  const hasUsableKey = row => {
    if (!row.providerRef) return Boolean(!row.clearApiKey && (row.apiKey || row.hasKey));
    const provider = providerRows().find(item => item.id === row.providerRef);
    return Boolean(provider && (provider.apiKey || provider.hasKey || provider.apiKeyEnv));
  };
  const requiresKey = row => speech || presetFor(row)?.requiresKey !== false;
  const validDefault = () => {
    const row = rows.find(row => row.id === store.defaultSourceId);
    return Boolean(row?.enabled && (!requiresKey(row) || hasUsableKey(row)));
  };
  const ask = async (message, action) => {
    const accepted = await confirm(message, action);
    return accepted && available();
  };
  const setEnabled = event => {
    if (!available()) return;
    if (event.target.checked && !validDefault()) {
      event.target.checked = false;
      toast("请先选择一个已启用且凭据完整的默认来源", "warning");
      return;
    }
    store.enabled = event.target.checked;
    render();
  };
  const setRowEnabled = async row => {
    if (!available()) return;
    if (row.enabled && activeDefault(row)) {
      if (!await ask(`停用当前默认项将关闭${speech ? "语音听写" : "网页搜索"}，不会切换到其他来源。继续？`, "停用并关闭")) return;
      store.enabled = false;
    }
    mutate(row, "enabled", !row.enabled);
    render();
  };
  const remove = async row => {
    if (!available()) return;
    const defaultRow = store.defaultSourceId === row.id;
    const message = defaultRow && store.enabled
      ? `删除「${row.name}」将关闭此能力，并清空默认来源。不会自动切换到其他厂商。继续？`
      : `删除来源「${row.name}」？此操作仅在保存设置后生效。`;
    if (!await ask(message, defaultRow && store.enabled ? "删除并关闭" : "删除")) return;
    if (defaultRow) {
      store.enabled = false;
      store.defaultSourceId = "";
    }
    invalidate(row);
    rows.splice(rows.indexOf(row), 1);
    render();
  };
  const chooseDefault = row => {
    if (!available() || !row.enabled) return;
    if (store.enabled && requiresKey(row) && !hasUsableKey(row)) {
      toast("该来源缺少凭据，请填写后再切换默认项", "warning");
      return;
    }
    store.defaultSourceId = row.id;
    render();
  };
  const toggleClear = async row => {
    if (!available()) return;
    if (!row.clearApiKey) {
      if (activeDefault(row) && requiresKey(row)) {
        if (!await ask("清除默认来源的独立密钥将关闭此能力，不会自动选择替代来源。继续？", "清除并关闭")) return;
        store.enabled = false;
      } else if (row.apiKey && !await ask("清除当前未保存的密钥输入及已保存密钥？", "清除")) {
        return;
      }
      mutate(row, "apiKey", "");
      mutate(row, "clearApiKey", true);
    } else {
      mutate(row, "clearApiKey", false);
    }
    render();
  };
  const switchProvider = async (row, ref) => {
    if (!available() || row.providerRef === ref) return;
    if (ref) {
      if ((row.hasKey || row.apiKey) && !await ask(
        "引用模型来源将只使用该模型来源的凭据，保存后移除原独立密钥。是否继续？", "使用引用"
      )) { render(); return; }
      mutate(row, "apiKey", "");
      mutate(row, "clearApiKey", false);
      mutate(row, "providerRef", ref);
      mutate(row, "endpoint", "");
    } else {
      mutate(row, "providerRef", "");
      mutate(row, "endpoint", presetFor(row)?.endpoint ?? "");
      // A former reference has no standalone key. Never reuse an unrelated key.
      mutate(row, "apiKey", "");
      if (activeDefault(row) && requiresKey(row) && !row.hasKey) {
        store.enabled = false;
        toast("已取消引用并关闭搜索；填写独立密钥后可以重新启用", "warning");
      }
    }
    render();
  };
  const switchProtocol = async (row, protocol) => {
    if (!available() || row.protocol === protocol) return;
    if (row.apiKey && !await ask(
      "切换协议时会清除当前未保存的密钥输入；如需继续使用请重新填写。继续？", "切换协议"
    )) { render(); return; }
    const preset = presets.find(p => p.protocol === protocol);
    if (!preset) return;
    mutate(row, "protocol", protocol);
    mutate(row, "endpoint", preset.endpoint ?? "");
    mutate(row, "model", preset.model ?? "");
    mutate(row, "apiKey", "");
    if (!speech) mutate(row, "providerRef", "");
    // Existing key can only be retained at its original protocol/origin;
    // server checks this on test/save. Point out required edit instead of copying it.
    if (row.hasKey) toast("协议或地址变更后请重新填写密钥，或显式清除旧密钥", "warning");
    render();
  };
  const add = () => {
    if (!available()) return;
    const preset = presets.find(p => p.id === selectedPreset);
    if (!preset) return;
    const id = newId();
    const base = preset.company || preset.label || title;
    let n = 1;
    while (rows.some(row => row.name === `${base} ${n}`)) n++;
    const row = {
      id, name: `${base} ${n}`, company: preset.company || "",
      protocol: preset.protocol, endpoint: preset.endpoint || "", model: preset.model || "",
      enabled: true, hasKey: false, apiKey: "", apiKeyPreview: "",
      clearApiKey: false, apiKeyName: "",
      ...(speech ? { tier: preset.tier || "medium", autoPunctuate: preset.autoPunctuate !== false } : { providerRef: "" }),
    };
    rows.push(row);
    render();
  };
  /** Validate after confirmation again: no stale draft/revision/row may spend on a changed target. */
  const test = async (row, mode) => {
    if (!available() || testState.inflight) return;
    let target;
    try {
      target = sourceTestTarget(kind, row, savedProviders(), currentProviders());
    } catch (err) {
      toast(err.message || "测试草稿不合法", "warning");
      return;
    }
    const snapshot = canonicalStringify(target.draft);
    const generation = generations.get(row.id) ?? 0;
    const revision = currentRevision();
    if (!revision) { toast("设置版本未知，请先重新加载", "warning"); return; }
    const operation = speech
      ? (row.protocol === "deepseek-asr"
          ? "服务端向 DeepSeek ASR 上传 0.1 秒固定静音 WAV 样本，不使用麦克风；仅核验接口与密钥，不衡量识别准确率。"
          : mode === "sample"
            ? "服务端发送固定 80ms 静音 PCM 样音，不使用麦克风；仅核验识别会话，不衡量识别准确率。"
            : "服务端建立并关闭实时语音会话，不发送音频、不使用麦克风。")
      : "服务端向该来源发送固定公开词搜索 Python，最多取 1 条结果，不发送当前对话。";
    const insecure = target.origin.startsWith("http:") ? "\n注意：无密钥 SearXNG 使用 HTTP，查询可能明文传输。" : "";
    if (!await ask(`目标：${target.origin}\n${operation}${insecure}\n请求可能产生厂商费用。确定现在测试未保存草稿？`, "确认测试")) return;
    if (testState.inflight || currentRevision() !== revision || !rows.includes(row)
        || canonicalStringify(normalizeSourceRow(kind, row)) !== snapshot
        || (generations.get(row.id) ?? 0) !== generation) {
      toast("草稿或设置版本已改变，请重新确认测试", "warning");
      return;
    }
    // Re-evaluate provider-reference target after the confirmation (model draft may have changed).
    try {
      const latest = sourceTestTarget(kind, row, savedProviders(), currentProviders());
      if (latest.origin !== target.origin) throw new Error("目标已改变");
    } catch (err) {
      toast(err.message || "测试目标已改变", "warning");
      return;
    }
    const token = Object.freeze({ kind, id: row.id, generation });
    testState.inflight = token;
    results.delete(row.id);
    testState.onChange?.();
    render();
    let reply = null;
    let error = false;
    try {
      reply = await call(speech ? "speech.test" : "search.test", {
        draft: target.draft, ...(speech ? { mode } : {}),
        confirmed: true, expectedRevision: revision,
      });
    } catch (err) {
      // Server error may include transport details: don't echo arbitrary provider text or keys.
      error = true;
      if (err?.extra?.code === "SETTINGS_CONFLICT") {
        toast("测试前设置版本已变化；请重新打开设置核对，未自动重试", "warning");
      }
    } finally {
      if (testState.inflight === token) {
        testState.inflight = null;
        testState.onChange?.();
      }
    }
    if (isActive() && currentRevision() === revision && rows.includes(row)
        && (generations.get(row.id) ?? 0) === generation
        && canonicalStringify(normalizeSourceRow(kind, row)) === snapshot) {
      let validTarget = true;
      try {
        validTarget = sourceTestTarget(kind, row, savedProviders(), currentProviders()).origin === target.origin;
      } catch { validTarget = false; }
      if (validTarget) {
        // Only fields explicitly returned by the safe backend contract; never echo upstream error body.
        const matches = text(reply?.targetHost).toLowerCase().replace(/^\[|\]$/g, "") === target.host;
        const key = text(target.draft.apiKey);
        const safe = value => {
          const content = text(value);
          return key ? content.split(key).join("[已脱敏]") : content;
        };
        results.set(row.id, {
          ok: !error && matches && reply?.ok === true,
          error: error ? "请求失败、结果未确认；未自动重试"
            : !matches ? "返回的目标与确认目标不一致或未建立连接"
            : reply?.ok ? "" : "测试未通过（" + (["auth", "network", "protocol", "rate_limit", "http", "timeout", "response"].includes(reply?.errorKind) ? reply.errorKind : "服务端拒绝") + "）",
          origin: target.origin,
          generation,
          revision,
          billed: reply?.billed === true,
          mode,
          empty: reply?.emptyResult === true,
          title: safe(reply?.title).slice(0, 200),
          domain: safe(reply?.domain).slice(0, 120),
        });
      }
    }
    if (isActive()) render();
  };
  const textInput = (row, key, caption, props = {}) => {
    const node = h("input", {
      value: text(row[key]), oninput: () => mutate(row, key, node.value), ...props,
    });
    return label(caption, editable(node));
  };
  const numberInput = (row, key, caption, props = {}) => {
    const node = h("input", {
      type: "number", value: row[key] == null ? "" : String(row[key]),
      oninput: () => {
        if (!available()) return;
        if (node.value === "") {
          delete row[key]; invalidate(row);
        } else mutate(row, key, Number(node.value));
      }, ...props,
    });
    return label(caption, editable(node));
  };
  const toggle = (row, key, caption) => {
    const node = h("select", { onchange: () => {
      if (!available()) return;
      if (node.value === "default") {
        delete row[key]; invalidate(row);
      } else mutate(row, key, node.value === "yes");
    } },
      h("option", { value: "default" }, "保留已有值 / 服务端默认"),
      h("option", { value: "yes" }, "开启"),
      h("option", { value: "no" }, "关闭"));
    node.value = row[key] === true ? "yes" : row[key] === false ? "no" : "default";
    return label(caption, editable(node));
  };
  const sourceOptions = row => {
    const hasReference = ["deepseek", "deepseek-official"].includes(row.protocol);
    const provider = providerRows().find(item => item.id === row.providerRef);
    const children = [
      textInput(row, "name", "来源昵称"),
      textInput(row, "company", "公司（仅显示）"),
    ];
    const protocol = h("select", { onchange: event => switchProtocol(row, event.target.value) },
      ...presets.map(p => h("option", { value: p.protocol }, p.label || p.protocol)));
    protocol.value = row.protocol;
    children.push(label("接口协议", editable(protocol)));
    if (!speech && hasReference) {
      const ref = h("select", { onchange: event => switchProvider(row, event.target.value) },
        h("option", { value: "" }, "独立搜索 API Key"),
        ...providerRows().map(item => h("option", { value: item.id }, `${item.name || item.id} · ${item.baseUrl}`)),
        row.providerRef && !provider ? h("option", { value: row.providerRef }, `失效引用：${row.providerRef}（请更换）`) : null
      );
      ref.value = row.providerRef || "";
      children.push(label("凭据方式 / 模型来源引用", editable(ref)));
      if (row.providerRef) children.push(h("p.dim", {}, "引用仅允许相同协议、域名及端口；测试使用已保存的模型来源凭据。先保存模型来源的修改，再测试。"));
    }
    const isDeepSeekSpeech = speech && row.protocol === "deepseek-asr";
    if (row.providerRef) {
      children.push(label("继承的 Base URL（模型来源）", h("input", {
        value: text(provider?.baseUrl) || "(引用不存在)",
        readOnly: true,
      })));
    } else if (speech) {
      children.push(label(isDeepSeekSpeech ? "官方 ASR 地址（固定）" : "官方 WSS 地址（固定）", h("input", { value: row.endpoint, readOnly: true })));
    } else {
      children.push(textInput(row, "endpoint", "可信 API Base URL（会发送查询与凭据）", { placeholder: "https://..." }));
    }
    if (speech) {
      children.push(label("固定模型", h("input", {
        value: row.model || presetFor(row)?.model || (isDeepSeekSpeech ? "deepseek-asr" : "seed-asr-realtime-2.0"),
        readOnly: true,
      })));
    } else if (hasReference) children.push(textInput(row, "model", "模型标识"));
    if (speech && !isDeepSeekSpeech) {
      const tier = h("select", { onchange: e => mutate(row, "tier", e.target.value) },
        h("option", { value: "fast" }, "低延迟（low）"),
        h("option", { value: "medium" }, "均衡（medium）"),
        h("option", { value: "accurate" }, "高准确率（high）"));
      tier.value = row.tier || "medium";
      children.push(label("识别档位", editable(tier)));
      children.push(h("p.dim", {}, "档位使用官方 delay 字段；自动标点尚未接线。真实厂商效果仍待验收。"));
    } else if (isDeepSeekSpeech) {
      children.push(h("p.dim", {}, "非流式语音转文字：停止录音后自动打包为 16kHz PCM WAV 上传识别（单次最长 120 秒，自动检测语言）。"));
    }
    if (!row.providerRef && row.protocol !== "searxng") {
      const password = h("input", {
        type: "password", value: row.apiKey || "", autocomplete: "new-password",
        placeholder: row.clearApiKey ? "保存时将清除" : row.hasKey ? "留空保留已保存密钥" : "输入新 API Key",
        oninput: () => { mutate(row, "apiKey", password.value); if (password.value && row.clearApiKey) mutate(row, "clearApiKey", false); },
      });
      children.push(textInput(row, "apiKeyName", "密钥备注（可选）"),
        label("API Key（仅写入，不回显）", editable(password)),
        h("div.provider-head", {},
          h("span.dim", {}, row.clearApiKey ? "待清除（保存后生效）" : row.hasKey ? "服务端已有密钥，留空保持" : "未配置独立密钥"),
          button(row.clearApiKey ? "撤销清除" : "清除已保存密钥", () => toggleClear(row), "", {
            disabled: !available() || (!row.hasKey && !row.apiKey && !row.clearApiKey)
          })
        ));
    } else if (row.protocol === "searxng") {
      children.push(h("p.dim", {}, "当前 SearXNG 协议不发送认证密钥。"));
      if (row.hasKey || row.clearApiKey || row.apiKey) children.push(button(
        row.clearApiKey ? "撤销清除" : "清除已保存密钥", () => toggleClear(row),
        "", { disabled: !available() }
      ));
    }
    if (!speech) {
      const details = h("details", {}, h("summary", {}, "高级搜索预算与正文抓取"));
      const numeric = [
        ["maxTokens", "单次最大 Token", { min: 1, max: 32768, step: 1 }],
        ["maxUses", "网页搜索最大使用次数", { min: 1, max: 20, step: 1 }],
        ["maxResults", "每次结果数", { min: 1, max: 50, step: 1 }],
        ["searchMaxQueries", "最大查询数", { min: 1, max: 10, step: 1 }],
        ["timeoutSeconds", "超时（秒）", { min: 0.1, max: 120, step: "any" }],
        ["requestsPerSecond", "每秒请求上限", { min: 1, max: 50, step: 1 }],
        ["maxInflightAsync", "并发上限", { min: 1, max: 10, step: 1 }],
      ];
      const fields = h("div.fields", {}, h("p.dim", {}, "留空保留已存在的参数，新来源则使用服务端默认值。"));
      for (const [key, caption, props] of numeric) fields.append(numberInput(row, key, caption, props));
      if (hasReference) {
        fields.append(toggle(row, "fetch", "启用 web_fetch 正文抓取"),
          textInput(row, "fetchBaseUrl", "抓取 Base URL（可信；引用凭据时必须同源，变更 origin 时重填独立密钥）"),
          numberInput(row, "fetchMaxChars", "抓取字符上限", { min: 1000, max: 1000000, step: 1 }),
          toggle(row, "sendOriginalQuestion", "发送经过脱敏的原始问题（仅适用协议）"),
          toggle(row, "digest", "启用网页正文提炼"),
          numberInput(row, "digestThresholdChars", "提炼阈值（字符）", { min: 500, max: 50000, step: 1 }));
      }
      details.append(fields); children.push(details);
    }
    return children;
  };
  const card = row => {
    const active = store.defaultSourceId === row.id;
    const testing = testState.inflight?.id === row.id && testState.inflight?.kind === kind;
    const testDisabled = !available() || Boolean(testState.inflight);
    let result = results.get(row.id);
    if (result) {
      let validTest = currentRevision() === result.revision
        && (generations.get(row.id) ?? 0) === result.generation;
      try {
        if (validTest) validTest = sourceTestTarget(kind, row, savedProviders(), currentProviders()).origin === result.origin;
      } catch { validTest = false; }
      if (!validTest) { results.delete(row.id); result = null; }
    }
    const resultsContent = testing ? h("div.provider-result", {}, "测试中（不会保存草稿）") :
      result ? h("div.provider-result" + (result.ok ? ".ok" : ".fail"), {},
        h("b", {}, result.ok ? (result.empty ? "连通，合法空结果" : "草稿测试通过") : result.error),
        h("span.dim", {}, result.origin + (result.billed ? " · 已发送可能计费的样音/查询" : " · 厂商仍可能计费")),
        !speech && result.ok && !result.empty ? h("span", {}, result.title, result.domain ? " · " + result.domain : "") : null,
      ) : null;
    return h("section.provider-card", { "data-source-id": row.id },
      h("div.provider-head", {}, h("b", {}, row.name || "未命名"),
        active ? h("span.badge", {}, store.enabled && !readonly && row.enabled
          && (!requiresKey(row) || hasUsableKey(row)) ? "默认项（保存后生效）" : "已选默认（未启用或不可用）") : null,
        h("span.badge", {}, row.enabled ? "启用" : "停用"),
        h("span.provider-actions", {},
          button(active ? "已设默认" : "设为默认", () => chooseDefault(row), "", { disabled: !available() || active || !row.enabled }),
          button(row.enabled ? "停用" : "启用", () => setRowEnabled(row), "", { disabled: !available() }),
          button("删除", () => remove(row), "danger", { disabled: !available() }))),
      h("div.fields.provider-form", {}, ...sourceOptions(row)),
      h("div.provider-form-footer", {},
        speech && row.protocol === "deepseek-asr"
          ? button("试识别（静音 WAV 样本）", () => test(row, "sample"), "provider-test", { disabled: testDisabled })
          : [
              button(speech ? "测试连接" : "测试搜索", () => test(row, speech ? "connect" : "query"), "provider-test", { disabled: testDisabled }),
              speech ? button("试识别（静音样本）", () => test(row, "sample"), "provider-test", { disabled: testDisabled }) : null,
            ]),
      h("div.provider-result-wrap", { "data-source-result": row.id, role: "status" }, resultsContent),
    );
  };
  function render() {
    controls = [];
    if (!valid) {
      root.replaceChildren(h("p.warning", {}, "此来源配置版本不受当前客户端支持，已禁止编辑；其他设置保存不会覆盖它。"));
      return;
    }
    const enable = h("input", { type: "checkbox", checked: store.enabled, onchange: setEnabled });
    const preset = h("select", { onchange: event => { selectedPreset = event.target.value; } },
      ...presets.map(p => h("option", { value: p.id }, `${p.company || "自定义"} · ${p.label || p.protocol}`)));
    preset.value = selectedPreset;
    const overrideInfo = readonly
      ? h("p.warning", {}, `网页搜索当前由 ${store.overrideSource} 外部覆盖。本页仅展示持久来源；实际执行为外部设置：${effectiveSearch?.active ? effectiveSearch.provider || "启用" : "未启用"}。请在外部配置中修改。`)
      : !speech && !rows.length
        ? h("p.dim", {}, `尚无持久搜索来源；现有搜索${effectiveSearch?.active ? "已启用（" + (effectiveSearch.provider || "自动发现") + "）" : "未启用"}。未显式保存此页时保留现有自动发现/旧配置；显式配置来源后只使用所选默认项。`)
        : null;
    root.replaceChildren(
      h("p.dim", {}, `${title}与聊天模型独立。可为同一公司保存多个账号；每项用稳定 ID 区分。测试仅使用草稿，不改变默认、不会自动重试；编辑后旧测试结果失效。所有修改通过设置页保存。`),
      overrideInfo,
      !speech && !readonly && !rows.length && effectiveSearch?.active ? button(
        store._explicitSave ? "撤销显式关闭" : "显式关闭现有搜索", async () => {
          if (!available()) return;
          if (store._explicitSave) { store._explicitSave = false; render(); return; }
          if (await ask("保存后显式关闭自动发现/旧搜索，不自动回退到其他服务。继续？", "关闭搜索")) {
            store.enabled = false; store.defaultSourceId = ""; store._explicitSave = true; render();
          }
        }, "", { disabled: !available() }) : null,
      h("label.check", {}, editable(enable), h("span", {}, speech ? "启用语音听写" : "启用网页搜索")),
      h("div.provider-card", {},
        h("b", {}, "添加来源"), label("公司与协议预设", editable(preset)),
        button("添加来源", add, "primary", { disabled: !available() || !presets.length })),
      ...rows.map(card),
    );
  }
  render();
  return {
    element: root,
    render,
    setBusy(value) {
      busy = value;
      // No secret-bearing form may be edited while its frozen save is in flight.
      for (const control of controls) control.disabled = !available();
      for (const element of root.querySelectorAll("button")) element.disabled = true;
      if (!value) render();
    },
    clearResults() { results.clear(); generations.clear(); render(); },
  };
}
