import { createServer } from 'node:http';
import { readFile } from 'node:fs/promises';
import { execFile } from 'node:child_process';
import { promisify } from 'node:util';
import { fileURLToPath } from 'node:url';
import { createDeliveryShares } from './deliveryShares.js';
import { createDeliveryVoice } from './deliveryVoice.js';
import { createPitchAddressEvidence } from './pitchAddressEvidence.js';

const run = promisify(execFile);
const host = process.env.ALAMAT_DEMO_HOST || '127.0.0.1';
const port = Number(process.env.ALAMAT_DEMO_PORT || 4817);
const origin = new URL(process.env.ALAMAT_DEMO_ORIGIN || `http://${host}:${port}`).origin;
const shares = createDeliveryShares();
const voice = createDeliveryVoice({ apiKey: process.env.OPENAI_API_KEY?.trim(), model: process.env.ALAMAT_REALTIME_MODEL });
const evidence = createPitchAddressEvidence();
const evidenceReader = fileURLToPath(new URL('./read-pitch-plates.py', import.meta.url));
const ocrPython = process.env.ALAMAT_DEMO_PYTHON ||
  fileURLToPath(new URL('../.addresses/bin/python', import.meta.url));

const demoOrder = {
  id: 'B1042',
  name: 'Alamat 测试收件人',
  nameEn: 'Alamat test recipient',
  phone: '+60 00-000 0000',
};

const assets = new Map([
  ['/', ['index.html', 'text/html']],
  ['/index.html', ['index.html', 'text/html']],
  ['/delivery', ['delivery.html', 'text/html']],
  ['/delivery-client.js', ['delivery-client.js', 'text/javascript']],
  ['/delivery-page.js', ['delivery-page.js', 'text/javascript']],
  ['/delivery-voice.js', ['delivery-voice.js', 'text/javascript']],
  ['/pitch.js', ['pitch.js', 'text/javascript']],
  ['/language.js', ['language.js', 'text/javascript']],
  ['/server/app-language.js', ['../server/app-language.js', 'text/javascript']],
  ['/chinese-copy.js', ['chinese-copy.js', 'text/javascript']],
  ['/accuracy-map.js', ['accuracy-map.js', 'text/javascript']],
  ['/src/lineGeometry.js', ['../src/lineGeometry.js', 'text/javascript']],
  ['/pitch.css', ['pitch.css', 'text/css']],
  ['/taman.jpg', ['taman.jpg', 'image/jpeg']],
  ['/taman-gates.jpg', ['taman-gates.jpg', 'image/jpeg']],
]);

function send(response, status, body, contentType = 'application/json; charset=utf-8') {
  response.writeHead(status, {
    'Content-Type': contentType,
    'Cache-Control': 'no-store',
    'Referrer-Policy': 'no-referrer',
    'X-Content-Type-Options': 'nosniff',
  });
  response.end(typeof body === 'object' && !Buffer.isBuffer(body) ? JSON.stringify(body) : body);
}

async function readJson(request, maxLength = 4096) {
  if (!/^application\/json(?:;|$)/i.test(request.headers['content-type'] ?? '')) {
    throw new TypeError('Expected JSON');
  }
  const chunks = [];
  let size = 0;
  for await (const chunk of request.iterator({ destroyOnReturn: false })) {
    size += chunk.length;
    if (size > maxLength) {
      request.resume();
      throw new RangeError('Request too large');
    }
    chunks.push(chunk);
  }
  const value = JSON.parse(Buffer.concat(chunks, size).toString('utf8'));
  if (!value || typeof value !== 'object' || Array.isArray(value)) throw new TypeError('Expected an object');
  return value;
}

async function handleEvidence(response, route, body) {
  if (route.endsWith('/confirm')) {
    const address = evidence.confirm(body.evidenceId, body.candidateId);
    send(response, address ? 200 : 409, address ?? { error: 'candidate_requires_review' });
    return;
  }

  if (typeof body.number !== 'string' || !/^[0-9]{1,8}[A-Z]?$/.test(body.number) ||
      !['full', 'missing'].includes(body.coverage)) {
    send(response, 400, { error: 'invalid_address_input' });
    return;
  }

  try {
    const { stdout } = await run(ocrPython, [evidenceReader, body.coverage], { timeout: 10000, maxBuffer: 65536 });
    const result = evidence.investigate(body.number, JSON.parse(stdout));
    send(response, 200, result);
  } catch {
    send(response, 503, { error: 'photo_reader_unavailable' });
  }
}

async function handleShare(response, pathname, body) {
  if (pathname === '/api/delivery-shares/claim') {
    const result = shares.claim(body.token, { withExpiry: true });
    if (!result) {
      send(response, 410, { error: 'unavailable' });
      return;
    }
    const voiceToken = voice.grant(result.delivery, result.expiresAt);
    send(response, 200, { ...result.delivery, ...(voiceToken ? { voiceToken } : {}) });
    return;
  }

  const delivery = evidence.delivery(body.addressRef, body.handoffMode);
  if (!delivery) {
    send(response, 409, { error: 'address_confirmation_required' });
    return;
  }

  let grant;
  try {
    grant = shares.issue({ ...demoOrder, ...delivery }, body.fields, 15 * 60 * 1000);
  } catch (error) {
    if (!(error instanceof TypeError || error instanceof RangeError)) throw error;
    send(response, 400, { error: 'invalid_sharing_options' });
    return;
  }

  // Keep the bearer token in the URL fragment, out of request paths and access logs.
  const claimLink = new URL('/delivery', origin);
  if (['zh-Hans', 'en'].includes(body.lang)) claimLink.searchParams.set('lang', body.lang);
  claimLink.hash = grant.token;
  const claimUrl = claimLink.href;
  try {
    // SVG keeps the QR in memory and survives text-mode stdout on Windows.
    const { stdout } = await run('qrencode', ['-t', 'SVG', '-s', '6', '-m', '4', '-o', '-', claimUrl], {
      encoding: 'buffer', timeout: 3000, maxBuffer: 131072,
    });
    send(response, 201, {
      ...grant,
      claimUrl,
      qrImage: 'data:image/svg+xml;base64,' + stdout.toString('base64'),
    });
  } catch {
    shares.claim(grant.token);
    send(response, 503, { error: 'qr_unavailable' });
  }
}

const postRoutes = new Map([
  ['/api/address-evidence', handleEvidence],
  ['/api/address-evidence/confirm', handleEvidence],
  ['/api/delivery-shares', handleShare],
  ['/api/delivery-shares/claim', handleShare],
  ['/api/delivery-shares/voice', async (response, _pathname, body) => {
    try {
      const answer = await voice.connect(body.token, body.sdp);
      send(response, answer ? 200 : 410, answer ?? { error: 'unavailable' });
    } catch (error) {
      send(response, error instanceof TypeError ? 400 : 503, { error: 'voice_unavailable' });
    }
  }],
]);

createServer(async (request, response) => {
  const pathname = (request.url ?? '').split('?')[0];
  try {
    const handler = request.method === 'POST' ? postRoutes.get(pathname) : null;
    if (handler) {
      let body;
      try {
        body = await readJson(request, pathname === '/api/delivery-shares/voice' ? 65_000 : undefined);
      } catch {
        send(response, 400, { error: 'invalid_request' });
        return;
      }
      await handler(response, pathname, body);
      return;
    }
    const asset = request.method === 'GET' ? assets.get(pathname) : null;
    if (asset) {
      const [file, mime] = asset;
      const content = await readFile(new URL('../pitch/' + file, import.meta.url));
      send(response, 200, content, mime + (mime.startsWith('text/') ? '; charset=utf-8' : ''));
      return;
    }
    send(response, 404, { error: 'not_found' });
  } catch {
    send(response, 500, { error: 'server_error' });
  }
}).listen(port, host, () => {
  console.log(`Alamat pitch and delivery engine ready at ${origin}/`);
});
