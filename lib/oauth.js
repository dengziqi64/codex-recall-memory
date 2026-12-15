import {base64url, bytes, digest, equalSecret, html, isObject, json, randomKey, readBody} from './common.js';
import {initialize} from './storage.js';

const callback = 'https://chatgpt.com/connector_platform_oauth_redirect';
const scopes = ['memory.read','memory.write','offline_access'];
const error = (name = 'invalid_request', status = 400) => json({error:name}, status);
const seconds = () => Math.floor(Date.now() / 1000);
const challengePattern = /^[A-Za-z0-9_-]{43}$/;
export const enabled = (url,env) => url.protocol === 'https:' && url.origin === env.OAUTH_ORIGIN;
const clientPattern = /^recall\.([A-Za-z0-9_-]{43})\.([A-Za-z0-9_-]{43})$/;

// A single resource server is implicit. Never accept a second audience.
function resourceAllowed(url,body) {
  const resources = url.searchParams.getAll('resource');
  if (body) resources.push(...body.getAll('resource'));
  if (!resources.length) return true;
  if (resources.length !== 1) return false;
  const target = url.origin + '/mcp';
  const value = resources[0];
  return value.startsWith(target) && /^\/*$/.test(value.slice(target.length));
}

// Signed public client ids avoid unauthenticated registration writes to D1.
async function sign(env, context, value) {
  const key = await crypto.subtle.importKey('raw', bytes(env.MEMORY_API_KEY), {name:'HMAC',hash:'SHA-256'},false,['sign']);
  return base64url(await crypto.subtle.sign('HMAC', key, bytes(JSON.stringify([env.OAUTH_ORIGIN,context,value]))));
}
async function clientValid(env, id) {
  const match = clientPattern.exec(id);
  return !!match && await equalSecret(match[2],await sign(env,'client',match[1]));
}
async function register(request, env) {
  let data;
  try { data = JSON.parse(await readBody(request,16384)); } catch { return error('invalid_client_metadata'); }
  if (!isObject(data) || !Array.isArray(data.redirect_uris) || data.redirect_uris.length !== 1
    || data.redirect_uris[0] !== callback) return error('invalid_redirect_uri');
  if (data.token_endpoint_auth_method && data.token_endpoint_auth_method !== 'none') return error('invalid_client_metadata');
  const nonce = randomKey();
  return json({
    client_id:'recall.' + nonce + '.' + await sign(env,'client',nonce),client_id_issued_at:seconds(),
    redirect_uris:[callback],response_types:['code'],grant_types:['authorization_code','refresh_token'],
    token_endpoint_auth_method:'none',scope:scopes.join(' ')
  },201);
}
function consentForm(nonce,write,offline,cspNonce,host) {
  const domain = host.replaceAll('&','&amp;').replaceAll('<','&lt;').replaceAll('>','&gt;');
  const form = html(`<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<link rel="icon" type="image/svg+xml" href="/icon.svg" referrerpolicy="no-referrer"><title>授权 ChatGPT · 拾忆</title>
<style>
*{box-sizing:border-box}
body{color-scheme:dark;background:radial-gradient(ellipse at top,#173932,transparent 62%),#0c1216;color:#edf5f3;
font:15px/1.7 system-ui,"Microsoft YaHei",sans-serif;margin:0;min-height:100dvh;padding:24px 14px;display:grid;place-items:center}
main{width:min(100%,464px);min-width:0;background:#121c21;border:1px solid #31484a;border-radius:22px;
padding:clamp(20px,5vw,34px);box-shadow:0 24px 80px #0005}
header,.scopes{display:flex;align-items:center;gap:9px;flex-wrap:wrap}
header{font-weight:650;font-size:20px}small{font:600 12px system-ui;color:#99b6b3;letter-spacing:.14em}
h1{font-size:clamp(20px,5vw,25px);margin:20px 0 12px;line-height:1.4}
span{color:#a2f0d7;background:#1b3834;padding:3px 11px;font-size:13px;border-radius:16px}
p{color:#b6c9cc;margin:12px 0 18px;font-size:14px}
section{background:#0d181c;padding:12px 15px;border-left:3px solid #ebc68a;color:#efd3a7;font-size:13px;border-radius:5px 12px 12px 5px;margin-bottom:20px}
bdi{display:block;color:#f1fbfa;font:600 16px/1.6 Consolas,monospace;margin-bottom:4px;overflow-wrap:anywhere}
input,button{width:100%;min-height:46px;padding:11px 14px;border-radius:11px;font:inherit}
input{background:#0d161b;border:1px solid #536b70;color:inherit;margin:7px 0 16px}
button{background:#83e6c8;color:#082820;border:0;cursor:pointer;font-weight:650}
button[name=cancel]{margin-top:9px;background:#19272d;color:#d1e3e0;border:1px solid #364a4f}
button:hover{filter:brightness(1.1)}:focus-visible{outline:2px solid #83e6c8;outline-offset:3px}
</style></head><body><main>
<header><svg viewBox="0 0 40 40" width="32" height="32" aria-hidden="true">
<path fill="#83e6c8" d="M4 9a5 5 0 0 1 5-5h15v7H11v18h13v7H9a5 5 0 0 1-5-5Z"/>
<path d="M15 15h16a5 5 0 0 1 5 5v11a5 5 0 0 1-5 5h-3V22H15Z" fill="#4eab94"/>
<path fill="#ebc68a" d="M32 1q0 6 6 6-6 0-6 6 0-6-6-6 6 0 6-6Z"/></svg>拾忆 <small>RECALL</small></header>
<h1>允许 ChatGPT 访问拾忆？</h1>
<div class="scopes"><span>读取记忆</span>${write ? '<span>写入记忆</span>' : ''}<span>${offline ? '后台续期' : '有效期 1 小时'}</span></div>
<p>可读取核心画像、检索记忆和查看归档${write ? '，以及修改画像、新增、编辑和归档记忆' : ''}。${offline ? '每次续期的有效期为 30 天。' : ''}调用工具时，相关内容将传给 ChatGPT。</p>
<section><bdi>${domain}</bdi>请核对地址栏和上方域名。仅在你本人发起连接、且域名属于你的记忆库时继续。</section>
<form method="post"><input type="hidden" name="nonce" value="${nonce}"><label>本库访问密钥<input type="password" name="key" required autocomplete="off" maxlength="512"></label>
<button type="submit">确认授权</button></form>
<form method="post"><input type="hidden" name="nonce" value="${nonce}"><button name="cancel" value="1">取消授权</button></form>
</main></body></html>`,cspNonce);

  form.headers.set('Set-Cookie','__Host-recall=' + nonce + '; Secure; HttpOnly; SameSite=Strict; Path=/; Max-Age=300');
  return form;
}
async function authorize(request,url,env,cspNonce) {
  const q = url.searchParams;
  if (!resourceAllowed(url)) return error('invalid_target');
  const client = q.get('client_id');
  const challenge = q.get('code_challenge');
  if (!(await clientValid(env,client)) || q.get('redirect_uri') !== callback
    || q.get('response_type') !== 'code'
    || q.get('code_challenge_method') !== 'S256' || !challengePattern.test(challenge)
    || !q.get('state') || q.get('state').length > 2048) return error();
  const requested = (q.get('scope') || 'memory.read').split(' ').filter(Boolean);
  if (!requested.includes('memory.read') || requested.some(s => !scopes.includes(s))) return error('invalid_scope');
  const nonce = randomKey();
  if (request.method === 'GET') return consentForm(nonce,requested.includes('memory.write'),requested.includes('offline_access'),cspNonce,url.host);
  const body = new URLSearchParams(await readBody(request,4096));
  if (!resourceAllowed(url,body)) return error('invalid_target');
  const cookie = /(?:^|;\s*)__Host-recall=([A-Za-z0-9_-]{43})(?:;|$)/.exec(request.headers.get('cookie') || '');
  if (request.headers.get('origin') !== url.origin || !cookie || body.get('nonce') !== cookie[1]) return error('access_denied',403);
  const redirect = data => {
    const target = new URL(callback);
    target.search = new URLSearchParams({...data,state:q.get('state'),iss:url.origin}).toString();
    return new Response(null,{status:303,headers:{Location:target.href,'Set-Cookie':'__Host-recall=; Path=/; Max-Age=0; Secure; HttpOnly; SameSite=Strict'}});
  };
  if (body.get('cancel') === '1') return redirect({error:'access_denied'});
  if (!await equalSecret(body.get('key'),env.MEMORY_API_KEY)) return error('access_denied',401);
  const code = randomKey();
  await initialize(env.DB);
  await env.DB.batch([
    env.DB.prepare('DELETE FROM oauth_grants WHERE expires<=?').bind(seconds()),
    await grant(env,'code',code,client,challenge,requested.join(' '),120)
  ]);
  return redirect({code});
}
async function grant(env,kind,value,client,challenge,scope,ttl) {
  return env.DB.prepare('INSERT INTO oauth_grants(digest,kind,client,challenge,scope,expires) VALUES(?,?,?,?,?,?)')
    .bind(await sign(env,kind,value),kind,client,challenge,scope,seconds()+ttl);
}
async function token(request,url,env) {
  const b = new URLSearchParams(await readBody(request,16384));
  const client = b.get('client_id');
  if (!await clientValid(env,client)) return error('invalid_client',401);
  const refresh = b.get('grant_type') === 'refresh_token';
  if (!refresh && b.get('grant_type') !== 'authorization_code') return error('unsupported_grant_type');
  if (!resourceAllowed(url,b)) return error('invalid_target');
  const raw = b.get(refresh ? 'refresh_token' : 'code');
  const verifier = b.get('code_verifier');
  if (!challengePattern.test(raw) || (!refresh && (b.get('redirect_uri') !== callback
    || !/^[\w.~\-]{43,128}$/.test(verifier)))) return error('invalid_grant');
  const kind = refresh ? 'refresh' : 'code';
  await initialize(env.DB);
  // Mint and consume in one D1 transaction. A failed issue must leave the old grant usable.
  const accessToken = randomKey(), refreshToken = randomKey();
  const [source,accessHash,refreshHash,challenge] = await Promise.all([
    sign(env,kind,raw),sign(env,'access',accessToken),sign(env,'refresh',refreshToken),
    refresh ? '' : digest(verifier)
  ]);
  const now = seconds();
  const offline = " AND instr(' ' || scope || ' ', ' offline_access ') > 0";
  const valid = 'digest=? AND kind=? AND client=? AND challenge=? AND expires>?' + (refresh ? offline : '');
  const match = [source,kind,client,challenge,now];
  const issue = "INSERT INTO oauth_grants(digest,kind,client,challenge,scope,expires) "
    + "SELECT ?,?,client,'',scope,? FROM oauth_grants WHERE " + valid;
  const [, , consumed] = await env.DB.batch([
    env.DB.prepare(issue).bind(accessHash,'access',now+3600,...match),
    env.DB.prepare(issue + (refresh ? '' : offline)).bind(refreshHash,'refresh',now+2592000,...match),
    env.DB.prepare('DELETE FROM oauth_grants WHERE ' + valid + ' RETURNING scope').bind(...match),
    env.DB.prepare('DELETE FROM oauth_grants WHERE expires<=?').bind(now)
  ]);
  const row = consumed.results[0];
  if (!row) return error('invalid_grant');
  const response = {token_type:'Bearer',access_token:accessToken,expires_in:3600,scope:row.scope};
  if (row.scope.split(' ').includes('offline_access')) response.refresh_token = refreshToken;
  return json(response);
}
export async function accessScope(env,raw) {
  if (!challengePattern.test(raw)) return null;
  await initialize(env.DB);
  const row = await env.DB.prepare("SELECT scope FROM oauth_grants WHERE digest=? AND kind='access' AND expires>?")
    .bind(await sign(env,'access',raw),seconds()).first();
  return row?.scope || null;
}

export async function oauth(request,url,env,cspNonce) {
  const {origin,pathname} = url;
  if (request.method === 'GET') {
    if (['/.well-known/oauth-protected-resource','/.well-known/oauth-protected-resource/mcp'].includes(pathname)) {
      return json({resource:origin + '/mcp',authorization_servers:[origin],scopes_supported:scopes,
        bearer_methods_supported:['header'],resource_policy_uri:origin + '/privacy'});
    }
    if (pathname === '/.well-known/oauth-authorization-server') return json({
      issuer:origin,authorization_endpoint:origin + '/oauth/authorize',token_endpoint:origin + '/oauth/token',
      registration_endpoint:origin + '/oauth/register',response_types_supported:['code'],
      authorization_response_iss_parameter_supported:true,token_endpoint_auth_methods_supported:['none'],
      grant_types_supported:['authorization_code','refresh_token'],code_challenge_methods_supported:['S256'],scopes_supported:scopes
    });
  }
  if (pathname === '/oauth/authorize' && ['GET','POST'].includes(request.method)) return authorize(request,url,env,cspNonce);
  if (request.method === 'POST' && pathname === '/oauth/register') return register(request,env);
  if (request.method === 'POST' && pathname === '/oauth/token') return token(request,url,env);
  return error('not_found',404);
}
