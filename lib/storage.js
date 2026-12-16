import schema from '../schema.sql';
import {Failure, check, isObject} from './common.js';

const initialized = new WeakSet();
export async function initialize(db) {
  if (!db) throw new Failure(503, 'storage_unavailable', '请先绑定 D1 数据库 DB。');
  if (!initialized.has(db)) {
    const statements = schema.replaceAll('\r\n','\n').trim().split(/\n\s*\n/).map(sql => db.prepare(sql));
    await db.batch(statements);
    initialized.add(db);
  }
}

const publicFields = 'id,dedupe,title,content,tags,pinned,created_at,updated_at,deleted_at';
const fields = publicFields + ',normalized';
const values = '(?,?,?,?,?,?,?,?,?,?)';
const insert = 'INSERT INTO memories (' + fields + ') VALUES ' + values;
const update = 'UPDATE memories SET dedupe=?,title=?,content=?,tags=?,pinned=?,created_at=?,updated_at=?,deleted_at=?,normalized=? WHERE id=? AND updated_at=? RETURNING ' + publicFields;
const profileQuery = 'SELECT content,updated_at FROM profile WHERE id=1';
const profileHistory = 'SELECT content,updated_at FROM profile_revisions ORDER BY updated_at DESC,row_id DESC';
const normalize = value => value.trim().normalize('NFKC').toLowerCase();
const record = row => ({
  id:row.id, key:row.dedupe.startsWith('k:') ? row.dedupe.slice(2) : '',
  title:row.title, content:row.content, tags:JSON.parse(row.tags), pinned:!!row.pinned,
  created_at:row.created_at, updated_at:row.updated_at, deleted_at:row.deleted_at
});
function preview(row) {
  const item = record(row);
  if (item.content.length > 1000) {
    const chars = [...item.content];
    if (chars.length > 1000) item.content = chars.slice(0,1000).join('') + '…〔节选，请检索原文〕';
  }
  return item;
}
const conflict = () => new Failure(409, 'conflict', '记忆标识或正文重复，或数据已变化。请刷新后重试。');
function checkVersion(data, previous) {
  if (Object.hasOwn(data,'expected_updated_at') && data.expected_updated_at !== (previous?.updated_at ?? null))
    throw new Failure(409,'conflict','内容已在其他位置更改，请刷新后重新核对。');
}
function required(row) {
  if (!row) throw new Failure(404,'not_found','找不到这条记忆。');
  return row;
}
function string(value, max, nonempty = false) {
  check(typeof value === 'string' && !/[\u0000\uD800-\uDFFF]/u.test(value), '请输入有效文本。');
  value = value.trim();
  check([...value].length <= max && (!nonempty || value), '请填写不超过 ' + max + ' 字的有效文本。');
  return value;
}
function idOf(value) {
  check(typeof value === 'string' && /^[a-zA-Z0-9_-]{1,80}$/.test(value), '记忆编号无效。');
  return value;
}
function timestamp(value) {
  check(typeof value === 'string' && /^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$/.test(value)
    && !value.startsWith('0000') && Number.isFinite(Date.parse(value)) && new Date(value).toISOString() === value,
    '请使用带毫秒的 UTC 时间。');
  return value;
}
function currentTime(value) {
  check(!timestamp(value).startsWith('9999-'), '当前记录的更新时间不能超过 9998 年。');
  return value;
}
function now(previous) {
  const floor = previous && !previous.startsWith('9999-') ? Date.parse(previous) + 1 : 0;
  return timestamp(new Date(Math.max(Date.now(), floor)).toISOString());
}
function integer(value, min, max) {
  if (typeof value === 'string' && /^\d{1,10}$/.test(value)) value = Number(value);
  check(Number.isSafeInteger(value) && value >= min && value <= max, '分页参数超出范围。');
  return value;
}
function identity(data, old) {
  check(isObject(data));
  const content = string(data.content,12000,true);
  const key = normalize(string(data.key === undefined ? old?.key ?? '' : data.key,128));
  check([...key].length <= 128, '规范化后的标识超过 128 字。');
  const dedupe = key ? 'k:' + key : 'c:' + normalize(content).replace(/\s+/gu,' ');
  return {content,dedupe};
}
function createRow(data, old, importing = false) {
  const {content,dedupe} = identity(data,old);
  const input = {title:'',tags:[],pinned:false,...old,...data};
  const title = string(input.title,160);
  check(Array.isArray(input.tags) && input.tags.length <= 16, '标签最多 16 个。');
  const tags = [...new Set(input.tags.map(t => string(t,40)).filter(Boolean))];
  check(typeof input.pinned === 'boolean', '置顶状态必须是布尔值。');
  const id = old?.id ?? (data.id !== undefined ? idOf(data.id) : crypto.randomUUID());
  const updated = importing && data.updated_at !== undefined ? timestamp(data.updated_at) : now(old?.updated_at);
  let created = importing && data.created_at !== undefined ? timestamp(data.created_at) : old?.created_at ?? updated;
  if (!importing && created > updated) created = updated;
  const deleted = importing && data.deleted_at != null ? timestamp(data.deleted_at) : null;
  check(created <= updated && (!deleted || (deleted >= created && deleted <= updated)), '创建、更新或归档时间顺序有误。');
  const normalized = normalize([title,content,...tags].join(' '));
  return [id,dedupe,title,content,JSON.stringify(tags),Number(input.pinned),created,updated,deleted,normalized];
}

function searchStatements(db, args, topic = false) {
  const {q='',limit=30,offset=0,archived=false} = args;
  const query = normalize(string(q,256));
  check([true,false,'0','1','false','true'].includes(archived),'归档参数无效。');
  let filter = [true,'1','true'].includes(archived) ? 'deleted_at IS NOT NULL' : 'deleted_at IS NULL';
  let pinnedOnly = false;
  if (Object.hasOwn(args,'pinned')) {
    check([true,false,'0','1','false','true'].includes(args.pinned),'置顶筛选参数无效。');
    if ([true,'1','true'].includes(args.pinned)) {
      pinnedOnly = true;
      filter += ' AND pinned=1';
    }
  }
  if (Object.hasOwn(args,'exclude_pinned')) {
    check([true,false,'0','1','false','true'].includes(args.exclude_pinned),'非置顶筛选参数无效。');
    if ([true,'1','true'].includes(args.exclude_pinned)) {
      check(!pinnedOnly,'置顶与非置顶筛选不能同时启用。');
      filter += ' AND pinned=0';
    }
  }
  let order = 'pinned DESC,updated_at DESC,id DESC';
  if (Object.hasOwn(args,'sort') && args.sort !== '') {
    check(args.sort === 'updated_desc' || args.sort === 'created_desc' || args.sort === 'created_asc','排序参数无效。');
    if (args.sort === 'created_desc') order = 'pinned DESC,created_at DESC,id DESC';
    else if (args.sort === 'created_asc') order = 'pinned DESC,created_at ASC,id ASC';
  }
  const hasTranscript = Object.hasOwn(args,'transcript');
  const hasGroup = Object.hasOwn(args,'group');
  check(!(hasTranscript && hasGroup),'对话筛选参数不能同时使用。');
  if (hasTranscript) {
    check([true,'1','true'].includes(archived) && typeof args.transcript === 'string' &&
      /^chatlog_[a-f0-9]{16}$/.test(args.transcript),'请使用有效的归档对话编号。');
    order = 'id DESC';
  }
  if (hasGroup) {
    check(typeof args.group === 'string' && /^chatlog_[a-f0-9]{16}$/.test(args.group),'请使用有效的对话编号。');
    order = 'id DESC';
  }
  const terms = [], ranking = [];
  if (query) {
    const words = query.split(/[\s，。；：、！？,!?;:]+/u)
      .filter(word => word && !/^(and|or|the|a|an|is|of|to)$/i.test(word)).slice(0,8);
    const distinct = [...new Set(words)];
    terms.push(...new Set([query,...words]));
    const predicates = terms.map(() => 'instr(normalized,?)>0');
    if (!topic) {
      predicates.push("EXISTS (SELECT 1 FROM archive_attachments a WHERE a.memory_id=memories.id " +
        "AND a.name NOT LIKE '.recall-original-%' AND instr(a.normalized_name,?)>0)");
      terms.push(query);
    } else {
      predicates.push('EXISTS (SELECT 1 FROM json_each(memories.tags) WHERE length(value)>=2 AND instr(?,lower(value))>0)');
      terms.push(query);
    }
    filter += ' AND (' + predicates.join(' OR ') + ')';
    const scores = ['(instr(normalized,?)>0) DESC'];
    ranking.push(query);
    if (distinct.length >= 2) {
      scores.push('(' + distinct.map(() => '(instr(normalized,?)>0)').join(' + ') + ') DESC');
      ranking.push(...distinct);
    }
    scores.push('(instr(lower(title),?)>0) DESC');
    ranking.push(distinct[0] || query);
    order = scores.join(',') + ',' + order;
  }
  if (hasTranscript) {
    filter += ' AND id GLOB ?';
    terms.push(args.transcript + '_[0-9][0-9][0-9][0-9]');
  }
  if (hasGroup) {
    filter += ' AND id GLOB ?';
    terms.push(args.group + '_[0-9][0-9][0-9][0-9]');
  }
  const count = db.prepare('SELECT count(*) AS total FROM memories WHERE ' + filter);
  const statements = [
    db.prepare('SELECT ' + publicFields + ' FROM memories WHERE ' + filter + ' ORDER BY ' + order + ' LIMIT ? OFFSET ?')
      .bind(...terms,...ranking,integer(limit,1,100),integer(offset,0,2147483647)),
    terms.length ? count.bind(...terms) : count
  ];
  if (hasTranscript) {
    statements.push(db.prepare(
      'SELECT COALESCE(SUM(CASE WHEN deleted_at IS NULL THEN 1 ELSE 0 END), 0) AS active,' +
      ' COALESCE(SUM(CASE WHEN deleted_at IS NOT NULL THEN 1 ELSE 0 END), 0) AS archived' +
      ' FROM memories WHERE id GLOB ?'
    ).bind(args.transcript + '_[0-9][0-9][0-9][0-9]'));
  }
  return statements;
}

async function save(db, data) {
  check(isObject(data));
  const id = data.id === undefined ? null : idOf(data.id);
  const prior = id ? required(await db.prepare('SELECT ' + publicFields + ' FROM memories WHERE id=?').bind(id).first())
    : await db.prepare('SELECT ' + publicFields + ' FROM memories WHERE dedupe=?').bind(identity(data).dedupe).first();
  checkVersion(data,prior);
  const row = createRow(data,prior && record(prior));
  const stored = prior
    ? await db.prepare(update).bind(...row.slice(1),prior.id,prior.updated_at).first()
    : await db.prepare(insert + ' RETURNING ' + publicFields).bind(...row).first();
  if (!stored) throw conflict();
  return {memory:record(stored)};
}

async function archive(db,args) {
  const {id} = args;
  const old = required(await db.prepare('SELECT ' + publicFields + ' FROM memories WHERE id=?').bind(idOf(id)).first());
  checkVersion(args,old);
  if (old.deleted_at) return {memory:record(old)};
  const time = now(old.updated_at);
  const row = await db.prepare('UPDATE memories SET deleted_at=?,updated_at=?,created_at=min(created_at,?) WHERE id=? AND updated_at=? RETURNING ' + publicFields)
    .bind(time,time,time,id,old.updated_at).first();
  if (!row) throw conflict();
  return {memory:record(row)};
}

export async function execute(db, name, args) {
  check(isObject(args));
  switch(name) {
    case 'getProfile': return {profile:await db.prepare(profileQuery).first()};
    case 'listProfileRevisions': return {items:(await db.prepare(profileHistory).all()).results};
    case 'updateProfile': {
      const prev = await db.prepare(profileQuery).first();
      checkVersion(args,prev);
      const profile = await db.prepare('UPDATE profile SET content=?,updated_at=? WHERE id=1 AND updated_at IS ? RETURNING content,updated_at')
        .bind(string(args.content,24000),now(prev.updated_at),prev.updated_at).first();
      if (!profile) throw conflict();
      return {profile};
    }
    case 'saveMemory': return save(db,args);
    case 'deleteMemory': return archive(db,args);
    case 'lookupMemories': {
      // One indexed read across active and archived rows. Do not include attachment metadata.
      const {keys} = args;
      check(Object.keys(args).length === 1 && Array.isArray(keys) && keys.length > 0 && keys.length <= 100);
      for (const key of keys) {
        check(typeof key === 'string' && key.length > 2 && !/[\u0000\uD800-\uDFFF]/u.test(key)
          && (key.startsWith('c:') || (key.startsWith('k:') && [...key].length <= 130)));
      }
      const page = await db.prepare('SELECT ' + publicFields +
        ' FROM memories WHERE dedupe IN (SELECT value FROM json_each(?))').bind(JSON.stringify(keys)).all();
      return {items:page.results.map(record)};
    }
    case 'searchMemories': {
      const [page,count,summary] = await db.batch(searchStatements(db,args));
      const result = {items:page.results.map(record),total:count.results[0].total};
      if (summary) {
        const counts = summary.results[0] || {active:0,archived:0};
        result.transcript_counts = {active:Number(counts.active || 0),archived:Number(counts.archived || 0)};
      }
      return result;
    }
    case 'listTags': {
      const archived = args.archived === undefined ? false : args.archived;
      check([true,false,'0','1','false','true'].includes(archived),'归档参数无效。');
      const filter = [true,'1','true'].includes(archived) ? 'deleted_at IS NOT NULL' : 'deleted_at IS NULL';
      const limit = integer(args.limit === undefined ? 24 : args.limit,1,50);
      const rows = (await db.prepare(
        'SELECT j.value AS tag, COUNT(*) AS count FROM memories, json_each(memories.tags) AS j WHERE ' +
        filter + ' GROUP BY j.value ORDER BY count DESC, j.value ASC LIMIT ?'
      ).bind(limit).all()).results;
      return {items:rows.map(row => ({tag:row.tag,count:Number(row.count || 0)}))};
    }
    case 'bootstrap': {
      const topic = string(args.topic === undefined ? '' : args.topic,256);
      const [profile,pinned,recent,related] = await db.batch([
        db.prepare(profileQuery),
        db.prepare('SELECT ' + publicFields + ' FROM memories WHERE deleted_at IS NULL AND pinned=1 ORDER BY updated_at DESC,id DESC LIMIT 10'),
        db.prepare('SELECT ' + publicFields + ' FROM memories WHERE deleted_at IS NULL ORDER BY updated_at DESC,id DESC LIMIT 8'),
        ...(topic ? [searchStatements(db,{q:topic,limit:8},true)[0]] : [])
      ]);
      return {profile:profile.results[0],pinned:pinned.results.map(preview),recent:recent.results.map(preview),
        related:related ? related.results.map(preview) : []};
    }
    case 'listRevisions': {
      const id = idOf(args.id);
      required(await db.prepare('SELECT id FROM memories WHERE id=?').bind(id).first());
      return {items:(await db.prepare('SELECT ' + publicFields + ' FROM memory_revisions WHERE id=? ORDER BY updated_at DESC').bind(id).all()).results.map(record)};
    }
    case 'handoffSnapshot': {
      // Use a single D1 transaction so pages cannot drift while another device edits a memory.
      const [profile,memories,count] = await db.batch([
        db.prepare(profileQuery),
        db.prepare('SELECT ' + publicFields + ' FROM memories WHERE deleted_at IS NULL ORDER BY pinned DESC,updated_at DESC,id DESC'),
        db.prepare('SELECT COUNT(*) AS total FROM memories WHERE deleted_at IS NULL')
      ]);
      return {profile:profile.results[0],items:memories.results.map(record),total:count.results[0].total};
    }
    case 'exportMemories': {
      const withLinks = args.include_attachments === '1';
      const [profile,memories,revisions,history,links] = await db.batch([
        db.prepare(profileQuery),db.prepare('SELECT ' + publicFields + ' FROM memories ORDER BY id'),
        db.prepare('SELECT ' + publicFields + ' FROM memory_revisions ORDER BY id,updated_at DESC'),db.prepare(profileHistory),
        ...(withLinks ? [db.prepare('SELECT memory_id,sha256,shard,name,parts,size FROM archive_attachments ORDER BY memory_id,sha256,name')] : [])
      ]);
      return {version:1,exported_at:now(),profile:profile.results[0],memories:memories.results.map(record),
        revisions:revisions.results.map(record),profile_revisions:history.results,
        ...(withLinks ? {attachment_links:links.results} : {})};
    }
    case 'importMemories': return restore(db,args);
    case 'getSyncStatus': return getSyncStatus(db);
    case 'putSyncStatus': return putSyncStatus(db,args);
    default: throw new Failure(404,'not_found','接口不存在。');
  }
}

const syncStatusTableSql =
  'CREATE TABLE IF NOT EXISTS sync_status_summary (' +
  'id INTEGER PRIMARY KEY CHECK(id=1),' +
  'payload TEXT NOT NULL,' +
  'updated_at TEXT NOT NULL)';
const allowedSyncStates = new Set([
  'synced','synced_one_way','manual_synced','stopped','source_unreadable',
  'syncing','pending','conflict','offline','failed','paused','auth_error','unconfigured','unknown'
]);
const allowedSyncKeys = new Set([
  'schema_version','state','reported_state','mode','paused','daemon_running','run_mode','stale',
  'pair_label','scope_summary','coverage_note','updated_at',
  'stale_after_sec','last_check_at','last_success_at','next_retry_at','pending_count','unconfirmed_count',
  'conflict_count','failed_count','excluded_count','unverified_count','last_error_code','last_error_message',
  'local_to_cloud','cloud_to_local','can_control','capabilities'
]);
const allowedDirKeys = new Set([
  'enabled','scope_label','capability_note','last_check_at','last_success_at','pending_count','unconfirmed_count',
  'conflict_count','failed_count','excluded_count','unverified_count','next_retry_at','complete',
  'error_code','error_message'
]);
const syncForbiddenPattern = /(?:[A-Za-z]:\\|file:\/\/\/|\/Users\/|\/home\/|bearer\s+\S{8,}|sk-[A-Za-z0-9_-]{12,}|gh[pousr]_[A-Za-z0-9]{16,}|-----BEGIN|password\s*[:=]|memory_api_key)/i;

function syncShortText(value, max) {
  if (value === undefined || value === null) return '';
  const text = string(value, max);
  check(!syncForbiddenPattern.test(text), '状态摘要不得包含路径、正文或敏感凭据。');
  return text;
}
function syncOptionalStamp(value) {
  if (value === undefined || value === null || value === '') return null;
  check(typeof value === 'string' && /^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{3})?Z$/.test(value)
    && Number.isFinite(Date.parse(value)), '状态摘要时间戳格式无效。');
  return value;
}
function syncCount(value, max = 1000000) {
  check(Number.isSafeInteger(value) && value >= 0 && value <= max, '状态摘要计数无效。');
  return value;
}
function validateSyncDirection(raw) {
  check(isObject(raw), '方向同步摘要格式无效。');
  for (const k of Object.keys(raw)) check(allowedDirKeys.has(k), '方向同步摘要包含未允许字段。');
  return {
    enabled: raw.enabled === undefined ? true : Boolean(raw.enabled),
    scope_label: syncShortText(raw.scope_label, 120),
    capability_note: syncShortText(raw.capability_note, 120),
    last_check_at: syncOptionalStamp(raw.last_check_at),
    last_success_at: syncOptionalStamp(raw.last_success_at),
    pending_count: syncCount(raw.pending_count ?? 0),
    unconfirmed_count: syncCount(raw.unconfirmed_count ?? 0),
    conflict_count: syncCount(raw.conflict_count ?? 0),
    failed_count: syncCount(raw.failed_count ?? 0),
    excluded_count: syncCount(raw.excluded_count ?? 0),
    unverified_count: syncCount(raw.unverified_count ?? 0),
    next_retry_at: syncOptionalStamp(raw.next_retry_at),
    complete: Boolean(raw.complete),
    error_code: syncShortText(raw.error_code, 64),
    error_message: syncShortText(raw.error_message, 160)
  };
}
function validateSyncSummary(raw) {
  check(isObject(raw), '同步状态摘要格式无效。');
  for (const k of Object.keys(raw)) check(allowedSyncKeys.has(k), '同步状态摘要包含未允许字段。');
  check(typeof raw.state === 'string' && allowedSyncStates.has(raw.state), '同步状态枚举无效。');
  const staleAfter = syncCount(raw.stale_after_sec ?? 720, 86400);
  check(staleAfter >= 30, '状态过期阈值不能小于 30 秒。');
  const runMode = raw.run_mode === undefined || raw.run_mode === null ? '' : String(raw.run_mode);
  check(['', 'daemon', 'manual'].includes(runMode), '同步运行模式无效。');
  let caps = {};
  if (raw.capabilities !== undefined) {
    check(isObject(raw.capabilities), '能力字段格式无效。');
    const allowedCaps = new Set(['local_in_place_update','local_full_list_api','cloud_in_place_update']);
    for (const k of Object.keys(raw.capabilities)) {
      check(allowedCaps.has(k), '能力字段包含未允许键。');
      caps[k] = Boolean(raw.capabilities[k]);
    }
  }
  const updatedAt = syncOptionalStamp(raw.updated_at) || now();
  const l2c = validateSyncDirection(raw.local_to_cloud || {});
  const c2l = validateSyncDirection(raw.cloud_to_local || {});
  const daemonRunning = raw.daemon_running === undefined ? true : Boolean(raw.daemon_running);
  return {
    schema_version: 1,
    state: raw.state,
    mode: 'summary',
    paused: Boolean(raw.paused),
    daemon_running: daemonRunning,
    run_mode: runMode,
    pair_label: syncShortText(raw.pair_label, 80),
    scope_summary: syncShortText(raw.scope_summary, 160),
    coverage_note: syncShortText(raw.coverage_note, 200),
    updated_at: updatedAt,
    stale_after_sec: staleAfter,
    last_check_at: syncOptionalStamp(raw.last_check_at),
    last_success_at: syncOptionalStamp(raw.last_success_at),
    next_retry_at: syncOptionalStamp(raw.next_retry_at),
    pending_count: syncCount(raw.pending_count ?? 0),
    unconfirmed_count: syncCount(raw.unconfirmed_count ?? 0),
    conflict_count: syncCount(raw.conflict_count ?? 0),
    failed_count: syncCount(raw.failed_count ?? 0),
    excluded_count: syncCount(raw.excluded_count ?? 0),
    unverified_count: syncCount(raw.unverified_count ?? 0),
    last_error_code: syncShortText(raw.last_error_code, 64),
    last_error_message: syncShortText(raw.last_error_message, 180),
    local_to_cloud: l2c,
    cloud_to_local: c2l,
    can_control: false,
    capabilities: caps
  };
}
function evaluateSyncFreshness(summary, receivedAt) {
  const ref = Date.parse(summary.updated_at || receivedAt || '');
  const limitMs = Math.max(30, Number(summary.stale_after_sec) || 720) * 1000;
  const stale = Boolean(summary.stale) || !Number.isFinite(ref) || (Date.now() - ref > limitMs);
  let effectiveState = stale ? 'unknown' : summary.state;
  if (effectiveState === 'synced') {
    const l2cOk = summary.local_to_cloud?.enabled !== false && Boolean(summary.local_to_cloud?.complete);
    const c2lOk = summary.cloud_to_local?.enabled !== false && Boolean(summary.cloud_to_local?.complete);
    if (summary.paused || summary.daemon_running === false || !l2cOk || !c2lOk) {
      effectiveState = summary.paused ? 'paused' : (summary.daemon_running === false ? 'stopped' : 'unknown');
    }
  }
  return {
    ...summary,
    available: true,
    server_received_at: receivedAt,
    stale,
    reported_state: summary.state,
    state: effectiveState
  };
}
async function getSyncStatus(db) {
  const exists = await db.prepare("SELECT 1 AS ok FROM sqlite_master WHERE type='table' AND name='sync_status_summary'").first();
  const row = exists ? await db.prepare('SELECT payload,updated_at FROM sync_status_summary WHERE id=1').first() : null;
  if (!row) {
    return {
      available: false,
      state: 'unknown',
      reported_state: 'unknown',
      mode: 'summary',
      can_control: false,
      stale: false,
      paused: false,
      pair_label: '',
      scope_summary: '尚未收到本机同步程序的授权状态摘要',
      coverage_note: '云端网页无法直接访问本机服务；请在本机运行同步程序并开启授权状态摘要，或打开本机桌面控制台查看。',
      updated_at: null,
      stale_after_sec: 720,
      last_check_at: null,
      last_success_at: null,
      next_retry_at: null,
      pending_count: 0,
      unconfirmed_count: 0,
      conflict_count: 0,
      failed_count: 0,
      excluded_count: 0,
      unverified_count: 0,
      last_error_code: '',
      last_error_message: '',
      local_to_cloud: null,
      cloud_to_local: null,
      capabilities: {}
    };
  }
  const parsed = JSON.parse(row.payload);
  return evaluateSyncFreshness(parsed, row.updated_at);
}
async function putSyncStatus(db, args) {
  const clean = validateSyncSummary(args);
  const encoded = JSON.stringify(clean);
  check(encoded.length <= 8192, '同步状态摘要体积过大。');
  const receivedAt = now();
  await db.prepare(syncStatusTableSql).run();
  await db.prepare(
    'INSERT INTO sync_status_summary(id,payload,updated_at) VALUES(1,?,?) ' +
    'ON CONFLICT(id) DO UPDATE SET payload=excluded.payload,updated_at=excluded.updated_at'
  ).bind(encoded, receivedAt).run();
  return evaluateSyncFreshness(clean, receivedAt);
}

const columns = fields.split(',');
const fromValues = row => Object.fromEntries(columns.map((name,i) => [name,row[i]]));
function mergeVersion(known,incoming) {
  for (const [key,value] of Object.entries(incoming)) {
    if (Object.hasOwn(known,key) && JSON.stringify(known[key]) !== JSON.stringify(value)) {
      throw new Failure(409,'conflict','同一编号及时间存在不同的记忆，请核对当前内容和历史版本。');
    }
    known[key] = value;
  }
}

// Check only the versions in this backup. A timestamp collision must not discard a branch.
function trackVersion(versions,input,row) {
  const item = record(fromValues(row));
  const key = item.id + ':' + item.updated_at;
  if (!versions.has(key)) versions.set(key,{});
  const fields = Object.entries(item).filter(([name]) => Object.hasOwn(input,name));
  mergeVersion(versions.get(key),Object.fromEntries(fields));
}

async function checkStoredVersions(db,versions) {
  const pairs = [...versions.keys()].map(key => [key.slice(0,key.indexOf(':')),key.slice(key.indexOf(':')+1)]);
  // Bind JSON in bounded groups to stay under the per-parameter D1 size limit.
  const reads = [];
  for (let i=0; i<pairs.length; i+=500) {
    reads.push(db.prepare(
      "WITH wanted AS (SELECT json_extract(value,'$[0]') id, json_extract(value,'$[1]') updated_at FROM json_each(?)) " +
      "SELECT " + fields + " FROM memories JOIN wanted USING(id,updated_at) UNION ALL " +
      "SELECT " + fields + " FROM memory_revisions JOIN wanted USING(id,updated_at)"
    ).bind(JSON.stringify(pairs.slice(i,i+500))));
  }
  if (!reads.length) return;
  for (const result of await db.batch(reads)) {
    for (const row of result.results) mergeVersion(versions.get(row.id + ':' + row.updated_at),record(row));
  }
}

// A conditional UPDATE that affects zero rows does not abort a D1 batch.
// Recheck the read set inside that batch. A changed version selects the existing
// singleton's primary key again, making SQLite abort the entire merge on conflict.
function importGuards(db, profileVersion, rows) {
  const guards = [];
  const guard = 'INSERT INTO profile(id) SELECT id FROM profile WHERE id=1 AND ';
  if (profileVersion !== undefined) {
    guards.push(db.prepare(guard + 'updated_at IS NOT ?').bind(profileVersion));
  }
  for (let i=0; i<rows.length; i+=500) {
    guards.push(db.prepare(guard + 'EXISTS (SELECT 1 FROM json_each(?) AS e ' +
      "LEFT JOIN memories AS m ON m.id=json_extract(e.value,'$[0]') " +
      "WHERE m.updated_at IS NOT json_extract(e.value,'$[1]'))")
      .bind(JSON.stringify(rows.slice(i,i+500))));
  }
  return guards;
}

// Only load metadata for the IDs and deduplication keys this batch can touch.
// The incoming content is mandatory, even for partial updates. Very long
// unkeyed bodies use bounded JSON lists to stay below D1's parameter limit.
async function matchingRows(db, memories, revisions) {
  const ids = new Set();
  const keys = new Set();
  for (const item of memories) {
    check(isObject(item));
    if (item.id !== undefined) ids.add(idOf(item.id));
    keys.add(identity(item).dedupe);
  }
  for (const item of revisions) {
    check(isObject(item));
    ids.add(idOf(item.id));
  }
  const result = new Map();
  for (const [column, values] of [['id',ids],['dedupe',keys]]) {
    const sql = 'SELECT id,dedupe,title,tags,pinned,created_at,updated_at,deleted_at ' +
      'FROM memories WHERE ' + column + ' IN (SELECT value FROM json_each(?))';
    const reads = [];
    let group = [], length = 0;
    for (const value of values) {
      group.push(value);
      length += JSON.stringify(value).length + 1;
      if (length > 360000 || group.length === 500) {
        reads.push(db.prepare(sql).bind(JSON.stringify(group)));
        group = [];
        length = 0;
      }
    }
    if (group.length) reads.push(db.prepare(sql).bind(JSON.stringify(group)));
    if (reads.length) {
      for (const page of await db.batch(reads))
        for (const row of page.results) result.set(row.id,row);
    }
  }
  return [...result.values()];
}

// Validate everything before the atomic D1 batch. A failed write rolls back the entire merge.
async function restore(db, data) {
  const {version=1,memories=[],revisions=[],profile,profile_revisions:history=[]} = data;
  check(version === 1 && (profile !== undefined || data.memories !== undefined || data.profile_revisions !== undefined)
    && Array.isArray(memories) && Array.isArray(revisions) && Array.isArray(history), '备份格式或版本不正确。');
  const existing = await matchingRows(db,memories,revisions);
  const ids = new Map(existing.map(row => [row.id,row]));
  const keys = new Map(existing.map(row => [row.dedupe,row.id]));
  const pending = [], versions = new Map();
  const observed = new Set();
  let profileVersion;
  if (profile !== undefined) {
    check(isObject(profile));
    const value = string(profile.content,24000);
    if (profile.updated_at != null) {
      const time = currentTime(profile.updated_at);
      const current = await db.prepare(profileQuery).first();
      profileVersion = current.updated_at;
      if (current.updated_at === time && current.content !== value) {
        throw new Failure(409,'conflict','同一更新时间存在不同的核心画像，请先核对两个版本。');
      }
      pending.push(db.prepare('UPDATE profile SET content=?,updated_at=? WHERE id=1 AND (updated_at IS NULL OR updated_at<?)').bind(value,time,time));
    } else if (value) {
      pending.push(db.prepare('UPDATE profile SET content=?,updated_at=? WHERE id=1 AND updated_at IS NULL').bind(value,now()));
    }
  }
  const start = pending.length;
  for (const item of memories) {
    check(isObject(item));
    let old = item.id === undefined ? undefined : ids.get(idOf(item.id));
    const {dedupe} = identity(item,old && record(old));
    const owner = keys.get(dedupe);
    if (owner && item.id !== undefined && item.id !== owner) throw conflict();
    if (owner) old = ids.get(owner);
    if (old) observed.add(old.id);
    const row = createRow(item, old && record(old),true);
    if (item.updated_at !== undefined) {
      currentTime(item.updated_at);
      trackVersion(versions,item,row);
    }
    if (old && (!item.updated_at || row[7] <= old.updated_at)) continue;
    if (old) {
      keys.delete(old.dedupe);
      pending.push(db.prepare(update).bind(...row.slice(1),old.id,old.updated_at));
    } else {
      pending.push(db.prepare(insert + ' RETURNING id').bind(...row));
    }
    ids.set(row[0],fromValues(row));
    keys.set(dedupe,row[0]);
  }
  const end = pending.length;
  // Insert oldest first so equal timestamps retain their exported order.
  for (let i=history.length-1; i>=0; i--) {
    const rev = history[i];
    check(isObject(rev),'画像历史格式无效。');
    pending.push(db.prepare('INSERT OR IGNORE INTO profile_revisions(content,updated_at) VALUES(?,?)')
      .bind(string(rev.content,24000,true),timestamp(rev.updated_at)));
  }
  for (const rev of revisions) {
    check(isObject(rev) && rev.id && rev.updated_at, '历史记录缺少编号或时间。');
    required(ids.get(idOf(rev.id)));
    observed.add(rev.id);
    const row = createRow(rev,null,true);
    trackVersion(versions,rev,row);
    pending.push(db.prepare('INSERT OR IGNORE INTO memory_revisions (' + fields + ') VALUES ' + values).bind(...row));
  }
  await checkStoredVersions(db,versions);
  const rows = existing.filter(row => observed.has(row.id)).map(row => [row.id,row.updated_at]);
  const guards = importGuards(db,profileVersion,rows);
  const applied = pending.length ? (await db.batch([...guards,...pending])).slice(guards.length) : [];
  const imported = applied.slice(start,end).filter(result => result.results.length > 0).length;
  return {imported,skipped:memories.length-imported};
}
