// keymule's opt-in install count (see src/app/ping.rs in the repo).
//
// POST {"id","version","os","arch"} from `keymule init`, after the user said
// yes in a dialog. Ids only go into Redis HyperLogLogs, which count distinct
// values but can't list them, so nothing here can be traced back to an
// install. No IP or user agent is stored.
//
// GET returns the counts: total installs, the last 30 days, by version, by OS.

import { Redis } from '@upstash/redis'

declare const process: { env: Record<string, string | undefined> }

const redis = new Redis({
  url: process.env.KV_REST_API_URL ?? process.env.UPSTASH_REDIS_REST_URL ?? '',
  token: process.env.KV_REST_API_TOKEN ?? process.env.UPSTASH_REDIS_REST_TOKEN ?? '',
})

const OSES = new Set(['macos', 'linux', 'windows', 'other'])
const ARCHES = new Set(['aarch64', 'x86_64', 'other'])

const json = (body: unknown, status = 200, cache = 'no-store') =>
  new Response(JSON.stringify(body), {
    status,
    headers: { 'content-type': 'application/json', 'cache-control': cache },
  })

const day = (offset = 0) => new Date(Date.now() - offset * 86_400_000).toISOString().slice(0, 10)

export async function POST(request: Request) {
  let b: Record<string, unknown>
  try {
    b = await request.json()
  } catch {
    return json({ error: 'expected JSON' }, 400)
  }
  const id = typeof b.id === 'string' ? b.id : ''
  const version = typeof b.version === 'string' ? b.version : ''
  const os = typeof b.os === 'string' && OSES.has(b.os) ? b.os : null
  const arch = typeof b.arch === 'string' && ARCHES.has(b.arch) ? b.arch : null
  if (!/^[0-9a-f]{32}$/.test(id) || !/^\d{1,3}\.\d{1,3}\.\d{1,3}([-+][0-9A-Za-z.-]{1,20})?$/.test(version) || !os || !arch) {
    return json({ error: 'expected {id, version, os, arch}' }, 400)
  }
  const platform = `${os}-${arch}`
  const p = redis.pipeline()
  p.pfadd('installs:all', id)
  p.pfadd(`installs:day:${day()}`, id)
  p.pfadd(`installs:version:${version}`, id)
  p.pfadd(`installs:platform:${platform}`, id)
  p.sadd('installs:versions', version)
  p.sadd('installs:platforms', platform)
  await p.exec()
  return new Response(null, { status: 204 })
}

export async function GET() {
  const days = Array.from({ length: 30 }, (_, i) => day(29 - i))
  const [versions, platforms] = await Promise.all([
    redis.smembers('installs:versions'),
    redis.smembers('installs:platforms'),
  ])
  const p = redis.pipeline()
  p.pfcount('installs:all')
  days.forEach(d => p.pfcount(`installs:day:${d}`))
  versions.forEach(v => p.pfcount(`installs:version:${v}`))
  platforms.forEach(o => p.pfcount(`installs:platform:${o}`))
  const counts = (await p.exec()) as number[]
  let i = 1
  return json(
    {
      total: counts[0],
      last_30_days: days.map(d => ({ day: d, installs: counts[i++] })),
      by_version: Object.fromEntries(versions.map(v => [v, counts[i++]])),
      by_platform: Object.fromEntries(platforms.map(o => [o, counts[i++]])),
      note: 'Opt-in, anonymous installs counted by keymule init (distinct random ids).',
    },
    200,
    'public, max-age=300',
  )
}
