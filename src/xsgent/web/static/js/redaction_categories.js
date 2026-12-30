// 0047 public projection vocabulary. Synchronized with xsgent.redaction_categories
// by a cross-language contract test. Never display unknown/untrusted category keys.
export const CATEGORY_LABELS = Object.freeze({
  "secret": {
    "label": "凭据",
    "tone": "secret"
  },
  "private_key": {
    "label": "私钥",
    "tone": "secret"
  },
  "jwt": {
    "label": "JWT",
    "tone": "secret"
  },
  "api_key_sk": {
    "label": "API Key",
    "tone": "secret"
  },
  "github_token": {
    "label": "GitHub Token",
    "tone": "secret"
  },
  "slack_token": {
    "label": "Slack Token",
    "tone": "secret"
  },
  "google_api_key": {
    "label": "Google API Key",
    "tone": "secret"
  },
  "aws_key": {
    "label": "AWS Key",
    "tone": "secret"
  },
  "auth_header": {
    "label": "认证头",
    "tone": "secret"
  },
  "cookie_header": {
    "label": "Cookie",
    "tone": "secret"
  },
  "bearer": {
    "label": "Bearer 凭据",
    "tone": "secret"
  },
  "url_credential": {
    "label": "URL 内嵌凭据",
    "tone": "secret"
  },
  "url_secret_query": {
    "label": "URL 查询凭据",
    "tone": "secret"
  },
  "secret_kv": {
    "label": "敏感键值",
    "tone": "secret"
  },
  "webhook_url": {
    "label": "Webhook URL",
    "tone": "secret"
  },
  "gitlab_token": {
    "label": "GitLab Token",
    "tone": "secret"
  },
  "hf_token": {
    "label": "HuggingFace Token",
    "tone": "secret"
  },
  "npm_token": {
    "label": "npm Token",
    "tone": "secret"
  },
  "pypi_token": {
    "label": "PyPI Token",
    "tone": "secret"
  },
  "tailscale_key": {
    "label": "Tailscale Key",
    "tone": "secret"
  },
  "stripe_key": {
    "label": "Stripe Key",
    "tone": "secret"
  },
  "url": {
    "label": "URL",
    "tone": "network"
  },
  "host": {
    "label": "主机名",
    "tone": "network"
  },
  "ssh_target": {
    "label": "SSH",
    "tone": "network"
  },
  "email": {
    "label": "邮箱",
    "tone": "identity"
  },
  "workspace": {
    "label": "工作区",
    "tone": "path"
  },
  "home": {
    "label": "主目录",
    "tone": "path"
  },
  "path": {
    "label": "路径",
    "tone": "path"
  },
  "username": {
    "label": "用户名",
    "tone": "identity"
  },
  "internal_host": {
    "label": "内部主机名",
    "tone": "network"
  },
  "private_ip": {
    "label": "私网 IPv4 / CIDR",
    "tone": "network"
  },
  "public_ip": {
    "label": "公网 IPv4 / CIDR",
    "tone": "network"
  },
  "ipv6": {
    "label": "IPv6 / CIDR",
    "tone": "network"
  },
  "ip": {
    "label": "IP / CIDR",
    "tone": "network"
  },
  "project": {
    "label": "Project",
    "tone": "project"
  },
  "custom_keyword": {
    "label": "你的词",
    "tone": "term"
  },
  "custom_pattern": {
    "label": "自定义规则",
    "tone": "term"
  },
  "pii": {
    "label": "个人信息",
    "tone": "identity"
  },
  "overlap": {
    "label": "重叠内容",
    "tone": "neutral"
  }
});

export const LEGACY_CATEGORY_ALIASES = Object.freeze({
  "aws_access_key": "aws_key",
  "secret_kv_numeric": "secret_kv",
  "url_secret": "url_secret_query",
  "secret_field": "secret",
  "known_secret": "secret",
  "custom_term": "custom_keyword",
  "custom_regex": "custom_pattern",
  "home_user": "username",
  "unc_path": "path",
  "ipv4": "ip",
  "ip_cidr": "ip",
  "ssh_fingerprint": "ssh_target",
  "ssh_public_key": "ssh_target",
  "mac": "host",
  "phone": "pii",
  "address": "pii",
  "id_card": "pii",
  "passport": "pii",
  "bearer_token": "bearer",
  "cookie": "cookie_header",
  "url_password": "url_credential"
});

export function canonicalRedactionCategory(kind) {
  if (typeof kind !== "string") return null;
  if (Object.hasOwn(CATEGORY_LABELS, kind)) return kind;
  if (/^custom_regex_[0-9]+$/.test(kind) && !/\s/.test(kind)) return "custom_pattern";
  return Object.hasOwn(LEGACY_CATEGORY_ALIASES, kind) ? LEGACY_CATEGORY_ALIASES[kind] : null;
}

export function projectRedactionCounts(counts) {
  const safe = {};
  if (!counts || typeof counts !== "object" || Array.isArray(counts)) return safe;
  for (const [kind, value] of Object.entries(counts)) {
    const category = canonicalRedactionCategory(kind);
    if (category && Number.isSafeInteger(value) && value >= 0) {
      safe[category] = Math.min((safe[category] || 0) + value, 2 ** 31 - 1);
    }
  }
  return safe;
}
