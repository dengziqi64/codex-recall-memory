import {Failure, check, isObject, json} from './common.js';

const maxPart = 768000;
const ready = new WeakSet();
const conflict = message => new Failure(409, 'conflict', message);
const notFound = () => new Failure(404, 'not_found', '找不到这项附件或归档记录。');

async function mediaStore(env, shard) {
  check(Number.isInteger(shard) && shard >= 0 && shard < 1000, '附件库编号无效。');
  const db = env['MEDIA' + shard];
  if (!db) throw new Failure(503, 'storage_unavailable', '当前附件库未配置。');
  if (!ready.has(db)) {
    await db.prepare(
      'CREATE TABLE IF NOT EXISTS media_parts (' +
      'file TEXT NOT NULL, part INTEGER NOT NULL, sha256 TEXT NOT NULL, ' +
      'size INTEGER NOT NULL, body TEXT NOT NULL, PRIMARY KEY(file,part))'
    ).run();
    ready.add(db);
  }
  return db;
}

async function readPart(request) {
  const tooBig = new Failure(413, 'too_large', '单个分片不能超过 768000 字节。');
  if (Number(request.headers.get('Content-Length')) > maxPart) throw tooBig;
  check(request.body, '没有分片数据。');
  const reader = request.body.getReader();
  const data = new Uint8Array(maxPart);
  let size = 0;
  try {
    for (;;) {
      const {value, done} = await reader.read();
      if (done) break;
      if (size + value.length > maxPart) {
        reader.cancel().catch(() => {});
        throw tooBig;
      }
      data.set(value, size);
      size += value.length;
    }
  } finally {
    reader.releaseLock();
  }
  check(size > 0, '没有分片数据。');
  return data.subarray(0, size);
}

async function savePart(db, file, part, request) {
  if (!/^application\/octet-stream(?:;|$)/i.test(request.headers.get('Content-Type') || ''))
    throw new Failure(415, 'unsupported_media_type', '请使用 application/octet-stream。');
  const bytes = await readPart(request);
  const hash = new Uint8Array(await crypto.subtle.digest('SHA-256', bytes)).toHex();
  // Store compact ASCII. D1's BLOB interface expands every byte to a JS number.
  const result = await db.prepare(
    'INSERT INTO media_parts(file,part,sha256,size,body) VALUES(?,?,?,?,?) ' +
    'ON CONFLICT(file,part) DO NOTHING RETURNING sha256,size'
  ).bind(file, part, hash, bytes.length, bytes.toBase64()).first();
  if (result) return result;
  const previous = await db.prepare('SELECT sha256,size FROM media_parts WHERE file=? AND part=?')
    .bind(file, part).first();
  if (previous?.sha256 !== hash || previous.size !== bytes.length)
    throw conflict('该分片已存在且内容不同。');
  return previous;
}

export async function mediaRoute(request, url, env) {
  const m = /^\/api\/media\/(\d{1,3})(?:\/([0-9a-f]{64})(?:\/(\d{1,6}))?)?$/.exec(url.pathname);
  if (!m) throw notFound();
  const db = await mediaStore(env, Number(m[1]));
  const file = m[2];
  if (request.method === 'PUT' && m[3] != null)
    return json(await savePart(db, file, Number(m[3]), request));
  if (request.method !== 'GET') throw notFound();
  if (!file) {
    const limit = Number(url.searchParams.get('limit') ?? 1000);
    const offset = Number(url.searchParams.get('offset') ?? 0);
    check(Number.isSafeInteger(limit) && limit > 0 && limit <= 1000 &&
      Number.isSafeInteger(offset) && offset >= 0, '分页参数无效。');
    const result = await db.prepare(
      'SELECT file,part,sha256,size FROM media_parts ORDER BY file,part LIMIT ? OFFSET ?'
    ).bind(limit, offset).all();
    return json({items:result.results});
  }
  if (m[3] == null) {
    const result = await db.prepare(
      'SELECT part,sha256,size FROM media_parts WHERE file=? ORDER BY part'
    ).bind(file).all();
    return json({items:result.results});
  }
  const stored = await db.prepare(
    'SELECT body FROM media_parts WHERE file=? AND part=?'
  ).bind(file, Number(m[3])).first();
  if (!stored) throw notFound();
  return new Response(Uint8Array.fromBase64(stored.body), {headers:{
    'Content-Type':'application/octet-stream',
    'Content-Disposition':'attachment'
  }});
}

const metadata = 'sha256,shard,name,parts,size';

export async function includeAttachments(db, page) {
  if (!page.items.length) return;
  const byId = new Map(page.items.map(item => [item.id, item]));
  const links = await db.prepare(
    'SELECT memory_id,' + metadata + ' FROM archive_attachments ' +
    'WHERE memory_id IN (SELECT value FROM json_each(?)) ORDER BY name,sha256'
  ).bind(JSON.stringify([...byId.keys()])).all();
  for (const {memory_id, ...file} of links.results) {
    const owner = byId.get(memory_id);
    (owner.attachments ??= []).push(file);
  }
}

export async function attachToMemory(env, memory, method, input) {
  const owner = await env.DB.prepare('SELECT id FROM memories WHERE id=?').bind(memory).first();
  if (!owner) throw notFound();
  if (method === 'GET') {
    const listing = await env.DB.prepare(
      'SELECT ' + metadata + ' FROM archive_attachments WHERE memory_id=? ORDER BY name,sha256'
    ).bind(memory).all();
    return {items:listing.results};
  }
  if (method !== 'POST') throw notFound();
  check(isObject(input));
  const {sha256,shard,name,parts,size} = input;
  check(typeof sha256 === 'string' && /^[0-9a-f]{64}$/.test(sha256), '文件摘要无效。');
  check(typeof name === 'string' && name.trim() && name !== '.' && name !== '..' &&
    name.length <= 512 && !/[\x00-\x1f\x7f/\\\u202a-\u202e\u2066-\u2069]/u.test(name), '文件名无效。');
  check(Number.isSafeInteger(parts) && parts > 0 && parts <= 1000000 &&
    Number.isSafeInteger(size) && size > 0 && size <= parts * maxPart, '文件大小或分片数无效。');
  const db = await mediaStore(env, shard);
  const actual = await db.prepare(
    'SELECT count(*) AS n, max(part) AS last, sum(size) AS bytes FROM media_parts WHERE file=?'
  ).bind(sha256).first();
  if (actual.n !== parts || actual.last !== parts - 1 || actual.bytes !== size)
    throw conflict('附件分片尚未完整上传，或大小有误。');
  const row = await env.DB.prepare(
    'INSERT INTO archive_attachments(memory_id,sha256,shard,name,normalized_name,parts,size) ' +
    'VALUES(?,?,?,?,?,?,?) ON CONFLICT(memory_id,sha256,name) DO NOTHING RETURNING ' + metadata
  ).bind(memory, sha256, shard, name, name.normalize('NFKC').toLowerCase(), parts, size).first();
  if (row) return {attachment:row};
  const prior = await env.DB.prepare(
    'SELECT ' + metadata + ' FROM archive_attachments WHERE memory_id=? AND sha256=? AND name=?'
  ).bind(memory, sha256, name).first();
  if (!prior || prior.shard !== shard || prior.parts !== parts || prior.size !== size)
    throw conflict('已存在其他附件信息。');
  return {attachment:prior};
}
