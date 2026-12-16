import consolePage from './web/console.html';
import policy from './web/privacy.html';
import manifest from './web/manifest.webmanifest';
import icon from './web/icon.svg';
import icon192 from './web/icon-192.png';
import icon512 from './web/icon-512.png';
import openapi from './pack/openapi.json';
import tools from './tools.json';
import {Failure, configured, equalSecret, html, isObject, json, randomKey, readBody} from './lib/common.js';
import {execute, initialize} from './lib/storage.js';
import {mediaRoute, attachToMemory, includeAttachments} from './lib/media.js';
import {accessScope, enabled, listGrants, oauth, revokeGrants} from './lib/oauth.js';

const protocols = ['2025-11-25','2025-06-18','2025-03-26'];
const publicAssets = new Map([
  ['/manifest.webmanifest',[manifest,'application/manifest+json; charset=utf-8']],
  ['/icon.svg',[icon,'image/svg+xml']],
  ['/icon-192.png',[icon192,'image/png']],
  ['/icon-512.png',[icon512,'image/png']]
]);
const routes = new Map([
  ['GET /api/bootstrap','bootstrap'], ['GET /api/profile','getProfile'], ['PUT /api/profile','updateProfile'],
  ['GET /api/profile/revisions','listProfileRevisions'],
  ['GET /api/memories','searchMemories'], ['POST /api/memories','saveMemory'],
  ['GET /api/tags','listTags'],
  ['POST /api/lookup','lookupMemories'],
  ['GET /api/export','exportMemories'], ['POST /api/import','importMemories'],
  ['GET /api/handoff','handoffSnapshot'],
  ['GET /api/sync/status','getSyncStatus'], ['PUT /api/sync/status','putSyncStatus']
]);
function failure(err) {
  if (err instanceof Failure) return err;
  if (/UNIQUE constraint failed: profile\.id\b/i.test(err?.message))
    return new Failure(409,'conflict','合并期间资料已更新，整批未写入。请重新核对后再试。');
  if (/UNIQUE constraint failed/i.test(err?.message)) return new Failure(409,'conflict','标识或正文重复，请刷新后重试。');
  return new Failure(500,'internal_error','操作失败，请检查 D1 绑定、数据库状态及服务额度。');
}
const rpcError = (code,message,id=null,status=200) => json({jsonrpc:'2.0',id,error:{code,message}},status);

async function rpc(db,data,scope) {
  if (!isObject(data) || data.jsonrpc !== '2.0' || typeof data.method !== 'string')
    return rpcError(-32600,'无效的 JSON-RPC 请求。',null,400);
  if (!Object.hasOwn(data,'id')) return new Response(null,{status:202});
  const {method,params={},id} = data;
  if (typeof id !== 'string' && !Number.isSafeInteger(id)) return rpcError(-32600,'无效的请求编号。',null,400);
  if (!isObject(params)) return rpcError(-32602,'参数格式不正确。',id);
  const allowed = tools.filter(t => !scope || scope.split(' ').includes('memory.write') || t.annotations.readOnlyHint);
  let result;
  switch (method) {
    case 'initialize':
      result = {protocolVersion:protocols.includes(params.protocolVersion) ? params.protocolVersion : protocols[0],
        capabilities:{tools:{listChanged:false}},serverInfo:{name:'recall',version:openapi.info.version}};
      break;
    case 'ping': result = {}; break;
    case 'tools/list':
      result = {tools:enabledTools(allowed,scope)};
      break;
    case 'tools/call': {
      const tool = allowed.find(t => t.name === params.name);
      if (!tool) return rpcError(-32602,'工具不存在或未获相应授权。',id);
      const args = params.arguments === undefined ? {} : params.arguments;
      if (!isObject(args) || Object.keys(args).some(k => !Object.hasOwn(tool.inputSchema.properties,k))
        || (tool.name === 'searchMemories' && 'archived' in args && typeof args.archived !== 'boolean'))
        return rpcError(-32602,'参数格式不正确。',id);
      try {
        const content = await execute(db,tool.name,args);
        result = {content:[{type:'text',text:JSON.stringify(content)}],structuredContent:content};
      } catch (err) {
        const e = failure(err);
        result = {isError:true,content:[{type:'text',text:e.message}]};
      }
      break;
    }
    default: return rpcError(-32601,'未知方法。',id);
  }
  return json({jsonrpc:'2.0',id,result});
}
function enabledTools(list,scope) {
  if (!scope) return list;
  return list.map(tool => ({...tool,securitySchemes:[{type:'oauth2',
    scopes:tool.annotations.readOnlyHint ? ['memory.read'] : ['memory.read','memory.write']}]}));
}

async function route(request,env,url,nonce) {
  const path = url.pathname;
  const {method,headers} = request;
  if (method === 'OPTIONS') return new Response(null,{status:204});
  const ready = configured(env.MEMORY_API_KEY);
  if (method === 'GET') {
    const asset = publicAssets.get(path);
    if (asset) return new Response(asset[0],{headers:{'Content-Type':asset[1]}});
    if (path === '/') return html(consolePage,nonce);
    if (path === '/privacy') return html(policy,nonce);
    if (path === '/openapi.json') return json({...openapi,servers:[{url:url.origin}]});
    if (path === '/health') return json({ok:true,configured:ready});
  }
  if (!ready) throw new Failure(503,'not_configured','请先配置 32 至 512 位无空格的 ASCII 密钥 MEMORY_API_KEY。');
  const useOAuth = enabled(url,env);
  if (useOAuth && (path.startsWith('/.well-known/') || path.startsWith('/oauth/'))) return oauth(request,url,env,nonce);
  const bearer = /^Bearer\s+(\S+)$/i.exec(headers.get('Authorization') || '')?.[1];
  let scope = null;
  if (!await equalSecret(bearer || headers.get('X-API-Key'),env.MEMORY_API_KEY)) {
    if (path === '/mcp' && useOAuth && bearer) scope = await accessScope(env,bearer);
    if (!scope) throw new Failure(401,'unauthorized','请检查访问密钥或重新授权。');
  }
  if (path.startsWith('/api/media/')) return mediaRoute(request,url,env);
  if (path === '/api/oauth/grants') {
    if (method === 'GET') return json(await listGrants(env,useOAuth));
    if (method === 'DELETE') return json(await revokeGrants(env));
    throw new Failure(405,'method_not_allowed','仅支持 GET 或 DELETE。');
  }
  if (path === '/mcp') {
    if (method !== 'POST') return json({error:{code:'method_not_allowed',message:'请使用 POST。'}},405,{Allow:'POST, OPTIONS'});
    if (headers.has('MCP-Protocol-Version') && !protocols.includes(headers.get('MCP-Protocol-Version')))
      throw new Failure(400,'unsupported_protocol','不支持此 MCP 协议版本。');
  }
  let data;
  if (['POST','PUT'].includes(method)) {
    if (!/^application\/json(?:;|$)/i.test(headers.get('Content-Type') || ''))
      throw new Failure(415,'unsupported_media_type','请使用 application/json。');
    // NFKC can expand a single valid 12,000-character identity beyond 160 KiB.
    const limit = path === '/api/import' ? 8388608 : path === '/api/lookup' ? 524288 : 163840;
    const body = await readBody(request,limit);
    try { data = JSON.parse(body); }
    catch {
      if (path === '/mcp') return rpcError(-32700,'无法解析 JSON。',null,400);
      throw new Failure(400,'invalid_json','无法解析 JSON。');
    }
  }
  await initialize(env.DB);
  const attachmentPath = /^\/api\/attachments\/([a-zA-Z0-9_-]{1,80})$/.exec(path);
  if (attachmentPath) return json(await attachToMemory(env,attachmentPath[1],method,data));
  if (path === '/mcp') return rpc(env.DB,data,scope);
  let action = routes.get(method + ' ' + path);
  let args = data === undefined ? Object.fromEntries(url.searchParams) : data;
  const match = /^\/api\/memories\/([^/]+)(\/revisions)?$/.exec(path);
  if (match) {
    if (method === 'GET' && match[2]) action = 'listRevisions';
    if (method === 'DELETE' && !match[2]) action = 'deleteMemory';
    args = {id:match[1]};
    if (method === 'DELETE' && url.searchParams.has('expected_updated_at')) {
      args.expected_updated_at = url.searchParams.get('expected_updated_at');
    }
  }
  if (!action) throw new Failure(404,'not_found','接口不存在。');
  const result = await execute(env.DB,action,args);
  if (action === 'searchMemories') await includeAttachments(env.DB,result);
  if (action === 'exportMemories' && args.include_attachments === '1') {
    for (const link of result.attachment_links) {
      if (!env['MEDIA' + link.shard]) link.downloadable = false;
    }
  }
  return json(result);
}

export default {
  async fetch(request,env) {
    const url = new URL(request.url);
    const origin = request.headers.get('Origin');
    const nonce = randomKey();
    const allowed = !origin || origin === url.origin ||
      (env.ALLOWED_ORIGINS ?? 'null,file://').split(',').map(s => s.trim()).includes(origin);
    let response;
    try {
      if (!allowed) throw new Failure(403,'invalid_origin','来源未获允许。');
      response = await route(request,env,url,nonce);
    } catch (err) {
      const e = failure(err);
      response = json({error:{code:e.code,message:e.message}},e.status);
    }
    const h = response.headers;
    if (response.status === 401 && url.pathname === '/mcp' && enabled(url,env))
      h.set('WWW-Authenticate','Bearer resource_metadata="' + url.origin + '/.well-known/oauth-protected-resource/mcp", scope="memory.read memory.write offline_access"');
    h.set('Cache-Control','no-store');
    h.set('Permissions-Policy','camera=(), microphone=(), geolocation=(), payment=()');
    if (url.protocol === 'https:') h.set('Strict-Transport-Security','max-age=31536000; includeSubDomains');
    h.set('X-Content-Type-Options','nosniff');
    h.set('X-Frame-Options','DENY');
    h.set('Vary','Origin');
    const consent = url.pathname === '/oauth/authorize';
    h.set('Referrer-Policy',consent ? 'same-origin' : 'no-referrer');
    h.set('Content-Security-Policy',"default-src 'none'; script-src 'nonce-" + nonce +
      "'; style-src 'nonce-" + nonce + "'; connect-src 'self'; manifest-src 'self'; img-src 'self' data:; base-uri 'none'; frame-ancestors 'none'; form-action " +
      (consent ? "'self' https://chatgpt.com/connector_platform_oauth_redirect" : "'none'"));
    if (allowed && origin) {
      h.set('Access-Control-Allow-Origin',origin);
      h.set('Access-Control-Allow-Methods','GET, POST, PUT, DELETE, OPTIONS');
      h.set('Access-Control-Allow-Headers','Content-Type, Authorization, X-API-Key, MCP-Protocol-Version, MCP-Session-Id');
      h.set('Access-Control-Expose-Headers','WWW-Authenticate');
    }
    return response;
  }
};
