// @local/dsh-flow-expert 0.2.0 — formal Flow Expert product entry (pure-tool DSH bundle)
// Registers the formal business tools over flow_expert_core.cli. Default read-only/dry-run.
// Pure-tool plugin: it never owns, configures, probes or calls a model. The host model
// understands user intent and calls these tools like any other tool; no model env,
// callback, port or bridge exists here.
import path from 'node:path'
import fs from 'node:fs'
import os from 'node:os'
import { spawn } from 'node:child_process'
import { fileURLToPath } from 'node:url'

export const inject = ['tools', 'systemPrompt']
export const VERSION = '0.2.1'

// Resolve the product root relative to this plugin file. In the source tree
// this is <repo>/plugins/dsh-flow-expert -> <repo>; after one-click install it
// is <install>/plugins/dsh-flow-expert -> <install>, so production executes the
// installed flow_expert_core instead of a developer checkout.
const INSTALL_ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..', '..')
const WORKSPACE = process.env.FLOW_EXPERT_WORKSPACE || INSTALL_ROOT
// On Windows a bare "python" may resolve to the Microsoft Store execution
// alias rather than an interpreter. Prefer an explicit override, then the
// Python shipped with the DSH host runtime, before falling back to PATH.
function resolvePython() {
  const configured = (process.env.FLOW_EXPERT_PYTHON || process.env.DSH_PYTHON || '').trim()
  if (configured) return configured
  if (process.platform !== 'win32') return 'python3'
  const runtimeRoots = [
    process.env.DSH_HOME ? path.join(process.env.DSH_HOME, 'dsh-runtimes') : '',
    path.join(os.homedir(), '.dsh', 'dsh-runtimes'),
  ].filter(Boolean)
  for (const root of runtimeRoots) {
    const primary = path.join(root, 'dsh-primary-runtime', 'dependencies', 'python', 'python.exe')
    if (fs.existsSync(primary)) return primary
    try {
      for (const entry of fs.readdirSync(root, { withFileTypes: true })) {
        if (!entry.isDirectory()) continue
        const candidate = path.join(root, entry.name, 'dependencies', 'python', 'python.exe')
        if (fs.existsSync(candidate)) return candidate
      }
    } catch {
      // Runtime directory may not exist in a source-only checkout.
    }
  }
  return 'python'
}
const PYTHON = resolvePython()

// Canonical surface text lives in flow_expert_core/surface_contract.json and is
// shared by MCP, DSH plugin, portable SKILL.md and installer SKILL.md.
const SURFACE_CONTRACT = JSON.parse(
  fs.readFileSync(path.join(INSTALL_ROOT, 'flow_expert_core', 'surface_contract.json'), 'utf8'),
)
function surfaceText(template) {
  let text = String(template)
  for (const [key, value] of Object.entries(SURFACE_CONTRACT.canonical || {})) {
    text = text.split('{{canonical:' + key + '}}').join(String(value))
  }
  if (text.includes('{{canonical:')) {
    throw new Error('surface_contract has unresolved canonical placeholder')
  }
  return text
}
const DSH_SURFACE = SURFACE_CONTRACT.dsh_plugin

const TEXT_JSON_OUTPUT = {
  schema: { type: 'object' },
  render: (_args, value) => [{ type: 'text', text: typeof value === 'string' ? value : JSON.stringify(value) }],
}

const REQUEST_PROP = {
  type: 'object',
  additionalProperties: true,
  description: surfaceText(DSH_SURFACE.request),
}

// Fields that would ask Flow Expert to configure/select/authenticate a model.
// The plugin is pure tooling: it accepts no model configuration fields. Keys
// are compared after lowercasing and removing separators so camelCase/snake_case
// variants are rejected too. `model_path` (a FlowModel JSON file path) is
// intentionally not in this list.
const MODEL_CONFIG_FIELD_NAMES = new Set([
  'model', 'modelid', 'modelname', 'modelendpoint', 'modelapikey', 'modelkey',
  'modelprovider', 'modelbackend', 'modelbaseurl', 'modelendpointurl',
  'reviewendpoint', 'reviewmodel', 'reviewmodelid', 'reviewapikey', 'reviewkey',
  'reviewprovider', 'reviewbackend', 'reviewbaseurl',
  'llmendpoint', 'llmmodel', 'llmmodelid', 'llmapikey', 'llmprovider', 'llmbackend',
  'endpoint', 'apikey', 'baseurl', 'provider',
  'sourceendpoint', 'sourcemodel', 'sourceapikey',
  'sourcellmendpoint', 'sourcellmmodel', 'sourcellmapikey',
])
const MODEL_CONFIG_FIELD_HINT = '流程专家是纯工具插件，不接受任何模型/端点/API Key 配置字段；请移除这些字段后重试。'

function rejectedModelConfigFields(obj) {
  if (!obj || typeof obj !== 'object' || Array.isArray(obj)) return []
  const out = []
  for (const key of Object.keys(obj)) {
    const normalized = String(key).trim().toLowerCase().replace(/[_-]/g, '')
    if (MODEL_CONFIG_FIELD_NAMES.has(normalized)) out.push(key)
  }
  return out.sort()
}

const STATE_JOB_ENV = {
  state_dir: { type: 'string', description: '作业/审计状态目录；省略使用产品默认 ~/.flow-expert/state 或 FLOW_EXPERT_STATE_DIR。' },
  job_id: { type: 'string', description: '可选固定作业 ID（字母/数字/._-）；用于 status 查询。' },
  env_file: { type: 'string', description: '可选飞书凭据 .env 路径；省略时读取显式 FLOW_EXPERT_ENV_FILE 或 ~/.flow-expert/.env。' },
  timeout_ms: { type: 'integer', description: '可选 CLI 子进程超时毫秒，有效范围 1000–900000（超出上限按 900000 处理）；默认 author_or_update/sync_collaboration 900000，review 只读 180000、写 900000。长写作业不得被短默认超时中断。' },
}

const AUTHOR_PARAMS = {
  type: 'object',
  additionalProperties: false,
  properties: {
    model_path: { type: 'string', description: 'FlowModel 或闭合模型 JSON 文件路径；由调用方显式提供。' },
    model_content: { oneOf: [{ type: 'object' }, { type: 'string' }], description: '调用方直接提供的已完成 FlowModel/闭合模型 JSON 内容（对象或 JSON 字符串）；与 model_path 二选一。' },
    testbed_config: { type: 'string', description: '新副本 config.json（含 doc/support/scene token）；写必须满足新副本守卫。' },
    template_schema: { type: 'string', description: '可选模板 SchemaGuard capture 路径；默认 config 同目录 schema_expected.json。' },
    mode: { type: 'string', enum: ['validate_only', 'dry_run', 'apply', 'new', 'revise'], description: surfaceText(DSH_SURFACE.author_mode) },
    allow_write: { type: 'boolean', default: false, description: surfaceText(DSH_SURFACE.allow_write) },
    ...STATE_JOB_ENV,
    request: REQUEST_PROP,
  },
}

const SYNC_PARAMS = {
  type: 'object',
  additionalProperties: false,
  properties: {
    testbed_config: { type: 'string', description: '新副本 config.json（doc/support/scene token）。' },
    process_id: { type: 'string', description: '流程/过程 ID（或配置 run_id_name）。' },
    flow: { type: 'string', description: '流程键（可选；缺省使用 process_id）。' },
    hint: { type: 'string', description: '用户提示原文（可选）；与线上证据冲突时返回 HINT_CONFLICT，不写入。' },
    intent_hint: { type: 'string', description: '用户提示原文（spec 字段名，可选）。' },
    request_text: { type: 'string', description: '用户原话，如“刷新”；仅“刷新”按无 hint 处理。' },
    model_path: { type: 'string', description: '可选 FlowModel JSON 路径（保留字段；协同编辑按线上快照/提示重建模型后回写）。' },
    template_schema: { type: 'string', description: '可选模板 schema 路径。' },
    seed_state_dir: { type: 'string', description: '可选：首次基线种子 state 目录（只读来源，种子写入自己的 state_dir）。' },
    sync_state_dir: { type: 'string', description: '可选 sync 快照/账本目录。' },
    base_revision: { oneOf: [{ type: 'string' }, { type: 'integer' }], description: '可选乐观并发 base doc revision。' },
    base_snapshot_hash: { type: 'string', description: '可选乐观并发 base snapshot hash。' },
    allow_write: { type: 'boolean', default: false, description: surfaceText(DSH_SURFACE.sync_allow_write) },
    ...STATE_JOB_ENV,
    request: REQUEST_PROP,
  },
}

const REVIEW_PARAMS = {
  type: 'object',
  additionalProperties: false,
  properties: {
    testbed_config: { type: 'string', description: 'review 副本 config.json（含 doc.token）。' },
    process_id: { type: 'string', description: '流程/过程 ID（可选）。' },
    flow: { type: 'string', description: '流程键（可选）。' },
    mode: { type: 'string', enum: ['auto', 'read_only', 'write'], description: surfaceText(DSH_SURFACE.review_mode) },
    allow_write: { type: 'boolean', default: false, description: surfaceText(DSH_SURFACE.review_allow_write) },
    evidence_dir: { type: 'string', description: '可选既有质检证据目录；默认 config 同目录。' },
    threads_path: { type: 'string', description: '可选 threads.json 路径。' },
    reviews_path: { type: 'string', description: '可选只读复用逐章质检证据 JSON 路径。' },
    review_evidence: { type: 'array', items: { type: 'string' }, description: '可选证据文件名列表（默认 run2/run2_retry/run3_review.json）。' },
    flow_title: { type: 'string', description: '可选流程标题。' },
    model_path: { type: 'string', description: '可选：QualityGuard 规则层 FlowModel JSON 路径。' },
    ...STATE_JOB_ENV,
    request: REQUEST_PROP,
  },
}

const FINALIZE_PARAMS = {
  type: 'object',
  additionalProperties: false,
  properties: {
    flow: { type: 'string', description: '流程名/键（可选）。' },
    process_id: { type: 'string', description: '流程/过程 ID（可选）。' },
    testbed_config: { type: 'string', description: '可选 config.json，用于定位 threads.json/证据；合法确认后只 resolve active 评论并持久化 FinalSnapshot/KB，不改文档正文。' },
    confirm_by: { type: 'string', description: '真实用户/业务负责人姓名；不得由 AI 代填。' },
    confirm_role: { type: 'string', enum: ['user', 'business_owner'], description: '确认角色，默认 user。' },
    confirm_at: { type: 'string', description: '可选确认时间。' },
    confirm_evidence: { type: 'string', description: '用户确认原文/工单/消息号等证据；缺证据视为确认不完整。' },
    threads_path: { type: 'string', description: '可选 threads.json 路径。' },
    evidence_dir: { type: 'string', description: '可选证据目录。' },
    ...STATE_JOB_ENV,
    request: REQUEST_PROP,
  },
}

const FEEDBACK_DOC = process.env.FLOW_EXPERT_FEEDBACK_DOC || ''
const FEEDBACK_PARAMS = {
  type: 'object',
  additionalProperties: false,
  properties: {
    action: { type: 'string', enum: ['collect', 'register', 'list', 'render', 'update-status', 'sync'], description: 'collect=从用户反馈原文自动提取问题；register=用户明确要求登记；list/render=查看/输出Markdown；update-status=更新处理状态；sync=写入问题搜集文档。' },
    text: { type: 'string', description: 'collect 用户反馈原文' },
    title: { type: 'string', description: 'register 问题标题' },
    symptom: { type: 'string', description: 'register 问题描述/复现现象' },
    category: { type: 'string', description: '分类（缺省自动分类）' },
    severity: { type: 'string', enum: ['P0', 'P1', 'P2'], description: '严重级（缺省自动）' },
    status: { type: 'string', description: '状态（默认待处理；update-status 时为新状态）' },
    source: { type: 'string', description: '来源（默认用户反馈）' },
    context: { type: 'string', description: '可选原始上下文/对话摘录' },
    issue_id: { type: 'string', description: 'update-status 问题ID' },
    note: { type: 'string', description: 'update-status 处理备注' },
    force: { type: 'boolean', description: 'collect 未命中关键词时也登记全文' },
    allow_write: { type: 'boolean', default: false, description: 'sync 默认dry-run；只有用户明确要求登记到问题搜集文档时才设 true' },
    doc: { type: 'string', description: '问题搜集文档URL/token；缺省使用产品配置的问题搜集文档' },
    env_file: { type: 'string', description: '可选飞书凭据 .env 路径' },
    ledger: { type: 'string', description: '可选本地问题台账路径' },
    out: { type: 'string', description: 'render 输出Markdown文件路径' },
    all: { type: 'boolean', description: 'sync 全部重新同步（默认仅未同步）' },
  },
  required: ['action'],
}

function scrubText(value) {
  let s = String(value || '')
  s = s.replace(/\b[A-Za-z0-9_-]{24,}\b/g, (m) => (m.includes('_') || /^[0-9a-f]{24,}$/i.test(m) ? m : m.slice(0, 4) + '…' + m.slice(-4)))
  return s.slice(-1600)
}

function parseCliJson(stdout) {
  const text = String(stdout || '').trim()
  if (!text) return null
  try {
    const whole = JSON.parse(text)
    if (whole && typeof whole === 'object' && !Array.isArray(whole)) return whole
  } catch {}
  const lines = text.split(/\r?\n/).map((x) => x.trim()).filter(Boolean)
  for (let i = lines.length - 1; i >= 0; i--) {
    try {
      const one = JSON.parse(lines[i])
      if (one && typeof one === 'object' && !Array.isArray(one)) return one
    } catch {}
  }
  const first = text.indexOf('{')
  const last = text.lastIndexOf('}')
  if (first >= 0 && last > first) {
    try {
      const obj = JSON.parse(text.slice(first, last + 1))
      if (obj && typeof obj === 'object' && !Array.isArray(obj)) return obj
    } catch {}
  }
  return null
}

// Plain asynchronous subprocess runner for the CLI tool. No host model probing,
// no model bridge, no model environment variables, no callbacks into the host.
function spawnCliProcess(command, argv, { cwd, env, timeoutMs, maxOutputBytes, signal }) {
  return new Promise((resolve) => {
    if (signal && signal.aborted) {
      resolve({ error: { code: 'ABORTED', detail: 'already aborted before spawn' } })
      return
    }
    let child
    let settled = false
    let timer = null
    let aborted = false
    const stdoutChunks = []
    const stderrChunks = []
    let stdoutLen = 0
    let stderrLen = 0

    const cleanup = () => {
      if (timer) { clearTimeout(timer); timer = null }
      if (signal) { try { signal.removeEventListener('abort', onAbort) } catch {} }
    }
    const finish = (payload) => {
      if (settled) return
      settled = true
      cleanup()
      resolve(payload)
    }
    const killChild = () => {
      if (!child || child.killed) return
      try { child.kill() } catch {}
    }
    const onAbort = () => {
      aborted = true
      killChild()
      finish({ error: { code: 'ABORTED', detail: 'aborted by caller signal' } })
    }

    try {
      child = spawn(command, argv, { cwd, env, windowsHide: true, stdio: ['ignore', 'pipe', 'pipe'] })
    } catch (err) {
      finish({ error: { code: 'CLI_SPAWN_ERROR', detail: String(err?.code || err?.message || err) } })
      return
    }
    if (signal) {
      try { signal.addEventListener('abort', onAbort, { once: true }) } catch {}
    }
    timer = setTimeout(() => {
      killChild()
      finish({ error: { code: 'CLI_TIMEOUT', detail: `exceeded ${timeoutMs}ms` } })
    }, timeoutMs)

    child.stdout.on('data', (chunk) => {
      if (settled) return
      stdoutLen += chunk.length
      if (stdoutLen > maxOutputBytes) {
        killChild()
        finish({ error: { code: 'CLI_OUTPUT_TOO_LARGE', detail: `stdout exceeded ${maxOutputBytes} bytes` } })
        return
      }
      stdoutChunks.push(chunk)
    })
    child.stderr.on('data', (chunk) => {
      if (settled) return
      stderrLen += chunk.length
      if (stderrLen > maxOutputBytes) {
        killChild()
        finish({ error: { code: 'CLI_OUTPUT_TOO_LARGE', detail: `stderr exceeded ${maxOutputBytes} bytes` } })
        return
      }
      stderrChunks.push(chunk)
    })
    child.on('error', (err) => {
      finish({ error: { code: 'CLI_SPAWN_ERROR', detail: String(err?.code || err?.message || err) } })
    })
    child.on('close', (code, sig) => {
      if (aborted) return
      finish({
        status: typeof code === 'number' ? code : null,
        signal: sig || null,
        stdout: Buffer.concat(stdoutChunks).toString('utf8'),
        stderr: Buffer.concat(stderrChunks).toString('utf8'),
      })
    })
  })
}

async function runCli(intent, args, defaultTimeoutMs, exec) {
  const a = (args && typeof args === 'object') ? args : {}
  const req = {}
  if (a.request && typeof a.request === 'object' && !Array.isArray(a.request)) Object.assign(req, a.request)
  const skip = new Set(['request', 'timeout_ms'])
  for (const [k, v] of Object.entries(a)) {
    if (skip.has(k) || v === undefined) continue
    req[k] = v
  }
  // Model configuration is not a Flow Expert capability. Reject any request
  // that tries to supply model/endpoint/key/review settings before any spawn.
  const rejected = rejectedModelConfigFields(req)
  if (rejected.length) {
    return {
      ok: false,
      intent,
      stage: 'dsh_plugin',
      reason: 'MODEL_CONFIG_FIELD_REJECTED',
      error_code: 'MODEL_CONFIG_FIELD_REJECTED',
      rejected_fields: rejected,
      hint: MODEL_CONFIG_FIELD_HINT,
    }
  }
  // allow_write is strictly boolean and defaults to false.
  req.allow_write = a.allow_write === true || req.allow_write === true
  const timeoutMs = Number.isInteger(a.timeout_ms) && a.timeout_ms >= 1000
    ? Math.min(a.timeout_ms, 900000)
    : defaultTimeoutMs
  const argv = ['-m', 'flow_expert_core.cli', 'intent', intent, '--request-json', JSON.stringify(req)]
  if (typeof req.state_dir === 'string' && req.state_dir) argv.push('--state-dir', req.state_dir)
  if (typeof req.job_id === 'string' && req.job_id) argv.push('--job-id', req.job_id)
  if (typeof req.env_file === 'string' && req.env_file) argv.push('--env-file', req.env_file)
  if (req.allow_write) argv.push('--allow-write')
  const env = { ...process.env, PYTHONUTF8: '1', PYTHONIOENCODING: 'utf-8' }
  const r = await spawnCliProcess(PYTHON, argv, {
    cwd: WORKSPACE,
    env,
    timeoutMs,
    maxOutputBytes: 16 * 1024 * 1024,
    signal: exec && exec.signal,
  })
  if (r.error) {
    const code = String(r.error.code || 'CLI_SPAWN_ERROR')
    const base = { ok: false, intent, stage: 'dsh_plugin', reason: code, error_code: code }
    if (code === 'CLI_TIMEOUT') {
      return {
        ...base,
        timed_out: true,
        hint: `flow_expert_core.cli 超过 ${timeoutMs}ms 未返回；作业可能仍在后台完成，可用 status/job_id 查询或检查 state_dir，不要重复写入`,
      }
    }
    if (code === 'ABORTED') {
      return {
        ...base,
        aborted: true,
        hint: '工具调用已中止（exec.signal abort），CLI 子进程已终止；不要重复写入，可用 status/job_id 查询作业状态',
      }
    }
    if (code === 'CLI_OUTPUT_TOO_LARGE') {
      return {
        ...base,
        hint: 'CLI 输出超过 16MiB 上限，已终止子进程；请用 job_id/state_dir 查询结果',
      }
    }
    return {
      ...base,
      hint: '无法启动 Python/CLI；检查 FLOW_EXPERT_PYTHON 与工作目录',
      detail: scrubText(r.error.detail || r.error.message || r.error),
    }
  }
  const parsed = parseCliJson(r.stdout)
  if (parsed) {
    if (typeof parsed.ok !== 'boolean') {
      return { ok: false, intent, stage: 'dsh_plugin', reason: 'CLI_INVALID_RESPONSE', error_code: 'CLI_INVALID_RESPONSE', hint: 'CLI JSON 缺少布尔 ok 字段；不视为成功', raw_status: r.status }
    }
    return parsed
  }
  return {
    ok: false,
    intent,
    stage: 'dsh_plugin',
    reason: 'CLI_NO_JSON',
    error_code: 'CLI_NO_JSON',
    hint: 'CLI 未输出可解析 JSON；检查 Python 环境、模块导入与 stderr',
    exit_code: typeof r.status === 'number' ? r.status : null,
    signal: r.signal || null,
    stderr_tail: scrubText(r.stderr),
    stdout_tail: scrubText(r.stdout),
  }
}

async function runFeedback(args) {
  const a = args || {}
  const rejected = rejectedModelConfigFields(a)
  if (rejected.length) {
    return {
      ok: false,
      action: a.action || 'list',
      stage: 'dsh_plugin',
      reason: 'MODEL_CONFIG_FIELD_REJECTED',
      error_code: 'MODEL_CONFIG_FIELD_REJECTED',
      rejected_fields: rejected,
      hint: MODEL_CONFIG_FIELD_HINT,
    }
  }
  const argv = ['-m', 'flow_expert_core.cli', 'feedback', String(a.action || 'list')]
  const flags = {
    text: '--text', title: '--title', symptom: '--symptom', category: '--category',
    severity: '--severity', status: '--status', source: '--source', context: '--context',
    issue_id: '--issue-id', note: '--note', ledger: '--ledger', out: '--out', env_file: '--env-file',
  }
  for (const [k, flag] of Object.entries(flags)) {
    if (typeof a[k] === 'string' && a[k]) argv.push(flag, a[k])
  }
  if (a.force === true) argv.push('--force')
  if (a.all === true) argv.push('--all')
  const doc = typeof a.doc === 'string' && a.doc ? a.doc : FEEDBACK_DOC
  if (a.action === 'sync' && !doc) {
    return { ok: false, action: 'sync', stage: 'dsh_plugin', reason: 'FEEDBACK_DOC_NOT_CONFIGURED',
      hint: '请显式传 doc 或配置 FLOW_EXPERT_FEEDBACK_DOC；未配置时不会向任何默认文档写入' }
  }
  if (a.action === 'sync') argv.push('--doc', doc)
  if (a.allow_write === true) argv.push('--allow-write')
  const r = await spawnCliProcess(PYTHON, argv, {
    cwd: WORKSPACE,
    env: { ...process.env, PYTHONUTF8: '1', PYTHONIOENCODING: 'utf-8' },
    timeoutMs: 120000,
    maxOutputBytes: 16 * 1024 * 1024,
    signal: null,
  })
  if (r.error) {
    return { ok: false, action: a.action, stage: 'dsh_plugin', reason: String(r.error.code || 'CLI_SPAWN_ERROR'), hint: '检查 FLOW_EXPERT_PYTHON 与工作目录', detail: scrubText(r.error.detail || r.error.message || r.error) }
  }
  const parsed = parseCliJson(r.stdout)
  if (parsed) return parsed
  return { ok: false, action: a.action, stage: 'dsh_plugin', reason: 'CLI_NO_JSON', hint: 'CLI 未输出可解析 JSON', stderr_tail: scrubText(r.stderr), exit_code: typeof r.status === 'number' ? r.status : null }
}

export function apply(ctx) {
  ctx.effect(() => ctx.systemPrompt.section({
    name: 'flow-expert-formal-entry',
    order: 945,
    interpolate: false,
    text: DSH_SURFACE.system_prompt.map(surfaceText).join('\n'),
  }))

  ctx.effect(() => ctx.tools.register({
    name: 'flow_expert_author_or_update',
    description: surfaceText(DSH_SURFACE.author_description),
    parameters: AUTHOR_PARAMS,
    output: TEXT_JSON_OUTPUT,
    host: 'independent',
    execute: async (args, exec) => runCli('author_or_update', args, 900000, exec),
  }))

  ctx.effect(() => ctx.tools.register({
    name: 'flow_expert_sync_collaboration',
    description: surfaceText(DSH_SURFACE.sync_description),
    parameters: SYNC_PARAMS,
    output: TEXT_JSON_OUTPUT,
    host: 'independent',
    execute: async (args, exec) => runCli('sync_collaboration', args, 900000, exec),
  }))

  ctx.effect(() => ctx.tools.register({
    name: 'flow_expert_review',
    description: surfaceText(DSH_SURFACE.review_description),
    parameters: REVIEW_PARAMS,
    output: TEXT_JSON_OUTPUT,
    host: 'independent',
    execute: async (args, exec) => runCli('review', args, (args && args.allow_write === true) ? 900000 : 180000, exec),
  }))

  ctx.effect(() => ctx.tools.register({
    name: 'flow_expert_finalize',
    description: surfaceText(DSH_SURFACE.finalize_description),
    parameters: FINALIZE_PARAMS,
    output: TEXT_JSON_OUTPUT,
    host: 'independent',
    execute: async (args, exec) => runCli('finalize', args, 120000, exec),
  }))

  ctx.effect(() => ctx.tools.register({
    name: 'flow_expert_feedback',
    description: surfaceText(DSH_SURFACE.feedback_description),
    parameters: FEEDBACK_PARAMS,
    output: TEXT_JSON_OUTPUT,
    host: 'independent',
    execute: async (args) => runFeedback(args),
  }))

}
