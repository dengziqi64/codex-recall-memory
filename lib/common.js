const encoder = new TextEncoder();
export const bytes = value => encoder.encode(value);
export const base64url = buffer => btoa(String.fromCharCode(...new Uint8Array(buffer)))
  .replaceAll('+', '-').replaceAll('/', '_').replaceAll('=', '');
export const randomKey = () => base64url(crypto.getRandomValues(new Uint8Array(32)));
export const digest = async value => base64url(await crypto.subtle.digest('SHA-256', bytes(value)));

export class Failure extends Error {
  constructor(status, code, message) {
    super(message);
    this.status = status;
    this.code = code;
  }
}

export function check(ok, message = '参数格式不正确。') {
  if (!ok) throw new Failure(400, 'invalid_input', message);
}

export const isObject = obj => obj !== null && typeof obj === 'object' && !Array.isArray(obj);
export const json = (value, status = 200, headers) => Response.json(value, {status, headers});
export const html = (template,nonce,status = 200) => new Response(
  template.replace(/<(style|script)>/g, '<$1 nonce="' + nonce + '">'),
  {status, headers: {'Content-Type':'text/html; charset=utf-8'}}
);

export async function readBody(request, limit = 163840) {
  const tooBig = new Failure(413, 'too_large', '请求体过大，请缩小内容或拆分备份。');
  if (Number(request.headers.get('Content-Length')) > limit) throw tooBig;
  if (!request.body) return '';
  const reader = request.body.getReader();
  const decoder = new TextDecoder('utf-8', {fatal:true});
  let text = '', size = 0;
  try {
    for (;;) {
      const {done, value} = await reader.read();
      if (done) return text + decoder.decode();
      size += value.byteLength;
      if (size > limit) {
        reader.cancel().catch(() => {});
        throw tooBig;
      }
      text += decoder.decode(value, {stream:true});
    }
  } catch (err) {
    if (err instanceof Failure) throw err;
    throw new Failure(400, 'invalid_body', '请检查请求体与 UTF-8 编码。');
  } finally {
    reader.releaseLock();
  }
}

export function configured(key) {
  return typeof key === 'string' && /^[!-~]{32,512}$/.test(key);
}

// Compare fixed-size digests with native constant-time primitives on both runtimes.
export async function equalSecret(input, expected) {
  if (typeof input !== 'string' || !input || input.length > 512 || !configured(expected)) return false;
  const [a,b] = await Promise.all([input, expected].map(s => crypto.subtle.digest('SHA-256', bytes(s))));
  if (crypto.subtle.timingSafeEqual) return crypto.subtle.timingSafeEqual(a, b);
  const key = await crypto.subtle.importKey('raw', b, {name:'HMAC',hash:'SHA-256'}, false, ['sign','verify']);
  const signature = await crypto.subtle.sign('HMAC', key, b);
  return crypto.subtle.verify('HMAC', key, signature, a);
}
