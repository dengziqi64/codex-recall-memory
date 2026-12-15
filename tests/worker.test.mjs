import {test} from 'node:test';
import assert from 'node:assert/strict';
import {registerHooks} from 'node:module';
import {runInNewContext} from 'node:vm';
import {DatabaseSync} from 'node:sqlite';
import {readFileSync} from 'node:fs';
import {randomBytes,createHash} from 'node:crypto';

// Load exactly the modules consumed by Wrangler. Only D1's binding is adapted.
registerHooks({
  load(url,context,next) {
    if (/\.(json|html|sql|webmanifest|svg)$/.test(url)) {
      const raw = readFileSync(new URL(url),'utf8');
      return {shortCircuit:true,format:'module',source:'export default ' + (url.endsWith('.json') ? raw : JSON.stringify(raw))};
    }
    if (/\.png$/i.test(url)) {
      const b64 = readFileSync(new URL(url)).toString('base64');
      // Exercise both BufferSource forms without sharing an underlying Buffer pool.
      const suffix = url.endsWith('512.png') ? '.buffer' : '';
      return {shortCircuit:true,format:'module',source:`export default Uint8Array.from(atob(${JSON.stringify(b64)}), c => c.charCodeAt(0))${suffix};`};
    }
    return next(url,context);
  }
});
const worker = (await import('../worker.js')).default;
const seed = JSON.parse(readFileSync(new URL('../pack/seed.json',import.meta.url),'utf8'));
const base = 'https://recall.invalid';
const master = randomBytes(32).toString('hex');

class Binding {
  constructor(){ this.db = new DatabaseSync(':memory:'); }
  prepare(sql) {
    const binding = this;
    const db = this.db;
    return {
      sql,params:[],
      bind(...params){this.params=params; return this;},
      run() {
        assert.ok(this.params.length <= 100);
        return {success:true,results:db.prepare(sql).all(...this.params)};
      },
      async first(){
        const row = this.run().results[0] ?? null;
        if (binding.onRead && sql.startsWith('SELECT ') && sql.endsWith(' FROM memories WHERE id=?')) await binding.onRead();
        return row;
      },
      async all(){return this.run();}
    };
  }
  async batch(stmts) {
    this.db.exec('BEGIN');
    try {
      const results = stmts.map(s => s.run());
      this.db.exec('COMMIT');
      return results;
    } catch (err) {
      this.db.exec('ROLLBACK');
      throw err;
    }
  }
}
function service(extra={}) {
  const env = {DB:new Binding(),MEMORY_API_KEY:master,...extra};
  async function call(path,method='GET',body,auth=master,headers={}) {
    const h = new Headers(headers);
    if (auth) h.set('Authorization','Bearer ' + auth);
    if (body instanceof Uint8Array) {
      h.set('Content-Type','application/octet-stream');
    } else if (body !== undefined && typeof body !== 'string') {
      h.set('Content-Type','application/json');
      body = JSON.stringify(body);
    }
    const response = await worker.fetch(new Request(base+path,{method,headers:h,body}),env);
    const type = response.headers.get('Content-Type') || '';
    if (type.startsWith('image/png') || type.startsWith('application/octet-stream')) {
      const bytes = new Uint8Array(await response.arrayBuffer());
      return {status:response.status,headers:response.headers,data:bytes};
    }
    const raw = await response.text();
    return {status:response.status,headers:response.headers,
      data:raw && type.includes('json') ? JSON.parse(raw) : raw};
  }
  const ok = async (...params) => {
    const r = await call(...params);
    assert.equal(r.status,200,JSON.stringify(r.data).slice(0,200));
    return r.data;
  };
  const rpc = (method,params={},id=1,auth=master) => call('/mcp','POST',{jsonrpc:'2.0',id,method,params},auth);
  return {call,ok,rpc,env};
}
test('Immutable media parts, safe retries, scoped links, archive search and independent backups',async () => {
  const {call,ok} = service({MEDIA0:new Binding(),MEDIA1:new Binding()});
  const raw = randomBytes(768001);
  const hash = data => createHash('sha256').update(data).digest('hex');
  const file = hash(raw);
  const data = raw.subarray(0,768000);
  const path = '/api/media/0/' + file;
  const archiveTime = '2026-12-13T01:02:03.000Z';
  const owner = {id:'abc',content:'transcript',updated_at:archiveTime,deleted_at:archiveTime};
  await ok('/api/import','POST',{memories:[owner]});
  const addr = '/api/attachments/abc';
  const link = {sha256:file,name:'résumé-资料.png',shard:0,size:raw.length,parts:2};
  assert.equal((await call(path+'/0','PUT',data,null)).status,401);
  assert.equal((await call(path+'/0','GET',undefined,null)).status,401);
  assert.equal((await call(addr,'GET',undefined,null)).status,401);
  assert.equal((await call(path+'/0','PUT',raw)).status,413);
  assert.equal((await call(path+'/0','PUT','abc')).status,415);
  assert.equal((await call(path+'/0','GET')).status,404);
  assert.equal((await call('/api/media/4')).status,503);
  const expected = {sha256:hash(data),size:data.length};
  assert.deepEqual(await ok(path+'/0','PUT',data),expected);
  assert.deepEqual(await ok(path+'/0','PUT',data),expected);
  assert.equal((await call(path+'/0','PUT',raw.subarray(1))).status,409);
  assert.deepEqual(await ok(path),{items:[{part:0,...expected}]});
  assert.deepEqual(await ok('/api/media/1'),{items:[]});
  assert.equal((await call(addr,'POST',link)).status,409);
  const last = await ok(path+'/1','PUT',raw.subarray(data.length));
  assert.deepEqual(await ok('/api/media/0?limit=1&offset=1'),{items:[{file,part:1,...last}]});
  assert.equal((await call(addr,'POST',{...link,name:'../bad'})).status,400);
  assert.equal((await call(addr,'POST',{...link,size:raw.length+1})).status,409);
  assert.deepEqual(await ok(addr,'POST',link),{attachment:link});
  assert.deepEqual(await ok(addr,'POST',link),{attachment:link});
  assert.deepEqual(await ok(addr),{items:[link]});
  assert.deepEqual(await ok('/api/memories'),{items:[],total:0});
  const q = await ok('/api/memories?archived=1&q='+encodeURIComponent('资料'));
  assert.equal(q.total,1);
  assert.deepEqual(q.items[0].attachments,[link]);
  assert.equal((await ok('/api/export')).memories[0].attachments,undefined);
  assert.equal((await ok('/api/export')).attachment_links,undefined);
  assert.deepEqual((await ok('/api/export?include_attachments=1')).attachment_links,[{memory_id:'abc',...link}]);
  assert.deepEqual((await ok('/api/handoff')).items,[]);
  assert.equal(hash(Buffer.concat([await ok(path+'/0'),await ok(path+'/1')])),file);
});

test('Handoff reads every active row and the current profile in one batch, independent of filters',async () => {
  const {call,ok,env} = service();
  assert.equal((await call('/api/handoff','GET',undefined,null)).status,401);
  assert.equal((await call('/api/export?include_attachments=1','GET',undefined,null)).status,401);
  const empty = await ok('/api/handoff');
  assert.equal(empty.total,0);
  assert.deepEqual(empty.items,[]);
  const updated_at = '2026-12-13T12:00:00.000Z';
  const raw = '---\nname: recall-account-handoff\ndescription: Synthetic\n---\n\n## Test\n  - Text\n' + '例'.repeat(2400);
  const memories = Array.from({length:1031},(_,i)=>({
    id:'entry-'+i,key:i?'field-'+i:'recall-account-handoff-v1',content:i?'text-'+i:raw,updated_at,
    pinned:i===0,deleted_at:i<1029 ? null:updated_at
  }));
  await ok('/api/import','POST',{profile:{content:'profile alpha',updated_at},memories});
  const previous = await ok('/api/export');
  const callBatch = env.DB.batch.bind(env.DB);
  let batches = 0;
  env.DB.batch = async statements => {
    batches++;
    assert.equal(statements.length,3);
    assert.ok(statements.every(s=>/^SELECT /i.test(s.sql)));
    return callBatch(statements);
  };
  const data = await ok('/api/handoff?limit=1&offset=900&q=absent&archived=1');
  env.DB.batch = callBatch;
  assert.equal(batches,1);
  assert.deepEqual(data.profile,previous.profile);
  assert.equal(data.total,1029);
  assert.equal(new Set(data.items.map(r=>r.id)).size,data.total);
  assert.equal(data.items[0].content,raw);
  assert.ok(data.items.every(item=>!item.deleted_at));
  const after = await ok('/api/export');
  assert.deepEqual({...after,exported_at:null},{...previous,exported_at:null});
});

test('Lookup authenticates, uses the dedupe index and returns only requested active and archived records',async () => {
  const {ok,call,env} = service();
  const path = '/api/lookup';
  assert.equal((await call(path,'POST',{keys:['k:old']},null)).status,401);
  assert.equal((await call(path)).status,404);
  const a = (await ok('/api/memories','POST',{key:'Ｏｌｄ',title:'keep',content:'before',tags:['tag'],pinned:true})).memory;
  const b = (await ok('/api/memories','POST',{content:'Ｆｏｏ\n\tBar'})).memory;
  const archived = (await ok('/api/memories/'+b.id,'DELETE')).memory;
  await ok('/api/memories','POST',{content:'unrelated'});
  const before = await ok('/api/export');
  const prepare = env.DB.prepare.bind(env.DB);
  const sql = [];
  env.DB.prepare = query => { sql.push(query); return prepare(query); };
  const result = await call(path,'POST',{keys:['k:old','k:old','c:foo bar','k:unrelated']});
  assert.equal(result.status,200);
  assert.equal(result.headers.get('cache-control'),'no-store');
  assert.deepEqual(result.data.items.sort((x,y)=>x.key.localeCompare(y.key)),[archived,a]);
  assert.equal(sql.length,1);
  const plan = env.DB.db.prepare('EXPLAIN QUERY PLAN '+sql[0]).all('[]');
  assert.ok(plan.some(row=>/SEARCH memories USING INDEX .*dedupe=/.test(row.detail)));
  assert.deepEqual(await ok(path,'POST',{keys:['c:missing']}),{items:[]});
  for (const keys of [null,{},[],[null],['x:test'],['c:'],['k:'+ 'a'.repeat(129)],['c:\u0000'],Array(101).fill('k:old')]) {
    assert.equal((await call(path,'POST',{keys})).status,400);
  }
  assert.equal((await call(path,'POST',{keys:['k:old'],extra:1})).status,400);
  assert.equal((await call(path,'POST',{keys:['c:'+'x'.repeat(524288)]})).status,413);
  const after = await ok('/api/export');
  assert.deepEqual({...after,exported_at:before.exported_at},before);
});

test('Import resolves IDs, keyed and unkeyed matches without a full table read',async () => {
  const {ok,call,env} = service();
  const keyed = (await ok('/api/memories','POST',{key:'old',title:'preserve',tags:['x'],pinned:true,content:'one'})).memory;
  const unkeyed = (await ok('/api/memories','POST',{content:'two'})).memory;
  const prepare = env.DB.prepare.bind(env.DB);
  env.DB.prepare = sql => {
    assert.doesNotMatch(sql,/SELECT .* FROM memories$/);
    return prepare(sql);
  };
  const updated_at = '2099-01-01T00:00:00.000Z';
  const incoming = [{id:keyed.id,content:'two',updated_at},{key:'another',content:'three'}];
  assert.deepEqual(await ok('/api/import','POST',{memories:incoming}),{imported:2,skipped:0});
  const updated = (await ok('/api/memories')).items.find(item => item.id === keyed.id);
  assert.deepEqual(updated,{...keyed,content:'two',updated_at});
  assert.deepEqual(await ok('/api/import','POST',{memories:[{content:'two'}]}),{imported:0,skipped:1});
  assert.equal((await call('/api/import','POST',{memories:[{id:unkeyed.id,key:'old',content:'other'}]})).status,409);
});

test('Response policies cover success, errors and HTTP development', async () => {
  const {env} = service();
  for (const protocol of ['http:', 'https:']) {
    for (const path of ['/', '/health', '/api/profile', '/unknown']) {
      const {headers} = await worker.fetch(new Request(protocol+'//recall.invalid'+path),env);
      assert.equal(headers.get('permissions-policy'),'camera=(), microphone=(), geolocation=(), payment=()');
      assert.equal(headers.get('strict-transport-security'),protocol==='https:' ? 'max-age=31536000; includeSubDomains' : null);
    }
  }
});
test('Public assets, PWA manifest/icons, dynamic OpenAPI, health, CSP, no secret in public responses',async () => {
  const {call,ok} = service();
  for (const path of ['/','/privacy','/health','/openapi.json','/manifest.webmanifest','/icon.svg','/icon-192.png','/icon-512.png']) {
    const r = await call(path,'GET',undefined,null);
    assert.equal(r.status,200,path);
    if (!(r.data instanceof Uint8Array)) assert.ok(!JSON.stringify(r.data).includes(master));
    assert.equal(r.headers.get('Cache-Control'),'no-store');
  }
  const page = await call('/');
  const nonce = /<script nonce="([^"]+)">/.exec(page.data)[1];
  const csp = page.headers.get('content-security-policy');
  assert.ok(csp.includes(nonce));
  assert.notEqual((await call('/')).headers.get('content-security-policy'),csp);
  for (const response of [page,await call('/privacy')]) checkStyle(response);
  assert.ok(csp.includes("manifest-src 'self'"));
  assert.ok(csp.includes("img-src 'self' data:"));
  assert.match(page.data,/href="\/manifest\.webmanifest"/);
  const manifest = await ok('/manifest.webmanifest');
  assert.equal(manifest.display,'standalone');
  assert.ok(manifest.icons.some(icon => icon.src === '/icon-192.png'));
  const svg = await call('/icon.svg','GET',undefined,null);
  assert.match(svg.headers.get('content-type'),/^image\/svg\+xml/);
  assert.match(svg.data,/<svg[\s>]/);
  for (const pngPath of ['/icon-192.png','/icon-512.png']) {
    const png = await call(pngPath,'GET',undefined,null);
    assert.equal(png.headers.get('content-type'),'image/png');
    assert.deepEqual(Buffer.from(png.data),readFileSync(new URL('../web'+pngPath,import.meta.url)));
  }
  assert.match(await ok('/privacy'),/隐私政策/);
  const api = await ok('/openapi.json');
  assert.equal(api.openapi,'3.1.0');
  assert.equal(api.servers[0].url,base);
  assert.equal(api.paths['/api/memories'].post['x-openai-isConsequential'],true);
  assert.equal(api.paths['/api/bootstrap'].get.operationId,'bootstrap');
  assert.equal(api.paths['/api/profile/revisions'].get.operationId,'listProfileRevisions');
});
function checkStyle(page) {
  const csp = page.headers.get('content-security-policy');
  const nonce = csp.match(/style-src 'nonce-([^']+)'/)[1];
  assert.ok(page.data.includes('<style nonce="'+nonce+'">'));
  assert.doesNotMatch(page.data,/\sstyle="/);
  assert.doesNotMatch(csp,/unsafe-inline|unsafe-eval/);
}
test('Fail closed, both header formats, Origin gate and CORS preflight',async () => {
  for (const key of [undefined,'','short']) {
    const {call} = service({MEMORY_API_KEY:key});
    for (const path of ['/mcp','/api/bootstrap','/api/export']) assert.equal((await call(path)).status,503);
  }
  const {call,env} = service();
  for (const auth of [null,'wrong',master+'x']) assert.equal((await call('/api/profile','GET',undefined,auth)).status,401);
  assert.equal(env.DB.db.prepare('SELECT count(*) n FROM sqlite_master').get().n,0);
  assert.equal((await call('/api/profile','GET',undefined,null,{'X-API-Key':master})).status,200);
  const r = await call('/mcp','OPTIONS',undefined,null,{Origin:'null'});
  assert.equal(r.status,204);
  assert.equal(r.headers.get('access-control-allow-origin'),'null');
  const localFile = {Origin:'file://'};
  assert.equal((await call('/health','GET',undefined,null,localFile)).headers.get('access-control-allow-origin'),'file://');
  assert.equal((await call('/api/profile','GET',undefined,null,localFile)).status,401);
  assert.equal((await call('/api/profile','GET',undefined,master,{Origin:'file://remote'})).status,403);
  assert.equal((await service({ALLOWED_ORIGINS:''}).call('/health','GET',undefined,null,localFile)).status,403);
  assert.equal((await call('/mcp','POST',{},master,{Origin:'https://untrusted.invalid'})).status,403);
  assert.equal((await service({DB:null}).call('/api/profile')).status,503);
});
test('First request schema, repeated schema, complete Chinese profile, profile revisions and validation',async () => {
  const {ok,call,env} = service();
  assert.deepEqual(await ok('/api/profile'),{profile:{content:'',updated_at:null}});
  assert.deepEqual(await ok('/api/profile/revisions'),{items:[]});
  const content = '兽'.repeat(24000);
  const firstProfile = (await ok('/api/profile','PUT',{content})).profile;
  assert.deepEqual(await ok('/api/profile/revisions'),{items:[]});
  assert.equal((await call('/api/profile','PUT',{content:'旧版本冲突',expected_updated_at:'2020-01-01T00:00:00.000Z'})).status,409);
  const secondProfile = (await ok('/api/profile','PUT',{content:'第二版画像',expected_updated_at:firstProfile.updated_at})).profile;
  await ok('/api/profile','PUT',{content:'第三版画像',expected_updated_at:secondProfile.updated_at});
  const revs = (await ok('/api/profile/revisions')).items;
  assert.equal(revs.length,2);
  assert.equal(revs[0].content,'第二版画像');
  assert.equal(revs[1].content,content);
  const fresh = new Binding();
  fresh.db = env.DB.db;
  assert.equal((await service({DB:fresh}).ok('/api/profile')).profile.content,'第三版画像');
  assert.equal((await call('/api/profile','PUT',{content:content+'字'})).status,400);
  assert.equal((await call('/api/memories','POST',{content:'x'.repeat(164000)})).status,413);
  for (const bad of [null,[],{content:' '},{content:'a',pinned:1},{content:'z',tags:[1]}])
    assert.equal((await call('/api/memories','POST',bad)).status,400);
});
test('Seed, 1/2/3+ Chinese, literal punctuation, English case, FTS-independent search, bootstrap', async () => {
  const {ok} = service();
  const n = seed.memories.length;
  assert.deepEqual(await ok('/api/import','POST',seed),{imported:n,skipped:0});
  assert.deepEqual(await ok('/api/import','POST',seed),{imported:0,skipped:n});
  for (const q of ['学','学习','英语','复盘','计算机','计算机基础','python','NODE.JS','ｐＹｔｈｏｎ','Android','%']) {
    const result = await ok('/api/memories?q='+encodeURIComponent(q));
    assert.ok(result.total>0 && result.total<n,q);
  }
  assert.equal((await ok('/api/memories?q='+encodeURIComponent("nonexistent' OR 1=1 --"))).total,0);
  assert.equal((await ok('/api/memories?limit=1&offset=1')).items.length,1);
  const result = await ok('/api/bootstrap?topic=我今天想复习英语');
  assert.equal(result.profile.content,seed.profile.content);
  assert.ok(result.pinned.length && result.pinned.every(m=>m.pinned));
  assert.ok(result.related.some(m=>m.key==='study-goal'));
  assert.equal(result.recent.length,Math.min(8,n));
});
test('Bootstrap bounds long previews, search and export preserve the original', async () => {
  const {ok} = service();
  const content = '长'.repeat(12000);
  await ok('/api/memories','POST',{content,pinned:true});
  const data = await ok('/api/bootstrap?topic=长');
  for (const group of ['pinned','recent','related']) assert.match(data[group][0].content,/节选/);
  assert.equal((await ok('/api/memories?q=长')).items[0].content,content);
  assert.equal((await ok('/api/export')).memories[0].content,content);
});
test('Smart upsert, concurrent conflict, history, archive, restore and idempotence', async () => {
  const {ok,call,env} = service();
  const save = async data => (await ok('/api/memories','POST',data)).memory;
  const a = await save({content:'Alpha   Beta'});
  assert.equal((await save({content:'ＡLPHA beta'})).id,a.id);
  const b = await save({key:'Plan',title:'计划',content:'Old',pinned:true});
  const c = await save({key:'plan',content:'Current'});
  assert.equal(c.id,b.id);
  assert.equal(c.title,'计划');
  assert.equal(c.pinned,true);
  assert.equal((await call('/api/memories','POST',{id:a.id,key:'plan',content:'Conflict'})).status,409);
  const path = '/api/memories/'+b.id;
  assert.ok((await ok(path,'DELETE')).memory.deleted_at);
  await ok(path,'DELETE');
  assert.equal((await ok('/api/memories?archived=true')).total,1);
  assert.equal((await ok('/api/bootstrap?topic=Current')).related.length,0);
  assert.deepEqual((await ok(path+'/revisions')).items.map(m=>m.content),['Current','Old']);
  assert.equal((await save({id:c.id,content:'Restored'})).deleted_at,null);
  // Force the two reads to observe the same revision before either write.
  const barrier = Promise.withResolvers();
  let readers = 0;
  env.DB.onRead = () => {
    if (++readers === 2) barrier.resolve();
    return barrier.promise;
  };
  const concurrent = await Promise.all(['A','B'].map(content=>call('/api/memories','POST',{id:c.id,content})));
  env.DB.onRead = null;
  assert.equal(readers,2);
  assert.deepEqual(concurrent.map(r=>r.status).sort(),[200,409]);
  assert.equal((await ok(path+'/revisions')).items.length,4);
});
test('Export round trip, revisions, stale merge, conflict rollback, invalid input rollback', async () => {
  const source = service(), destination = service();
  await source.ok('/api/import','POST',seed);
  const first = (await source.ok('/api/memories')).items[0];
  await source.ok('/api/profile','PUT',{content:'更新后的画像'});
  await source.ok('/api/memories','POST',{id:first.id,content:'Changed'});
  await source.ok('/api/memories/'+first.id,'DELETE');
  const data = await source.ok('/api/export');
  assert.equal(data.revisions.length,2);
  assert.equal(data.profile_revisions.length,1);
  assert.equal(data.profile_revisions[0].content,seed.profile.content);
  await destination.ok('/api/import','POST',data);
  await destination.ok('/api/import','POST',data);
  const copy = await destination.ok('/api/export');
  for (const key of ['profile','profile_revisions','memories','revisions']) assert.deepEqual(copy[key],data[key]);
  // Legacy backup without profile_revisions still imports cleanly.
  const legacy = service();
  const {profile_revisions:_, ...legacyBackup} = data;
  await legacy.ok('/api/import','POST',legacyBackup);
  assert.equal((await legacy.ok('/api/memories')).total,data.memories.filter(m=>!m.deleted_at).length);
  await destination.ok('/api/profile','PUT',{content:'New profile'});
  await destination.ok('/api/import','POST',data);
  await destination.ok('/api/import','POST',seed);
  assert.equal((await destination.ok('/api/profile')).profile.content,'New profile');
  assert.equal((await destination.call('/api/import','POST',{memories:[{content:'uncommitted'},{content:''}]})).status,400);
  assert.equal((await destination.call('/api/import','POST',{memories:[{...first,id:'other'}]})).status,409);
  assert.equal((await destination.ok('/api/memories?q=uncommitted')).total,0);
});
test('Stateless streamable HTTP JSON-RPC, negotiation, notifications, errors, ping and all six tools', async () => {
  const {rpc,call,ok} = service();
  assert.equal((await rpc('initialize')).data.result.serverInfo.version,(await ok('/openapi.json')).info.version);
  assert.equal((await call('/mcp')).status,405);
  assert.equal((await call('/mcp','POST',{},master,{'MCP-Protocol-Version':'unknown'})).status,400);
  assert.equal((await call('/mcp','POST','{',master,{'content-type':'application/json'})).data.error.code,-32700);
  assert.equal((await rpc('initialize',{protocolVersion:'2025-06-18'})).data.result.protocolVersion,'2025-06-18');
  assert.equal((await rpc('initialize',{protocolVersion:'unknown'})).data.result.protocolVersion,'2025-11-25');
  assert.equal((await call('/mcp','POST',{jsonrpc:'2.0',method:'notifications/initialized'})).status,202);
  assert.deepEqual((await rpc('ping',{},'abc')).data,{jsonrpc:'2.0',id:'abc',result:{}});
  assert.equal((await rpc('tools/list')).data.result.tools.length,6);
  assert.equal((await rpc('invalid')).data.error.code,-32601);
  assert.equal((await rpc('tools/call',{name:'exportMemories'})).data.error.code,-32602);
  const tool = async (name,args={}) => {
    const result = (await rpc('tools/call',{name,arguments:args})).data.result;
    assert.deepEqual(JSON.parse(result.content[0].text),result.structuredContent);
    return result.structuredContent;
  };
  await tool('updateProfile',{content:'中文'});
  assert.equal((await tool('getProfile')).profile.content,'中文');
  const {memory} = await tool('saveMemory',{content:'英语 exam'});
  assert.equal((await tool('bootstrap',{topic:'英语'})).related.length,1);
  assert.equal((await tool('searchMemories',{q:'EXAM'})).total,1);
  await tool('deleteMemory',{id:memory.id});
  assert.equal((await tool('searchMemories',{archived:true})).total,1);
  assert.equal((await rpc('tools/call',{name:'searchMemories',arguments:{archived:'true'}})).data.error.code,-32602);
  assert.ok((await rpc('tools/call',{name:'saveMemory',arguments:{}})).data.result.isError);
});
test('Opt-in OAuth: discovery, DCR, consent, PKCE, narrow scope, rotation, replay and revocation', async () => {
  const {call,ok,rpc,env} = service({OAUTH_ORIGIN:base});
  const challenge = await call('/mcp','POST',{},null);
  assert.match(challenge.headers.get('www-authenticate'),/resource_metadata/);
  assert.equal((await ok('/.well-known/oauth-protected-resource/mcp')).resource,base+'/mcp');
  assert.equal((await ok('/.well-known/oauth-authorization-server')).issuer,base);
  const redirect_uri = 'https://chatgpt.com/connector_platform_oauth_redirect';
  assert.equal((await call('/oauth/register','POST',{redirect_uris:['https://untrusted.invalid']},null)).status,400);
  const client_id = (await call('/oauth/register','POST',{redirect_uris:[redirect_uri]},null)).data.client_id;
  const verifier = randomBytes(32).toString('base64url');
  const resource = base + '/mcp';
  const form = (path,params,headers={}) => call(path,'POST',String(new URLSearchParams(params)),null,
    {'Content-Type':'application/x-www-form-urlencoded',...headers});
  async function verifyRollback(params) {
    const db = env.DB.db;
    const grants = () => db.prepare('SELECT * FROM oauth_grants ORDER BY digest').all();
    const before = grants();
    db.exec("CREATE TRIGGER fail_refresh BEFORE INSERT ON oauth_grants WHEN NEW.kind='refresh' BEGIN SELECT RAISE(ABORT,'write failed'); END;");
    try {
      assert.equal((await form('/oauth/token',params)).status,500);
      assert.deepEqual(grants(),before);
    } finally { db.exec('DROP TRIGGER fail_refresh'); }
  }
  async function issue(scope, resourceParam) {
    const query = {client_id,redirect_uri,response_type:'code',
      state:'s1',scope,code_challenge_method:'S256',code_challenge:createHash('sha256').update(verifier).digest('base64url')};
    if (resourceParam !== undefined) query.resource = resourceParam;
    const path = '/oauth/authorize?' + new URLSearchParams(query);
    const page = await call(path,'GET',undefined,null);
    assert.equal(page.status,200);
    checkStyle(page);
    assert.ok(page.data.includes('<link rel="icon" type="image/svg+xml" href="/icon.svg" referrerpolicy="no-referrer">'));
    assert.ok(page.data.includes('<bdi>'+new URL(base).host+'</bdi>'));
    assert.equal(page.data.match(/<style\b/g)?.length,1);
    assert.doesNotMatch(page.data,/<script\b|\son\w+=|\sstyle=/i);
    assert.equal(page.data.includes('写入记忆'),scope.includes('memory.write'));
    assert.equal(page.data.includes('后台续期'),scope.includes('offline_access'));
    const cookie = page.headers.get('set-cookie').split(';')[0];
    const nonce = cookie.split('=')[1];
    assert.ok(page.data.includes(nonce));
    const denied = await form(path,{nonce,cancel:1},{Origin:base,Cookie:cookie});
    const cancelled = new URL(denied.headers.get('location'));
    assert.equal(cancelled.searchParams.get('error'),'access_denied');
    assert.equal(cancelled.searchParams.get('iss'),base);
    assert.ok(!cancelled.searchParams.has('code'));
    assert.equal((await form(path,{nonce,key:master})).status,403);
    const extra = {nonce,key:master,resource:resourceParam === undefined ? base : resource};
    assert.equal((await form(path,extra,{Origin:base,Cookie:cookie})).status,400);
    const consent = await form(path,{nonce,key:master},{Origin:base,Cookie:cookie});
    assert.equal(consent.status,303);
    const target = new URL(consent.headers.get('location'));
    assert.equal(target.origin+target.pathname,redirect_uri);
    assert.equal(target.searchParams.get('iss'),base);
    assert.equal(target.searchParams.get('state'),'s1');
    const params = {client_id,redirect_uri,code:target.searchParams.get('code'),grant_type:'authorization_code',code_verifier:verifier};
    if (resourceParam !== undefined) params.resource = resourceParam;
    assert.equal((await form('/oauth/token',{...params,code_verifier:'x'.repeat(43)})).status,400);
    for (const invalid of ['',resource+'?x',resource+'#x',base+'/MCP',resource+' ',base,'https://other.invalid/mcp']) {
      assert.equal((await form('/oauth/token',{...params,resource:invalid})).data.error,'invalid_target');
    }
    const repeated = new URLSearchParams({...params,resource});
    repeated.append('resource',resource);
    assert.equal((await form('/oauth/token',repeated)).data.error,'invalid_target');
    assert.equal((await form('/oauth/token?resource='+encodeURIComponent(resource),{...params,resource})).data.error,'invalid_target');
    if (scope.includes('offline_access')) await verifyRollback(params);
    const tokens = await form('/oauth/token',params);
    assert.equal(tokens.status,200);
    assert.equal((await form('/oauth/token',params)).status,400);
    return tokens.data;
  }
  // Reject invalid audience and duplicate resource parameters.
  assert.equal((await call('/oauth/authorize?' + new URLSearchParams({client_id,redirect_uri,resource:base+'/other',response_type:'code',
    state:'s1',scope:'memory.read',code_challenge_method:'S256',code_challenge:createHash('sha256').update(verifier).digest('base64url')}),'GET',undefined,null)).status,400);
  // Accept omitted resource and trailing-slash resource normalization.
  const omitted = await issue('memory.read', undefined);
  assert.equal((await rpc('ping',{},1,omitted.access_token)).status,200);
  const slashed = await issue('memory.read', resource + '/');
  assert.equal((await rpc('ping',{},1,slashed.access_token)).status,200);
  const read = await issue('memory.read',resource);
  assert.equal((await rpc('tools/list',{},1,read.access_token)).data.result.tools.length,3);
  assert.equal((await rpc('tools/call',{name:'saveMemory',arguments:{content:'No'}},2,read.access_token)).data.error.code,-32602);
  assert.equal((await call('/api/export','GET',undefined,read.access_token)).status,401);
  const access = await issue('memory.read memory.write offline_access',resource);
  const refresh = {client_id,grant_type:'refresh_token',refresh_token:access.refresh_token,resource};
  await verifyRollback(refresh);
  assert.equal((await form('/oauth/token',{...refresh,resource:base})).status,400);
  const {resource:ignored, ...noAudience} = refresh;
  const race = await Promise.all([form('/oauth/token',noAudience),form('/oauth/token',{...refresh,resource:resource+'/'})]);
  assert.deepEqual(race.map(r=>r.status).sort(),[200,400]);
  const next = race.find(r=>r.status===200).data;
  assert.ok(next.access_token && next.refresh_token !== access.refresh_token);
  assert.equal((await form('/oauth/token',refresh)).status,400);
  assert.equal((await rpc('tools/list',{},1,next.access_token)).data.result.tools.length,6);
  assert.ok(!JSON.stringify(env.DB.db.prepare('SELECT * FROM oauth_grants').all()).includes(next.access_token));
  env.MEMORY_API_KEY = randomBytes(32).toString('hex');
  assert.equal((await rpc('ping',{},1,next.access_token)).status,401);
});

test('REST and MCP reject stale create, update, archive and restore requests', async () => {
  const {ok,call,rpc} = service();
  const save = body => ok('/api/memories','POST',body);
  const {memory:a} = await save({key:'plan',content:'original',expected_updated_at:null});
  const {memory:b} = await save({id:a.id,content:'newer',expected_updated_at:a.updated_at});
  for (const expected_updated_at of [a.updated_at,null]) {
    assert.equal((await call('/api/memories','POST',{key:'plan',content:'stale',expected_updated_at})).status,409);
  }
  const archive = m => call('/api/memories/'+m.id+'?expected_updated_at='+encodeURIComponent(m.updated_at),'DELETE');
  assert.equal((await archive(a)).status,409);
  const params = {name:'deleteMemory',arguments:{id:a.id,expected_updated_at:a.updated_at}};
  assert.equal((await rpc('tools/call',params)).data.result.isError,true);
  assert.equal((await ok('/api/memories')).items[0].content,b.content);
  const archived = (await archive(b)).data.memory;
  assert.ok(archived.deleted_at);
  assert.equal((await call('/api/memories','POST',{...b,expected_updated_at:b.updated_at})).status,409);
  assert.equal((await save({...b,expected_updated_at:archived.updated_at})).memory.deleted_at,null);
});

test('A conflicting branch in current or historical data rejects the whole backup',async () => {
  const {ok,call,env} = service();
  const {profile} = await ok('/api/profile','PUT',{content:'original'});
  const {memory:a} = await ok('/api/memories','POST',{key:'topic',content:'old',pinned:true});
  const {memory:b} = await ok('/api/memories','POST',{id:a.id,content:'new'});
  const snapshot = async () => {
    const {exported_at, ...data} = await ok('/api/export');
    return data;
  };
  const before = await snapshot();
  for (const bad of [
    {profile:{...profile,content:'other'}},
    {memories:[{...b,pinned:false}]},
    {memories:[{...a,content:'other'}]},
    {revisions:[{...a,tags:['other']}]},
    {revisions:[{...b,deleted_at:b.updated_at}]},
    {memories:[{...b,id:'fresh',key:'fresh'}],revisions:[{...b,id:'fresh',key:'fresh',title:'other'}]}
  ]) {
    const data = {...bad,memories:[{content:'uncommitted'},...bad.memories||[]]};
    assert.equal((await call('/api/import','POST',data)).status,409);
    assert.deepEqual(await snapshot(),before);
  }
  assert.deepEqual(await ok('/api/import','POST',{memories:[{id:b.id,updated_at:b.updated_at,content:b.content}]}),
    {imported:0,skipped:1});
  const end = '9999-12-31T23:59:59.999Z';
  for (const bad of [{memories:[{...b,updated_at:end}]},{profile:{content:'x',updated_at:end}}])
    assert.equal((await call('/api/import','POST',bad)).status,400);
  env.DB.db.prepare('UPDATE memories SET created_at=?,updated_at=? WHERE id=?').run(end,end,b.id);
  const safe = (await ok('/api/memories/'+b.id,'DELETE')).memory;
  assert.ok(safe.created_at <= safe.updated_at && safe.updated_at < end);
  await service().ok('/api/import','POST',await snapshot());
});

// Minimal DOM for running the actual inline scripts. Requests always go to this test's Worker.
function pageScript(file,server) {
  const html = readFileSync(new URL('../'+file,import.meta.url),'utf8');
  const ids = Object.create(null), events = {}, requests = [], copied = [], downloads = [];
  class Element {
    constructor(tag) {
      this.tagName = tag.toUpperCase();
      this.children = [];
      this.parentNode = null;
      this.dataset = {};
      this.attrs = {};
      this.className = this._value = this.text = '';
      this.checked = this.disabled = this.open = false;
      this.files = [];
      this.classList = {
        contains: name => this.className.split(/\s+/).filter(Boolean).includes(name),
        toggle: (name, force) => {
          const list = new Set(this.className.split(/\s+/).filter(Boolean));
          const add = force === undefined ? !list.has(name) : !!force;
          if (add) list.add(name); else list.delete(name);
          this.className = [...list].join(' ');
          return add;
        }
      };
    }
    set id(id) { ids[id] = this; }
    set value(v) {
      this._value = String(v);
      if (this.tagName === 'INPUT' && this._value === '') this.files = [];
    }
    get value() { return this._value; }
    set textContent(value) { this.text = String(value); this.children = []; }
    get textContent() { return this.text+this.children.map(e=>e.textContent??e).join(''); }
    get childElementCount() { return this.children.filter(e=>e instanceof Element).length; }
    append(...args) {
      for (const arg of args) {
        if (arg instanceof Element) {
          if (arg.parentNode) arg.parentNode.children = arg.parentNode.children.filter(c=>c!==arg);
          arg.parentNode = this;
        }
        this.children.push(arg);
      }
    }
    remove() {
      if (this.parentNode) {
        this.parentNode.children = this.parentNode.children.filter(c=>c!==this);
        this.parentNode = null;
      }
    }
    contains(el) { return el === this || this.children.some(c=>c instanceof Element && c.contains(el)); }
    replaceChildren(...args) { this.textContent=''; this.append(...args); }
    addEventListener(event,handler) { this['on'+event]=handler; }
    click() { if (!this.disabled) return this.onclick?.(); }
    showModal() { this.open=true; }
    close() { if (this.open) { this.open=false; this.onclose?.(); } }
    setAttribute(k,v) { this.attrs[k]=String(v); }
    getAttribute(k) { return this.attrs[k] ?? null; }
    removeAttribute(k) { delete this.attrs[k]; }
    focus() {} select() {} reset() {} scrollIntoView() {}
  }
  for (const [,tag,id] of html.matchAll(/<(\w+)[^<>]*?\sid="([^"]+)"/g)) ids[id]=new Element(tag);
  for (const [,id,type] of html.matchAll(/<input\b[^<>]*?\sid="([^"]+)"[^<>]*?\stype="([^"]+)"/g)) if (ids[id]) ids[id].type = type;
  for (const [,type,id] of html.matchAll(/<input\b[^<>]*?\stype="([^"]+)"[^<>]*?\sid="([^"]+)"/g)) if (ids[id]) ids[id].type = type;
  const dataButtons = {};
  for (const [,key,val] of html.matchAll(/\bdata-(view|copy|open)="([^"]+)"/g)) {
    const button = new Element('button');
    button.dataset[key]=val;
    (dataButtons[key]??={})[val]=button;
  }
  const body = new Element('body');
  const document = {
    body,
    addEventListener(name, handler) { events[name] = handler; },
    documentElement:new Element('html'),createTextNode:text=>text,
    getElementById:id=>ids[id],createElement:tag=>new Element(tag),createElementNS:(_,tag)=>new Element(tag),
    execCommand:()=>false,querySelector:q=>q==='dialog[open]'
      ? Object.values(ids).find(e=>e.tagName==='DIALOG' && e.open) || null
      : dataButtons.copy[q.match(/"([^"]+)"/)[1]],
    querySelectorAll(q) {
      if (q.includes('data-state')) return Object.values(ids).filter(e=>e.dataset.state==='pass');
      const key = q.match(/^\[data-(\w+)\]$/)?.[1];
      return Object.values(dataButtons[key]||{});
    }
  };
  const MockURL = class extends URL {
    static createObjectURL(blob) { downloads.push(blob); return 'blob:mock-' + downloads.length; }
    static revokeObjectURL() {}
  };
  const window = {addEventListener:(name,cb)=>{events[name]=cb;},confirm:()=>true,scrollY:0,scrollTo(_,y){this.scrollY=y;}};
  const context = {
    document,window,location:new URL(base),navigator:{clipboard:{writeText:async text=>{copied.push(text);}}},
    confirm:window.confirm,crypto,Blob,TextEncoder,TextDecoder,URL:MockURL,URLSearchParams,AbortController,clearTimeout,
    setTimeout:(fn,ms)=>setTimeout(fn,ms).unref(),
    async fetch(path,options) {
      const url = new URL(path,base);
      assert.equal(url.origin,base);
      assert.equal(options.redirect,'error');
      assert.equal(options.credentials,'omit');
      requests.push({url,options});
      const request = new Request(url,options);
      request.headers.set('Origin',file.includes('console') ? base : 'null');
      return worker.fetch(request,server.env);
    }
  };
  if (ids.relayScope) ids.relayScope.value='recent';
  let script = html.match(/<script>([\s\S]*?)<\/script>/)[1];
  if (file === 'web/console.html') {
    script = script.replace(/\}\)\(\);\s*$/, `
      window.testMedia = (file, progress, signal) => fetchMediaBytes(file, progress, session, undefined, signal);
      window.stale = stale;
      window.pendingCount = () => pending.size;
    })();`);
  }
  runInNewContext(script,context,{filename:file});
  return {ids,events,context,requests,copied,downloads,...dataButtons};
}
async function until(predicate) {
  const deadline = Date.now()+8000;
  while (!predicate()) {
    if (Date.now()>deadline) assert.fail('Timed out waiting for '+String(predicate));
    await new Promise(resolve=>setTimeout(resolve,5));
  }
}
function elements(parent) {
  return [parent,...parent.children.filter(x=>typeof x==='object').flatMap(elements)];
}
const button = (parent,label) => elements(parent).find(e=>e.title===label);
const checkbox = card => elements(card).find(e=>e.type==='checkbox');
const select = (card,checked=true) => {
  const box = checkbox(card);
  assert.ok(!box.disabled);
  box.checked = checked;
  box.onchange();
};
async function openRelay(server) {
  const page = pageScript('web/console.html',server);
  const {ids,view} = page;
  ids.token.value=master;
  await ids.login.onsubmit({preventDefault(){}});
  assert.equal(ids.desk.hidden,false);
  view.relay.click();
  const wait = () => until(()=>!ids.parseCapture.disabled);
  await wait();
  assert.equal(ids.openingError.textContent,'');
  assert.ok(ids.openingPack.value);
  const preview = async input => {
    ids.captureInput.value=typeof input==='string' ? input : JSON.stringify(input);
    ids.captureInput.oninput();
    await ids.parseCapture.click();
    return ids.captureList.children;
  };
  return {...page,preview,wait};
}
const fence = (value,language='json') => '\x60\x60\x60'+language+'\r\n'+
  (typeof value==='string'?value:JSON.stringify(value))+'\r\n\x60\x60\x60';

test('Quick Capture prioritizes JSON fences, rejects backups anywhere, validates individual fields and clears stale previews',async () => {
  const {ids,preview,requests} = await openRelay(service());
  const blocks = ['notes',fence('hello','js'),fence('{'),fence({content:'fallback'},''),fence({ok:true}),
    fence({memories:[{content:'chosen'}]},'JSON'),fence({content:'next'})].join('\r\n');
  const [card] = await preview(blocks);
  assert.match(card.textContent,/chosen/);
  assert.match(ids.captureSummary.textContent,/3 个可用代码块/);
  assert.equal((await preview({content:'text '+fence({content:'inner'})})).length,1);
  assert.equal((await preview('plain\n'+fence([{content:'one'}],''))).length,1);
  assert.equal((await preview('~~~json\n[{"content":"one"}]\n~~~')).length,1);
  assert.equal((await preview('~~~json\n[{"content":"one"}]\n~~~~')).length,1);
  assert.equal((await preview('\x60\x60\x60json {"content":"one"}\x60\x60\x60')).length,1);
  const before = requests.length;
  for (const marker of [{exported_at:null},{profile_revisions:[]},{revisions:[]},{profile:{}}]) {
    const snapshot = {memories:[{content:'not an increment'}],...marker};
    for (const input of [snapshot,fence({content:'valid'})+'\n'+fence(snapshot),
      fence({content:'valid'})+'\n\x60\x60\x60json '+JSON.stringify(snapshot)+'\x60\x60\x60']) {
      assert.equal((await preview(input)).length,0);
      assert.match(ids.captureError.textContent,/侧栏「导入」/);
      assert.equal(ids.commitCapture.disabled,true);
    }
  }
  for (const input of ['bad',Array(501).fill({content:'many'})]) {
    await preview(input);
    assert.ok(ids.captureError.textContent);
  }
  await preview([]);
  assert.match(ids.captureSummary.textContent,/无需写入/);
  assert.equal(requests.length,before);
  await preview([null,{content:'one',pinned:'false'},{content:'two',tags:[42]},{content:'\u0000'},
    {content:'three',key:'ﬃ'.repeat(100)},{title:'no body'},{content:'\ud800'}]);
  assert.match(ids.captureSummary.textContent,/格式有误 7/);
  assert.equal(requests.length,before);
  assert.equal(ids.commitCapture.disabled,true);
  await preview({content:'valid'});
  ids.captureInput.value='';
  ids.captureInput.oninput();
  assert.equal(ids.captureList.children.length,0);
  assert.equal(ids.commitCapture.disabled,true);
});

test('Quick Capture only sends identities, requires manual preview without keys and batches by UTF-8 bytes',async () => {
  const server = service();
  const {ids,preview,requests,context} = await openRelay(server);
  const begin = requests.length;
  ids.captureInput.value = JSON.stringify([{content:'Private draft'},{key:'test',content:'keyed'}]);
  ids.captureInput.oninput();
  await until(()=>ids.captureSummary.textContent.includes('无 key'));
  assert.equal(requests.length,begin);
  assert.equal(ids.commitCapture.disabled,true);
  const keyed = Array.from({length:201},(_,i)=>({key:'Ｋ-'+i,content:'private draft #'+i}));
  const long = Array.from({length:6},(_,i)=>({content:'测'.repeat(11999)+i}));
  const expanded = {content:'\ufdfa'.repeat(12000)};
  await server.ok('/api/memories','POST',expanded);
  await preview([...keyed,...long,expanded]);
  assert.equal(ids.captureError.textContent,'');
  assert.match(ids.captureSummary.textContent,/新增 207 .*一致跳过 1/);
  const batches = requests.slice(begin);
  assert.equal(batches.length,5);
  for (const {url,options} of batches) {
    assert.equal(url.pathname,'/api/lookup');
    assert.equal(url.search,'');
    assert.equal(options.method,'POST');
    assert.doesNotMatch(options.body,/private draft/);
    const {keys} = JSON.parse(options.body);
    assert.ok(keys.length <= 100);
    const size = Buffer.byteLength(options.body,'utf8');
    assert.ok(size <= 160*1024 || keys.length === 1 && size <= 512*1024);
  }
  assert.equal(JSON.parse(batches[0].options.body).keys[0],'k:k-0');
  await server.ok('/api/memories','POST',{key:'\u00a8x',content:'spacing mark'});
  await preview([{key:'\u00a8x',content:'spacing mark'},{key:'\u0308x',content:'combining mark'}]);
  assert.match(ids.captureSummary.textContent,/新增 1 .*一致跳过 1/);
  context.fetch = async () => Response.json({items:[{id:'unexpected'}]});
  await preview({key:'draft',content:'retry'});
  assert.match(ids.captureError.textContent,/查重结果不完整/);
  assert.equal(ids.commitCapture.disabled,true);
});

test('Quick Capture prevents repeated writes by normalized key and body, preserving explicit selection',async () => {
  const server = service();
  const {ids,preview,wait,requests} = await openRelay(server);
  const cards = await preview([{key:' Plan ',content:'one'},{key:'ＰＬＡＮ',content:'two'},
    {key:'other',content:' Ａlpha\n\tBeta '},{content:'alpha  beta'},{content:'third'}]);
  assert.match(ids.captureSummary.textContent,/同批重复 4/);
  for (const card of cards.slice(0,4)) {
    assert.match(card.textContent,/同批重复/);
    assert.equal(checkbox(card).checked,false);
  }
  select(cards[0]); select(cards[1]); select(cards[2]); select(cards[3]);
  assert.equal(checkbox(cards[0]).checked,false);
  assert.equal(checkbox(cards[2]).checked,false);
  assert.match(ids.captureSelected.textContent,/3 \/ 5/);
  ids.commitCapture.click();
  ids.commitCapture.click();
  await wait();
  assert.match(ids.captureResult.textContent,/成功 3 条 · 跳过 2 条 · 失败 0 条/);
  assert.equal(requests.filter(r=>r.url.pathname==='/api/memories' && r.options.method==='POST').length,3);
  const lookups = requests.filter(r=>r.url.pathname==='/api/lookup');
  assert.equal(lookups.length,1);
  assert.deepEqual(JSON.parse(lookups[0].options.body).keys,['k:plan','k:other','c:alpha beta','c:third']);
  const backup = await server.ok('/api/export');
  assert.deepEqual(backup.memories.map(x=>x.content).sort(),['alpha  beta','third','two']);
  assert.equal(backup.revisions.length,0);
});

test('Editing a card refreshes live and archived matches, duplicate badges, original metadata and restore consent',async () => {
  const server = service();
  const save = async body => (await server.ok('/api/memories','POST',body)).memory;
  const a = await save({key:'active',content:'same'});
  const {ids,context,preview,wait} = await openRelay(server);
  await preview([{key:'new',content:'draft'},{key:'other',content:'another'}]);
  const card = () => ids.captureList.children[0];
  const edit = async (key,body) => {
    button(card(),'调整').click();
    assert.equal(ids.commitCapture.disabled,true);
    const draft = elements(card()).find(e=>e.className==='sheet draft');
    const controls = elements(draft).filter(e=>['INPUT','TEXTAREA'].includes(e.tagName));
    controls[1].value=key;
    controls[2].value=body;
    await button(draft,'应用修改').click();
    assert.equal(ids.captureError.textContent,'');
  };
  await edit('Other','short');
  assert.match(ids.captureSummary.textContent,/同批重复 2/);
  await edit('ACTIVE','same');
  assert.match(card().textContent,/内容一致/);
  assert.match(ids.captureSummary.textContent,/一致跳过 1/);
  assert.doesNotMatch(ids.captureSummary.textContent,/同批重复/);
  await edit('active','new body');
  assert.match(card().textContent,/更新已有记忆/);
  assert.match(card().textContent,/same/);
  const b = await save({key:'stored',title:'stored title',content:'archived body',tags:['x'],pinned:true});
  await server.ok('/api/memories/'+b.id,'DELETE');
  await edit('ＳＴＯＲＥＤ','restored body');
  assert.match(card().textContent,/命中已归档记录（写入将自动恢复并更新）/);
  assert.match(card().textContent,/archived body/);
  assert.doesNotMatch(card().textContent,/same/);
  assert.match(ids.captureSummary.textContent,/新增 1 · 更新 0 · 已归档 1/);
  assert.equal(checkbox(card()).checked,false);
  select(card());
  context.window.confirm=()=>false;
  ids.commitCapture.click();
  assert.equal((await server.ok('/api/memories?archived=1')).total,1);
  context.window.confirm=()=>true;
  ids.commitCapture.click();
  await wait();
  assert.match(ids.captureResult.textContent,/成功 1 条/);
  const {items} = await server.ok('/api/memories');
  assert.equal(items.find(x=>x.id===a.id).content,'same');
  const saved = items.find(x=>x.id===b.id);
  assert.equal(saved.content,'restored body');
  assert.equal(saved.pinned,true);
  assert.equal(saved.title,b.title);
  assert.deepEqual(saved.tags,b.tags);
  assert.equal(saved.deleted_at,null);
});

test('Quick Capture rejects a stale update and a concurrent insert, keeps successful cards and redacted drafts intact',async () => {
  const server = service();
  const save = body => server.ok('/api/memories','POST',body);
  await save({key:'old',content:'before'});
  const {ids,preview,wait,context,copied} = await openRelay(server);
  ids.openingPack.value='edited';
  ids.openingPack.oninput();
  context.window.confirm=()=>false;
  await ids.buildOpening.click();
  assert.equal(copied.length,0);
  await preview([{key:'old',content:'my update'},{key:'new',content:'my insert'},{content:'ok'}]);
  await save({key:'old',content:'updated elsewhere'});
  await save({key:'new',content:'created elsewhere'});
  ids.commitCapture.click();
  await wait();
  assert.match(ids.captureResult.textContent,/成功 1 条 · 跳过 0 条 · 失败 2 条/);
  assert.match(ids.captureList.textContent,/请重新预览/);
  assert.equal(ids.commitCapture.disabled,true);
  assert.equal(ids.openingPack.value,'edited');
  assert.deepEqual((await server.ok('/api/memories')).items.map(x=>x.content).sort(),['created elsewhere','ok','updated elsewhere']);
  await ids.copyOpeningEdited.click();
  assert.equal(copied[0],'edited');
});

test('Opening pack paginates beyond 1,000, filters normalized keys, omits archives and blocks inconsistent pages',async () => {
  const server = service();
  const memories = Array.from({length:1002},(_,i)=>({key:'code-'+i,content:'record #'+i+'!',pinned:i===1,
    updated_at:new Date(Date.UTC(2025,1,1,0,0,i)).toISOString()}));
  await server.ok('/api/import','POST',{profile:{content:'profile 🌱'},memories});
  const {memory} = await server.ok('/api/memories','POST',{key:'private',content:'archived secret',pinned:true});
  await server.ok('/api/memories/'+memory.id,'DELETE');
  const {ids,preview,context,copied} = await openRelay(server);
  assert.match(ids.openingStatus.textContent,/^11 条/);
  assert.match(ids.openingPack.value,/record #1!/);
  assert.match(ids.openingPack.value,/record #1001!/);
  assert.doesNotMatch(ids.openingPack.value,/archived secret|record #0!/);
  ids.relayScope.value='pinned';
  await ids.refreshOpening.click();
  assert.match(ids.openingStatus.textContent,/^1 条/);
  ids.relayScope.value='all';
  await ids.buildOpening.click();
  assert.match(ids.openingStatus.textContent,/^1002 条/);
  assert.equal(copied[0],ids.openingPack.value);
  assert.equal(ids.openingStatus.textContent,'1002 条记忆 · '+[...copied[0]].length+' 字');
  ids.relayFilter.value='ＣＯＤＥ-0';
  await ids.refreshOpening.click();
  assert.match(ids.openingStatus.textContent,/^1 条/);
  assert.match(ids.openingPack.value,/profile 🌱/);
  assert.match(ids.openingPack.value,/record #0!/);
  const [old,archived] = await preview([{content:'update',key:'code-0'},{content:'restore',key:'PRIVATE'}]);
  assert.match(old.textContent,/更新已有记忆/);
  assert.match(archived.textContent,/命中已归档记录/);
  const fetch = context.fetch;
  context.fetch = async (path,options) => {
    const r = await fetch(path,options);
    if (!path.includes('offset=100&')) return r;
    const page = await r.json();
    return Response.json({...page,total:page.total+1});
  };
  await ids.refreshOpening.click();
  assert.match(ids.openingError.textContent,/列表发生变化/);
});

test('Clipboard fallback, text-only untrusted titles, logout during copy and profile history race',async () => {
  const server = service();
  const profile = content => server.ok('/api/profile','PUT',{content});
  await profile('first');
  await profile('second');
  const {ids,preview,context,events,view,wait} = await openRelay(server);
  const title = '<img src=x onerror=alert(1)>';
  const [card] = await preview({title,content:'contents'});
  assert.ok(card.textContent.includes(title));
  assert.ok(!elements(card).some(el=>el.tagName==='IMG'));
  context.navigator.clipboard.writeText = async () => {throw Error('unavailable');};
  await ids.copyExtractPrompt.click();
  assert.equal(ids.manualDialog.open,true);
  assert.equal(ids.manualText.value,ids.extractPromptPreview.textContent);
  ids.closeManual.click();
  assert.equal(ids.manualText.value,'');
  view.profile.click();
  await wait();
  ids.profileHistoryBtn.click();
  await until(()=>button(ids.versions,'恢复此版本'));
  await profile('third');
  button(ids.versions,'恢复此版本').click();
  await wait();
  assert.match(ids.historyError.textContent,/其他设备/);
  assert.equal((await server.ok('/api/profile')).profile.content,'third');
  ids.closeHistory.click();
  ids.profileBody.value='draft';
  ids.profileBody.oninput();
  ids.profileForm.onsubmit({preventDefault(){}});
  await wait();
  assert.match(ids.profileError.textContent,/复制待保留的草稿/);
  assert.equal(ids.profileBody.value,'draft');
  assert.equal((await server.ok('/api/profile')).profile.content,'third');
  view.relay.click();
  const delayed = Promise.withResolvers();
  context.navigator.clipboard.writeText=()=>delayed.promise;
  const pending = ids.copyOpeningEdited.click();
  events.pagehide();
  delayed.reject(Error('clipboard unavailable'));
  await pending;
  assert.equal(ids.manualDialog.open,false);
  for (const el of [ids.token,ids.manualText,ids.openingPack,ids.captureInput]) assert.equal(el.value,'');
  assert.equal(ids.captureList.children.length,0);
  assert.equal(ids.desk.hidden,true);
});

test('Guide generates scoped configuration, refuses ambiguous destinations and wipes manual secrets on pagehide',async () => {
  const server=service();
  const {context,ids,copy,events,requests} = pageScript('开始使用.html',server);
  ids.generate.click();
  assert.match(ids.key.value,/^[a-f0-9]{64}$/);
  assert.equal(ids.key.value,ids.testKey.value);
  for (const value of ['http://recall.invalid','https://user@recall.invalid','https://recall.invalid?a',
    'http://127.1','http://2130706433','https://0x7f000001','https://a..b','https://a.b:0','https://a.b:65536',
    'https://bad-.example','https://a.b/path','https://a.b#x','https://a.b\\x']) {
    context.setEndpoint(value);
    assert.equal(ids.consoleLink.hidden,true,value);
    assert.equal(copy.schema.disabled,true,value);
    assert.equal(ids.run.disabled,true);
  }
  ids.localDomain.click();
  assert.equal(ids.mcpUrl.textContent,'http://127.0.0.1:8787/mcp');
  assert.equal(copy.oauth.disabled,true);
  context.setEndpoint('Recall.Invalid:443/');
  assert.deepEqual(JSON.parse(ids.schema.textContent),await server.ok('/openapi.json'));
  assert.equal(ids.consoleLink.href,base+'/');
  for (const id of ['schema','instructions','toml','syncUp','syncDown','pull','oauth','privacyUrl','mcpUrl','openapiUrl']) {
    assert.ok(ids[id].textContent.includes(base),id);
    assert.ok(!ids[id].textContent.includes(ids.key.value));
  }
  assert.match(ids.toml.textContent,/bearer_token_env_var = "MEMORY_API_KEY"/);
  assert.match(ids.syncUp.textContent,/sync-up --url/);
  assert.match(ids.syncDown.textContent,/sync-down --url/);
  ids.verify.checked=true;
  ids.testDomain.value='https://different.invalid';
  await context.runChecks();
  assert.match(ids.result.textContent,/目标地址已改变/);
  assert.equal(requests.length,0);
  assert.equal(ids.verify.checked,false);
  context.navigator.clipboard.writeText=async()=>{throw Error('no clipboard');};
  await copy.key.click();
  assert.equal(ids.fallback.open,true);
  assert.equal(ids.manual.value,ids.key.value);
  events.pagehide();
  for (const el of [ids.key,ids.testKey,ids.manual]) assert.equal(el.value,'');
  assert.equal(ids.fallback.open,false);
});

test('Guide uses only read operations and leaves all records and revisions untouched',async () => {
  const server = service();
  const {context,ids,requests} = pageScript('开始使用.html',server);
  const run = async key => {
    context.setEndpoint(base);
    context.setSecret(key);
    ids.verify.checked=true;
    ids.verify.onchange();
    assert.equal(ids.run.disabled,false);
    await ids.run.click();
    assert.equal(ids.verify.checked,false);
    assert.equal(ids.run.disabled,true);
  };
  await run('0'.repeat(32));
  assert.equal(ids.score.textContent,'1 / 6');
  assert.equal(ids.check1.textContent,'HTTP 401');
  assert.equal(requests.length,2);
  const snapshot = async () => {
    const {exported_at,...state} = await server.ok('/api/export?include_attachments=1');
    return state;
  };
  const empty = await snapshot();
  await run(master);
  assert.equal(ids.score.textContent,'6 / 6',ids.checks.textContent);
  assert.deepEqual(await snapshot(),empty);
  await server.ok('/api/import','POST',seed);
  const {memory} = await server.ok('/api/memories','POST',{content:'Archive fixture'});
  await server.ok('/api/memories/'+memory.id,'DELETE');
  const populated = await snapshot();
  await run(master);
  assert.equal(ids.score.textContent,'6 / 6');
  assert.deepEqual(await snapshot(),populated);
  for (const {url,options} of requests) {
    assert.ok(!url.href.includes(master));
    assert.equal(options.referrerPolicy,'no-referrer');
    if (url.pathname==='/health') assert.equal(options.headers.Authorization,undefined);
    if (url.pathname !== '/mcp') assert.equal(options.method,'GET');
    else {
      const body = JSON.parse(options.body);
      assert.ok(['initialize','notifications/initialized','tools/list','tools/call'].includes(body.method));
      if (body.method==='tools/call') assert.equal(body.params.name,'getProfile');
    }
  }
  const fetch=context.fetch;
  context.fetch=async (url,opts)=>{
    if (new URL(url).pathname==='/api/handoff') return Response.json({profile:{content:''},items:[],total:1});
    return fetch(url,opts);
  };
  await run(master);
  assert.equal(ids.score.textContent,'5 / 6');
  assert.match(ids.check4.textContent,/响应不符合预期/);
  assert.deepEqual(await snapshot(),populated);
});

test('A write between import validation and batch execution rolls back the entire merge',async () => {
  for (const race of ['profile','memory']) {
    const {ok,call,env} = service();
    const {memory} = await ok('/api/memories','POST',{key:'shared',content:'original'});
    await ok('/api/profile','PUT',{content:'original'});
    const updated_at = '2099-03-12T01:23:45.000Z';
    const backup = {profile:{content:'incoming',updated_at},
      memories:[{content:'uncommitted'},{...memory,content:'incoming',updated_at}]};
    const db = env.DB;
    const batch = db.batch.bind(db);
    let triggered=false;
    db.batch = async statements => {
      if (!triggered && statements.some(s=>s.sql.startsWith('UPDATE memories'))) {
        triggered=true;
        if (race==='profile') await ok('/api/profile','PUT',{content:'concurrent'});
        else await ok('/api/memories','POST',{id:memory.id,content:'concurrent'});
      }
      return batch(statements);
    };
    const result = await call('/api/import','POST',backup);
    assert.ok(triggered);
    assert.equal(result.status,409);
    assert.match(result.data.error.message,/整批未写入/);
    const snapshot = await ok('/api/export');
    assert.equal(snapshot.profile.content,race==='profile'?'concurrent':'original');
    assert.deepEqual(snapshot.memories.map(m=>m.content),[race==='memory'?'concurrent':'original']);
    assert.equal(snapshot.profile_revisions.length+snapshot.revisions.length,1);
  }
});

test('Body reader releases its lock on completion, size rejection and decoding failure',async () => {
  const {readBody} = await import('../lib/common.js');
  for (const [bytes,status] of [[[65],200],[[65,66],413],[[255],400]]) {
    const req = new Request(base,{method:'POST',body:new Uint8Array(bytes)});
    if (status===200) assert.equal(await readBody(req,1),'A');
    else await assert.rejects(readBody(req,1),e=>e.status===status);
    assert.equal(req.body.locked,false);
  }
});

test('Archived transcript copy matches exact group IDs even when no segment text mentions the ID',async () => {
  const server = service();
  const {call,ok} = server;
  const prefix = 'chatlog_0123456789abcdef';
  const stamp = '2026-12-13T06:00:00.000Z';
  const archive = (id,content) => ({id,content,updated_at:stamp,deleted_at:stamp});
  const route = '/api/memories?archived=1&transcript='+prefix;
  await ok('/api/import','POST',{memories:[
    archive(prefix+'_9999','first piece'),archive(prefix+'_9998','second piece'),
    archive(prefix+'_999x','bad suffix'),archive(prefix+'_99990','extra digit'),
    archive('chatlog_0123456789abcdee_9999','unrelated '+prefix),
    {id:prefix+'_9997',content:'active'}
  ]});
  assert.equal((await call(route,'GET',undefined,null)).status,401);
  assert.equal((await call('/api/memories?transcript='+prefix)).status,400);
  for (const bad of ['',prefix+'*',prefix+'_9999',prefix.toUpperCase()]) {
    assert.equal((await call('/api/memories?archived=1&transcript='+bad)).status,400);
  }
  assert.equal((await ok('/api/memories?archived=1&q='+prefix)).total,1);
  const found = await ok(route);
  assert.equal(found.total,2);
  assert.deepEqual(found.items.map(item=>item.content),['first piece','second piece']);
  assert.equal((await ok(route+'&limit=1&offset=1')).items[0].id,prefix+'_9998');
  assert.equal((await ok(route+'&q=second')).total,1);
  const {ids,view,copied,requests} = pageScript('web/console.html',server);
  ids.token.value=master;
  await ids.login.onsubmit({preventDefault(){}});
  view.archived.click();
  const first = () => ids.records.children.find(card=>card.textContent.includes('first piece'));
  await until(first);
  const copy = button(first(),'复制整段对话');
  await copy.click();
  assert.equal(requests.at(-1).url.searchParams.get('transcript'),prefix);
  assert.equal(requests.at(-1).url.searchParams.has('q'),false);
  assert.ok(copied[0].endsWith('first piece\nsecond piece'));
  assert.doesNotMatch(copied[0],/unrelated|active|bad suffix|extra digit/);
  await ok('/api/import','POST',{memories:[archive(prefix+'_9996','after gap')]});
  await copy.click();
  assert.match(ids.toast.textContent,/缺少部分对话/);
  assert.equal(copied.length,1);
});

test('Encrypted RCLORG01 original transcripts stay out of filename search and decrypt locally with independent passphrase',async () => {
  const server = service({MEDIA0:new Binding()});
  const {ok} = server;
  const hash = data => createHash('sha256').update(data).digest('hex');
  const archiveTime = '2026-12-13T06:00:00.000Z';
  const id = 'chatlog_0123456789abcdef_9999';
  await ok('/api/import','POST',{memories:[{
    id,key:id,title:'Codex · 完整原文测试',content:'脱敏摘要正文',tags:['聊天迁移20261213','Codex'],
    pinned:false,created_at:archiveTime,updated_at:archiveTime,deleted_at:archiveTime
  }]});
  const photo = randomBytes(64);
  const photoHash = hash(photo);
  await ok('/api/media/0/'+photoHash+'/0','PUT',photo);
  await ok('/api/attachments/'+id,'POST',{sha256:photoHash,shard:0,name:'screenshot.png',parts:1,size:photo.length});

  const plainText = '【我】\n普通段落与完整链接 https://help.openai.com/en/articles/999?tab=chat#section\n<script>alert(1)</script>';
  const passphrase = 'orig-passphrase-independent-987654';
  const iterations = 100000;
  const salt = randomBytes(16);
  const iv = randomBytes(12);
  const header = new Uint8Array(40);
  header.set(new TextEncoder().encode('RCLORG01'),0);
  new DataView(header.buffer).setUint32(8,iterations,false);
  header.set(salt,12);
  header.set(iv,28);
  const baseKey = await crypto.subtle.importKey('raw',new TextEncoder().encode(passphrase),'PBKDF2',false,['deriveKey']);
  const aesKey = await crypto.subtle.deriveKey({name:'PBKDF2',salt,iterations,hash:'SHA-256'},baseKey,{name:'AES-GCM',length:256},false,['encrypt']);
  const cipher = new Uint8Array(await crypto.subtle.encrypt({name:'AES-GCM',iv,additionalData:header},aesKey,new TextEncoder().encode(plainText)));
  const blob = new Uint8Array(header.length + cipher.length);
  blob.set(header,0);
  blob.set(cipher,header.length);
  const blobHash = hash(blob);
  await ok('/api/media/0/'+blobHash+'/0','PUT',blob);
  await ok('/api/attachments/'+id,'POST',{sha256:blobHash,shard:0,name:'.recall-original-v1.rco',parts:1,size:blob.length});

  assert.equal((await ok('/api/memories?archived=1&q=.recall-original')).total,0);
  assert.equal((await ok('/api/memories?archived=1&q=screenshot.png')).total,1);

  const {ids,view,copied,events,context} = pageScript('web/console.html',server);
  ids.token.value = master;
  await ids.login.onsubmit({preventDefault(){}});
  await until(()=>!ids.desk.hidden);
  view.archived.click();
  await until(()=>ids.records.children[0]?.tagName === 'ARTICLE');
  const cardEl = ids.records.children[0];
  const allBtns = elements(cardEl).filter(e=>e.tagName==='BUTTON');
  assert.ok(allBtns.some(b=>b.textContent.includes('screenshot.png')));
  assert.ok(!allBtns.some(b=>(b.textContent + (b.title || '')).includes('.recall-original')));
  const openOrigBtn = allBtns.find(b=>b.textContent.includes('查看完整原文'));
  assert.ok(openOrigBtn);

  openOrigBtn.click();
  await until(()=>ids.originalKeyDialog.open);
  ids.originalPassphrase.value = master;
  ids.unlockOriginal.onsubmit({preventDefault(){}});
  assert.equal(ids.originalKeyDialog.open,true);
  assert.equal(ids.originalKeyHint.textContent,'你输入的是登录访问密钥，请改填独立的「完整原文解密口令」（两者不同）。');
  assert.equal(ids.originalPassphrase.value,'');
  ids.originalPassphrase.value = 'incorrect-independent-passphrase';
  ids.unlockOriginal.onsubmit({preventDefault(){}});
  await until(()=>ids.originalKeyDialog.open && ids.originalKeyHint.textContent.includes('原文口令不正确'));
  ids.originalPassphrase.value = passphrase;
  ids.unlockOriginal.onsubmit({preventDefault(){}});
  await until(()=>ids.originalDialog.open);
  assert.equal(ids.originalBody.textContent,plainText);
  await ids.copyOriginal.click();
  assert.equal(copied.at(-1),plainText);

  ids.closeOriginal.click();
  assert.equal(ids.originalDialog.open,false);
  assert.equal(ids.originalBody.textContent,'');

  // Reopen in same session reuses in-memory passphrase without prompting.
  openOrigBtn.click();
  await until(()=>ids.originalDialog.open);
  assert.equal(ids.originalKeyDialog.open,false);
  assert.equal(ids.originalBody.textContent,plainText);

  // Elapsed background time invalidates the passphrase, but keeps the session.
  let now = Date.now();
  context.Date = class extends Date { static now() { return now; } };
  context.document.hidden=true;
  events.visibilitychange();
  now+=300001;
  context.document.hidden=false;
  events.visibilitychange();
  assert.equal(ids.originalDialog.open,false);
  assert.equal(ids.originalBody.textContent,'');
  assert.equal(ids.desk.hidden,false);
  assert.match(ids.toast.textContent,/切屏自动清除/);
  openOrigBtn.click();
  await until(()=>ids.originalKeyDialog.open);
  ids.originalPassphrase.value=passphrase;
  ids.unlockOriginal.onsubmit({preventDefault(){}});
  await until(()=>ids.originalDialog.open);

  // Explicit forget clears in-memory passphrase.
  ids.forgetOriginalKey.click();
  ids.closeOriginal.click();
  openOrigBtn.click();
  await until(()=>ids.originalKeyDialog.open);
  ids.cancelOriginalKey.click();
  await until(()=>!ids.originalKeyDialog.open);

  // Pagehide wipes everything cleanly.
  ids.originalPassphrase.value = 'temp';
  events.pagehide();
  assert.equal(ids.originalPassphrase.value,'');
  assert.equal(ids.originalBody.textContent,'');
  assert.equal(ids.desk.hidden,true);
});

test('Search ranks phrases, distinct terms and title before pinning across pages',async () => {
  const {ok} = service();
  const rows = [['整句','算法 101 数据结构'],['算法笔记','101 与数据结构'],
    ['正文','数据结构 算法 以及101'],['算法','只有101']];
  for (const [i,[title,content]] of rows.entries()) {
    await ok('/api/memories','POST',{title,content,pinned:i>=2});
  }
  for (const q of ['算法 101 数据结构','算法，101、数据结构']) {
    const titles = [];
    for (const offset of [0,2]) {
      const page = await ok('/api/memories?'+new URLSearchParams({q,offset,limit:2}));
      assert.equal(page.total,4);
      titles.push(...page.items.map(row=>row.title));
    }
    assert.deepEqual(titles,q.includes(' ')?['整句','算法笔记','正文','算法']:['算法笔记','正文','整句','算法']);
  }
  for (const q of ['据','数据','数据结构']) {
    assert.equal((await ok('/api/memories?q='+encodeURIComponent(q))).total,3);
  }
});

async function loggedConsole(server = service()) {
  const page = pageScript('web/console.html',server);
  page.ids.token.value = master;
  await page.ids.login.onsubmit({preventDefault(){}});
  await until(()=>page.ids.total.textContent.includes('条'));
  return page;
}

async function mediaFixture() {
  const {context,ids} = await loggedConsole();
  const bytes = Buffer.from('mock');
  const file = {shard:0,parts:1,size:bytes.length,sha256:createHash('sha256').update(bytes).digest('hex')};
  const delays = [], progress = [];
  const {window} = context;
  context.setTimeout = (fn,ms) => {
    if (ms===30000) return setTimeout(fn,ms).unref();
    delays.push(ms);
    return setTimeout(fn,0);
  };
  const run = signal => window.testMedia(file,msg=>progress.push(msg),signal);
  return {run,context,window,ids,delays,progress,bytes};
}

test('Media GET retries plain 503 and network loss with bounded backoff and checksum',async () => {
  const {run,context,window,delays,progress,bytes} = await mediaFixture();
  let calls = 0;
  context.fetch = async (url,options) => {
    assert.match(url,/^\/api\/media\//);
    assert.equal(options.method,'GET');
    if (++calls===1) return new Response('unavailable',{status:503});
    if (calls===2) throw new TypeError('offline');
    return new Response(bytes);
  };
  assert.deepEqual(Buffer.from(await run()),bytes);
  assert.deepEqual(delays,[500,1500]);
  assert.equal(progress.filter(msg=>msg==='第 1 片重试中…').length,2);
  assert.equal(window.pendingCount(),0);
  calls = 0;
  context.fetch = async () => { calls++; return new Response(null,{status:500}); };
  await assert.rejects(run(),err=>err.status===500);
  assert.equal(calls,3);
});

test('Media rejects permanent HTTP failures without retries, including non-JSON errors',async () => {
  const {run,context,window,delays} = await mediaFixture();
  for (const status of [403,404,429,401]) {
    let calls = 0;
    context.fetch = async () => { calls++; return new Response('denied',{status}); };
    await assert.rejects(run(),err=>status===401 ? err===window.stale : err.status===status);
    assert.equal(calls,1);
    assert.equal(window.pendingCount(),0);
  }
  assert.deepEqual(delays,[]);
});

test('External cancellation is silent during fetch and backoff, logout cancels queued retries',async () => {
  const {run,context,window,ids,delays} = await mediaFixture();
  let calls = 0;
  context.fetch = (_, {signal}) => new Promise((resolve,reject)=>{
    calls++;
    signal.addEventListener('abort',()=>reject(new Error('aborted')),{once:true});
  });
  const controller = new AbortController();
  const download = run(controller.signal);
  controller.abort();
  await assert.rejects(download,e=>e===window.stale);
  assert.deepEqual(delays,[]);
  context.fetch = async () => { calls++; return new Response(null,{status:502}); };
  for (const logout of [false,true]) {
    const cancel = new AbortController();
    context.setTimeout = (fn,ms) => {
      if (ms===500) queueMicrotask(()=>logout ? ids.logout.click() : cancel.abort());
      return setTimeout(fn,ms).unref();
    };
    await assert.rejects(run(cancel.signal),e=>e===window.stale);
    assert.equal(window.pendingCount(),0);
  }
  assert.equal(calls,3);
});

test('Internal timeout retries only media GET',async () => {
  const {run,context,bytes} = await mediaFixture();
  let calls = 0;
  context.setTimeout = fn=>setTimeout(fn,0);
  context.fetch = async (_, {signal}) => {
    if (++calls===1) return new Promise((resolve,reject)=>{
      signal.addEventListener('abort',()=>reject(new Error('timeout')),{once:true});
    });
    return new Response(bytes);
  };
  assert.deepEqual(Buffer.from(await run()),bytes);
  assert.equal(calls,2);
});

test('Tag and empty search use one request each and keep the archive query',async () => {
  const server = service();
  await server.ok('/api/memories','POST',{content:'笔记',tags:['复习']});
  const {ids,requests} = await loggedConsole(server);
  const tag = button(ids.records,'复习');
  assert.equal(tag.tagName,'BUTTON');
  assert.equal(tag.type,'button');
  assert.equal(tag.className,'tag');
  const n = requests.length;
  tag.click();
  await until(()=>ids.total.textContent==='1 条');
  assert.equal(ids.query.value,'复习');
  ids.query.value = '旧对话';
  ids.search.onsubmit({preventDefault(){}});
  await until(()=>button(ids.records,'去归档中搜索'));
  assert.equal(requests.length,n+2);
  button(ids.records,'去归档中搜索').click();
  await until(()=>ids.total.textContent==='0 条');
  assert.equal(requests.length,n+3);
  assert.equal(ids.query.value,'旧对话');
  assert.equal(requests.at(-1).url.searchParams.get('archived'),'1');
  assert.equal(requests.at(-1).url.searchParams.get('q'),'旧对话');
  assert.ok(!button(ids.records,'去归档中搜索'));
});

test('Keyboard shortcuts respect focus, dialogs, composition and dirty profile',async () => {
  const {ids,events,view} = await loggedConsole();
  const actions = [];
  ids.query.focus = ()=>actions.push('focus');
  ids.query.select = ()=>actions.push('select');
  ids.editForm.requestSubmit = ()=>actions.push('edit');
  ids.profileForm.requestSubmit = ()=>actions.push('profile');
  const press = (key,target,opts={})=>events.keydown({key,target,preventDefault(){},...opts});
  press('/',ids.query);
  press('/',ids.records,{isComposing:true});
  press('/',ids.records);
  ids.editor.showModal();
  press('/',ids.records);
  press('Enter',ids.body,{ctrlKey:true});
  ids.editor.close();
  view.profile.click();
  await until(()=>!ids.profileForm.hidden && !ids.profileBody.readOnly);
  press('Enter',ids.profileBody,{metaKey:true});
  ids.profileBody.value = 'draft';
  press('Enter',ids.profileBody,{metaKey:true});
  assert.deepEqual(actions,['focus','select','edit','profile']);
});

test('Parallel media retries only the failed part and preserves byte order across batches',async () => {
  const {context,window,delays} = await mediaFixture();
  const file = {shard:0,parts:4,size:4,sha256:createHash('sha256').update('abcd').digest('hex')};
  const calls = [0,0,0,0], progress = [];
  context.fetch = async url => {
    const index = Number(url.split('/').at(-1));
    if (++calls[index]===1 && index===1) return new Response(null,{status:503});
    return new Response('abcd'[index]);
  };
  const result = await window.testMedia(file,msg=>progress.push(msg));
  assert.equal(Buffer.from(result).toString(),'abcd');
  assert.deepEqual(calls,[1,2,1,1]);
  assert.deepEqual(delays,[500]);
  assert.ok(progress.includes('第 2 片重试中…'));
  assert.equal(window.pendingCount(),0);
});

test('Console filters, literal marks, clipboard clearing, theme and lock', async () => {
  const server = service();
  const text = '笔记 [a.*] <b>正文</b>';
  await server.ok('/api/memories','POST',{title:'[a.*]',content:text,tags:['常用'],pinned:true});
  await server.ok('/api/memories','POST',{content:'other'});
  const {ids,copied,context,view} = await loggedConsole(server);
  ids.theme.click();
  assert.equal(context.document.documentElement.dataset.theme,'light');
  ids.theme.click();
  assert.equal(context.document.documentElement.dataset.theme,'dark');
  ids.pinsOnly.click();
  await until(()=>ids.total.textContent==='1 条');
  button(ids.quickTags,'常用').click();
  await until(()=>ids.total.textContent==='1 条');
  assert.equal(ids.query.value,'常用');
  button(ids.quickTags,'常用').click();
  assert.equal(ids.query.value,'');
  ids.query.value='[a.*]';
  ids.search.onsubmit({preventDefault(){}});
  await until(()=>ids.total.textContent==='1 条');
  assert.deepEqual(elements(ids.records).filter(e=>e.tagName==='MARK').map(e=>e.textContent),['[a.*]','[a.*]']);
  await button(ids.records,'复制').click();
  await ids.clearClipboard.click();
  assert.deepEqual(copied,[text,'']);
  view.archived.click();
  assert.equal(ids.pinsOnly.hidden,true);
  ids.lockScreen.click();
  assert.equal(ids.desk.hidden,true);
  assert.equal(ids.records.textContent,'');
  assert.equal(ids.quickTags.textContent,'');
  assert.match(ids.loginError.textContent,/锁屏/);
});


test('Idle clock rechecks activity, then locks and cancels its timer', async () => {
  const {context,events,ids} = pageScript('web/console.html',service());
  let now=1000000, timer;
  context.Date=class extends Date { static now() { return now; } };
  const schedule=context.setTimeout;
  context.setTimeout=(fn,ms)=>ms>30000 ? (timer={fn,ms}) : schedule(fn,ms);
  context.clearTimeout=handle=>{ if (handle===timer) timer=null; else clearTimeout(handle); };
  ids.token.value=master;
  await ids.login.onsubmit({preventDefault(){}});
  await until(()=>ids.total.textContent.includes('条'));
  assert.equal(timer.ms,900000);
  now+=600000;
  events.pointerdown();
  now+=300000;
  timer.fn();
  assert.equal(timer.ms,600000);
  assert.equal(ids.desk.hidden,false);
  now+=600000;
  timer.fn();
  assert.equal(timer,null);
  assert.equal(ids.desk.hidden,true);
  assert.match(ids.loginError.textContent,/15 分钟/);
});

test('Optional sites do not block a generic handoff receipt', async () => {
  const server=service();
  await server.ok('/api/profile','PUT',{content:'demo'});
  await server.ok('/api/memories','POST',{key:'recall-account-handoff-v1',pinned:true,
    content:'---\nname: recall-account-handoff\ndescription: test\n---\nRead only.'});
  const {ids,view,copied}=await loggedConsole(server);
  view.transfer.click();
  await until(()=>ids.packText.value);
  assert.match(ids.inventory.textContent,/未收录网站，可按需添加/);
  assert.equal(ids.packSummary.textContent,'资料已齐');
  await ids.copyAudit.click();
  assert.match(copied.at(-1),/网站为可选项/);
  const pack=ids.packText.value.match(/recall-pack-v1 ([a-f0-9]{64})/)[1];
  ids.auditInput.value=JSON.stringify({pack,active:1,profile:'ok',skill:'ok',github:'ok',recall:'ok',localSkills:'ok'});
  ids.auditSubmit.click();
  assert.equal(ids.auditResult.className,'vaultDone');
  await server.ok('/api/memories','POST',{key:'codex-toolkit-restoration',content:'https://example.github.io/project/'});
  ids.refreshTransfer.click();
  await until(()=>ids.inventory.textContent.includes('已收录 1 个网站入口'));
});

test('Handoff export verifies digest before copy/download, blocks stale snapshots and preserves relay draft', async () => {
  const server = service();
  const {ok} = server;
  await ok('/api/profile','PUT',{content:'合成核心画像'});
  const skill = '---\nname: recall-account-handoff\ndescription: demo\n---\n\n# Demo\n';
  await ok('/api/memories','POST',{key:'recall-account-handoff-v1',title:'换号技能',content:skill,pinned:true});
  const target = (await ok('/api/memories','POST',{key:'item-a',title:'条目甲',content:'版本 A 正文',tags:['阅读']})).memory;
  const {ids,view,copied,downloads,context} = await loggedConsole(server);
  view.relay.click();
  await until(()=>ids.openingPack.value);
  ids.openingPack.value = '手动修改的接力草稿';
  ids.openingPack.oninput();
  view.active.click();
  await until(()=>ids.total.textContent==='2 条');
  ids.quickTransfer.click();
  await until(()=>ids.transferConfirmDialog.open);
  assert.match(ids.transferConfirmSummary.textContent,/全部 2 条活跃记忆/);
  assert.match(ids.transferLead.textContent,/明文 · 核心画像 \+ 全部 2 条活跃记忆/);
  ids.cancelTransferConfirm.click();
  assert.equal(ids.transferConfirmDialog.open,false);
  ids.seePack.click();
  const previewA = ids.packText.value;
  const digestA = previewA.match(/<!-- recall-pack-v1 ([a-f0-9]{64}) -->/)[1];
  ids.auditInput.value = JSON.stringify({pack:digestA,active:2,profile:'ok',skill:'ok',recall:'ok',github:'ok',localSkills:'ok',sites:[]});
  ids.auditSubmit.click();
  assert.equal(ids.auditResult.className,'vaultDone');
  const receiptBefore = ids.auditResult.textContent;
  await ids.copyPack.click();
  assert.equal(copied.at(-1),previewA);
  assert.equal(ids.auditResult.textContent,receiptBefore);
  await ok('/api/memories','POST',{id:target.id,content:'版本 B 正文',expected_updated_at:target.updated_at});
  const copiedCount = copied.length;
  await ids.copyPack.click();
  assert.equal(copied.length,copiedCount);
  assert.match(ids.transferError.textContent,/预览后记忆有更新，请核对新版再继续/);
  assert.ok(ids.packText.value.includes('版本 B 正文'));
  assert.match(ids.auditResult.textContent,/已失效/);
  const previewB = ids.packText.value;
  await ids.copyPack.click();
  assert.equal(copied.at(-1),previewB);
  await ids.downloadPack.click();
  assert.equal(await downloads.at(-1).text(),previewB);
  const extra = (await ok('/api/memories','POST',{key:'item-extra',content:'新增条目'})).memory;
  const dlBefore = downloads.length;
  await ids.downloadPack.click();
  assert.equal(downloads.length,dlBefore);
  assert.match(ids.transferError.textContent,/预览后记忆有更新/);
  assert.match(ids.transferLead.textContent,/全部 3 条活跃记忆/);
  await ok('/api/memories/'+extra.id,'DELETE');
  const copyBeforeArchive = copied.length;
  await ids.copyPack.click();
  assert.equal(copied.length,copyBeforeArchive);
  assert.match(ids.transferError.textContent,/预览后记忆有更新/);
  const previewKeep = ids.packText.value;
  const realFetch = context.fetch;
  context.fetch = async (p,o) => p.includes('/api/handoff') ? Promise.reject(new TypeError('offline')) : realFetch(p,o);
  const dlFailBefore = downloads.length;
  await ids.downloadPack.click();
  assert.equal(downloads.length,dlFailBefore);
  assert.equal(ids.packText.value,previewKeep);
  assert.equal(ids.retryTransfer.hidden,false);
  context.fetch = realFetch;
  const gate = Promise.withResolvers();
  context.fetch = async (p,o) => p.includes('/api/handoff') ? gate.promise : realFetch(p,o);
  const inflight = ids.copyPack.click();
  ids.copyPack.click();
  ids.lockScreen.click();
  gate.resolve(Response.json(await ok('/api/handoff')));
  await inflight;
  assert.equal(ids.packText.value,'');
  assert.equal(ids.desk.hidden,true);
  context.fetch = realFetch;
  ids.token.value = master;
  await ids.login.onsubmit({preventDefault(){}});
  await until(()=>ids.total.textContent==='2 条');
  view.relay.click();
  await until(()=>ids.openingPack.value);
  ids.openingPack.value = '保留的手改开场包';
  ids.openingPack.oninput();
  view.transfer.click();
  await until(()=>ids.packText.value);
  ids.gotoRelay.click();
  assert.equal(ids.openingPack.value,'保留的手改开场包');
  await ids.copyOpeningEdited.click();
  assert.equal(copied.at(-1),'保留的手改开场包');
});

test('Offline vault recovery auto-locks on 15m idle or 5m hidden, warns at 60s and tracks exact backup verification', async () => {
  const server = service({MEDIA0:new Binding()});
  const {ok} = server;
  await ok('/api/profile','PUT',{content:'离线测试画像'});
  const rec = (await ok('/api/memories','POST',{title:'备份样例',content:'离线可见正文',tags:['阅读']})).memory;
  const rawFile = new TextEncoder().encode('synthetic-attachment-bytes');
  const fileHash = createHash('sha256').update(rawFile).digest('hex');
  await ok('/api/media/0/'+fileHash+'/0','PUT',rawFile);
  await ok('/api/attachments/'+rec.id,'POST',{sha256:fileHash,shard:0,name:'note.txt',parts:1,size:rawFile.length});

  const {ids,downloads} = await loggedConsole(server);
  ids.createVault.click();
  ids.vaultPass.value = 'backup-pass-12345';
  ids.vaultPassAgain.value = 'backup-pass-12345';
  await ids.vaultForm.onsubmit({preventDefault(){}});
  assert.match(ids.backupStatus.textContent,/已生成/);
  assert.ok(!ids.backupStatus.textContent.includes('已回读核验'));
  const backupBlob = downloads.at(-1);
  assert.ok(backupBlob.size > 40);

  ids.createVault.click();
  ids.vaultPass.value = 'other-pass-67890';
  ids.vaultPassAgain.value = 'other-pass-67890';
  await ids.vaultForm.onsubmit({preventDefault(){}});
  const secondBlob = downloads.at(-1);

  ids.inspectVault.click();
  ids.backupInput.files = [backupBlob];
  ids.vaultPass.value = 'backup-pass-12345';
  await ids.vaultForm.onsubmit({preventDefault(){}});
  assert.match(ids.vaultDone.textContent,/本地恢复完成/);
  assert.ok(!ids.backupStatus.textContent.includes('已回读核验'));

  ids.inspectVault.click();
  ids.backupInput.files = [secondBlob];
  ids.vaultPass.value = 'other-pass-67890';
  ids.vaultTextOnly.checked = true;
  await ids.vaultForm.onsubmit({preventDefault(){}});
  assert.match(ids.vaultDone.textContent,/附件尚未核验/);
  assert.equal(ids.recoverMedia.disabled,true);
  assert.ok(!ids.backupStatus.textContent.includes('已回读核验'));
  await ids.verifyVaultFiles.click();
  assert.match(ids.vaultDone.textContent,/本地恢复完成/);
  assert.match(ids.backupStatus.textContent,/已回读核验/);

  ids.lockScreen.click();
  assert.equal(ids.backupStatus.textContent,'本页尚未导出 .rclbak');

  const offline = pageScript('web/console.html',server);
  let now = 2000000, idleHandle = null;
  offline.context.Date = class extends Date { static now() { return now; } };
  const origSetTimeout = offline.context.setTimeout;
  offline.context.setTimeout = (fn,ms) => (ms >= 1000 && ms !== 30000 && ms !== 3600 && ms !== 7500)
    ? (idleHandle = {fn,ms}) : origSetTimeout(fn,ms);
  offline.context.clearTimeout = h => { if (h === idleHandle) idleHandle = null; else clearTimeout(h); };

  offline.ids.offlineVault.click();
  assert.equal(offline.ids.vaultDialog.open,true);
  assert.equal(idleHandle.ms,840000);

  offline.ids.backupInput.files = [secondBlob];
  offline.ids.vaultPass.value = 'wrong-passphrase-999';
  await offline.ids.vaultForm.onsubmit({preventDefault(){}});
  assert.match(offline.ids.vaultError.textContent,/备份口令不正确/);

  offline.ids.backupInput.files = [secondBlob.slice(0, secondBlob.size - 10)];
  offline.ids.vaultPass.value = 'other-pass-67890';
  await offline.ids.vaultForm.onsubmit({preventDefault(){}});
  assert.match(offline.ids.vaultError.textContent,/长度异常|不完整|损坏/);

  offline.ids.backupInput.files = [secondBlob];
  offline.ids.vaultPass.value = 'other-pass-67890';
  offline.ids.vaultTextOnly.checked = false;
  await offline.ids.vaultForm.onsubmit({preventDefault(){}});
  offline.ids.restoreBrowse.open = true;
  offline.ids.restoreBrowse.ontoggle();
  assert.match(offline.ids.restoreText.textContent,/离线测试画像/);

  now += 14 * 60 * 1000;
  idleHandle.fn();
  assert.equal(offline.ids.idleWarning.hidden,false);
  assert.equal(offline.ids.idleWarning.parentNode,offline.ids.vaultDialog);
  assert.match(offline.ids.idleWarningText.textContent,/60 秒/);
  offline.ids.extendSession.click();
  assert.equal(offline.ids.idleWarning.hidden,true);
  assert.equal(idleHandle.ms,840000);

  now += 15 * 60 * 1000;
  idleHandle.fn();
  assert.equal(offline.ids.vaultDialog.open,false);
  assert.equal(offline.ids.restoreText.textContent,'');
  assert.equal(offline.ids.vaultPass.value,'');
  assert.equal(idleHandle,null);
  assert.match(offline.ids.loginError.textContent,/15 分钟/);

  offline.ids.offlineVault.click();
  offline.ids.backupInput.files = [secondBlob];
  offline.ids.vaultPass.value = 'other-pass-67890';
  await offline.ids.vaultForm.onsubmit({preventDefault(){}});
  offline.context.document.hidden = true;
  offline.events.visibilitychange();
  now += 5 * 60 * 1000 + 1;
  offline.context.document.hidden = false;
  offline.events.visibilitychange();
  assert.equal(offline.ids.vaultDialog.open,false);
  assert.equal(idleHandle,null);
  assert.match(offline.ids.loginError.textContent,/后台超过 5 分钟/);

  offline.ids.offlineVault.click();
  assert.ok(idleHandle);
  offline.ids.closeVault.click();
  assert.equal(idleHandle,null);
});

test('Server-side pinned pagination uses one request per page for 1,001 records, cancels rapid search and keeps legacy fallback', async () => {
  const server = service();
  const {call,ok} = server;
  const rows = Array.from({length:1001},(_,i)=>({
    id:'pin-item-'+String(i).padStart(4,'0'),
    title:i===0 ? '置顶关键词样例' : '条目 '+i,
    content:i===0 ? '置顶专属检索词' : '常规正文 '+i,
    tags:[i<37 ? '置顶组' : '普通组'],
    pinned:i<37,
    updated_at:'2026-12-10T08:'+String(Math.floor(i/60)).padStart(2,'0')+':'+String(i%60).padStart(2,'0')+'.000Z'
  }));
  await ok('/api/import','POST',{memories:rows});
  assert.equal((await call('/api/memories?pinned=bad')).status,400);
  const p1 = await ok('/api/memories?pinned=1&limit=30&offset=0');
  const p2 = await ok('/api/memories?pinned=1&limit=30&offset=30');
  assert.equal(p1.total,37);
  assert.equal(p1.items.length,30);
  assert.equal(p2.total,37);
  assert.equal(p2.items.length,7);
  assert.ok([...p1.items,...p2.items].every(r=>r.pinned));
  const mcpRes = await ok('/mcp','POST',{jsonrpc:'2.0',id:1,method:'tools/call',params:{name:'searchMemories',arguments:{pinned:true}}});
  assert.equal(mcpRes.error.code,-32602);

  const {ids,requests,context} = await loggedConsole(server);
  const memReqs = () => requests.filter(r=>r.url.pathname==='/api/memories');
  const beforeP1 = memReqs().length;
  ids.pinsOnly.click();
  await until(()=>ids.total.textContent==='37 条');
  assert.equal(memReqs().length - beforeP1,1);
  assert.equal(memReqs().at(-1).url.searchParams.get('pinned'),'1');
  assert.equal(ids.records.children.length,30);

  const beforeP2 = memReqs().length;
  ids.next.click();
  await until(()=>ids.pageInfo.textContent==='第 2 / 2 页');
  assert.equal(memReqs().length - beforeP2,1);
  assert.equal(ids.records.children.length,7);

  ids.query.value = '置顶专属检索词';
  ids.search.onsubmit({preventDefault(){}});
  await until(()=>ids.total.textContent==='1 条');
  assert.equal(memReqs().at(-1).url.searchParams.get('pinned'),'1');

  button(ids.records,'取消置顶').click();
  await until(()=>ids.total.textContent==='0 条');
  assert.match(ids.records.textContent,/没有匹配的置顶记忆/);

  ids.query.value = '';
  ids.pinsOnly.click();
  await until(()=>ids.total.textContent==='1001 条');
  const realFetch = context.fetch;
  let abortedFirstList = false, writeAborted = false;
  const firstListGate = Promise.withResolvers(), writeGate = Promise.withResolvers();
  let listHits = 0;
  context.fetch = async (p,o) => {
    if (p.includes('/api/memories') && o.method==='GET') {
      if (++listHits === 1) {
        o.signal.addEventListener('abort',()=>{ abortedFirstList = true; firstListGate.reject(new Error('aborted')); });
        return firstListGate.promise;
      }
      return realFetch(p,o);
    }
    if (p.includes('/api/memories') && o.method==='POST') {
      o.signal.addEventListener('abort',()=>{ writeAborted = true; });
      return writeGate.promise;
    }
    return realFetch(p,o);
  };
  ids.query.value = '第一次输入';
  ids.search.onsubmit({preventDefault(){}});
  ids.query.value = '第二次输入';
  ids.search.onsubmit({preventDefault(){}});
  await until(()=>abortedFirstList);
  assert.equal(abortedFirstList,true);
  assert.equal(writeAborted,false);
  context.fetch = realFetch;

  const legacyServer = service();
  await legacyServer.ok('/api/memories','POST',{title:'置顶项',content:'P',pinned:true});
  await legacyServer.ok('/api/memories','POST',{title:'普通项',content:'N',pinned:false});
  const legacy = await loggedConsole(legacyServer);
  const lf = legacy.context.fetch;
  legacy.context.fetch = (p,o) => lf(p.replace(/&?pinned=1/g,''),o);
  legacy.ids.pinsOnly.click();
  await until(()=>legacy.ids.total.textContent==='1 条');
  assert.match(legacy.ids.records.textContent,/置顶项/);
  assert.doesNotMatch(legacy.ids.records.textContent,/普通项/);
});

test('Search renders deep context snippet, NFKC-mapped highlights, match sources and per-view session memory', async () => {
  const server = service({MEDIA0:new Binding()});
  const {ok} = server;
  const longBody = Array.from({length:35},(_,i)=> i===30
    ? '第31行：深层定位锚点-Alpha42 🚀 ＰＹＴＨＯＮ ﬁle [a.*] <b>原样</b>'
    : '第'+(i+1)+'行：常规铺垫正文内容。').join('\n');
  await ok('/api/memories','POST',{title:'深层命中卡',content:longBody,tags:['阅读']});
  await ok('/api/memories','POST',{title:'普通标题',content:'无关键词正文',tags:['专属标签词']});
  const archRec = (await ok('/api/memories','POST',{title:'归档文档卡',content:'普通归档正文',tags:['归档测试']})).memory;
  await ok('/api/memories/'+archRec.id,'DELETE');
  const fileBytes = Buffer.from('x');
  const fh = createHash('sha256').update(fileBytes).digest('hex');
  await ok('/api/media/0/'+fh+'/0','PUT',fileBytes);
  await ok('/api/attachments/'+archRec.id,'POST',{sha256:fh,shard:0,name:'旅行清单附件.pdf',parts:1,size:1});

  const {ids,view,copied} = await loggedConsole(server);
  ids.query.value = 'python';
  ids.search.onsubmit({preventDefault(){}});
  await until(()=>ids.total.textContent==='1 条');
  const bodyEl = elements(ids.records).find(e=>e.className.includes('bodyCopy'));
  assert.ok(bodyEl.textContent.startsWith('…'));
  assert.ok(bodyEl.textContent.includes('ＰＹＴＨＯＮ'));
  assert.deepEqual(elements(bodyEl).filter(e=>e.tagName==='MARK').map(e=>e.textContent),['ＰＹＴＨＯＮ']);
  button(ids.records,'展开全文').click();
  assert.ok(bodyEl.textContent.startsWith('第1行'));
  await button(ids.records,'复制').click();
  assert.equal(copied.at(-1),longBody);

  ids.query.value = 'fi [a.*] <b>原样</b>';
  ids.search.onsubmit({preventDefault(){}});
  await until(()=>ids.total.textContent==='1 条');
  const marks = elements(ids.records).filter(e=>e.tagName==='MARK').map(e=>e.textContent);
  assert.ok(marks.includes('ﬁ'));
  assert.ok(marks.includes('[a.*]'));
  assert.ok(marks.includes('<b>原样</b>'));
  assert.ok(!elements(ids.records).some(e=>e.tagName==='B'));

  ids.query.value = '专属标签词';
  ids.search.onsubmit({preventDefault(){}});
  await until(()=>ids.total.textContent==='1 条');
  assert.match(ids.records.textContent,/命中标签：专属标签词/);

  ids.pinsOnly.click();
  await until(()=>ids.total.textContent==='0 条');
  view.profile.click();
  await until(()=>!ids.profileForm.hidden);
  view.active.click();
  await until(()=>ids.total.textContent==='0 条');
  assert.equal(ids.query.value,'专属标签词');
  assert.equal(ids.pinsOnly.getAttribute('aria-pressed'),'true');

  view.archived.click();
  await until(()=>ids.total.textContent==='1 条');
  ids.query.value = '旅行清单附件';
  ids.search.onsubmit({preventDefault(){}});
  await until(()=>ids.total.textContent==='1 条');
  assert.match(ids.records.textContent,/命中附件：旅行清单附件\.pdf/);

  view.active.click();
  await until(()=>ids.query.value==='专属标签词');
  ids.lockScreen.click();
  ids.token.value = master;
  await ids.login.onsubmit({preventDefault(){}});
  await until(()=>ids.total.textContent==='2 条');
  assert.equal(ids.query.value,'');
  assert.equal(ids.pinsOnly.getAttribute('aria-pressed'),'false');
});

test('Read-only checkService and verifyFile use temporary snapshots without silently replacing previewed handoff pack', async () => {
  const server = service();
  const {ok} = server;
  await ok('/api/profile','PUT',{content:'返修一测试画像'});
  const skill = '---\nname: recall-account-handoff\ndescription: demo\n---\n\n# Demo\n';
  await ok('/api/memories','POST',{key:'recall-account-handoff-v1',title:'换号技能',content:skill,pinned:true});
  const target = (await ok('/api/memories','POST',{key:'item-r1',title:'变更样例',content:'正文版本 A',tags:['阅读']})).memory;
  const {ids,view,copied,downloads,context} = await loggedConsole(server);
  view.transfer.click();
  await until(()=>ids.packText.value.includes('正文版本 A'));
  ids.seePack.click();
  const packA = ids.packText.value;
  const digestA = packA.match(/<!-- recall-pack-v1 ([a-f0-9]{64}) -->/)[1];
  ids.hidePack.click();
  ids.auditInput.value = JSON.stringify({pack:digestA,active:2,profile:'ok',skill:'ok',recall:'ok',github:'ok',localSkills:'ok',sites:[]});
  ids.auditSubmit.click();
  assert.equal(ids.auditResult.className,'vaultDone');
  await ids.downloadPack.click();
  const fileA = downloads.at(-1);

  // Branch 1: Direct export blocked on A->B mutation
  const revB = (await ok('/api/memories','POST',{id:target.id,content:'正文版本 B',expected_updated_at:target.updated_at})).memory;
  const c0 = copied.length, d0 = downloads.length;
  await ids.copyPack.click();
  assert.equal(copied.length,c0);
  assert.equal(downloads.length,d0);
  assert.match(ids.transferError.textContent,/更新|核对/);
  assert.equal(ids.packPreview.hidden,false);
  assert.ok(ids.packText.value.includes('正文版本 B'));
  assert.match(ids.auditResult.textContent,/已失效/);
  const packB = ids.packText.value;
  await ids.copyPack.click();
  assert.equal(copied.at(-1),packB);
  await ids.downloadPack.click();
  assert.equal(await downloads.at(-1).text(),packB);

  // Branch 2: checkService must NOT silently replace previewed B with C
  const digestB = packB.match(/<!-- recall-pack-v1 ([a-f0-9]{64}) -->/)[1];
  ids.hidePack.click();
  ids.auditInput.value = JSON.stringify({pack:digestB,active:2,profile:'ok',skill:'ok',recall:'ok',github:'ok',localSkills:'ok',sites:[]});
  ids.auditSubmit.click();
  assert.equal(ids.auditResult.className,'vaultDone');
  const revC = (await ok('/api/memories','POST',{id:target.id,content:'正文版本 C',expected_updated_at:revB.updated_at})).memory;
  await ids.checkService.click();
  assert.equal(ids.packText.value,packB);
  assert.match(ids.auditResult.textContent,/已失效/);
  assert.match(ids.serviceStatus.textContent + ' ' + ids.transferError.textContent,/更新|不同|核对/);
  const c1 = copied.length, d1 = downloads.length;
  await ids.copyPack.click();
  assert.equal(copied.length,c1);
  assert.equal(downloads.length,d1);
  assert.equal(ids.packPreview.hidden,false);
  assert.ok(ids.packText.value.includes('正文版本 C'));
  const packC = ids.packText.value;
  await ids.copyPack.click();
  assert.equal(copied.at(-1),packC);
  await ids.downloadPack.click();
  assert.equal(await downloads.at(-1).text(),packC);

  // Branch 3: verifyFile must NOT silently replace previewed C with D
  const digestC = packC.match(/<!-- recall-pack-v1 ([a-f0-9]{64}) -->/)[1];
  ids.hidePack.click();
  ids.auditInput.value = JSON.stringify({pack:digestC,active:2,profile:'ok',skill:'ok',recall:'ok',github:'ok',localSkills:'ok',sites:[]});
  ids.auditSubmit.click();
  assert.equal(ids.auditResult.className,'vaultDone');
  await ok('/api/memories','POST',{id:target.id,content:'正文版本 D',expected_updated_at:revC.updated_at});
  ids.verifyFile.files = [fileA];
  await ids.verifyFile.onchange();
  await until(()=>ids.verifyStatus.className === 'review');
  assert.equal(ids.packText.value,packC);
  assert.match(ids.auditResult.textContent,/已失效/);
  const c2 = copied.length, d2 = downloads.length;
  await ids.downloadPack.click();
  assert.equal(copied.length,c2);
  assert.equal(downloads.length,d2);
  assert.equal(ids.packPreview.hidden,false);
  assert.ok(ids.packText.value.includes('正文版本 D'));
  const packD = ids.packText.value;
  await ids.downloadPack.click();
  assert.equal(await downloads.at(-1).text(),packD);

  // Branch 4: Read failure preserves preview D and blocks silent export
  const realFetch = context.fetch;
  context.fetch = async (p,o) => p.includes('/api/handoff') ? Promise.reject(new TypeError('offline')) : realFetch(p,o);
  const c3 = copied.length, d3 = downloads.length;
  await ids.copyPack.click();
  await ids.downloadPack.click();
  assert.equal(copied.length,c3);
  assert.equal(downloads.length,d3);
  assert.equal(ids.packText.value,packD);
  context.fetch = realFetch;
});

test('Logged-in and offline vault read dialog closes after 5m hidden in pending, decrypting and recovered states without breaking create mode', async () => {
  const server = service();
  await server.ok('/api/profile','PUT',{content:'返修二测试画像'});
  await server.ok('/api/memories','POST',{title:'样例',content:'加密测试正文'});
  const {ids,downloads,events,context} = await loggedConsole(server);
  let now = Date.now();
  context.Date = class extends Date { static now() { return now; } };
  ids.createVault.click();
  ids.vaultPass.value = 'backup-pass-12345';
  ids.vaultPassAgain.value = 'backup-pass-12345';
  await ids.vaultForm.onsubmit({preventDefault(){}});
  const backupBlob = downloads.at(-1);

  // Logged-in pending read: <5m stays open, >=5m closes & clears
  ids.inspectVault.click();
  ids.backupInput.files = [backupBlob];
  ids.backupInput.value = 'synthetic.rclbak';
  ids.vaultPass.value = 'backup-pass-12345';
  context.document.hidden = true;
  events.visibilitychange();
  now += 4 * 60 * 1000 + 59 * 1000;
  context.document.hidden = false;
  events.visibilitychange();
  assert.equal(ids.vaultDialog.open,true);
  assert.equal(ids.vaultPass.value,'backup-pass-12345');
  assert.equal(ids.backupInput.files.length,1);

  context.document.hidden = true;
  events.visibilitychange();
  now += 5 * 60 * 1000 + 1;
  context.document.hidden = false;
  events.visibilitychange();
  assert.equal(ids.vaultDialog.open,false);
  assert.equal(ids.vaultPass.value,'');
  assert.equal(ids.backupInput.value,'');
  assert.equal(ids.backupInput.files.length,0);

  // Logged-in decrypting in flight: delayed read cannot reopen content or form
  events.pointerdown();
  const gate = Promise.withResolvers();
  const slowFile = {
    size: backupBlob.size,
    slice(start,end) {
      const part = backupBlob.slice(start,end);
      return start === 0
        ? { arrayBuffer: () => gate.promise.then(() => part.arrayBuffer()) }
        : part;
    }
  };
  ids.inspectVault.click();
  ids.backupInput.files = [slowFile];
  ids.backupInput.value = 'slow.rclbak';
  ids.vaultPass.value = 'backup-pass-12345';
  const readingTask = ids.vaultForm.onsubmit({preventDefault(){}});
  context.document.hidden = true;
  events.visibilitychange();
  now += 5 * 60 * 1000 + 1;
  context.document.hidden = false;
  events.visibilitychange();
  assert.equal(ids.vaultDialog.open,false);
  gate.resolve();
  await readingTask;
  assert.equal(ids.vaultDialog.open,false);
  assert.equal(ids.restoreReport.hidden,true);
  assert.equal(ids.restoreText.textContent,'');
  assert.equal(ids.vaultPass.value,'');

  // Logged-in create mode: >=5m hidden must NOT disrupt create dialog
  events.pointerdown();
  ids.createVault.click();
  ids.vaultPass.value = 'create-pass-98765';
  context.document.hidden = true;
  events.visibilitychange();
  now += 6 * 60 * 1000;
  context.document.hidden = false;
  events.visibilitychange();
  assert.equal(ids.vaultDialog.open,true);
  assert.equal(ids.vaultPass.value,'create-pass-98765');
  ids.closeVault.click();

  // Offline pending & decrypting: <5m stays open, >=5m closes & clears
  const offline = pageScript('web/console.html',server);
  let offNow = Date.now();
  offline.context.Date = class extends Date { static now() { return offNow; } };
  offline.ids.offlineVault.click();
  offline.ids.backupInput.files = [backupBlob];
  offline.ids.backupInput.value = 'offline.rclbak';
  offline.ids.vaultPass.value = 'backup-pass-12345';
  offline.context.document.hidden = true;
  offline.events.visibilitychange();
  offNow += 4 * 60 * 1000;
  offline.context.document.hidden = false;
  offline.events.visibilitychange();
  assert.equal(offline.ids.vaultDialog.open,true);
  assert.equal(offline.ids.backupInput.files.length,1);

  offline.context.document.hidden = true;
  offline.events.visibilitychange();
  offNow += 5 * 60 * 1000 + 1;
  offline.context.document.hidden = false;
  offline.events.visibilitychange();
  assert.equal(offline.ids.vaultDialog.open,false);
  assert.equal(offline.ids.vaultPass.value,'');
  assert.equal(offline.ids.backupInput.value,'');
  assert.equal(offline.ids.backupInput.files.length,0);

  // Offline decrypting in flight: delayed completion must not reopen form or report
  const offGate = Promise.withResolvers();
  const offSlowFile = {
    size: backupBlob.size,
    slice(start,end) {
      const part = backupBlob.slice(start,end);
      return start === 0
        ? { arrayBuffer: () => offGate.promise.then(() => part.arrayBuffer()) }
        : part;
    }
  };
  offline.ids.offlineVault.click();
  offline.ids.backupInput.files = [offSlowFile];
  offline.ids.backupInput.value = 'offline-slow.rclbak';
  offline.ids.vaultPass.value = 'backup-pass-12345';
  const offReading = offline.ids.vaultForm.onsubmit({preventDefault(){}});
  offline.context.document.hidden = true;
  offline.events.visibilitychange();
  offNow += 5 * 60 * 1000 + 1;
  offline.context.document.hidden = false;
  offline.events.visibilitychange();
  assert.equal(offline.ids.vaultDialog.open,false);
  offGate.resolve();
  await offReading;
  assert.equal(offline.ids.vaultDialog.open,false);
  assert.equal(offline.ids.restoreReport.hidden,true);
  assert.equal(offline.ids.restoreText.textContent,'');
  assert.equal(offline.ids.vaultPass.value,'');
});

test('Offline recovery clears and masks login token on open, manual close, idle timeout and hidden timeout', async () => {
  const server = service();
  const offline = pageScript('web/console.html',server);
  let now = 5000000, idleHandle = null;
  offline.context.Date = class extends Date { static now() { return now; } };
  const origSetTimeout = offline.context.setTimeout;
  offline.context.setTimeout = (fn,ms) => (ms >= 1000 && ms !== 30000 && ms !== 3600 && ms !== 7500)
    ? (idleHandle = {fn,ms}) : origSetTimeout(fn,ms);
  offline.context.clearTimeout = h => { if (h === idleHandle) idleHandle = null; else clearTimeout(h); };

  // Open from login page with revealed fake token
  offline.ids.token.value = 'fake-revealed-token';
  offline.ids.reveal.click();
  assert.equal(offline.ids.token.type,'text');
  offline.ids.offlineVault.click();
  assert.equal(offline.ids.token.value,'');
  assert.equal(offline.ids.token.type,'password');
  offline.ids.closeVault.click();
  assert.equal(offline.ids.token.value,'');
  assert.equal(offline.ids.token.type,'password');

  // Idle 16m timeout also clears and masks login token
  offline.ids.token.value = 'fake-revealed-token-2';
  offline.ids.reveal.click();
  offline.ids.offlineVault.click();
  assert.equal(offline.ids.token.value,'');
  assert.equal(offline.ids.token.type,'password');
  offline.ids.token.value = 'unexpected-leftover';
  offline.ids.token.type = 'text';
  now += 16 * 60 * 1000;
  idleHandle.fn();
  assert.equal(offline.ids.vaultDialog.open,false);
  assert.equal(offline.ids.token.value,'');
  assert.equal(offline.ids.token.type,'password');

  // Hidden 6m timeout also clears and masks login token
  offline.ids.token.value = 'fake-revealed-token-3';
  offline.ids.reveal.click();
  offline.ids.offlineVault.click();
  offline.ids.token.value = 'unexpected-hidden';
  offline.ids.token.type = 'text';
  offline.context.document.hidden = true;
  offline.events.visibilitychange();
  now += 6 * 60 * 1000;
  offline.context.document.hidden = false;
  offline.events.visibilitychange();
  assert.equal(offline.ids.vaultDialog.open,false);
  assert.equal(offline.ids.token.value,'');
  assert.equal(offline.ids.token.type,'password');

  // Normal login session still works cleanly
  offline.ids.token.value = master;
  await offline.ids.login.onsubmit({preventDefault(){}});
  await until(()=>!offline.ids.desk.hidden);
  assert.equal(offline.ids.token.value,'');
  assert.equal(offline.ids.token.type,'password');
});

test('Locking on page 2 resets offset to 0 on re-login while preserving same-session page and scroll across profile switch', async () => {
  const server = service();
  const rows = Array.from({length:1001},(_,i)=>({
    id:'page-item-'+String(i).padStart(4,'0'),
    title:'分页条目 '+i,
    content:'分页正文 '+i,
    updated_at:'2026-12-10T08:'+String(Math.floor(i/60)).padStart(2,'0')+':'+String(i%60).padStart(2,'0')+'.000Z'
  }));
  await server.ok('/api/import','POST',{memories:rows});
  const {ids,view,requests,context} = await loggedConsole(server);
  await until(()=>ids.pageInfo.textContent === '第 1 / 34 页');
  ids.next.click();
  await until(()=>ids.pageInfo.textContent === '第 2 / 34 页');
  context.window.scrollY = 240;

  // Same session: switch to profile and back preserves page 2 and scrollY
  view.profile.click();
  await until(()=>!ids.profileForm.hidden);
  view.active.click();
  await until(()=>ids.pageInfo.textContent === '第 2 / 34 页');
  assert.equal(context.window.scrollY,240);

  // Lock and re-login: first request must have offset=0 and show page 1
  ids.lockScreen.click();
  const beforeRelogin = requests.length;
  ids.token.value = master;
  await ids.login.onsubmit({preventDefault(){}});
  await until(()=>!ids.desk.hidden && ids.pageInfo.textContent.includes('34 页'));
  const firstMemReq = requests.slice(beforeRelogin).find(r=>r.url.pathname === '/api/memories');
  assert.ok(firstMemReq);
  assert.equal(firstMemReq.url.searchParams.get('offset'),'0');
  assert.equal(ids.pageInfo.textContent,'第 1 / 34 页');
});

test('Stale handoff preview keeps audit receipt invalidated across resubmit, repaste, request end and offline error until new pack is reviewed', async () => {
  const server = service();
  const {ok} = server;
  await ok('/api/profile','PUT',{content:'复验一测试画像'});
  const skill = '---\nname: recall-account-handoff\ndescription: demo\n---\n\n# Demo\n';
  await ok('/api/memories','POST',{key:'recall-account-handoff-v1',title:'换号技能',content:skill,pinned:true});
  const target = (await ok('/api/memories','POST',{key:'item-v1',title:'复验条目',content:'版本 A 正文',tags:['测试']})).memory;

  const {ids,view,copied,downloads,context} = await loggedConsole(server);
  view.transfer.click();
  await until(()=>ids.packText.value.includes('版本 A 正文'));
  const packA = ids.packText.value;
  const digestA = packA.match(/<!-- recall-pack-v1 ([a-f0-9]{64}) -->/)[1];
  const receiptFor = digest => JSON.stringify({pack:digest,active:2,profile:'ok',skill:'ok',recall:'ok',github:'ok',localSkills:'ok',sites:[]});
  ids.auditInput.value = receiptFor(digestA);
  ids.auditSubmit.click();
  assert.equal(ids.auditResult.className,'vaultDone');
  assert.match(ids.auditResult.textContent,/新账号回执与当前换号清单一致/);
  await ids.downloadPack.click();
  const fileA = downloads.at(-1);

  // Path 1: checkService discovers A -> B mutation
  const revB = (await ok('/api/memories','POST',{id:target.id,content:'版本 B 正文',expected_updated_at:target.updated_at})).memory;
  await ids.checkService.click();
  assert.equal(ids.packText.value,packA);
  assert.equal(ids.auditResult.className,'review');
  assert.match(ids.auditResult.textContent,/已失效/);
  assert.match(ids.serviceStatus.textContent,/重新检查/);
  assert.doesNotMatch(ids.serviceStatus.textContent,/重新核对/);
  assert.equal(ids.rawSkill.disabled,true);

  // Resubmitting old receipt A without refreshing must stay invalid
  ids.auditSubmit.click();
  assert.equal(ids.auditResult.className,'review');
  assert.doesNotMatch(ids.auditResult.textContent,/新账号回执与当前换号清单一致/);

  // Repasting old receipt A and submitting must stay invalid
  ids.auditInput.value = receiptFor(digestA);
  ids.auditInput.oninput();
  assert.equal(ids.auditResult.hidden,false);
  assert.equal(ids.auditResult.className,'review');
  ids.auditSubmit.click();
  assert.equal(ids.auditResult.className,'review');
  assert.doesNotMatch(ids.auditResult.textContent,/新账号回执与当前换号清单一致/);

  // Temporary network failure during checkService / refreshTransfer must not clear stale state
  const realFetch = context.fetch;
  context.fetch = async (p,o) => p.includes('/api/') ? Promise.reject(new TypeError('offline')) : realFetch(p,o);
  await ids.checkService.click();
  await ids.refreshTransfer.click();
  context.fetch = realFetch;
  assert.equal(ids.packText.value,packA);
  ids.auditSubmit.click();
  assert.equal(ids.auditResult.className,'review');
  assert.doesNotMatch(ids.auditResult.textContent,/新账号回执与当前换号清单一致/);

  // First export blocked and updates preview to B; second export matches B exactly
  const c0 = copied.length, d0 = downloads.length;
  await ids.copyPack.click();
  assert.equal(copied.length,c0);
  assert.equal(downloads.length,d0);
  assert.ok(ids.packText.value.includes('版本 B 正文'));
  const packB = ids.packText.value;
  const digestB = packB.match(/<!-- recall-pack-v1 ([a-f0-9]{64}) -->/)[1];
  await ids.copyPack.click();
  assert.equal(copied.at(-1),packB);

  // After reviewing B: old receipt A fails, new matching receipt B passes
  ids.auditInput.value = receiptFor(digestA);
  ids.auditSubmit.click();
  assert.equal(ids.auditResult.className,'review');
  ids.auditInput.value = receiptFor(digestB);
  ids.auditSubmit.click();
  assert.equal(ids.auditResult.className,'vaultDone');
  assert.match(ids.auditResult.textContent,/新账号回执与当前换号清单一致/);

  // Path 2: verifyFile discovers B -> C mutation
  await ok('/api/memories','POST',{id:target.id,content:'版本 C 正文',expected_updated_at:revB.updated_at});
  ids.verifyFile.files = [fileA];
  await ids.verifyFile.onchange();
  await until(()=>ids.verifyStatus.className === 'review');
  assert.equal(ids.packText.value,packB);
  assert.equal(ids.auditResult.className,'review');
  ids.auditSubmit.click();
  assert.equal(ids.auditResult.className,'review');
  assert.doesNotMatch(ids.auditResult.textContent,/新账号回执与当前换号清单一致/);

  // Also check verifyFile with matching file C warns with 「重新检查」 (not 「重新核对」)
  const snapC = await ok('/api/handoff');
  assert.equal(snapC.total,2);
  await ids.refreshTransfer.click();
  assert.ok(ids.packText.value.includes('版本 C 正文'));
  const packC = ids.packText.value;
  const digestC = packC.match(/<!-- recall-pack-v1 ([a-f0-9]{64}) -->/)[1];
  ids.auditInput.value = receiptFor(digestB);
  ids.auditSubmit.click();
  assert.equal(ids.auditResult.className,'review');
  ids.auditInput.value = receiptFor(digestC);
  ids.auditSubmit.click();
  assert.equal(ids.auditResult.className,'vaultDone');
  assert.match(ids.auditResult.textContent,/新账号回执与当前换号清单一致/);
});

test('Offline original transcript decrypt honors vault generation across manual close, 5m hidden, 15m idle, reopen and normal retry', async () => {
  const hash = data => createHash('sha256').update(data).digest('hex');
  async function makeOriginalBlob(plainText, passphrase) {
    const iterations = 100000;
    const salt = randomBytes(16);
    const iv = randomBytes(12);
    const header = new Uint8Array(40);
    header.set(new TextEncoder().encode('RCLORG01'),0);
    new DataView(header.buffer).setUint32(8,iterations,false);
    header.set(salt,12);
    header.set(iv,28);
    const baseKey = await crypto.subtle.importKey('raw',new TextEncoder().encode(passphrase),'PBKDF2',false,['deriveKey']);
    const aesKey = await crypto.subtle.deriveKey({name:'PBKDF2',salt,iterations,hash:'SHA-256'},baseKey,{name:'AES-GCM',length:256},false,['encrypt']);
    const cipher = new Uint8Array(await crypto.subtle.encrypt({name:'AES-GCM',iv,additionalData:header},aesKey,new TextEncoder().encode(plainText)));
    const blob = new Uint8Array(header.length + cipher.length);
    blob.set(header,0);
    blob.set(cipher,header.length);
    return blob;
  }
  async function makeVaultWithOriginal(plainText, origPass, vaultPass) {
    const srv = service({MEDIA0:new Binding()});
    const ts = '2026-12-15T00:00:00.000Z';
    const id = 'chatlog_fedcba9876543210_9999';
    await srv.ok('/api/import','POST',{memories:[{
      id,key:id,title:'含原文合成归档',content:'脱敏摘要',tags:['测试'],pinned:false,created_at:ts,updated_at:ts,deleted_at:ts
    }]});
    const origBlob = await makeOriginalBlob(plainText, origPass);
    const origHash = hash(origBlob);
    await srv.ok('/api/media/0/'+origHash+'/0','PUT',origBlob);
    await srv.ok('/api/attachments/'+id,'POST',{sha256:origHash,shard:0,name:'.recall-original-v1.rco',parts:1,size:origBlob.length});
    const {ids,downloads} = await loggedConsole(srv);
    ids.createVault.click();
    ids.vaultPass.value = vaultPass;
    ids.vaultPassAgain.value = vaultPass;
    await ids.vaultForm.onsubmit({preventDefault(){}});
    return downloads.at(-1);
  }

  const origPass1 = 'orig-pass-first-12345';
  const origPass2 = 'orig-pass-second-67890';
  const vaultPass = 'vault-pass-offline-12345';
  const bak1 = await makeVaultWithOriginal('第一份合成加密原文', origPass1, vaultPass);
  const bak2 = await makeVaultWithOriginal('第二份合成加密原文', origPass2, vaultPass);

  const server = service();
  const offline = pageScript('web/console.html',server);
  let now = Date.now(), idleHandle = null;
  offline.context.Date = class extends Date { static now() { return now; } };
  const origSetTimeout = offline.context.setTimeout;
  offline.context.setTimeout = (fn,ms) => (ms >= 1000 && ms !== 30000 && ms !== 3600 && ms !== 7500)
    ? (idleHandle = {fn,ms}) : origSetTimeout(fn,ms);
  offline.context.clearTimeout = h => { if (h === idleHandle) idleHandle = null; else clearTimeout(h); };

  let pauseNextDerive = null;
  const realDeriveKey = crypto.subtle.deriveKey.bind(crypto.subtle);
  const wrappedCrypto = {
    getRandomValues: (...a) => crypto.getRandomValues(...a),
    randomUUID: () => crypto.randomUUID(),
    subtle: {
      importKey: (...a) => crypto.subtle.importKey(...a),
      digest: (...a) => crypto.subtle.digest(...a),
      encrypt: (...a) => crypto.subtle.encrypt(...a),
      decrypt: (...a) => crypto.subtle.decrypt(...a),
      async deriveKey(algo, baseKey, derived, extractable, usages) {
        const res = await realDeriveKey(algo, baseKey, derived, extractable, usages);
        if (pauseNextDerive && algo.iterations === 100000) {
          const gate = pauseNextDerive;
          pauseNextDerive = null;
          gate.hit.resolve();
          await gate.release.promise;
        }
        return res;
      }
    }
  };
  offline.context.crypto = wrappedCrypto;

  async function openOfflineBackup(blob) {
    offline.ids.offlineVault.click();
    offline.ids.backupInput.files = [blob];
    offline.ids.backupInput.value = 'backup.rclbak';
    offline.ids.vaultPass.value = vaultPass;
    await offline.ids.vaultForm.onsubmit({preventDefault(){}});
    assert.equal(offline.ids.restoreReport.hidden,false);
    offline.ids.restoreMedia.value = '0';
  }

  async function settleOrFail(task, label) {
    const done = await Promise.race([
      task.then(() => true),
      new Promise(r => setTimeout(() => r(false), 600))
    ]);
    if (!done) {
      const reopened = offline.ids.originalKeyDialog.open;
      if (offline.ids.originalKeyDialog.open) offline.ids.originalKeyDialog.close();
      assert.fail(label + ' did not settle (originalKeyDialog.open=' + reopened + ')');
    }
  }

  // 1) Normal session: wrong passphrase retries cleanly, right passphrase succeeds
  await openOfflineBackup(bak1);
  const normalTask = offline.ids.recoverReadable.click();
  await until(()=>offline.ids.originalKeyDialog.open);
  offline.ids.originalPassphrase.value = 'wrong-pass-once';
  offline.ids.unlockOriginal.onsubmit({preventDefault(){}});
  await until(()=>offline.ids.originalKeyDialog.open && offline.ids.originalKeyHint.textContent.includes('原文口令不正确'));
  offline.ids.originalPassphrase.value = origPass1;
  offline.ids.unlockOriginal.onsubmit({preventDefault(){}});
  await normalTask;
  assert.equal(offline.ids.originalDialog.open,true);
  assert.equal(offline.ids.originalBody.textContent,'第一份合成加密原文');
  offline.ids.closeOriginal.click();

  // 2) Hidden exactly 5 minutes during paused wrong-passphrase deriveKey -> must not reopen key dialog
  const gateHidden = { hit: Promise.withResolvers(), release: Promise.withResolvers() };
  pauseNextDerive = gateHidden;
  const hiddenTask = offline.ids.recoverReadable.click();
  await until(()=>offline.ids.originalKeyDialog.open);
  offline.ids.originalPassphrase.value = 'wrong-pass-hidden';
  offline.ids.unlockOriginal.onsubmit({preventDefault(){}});
  await gateHidden.hit.promise;
  offline.context.document.hidden = true;
  offline.events.visibilitychange();
  now += 5 * 60 * 1000;
  offline.context.document.hidden = false;
  offline.events.visibilitychange();
  assert.equal(offline.ids.vaultDialog.open,false);
  assert.equal(offline.ids.originalKeyDialog.open,false);
  gateHidden.release.resolve();
  await settleOrFail(hiddenTask, 'hiddenTask');
  assert.equal(offline.ids.originalKeyDialog.open,false);
  assert.equal(offline.ids.originalDialog.open,false);
  assert.equal(offline.ids.originalBody.textContent,'');
  assert.equal(offline.ids.vaultError.textContent,'');

  // 3) Manual close during paused RIGHT-passphrase deriveKey -> late success must not open original
  await openOfflineBackup(bak1);
  const gateManual = { hit: Promise.withResolvers(), release: Promise.withResolvers() };
  pauseNextDerive = gateManual;
  const manualTask = offline.ids.recoverReadable.click();
  await until(()=>offline.ids.originalKeyDialog.open);
  offline.ids.originalPassphrase.value = origPass1;
  offline.ids.unlockOriginal.onsubmit({preventDefault(){}});
  await gateManual.hit.promise;
  offline.ids.closeVault.click();
  assert.equal(offline.ids.vaultDialog.open,false);
  gateManual.release.resolve();
  await settleOrFail(manualTask, 'manualTask');
  assert.equal(offline.ids.originalDialog.open,false);
  assert.equal(offline.ids.originalKeyDialog.open,false);
  assert.equal(offline.ids.originalBody.textContent,'');

  // 4) 15-minute idle timeout during paused wrong-passphrase deriveKey -> must not reopen key dialog
  await openOfflineBackup(bak1);
  const gateIdle = { hit: Promise.withResolvers(), release: Promise.withResolvers() };
  pauseNextDerive = gateIdle;
  const idleTask = offline.ids.recoverReadable.click();
  await until(()=>offline.ids.originalKeyDialog.open);
  offline.ids.originalPassphrase.value = 'wrong-pass-idle';
  offline.ids.unlockOriginal.onsubmit({preventDefault(){}});
  await gateIdle.hit.promise;
  now += 15 * 60 * 1000;
  idleHandle.fn();
  assert.equal(offline.ids.vaultDialog.open,false);
  gateIdle.release.resolve();
  await settleOrFail(idleTask, 'idleTask');
  assert.equal(offline.ids.originalKeyDialog.open,false);
  assert.equal(offline.ids.originalDialog.open,false);
  assert.equal(offline.ids.originalBody.textContent,'');

  // 5) Close and reopen a second backup -> late failure & late success from backup 1 must not pollute backup 2
  await openOfflineBackup(bak1);
  const gateReopenFail = { hit: Promise.withResolvers(), release: Promise.withResolvers() };
  pauseNextDerive = gateReopenFail;
  const reopenFailTask = offline.ids.recoverReadable.click();
  await until(()=>offline.ids.originalKeyDialog.open);
  offline.ids.originalPassphrase.value = 'wrong-pass-reopen';
  offline.ids.unlockOriginal.onsubmit({preventDefault(){}});
  await gateReopenFail.hit.promise;
  offline.ids.closeVault.click();
  await openOfflineBackup(bak2);
  gateReopenFail.release.resolve();
  await settleOrFail(reopenFailTask, 'reopenFailTask');
  assert.equal(offline.ids.vaultDialog.open,true);
  assert.equal(offline.ids.originalKeyDialog.open,false);
  assert.equal(offline.ids.originalDialog.open,false);
  assert.equal(offline.ids.vaultError.textContent,'');

  offline.ids.closeVault.click();
  await openOfflineBackup(bak1);
  const gateReopenOk = { hit: Promise.withResolvers(), release: Promise.withResolvers() };
  pauseNextDerive = gateReopenOk;
  const reopenOkTask = offline.ids.recoverReadable.click();
  await until(()=>offline.ids.originalKeyDialog.open);
  offline.ids.originalPassphrase.value = origPass1;
  offline.ids.unlockOriginal.onsubmit({preventDefault(){}});
  await gateReopenOk.hit.promise;
  offline.ids.closeVault.click();
  await openOfflineBackup(bak2);
  gateReopenOk.release.resolve();
  await settleOrFail(reopenOkTask, 'reopenOkTask');
  assert.equal(offline.ids.vaultDialog.open,true);
  assert.equal(offline.ids.originalDialog.open,false);
  assert.equal(offline.ids.originalKeyDialog.open,false);
  assert.equal(offline.ids.originalBody.textContent,'');
});

test('Index-only attachments render highlighted non-downloadable rows without media requests while Worker downloads stay active', async () => {
  const server = service({MEDIA0:new Binding()});
  const {ok} = server;
  const activeRec = (await ok('/api/memories','POST',{title:'活跃附件卡',content:'普通内容',tags:[]})).memory;
  const archRec = (await ok('/api/memories','POST',{title:'归档附件卡',content:'归档普通内容',tags:[]})).memory;
  await ok('/api/memories/'+archRec.id,'DELETE');
  const bytes = Buffer.from('hello-attachment');
  const fileHash = createHash('sha256').update(bytes).digest('hex');
  await ok('/api/media/0/'+fileHash+'/0','PUT',bytes);
  for (const id of [activeRec.id, archRec.id]) {
    await ok('/api/attachments/'+id,'POST',{sha256:fileHash,shard:0,name:'文档.pdf',parts:1,size:bytes.length});
  }

  // Simulate index-only backend (downloadable: false) for both active and archived
  const indexSession = await loggedConsole(server);
  const origFetch = indexSession.context.fetch;
  let mediaCalls = 0;
  indexSession.context.fetch = async (p,o) => {
    if (String(p).includes('/api/media/')) mediaCalls++;
    const res = await origFetch(p,o);
    if (String(p).includes('/api/memories?')) {
      const data = await res.json();
      for (const item of data.items || []) {
        if (item.attachments) item.attachments = item.attachments.map(a => ({...a, downloadable:false}));
      }
      return Response.json(data);
    }
    return res;
  };

  for (const targetView of ['active','archived']) {
    indexSession.view[targetView].click();
    await until(()=>indexSession.ids.total.textContent !== '…');
    indexSession.ids.query.value = '文档';
    indexSession.ids.search.onsubmit({preventDefault(){}});
    await until(()=>indexSession.ids.total.textContent === '1 条');
    const attBox = elements(indexSession.ids.records).find(e=>e.className === 'attachments');
    assert.ok(attBox);
    assert.equal(elements(attBox).filter(e=>e.tagName === 'BUTTON').length,0);
    assert.match(attBox.textContent,/本机仅有附件索引/);
    assert.deepEqual(elements(attBox).filter(e=>e.tagName === 'MARK').map(e=>e.textContent),['文档']);
    assert.match(indexSession.ids.records.textContent,/命中附件：文档\.pdf/);
    assert.equal(mediaCalls,0);
  }

  // Worker backend with media support keeps working download buttons
  const workerSession = await loggedConsole(server);
  workerSession.ids.query.value = '文档';
  workerSession.ids.search.onsubmit({preventDefault(){}});
  await until(()=>workerSession.ids.total.textContent === '1 条');
  const dlBtn = elements(workerSession.ids.records).find(e=>e.tagName === 'BUTTON' && e.textContent.includes('文档.pdf'));
  assert.ok(dlBtn);
  await dlBtn.click();
  await until(()=>workerSession.downloads.length === 1);
  assert.equal(await workerSession.downloads[0].text(),'hello-attachment');
});
