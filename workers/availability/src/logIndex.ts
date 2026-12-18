/**
 * Event logs kept in KV, so no request has to read a chain's whole history.
 *
 * A copy of hoodfi-eth/gateway/src/logIndex.ts (same tests there): keep them identical.
 *
 * Every "from the deploy block to latest" query used to go to the dedicated (Alchemy) RPC in
 * 9M-block windows. Alchemy caps eth_getLogs at 10,000 blocks from 2027-02-01 unless we pay
 * for a 1M add-on, and on Robinhood Chain (~9.4 blocks a second) 10,000 blocks is ~18 minutes:
 * a whole-history read would be thousands of requests. So:
 *
 *   - the history is read once and stored in KV, up to `latest - confirmations`;
 *   - the cron tops it up every few minutes, a range of a few thousand blocks;
 *   - a request reads the stored logs plus the few blocks since, never the whole chain.
 *
 * Ranges up to `tailWindow` blocks go to the dedicated RPC. Wider catch-ups (a first build, or
 * an index left behind by a broken cron) go to `bulk`: on Robinhood Chain the public RPC, which
 * allows 9M-block ranges; on mainnet the dedicated RPC in 10,000-block windows, since public
 * mainnet RPCs refuse old logs.
 *
 * A failed read throws. A list built from the windows that happened to answer would drop rows
 * without saying so, which the callers' 502s exist to prevent.
 */

/** A log reduced to what the handlers use. All values are strings: KV stores JSON. */
export interface StoredLog {
  /** Block number, decimal. */
  b: string
  /** Log index within the block. */
  i: number
  /** Transaction hash. */
  tx: string
  /** The event's arguments the handler needs, as strings. */
  a: Record<string, string>
}

interface StoredIndex {
  v: 1
  /** Last block whose logs are all in `logs`, decimal. */
  to: string
  logs: StoredLog[]
}

/** The part of Cloudflare's KV binding used here. */
export interface KvLike {
  get(key: string, type: 'json'): Promise<unknown>
  put(key: string, value: string): Promise<void>
}

type Fetch = (fromBlock: bigint, toBlock: bigint) => Promise<StoredLog[]>

export interface LogSource {
  /** KV key. Change it (e.g. bump a version suffix) when `a`'s shape changes. */
  key: string
  /** First block that can hold a log. */
  fromBlock: bigint
  /** Stored only up to `latest - confirmations`; the rest is read live, so a reorg can't stick. */
  confirmations: bigint
  /** Latest block, from the dedicated client. */
  latest: () => Promise<bigint>
  /** Narrow ranges, on the dedicated client. */
  tail: Fetch
  /** At most this many blocks per `tail` call. Alchemy's PAYG cap is 10,000. */
  tailWindow: bigint
  /** Wide ranges. */
  bulk: Fetch
  /** At most this many blocks per `bulk` call. */
  bulkWindow: bigint
}

/** A gap of up to this many tail windows is read on the dedicated client; wider goes to bulk. */
const MAX_TAIL_CALLS = 3n

/** Windows read at once: public RPCs rate-limit per IP. */
const CONCURRENCY = 4

async function inWindows(fetch: Fetch, from: bigint, to: bigint, window: bigint): Promise<StoredLog[]> {
  const ranges: [bigint, bigint][] = []
  for (let start = from; start <= to; start += window) {
    const end = start + window - 1n
    ranges.push([start, end < to ? end : to])
  }
  const out: StoredLog[] = []
  for (let i = 0; i < ranges.length; i += CONCURRENCY) {
    const parts = await Promise.all(ranges.slice(i, i + CONCURRENCY).map(([a, b]) => fetch(a, b)))
    for (const p of parts) out.push(...p)
  }
  return out
}

function position(l: StoredLog): [bigint, number] {
  return [BigInt(l.b), l.i]
}

function byPosition(x: StoredLog, y: StoredLog): number {
  const [bx, ix] = position(x)
  const [by, iy] = position(y)
  return bx === by ? ix - iy : bx < by ? -1 : 1
}

function isStored(v: unknown): v is StoredIndex {
  const s = v as StoredIndex
  return !!s && s.v === 1 && typeof s.to === 'string' && /^[0-9]+$/.test(s.to) && Array.isArray(s.logs)
}

/**
 * Every log of `source` up to the latest block, in chain order.
 *
 * `persist` writes the index back (the cron always does). A request persists only after a wide
 * catch-up, so the next one starts from there instead of repeating it.
 */
export async function readLogs(
  source: LogSource,
  kv: KvLike | undefined,
  opts: { persist?: boolean } = {}
): Promise<StoredLog[]> {
  const latest = await source.latest()
  const raw = kv ? await kv.get(source.key, 'json') : null
  const stored = isStored(raw) ? raw : null
  const start = stored ? BigInt(stored.to) + 1n : source.fromBlock
  const base = stored?.logs ?? []

  let fresh: StoredLog[] = []
  let wide = false
  if (start <= latest) {
    const gap = latest - start + 1n
    wide = gap > source.tailWindow * MAX_TAIL_CALLS
    fresh = wide
      ? await inWindows(source.bulk, start, latest, source.bulkWindow)
      : await inWindows(source.tail, start, latest, source.tailWindow)
  }

  // Keyed by position, so a log read twice (a tail overlapping the stored range) counts once.
  const seen = new Set<string>()
  const logs = [...base, ...fresh]
    .filter((l) => {
      const k = `${l.b}:${l.i}`
      if (seen.has(k)) return false
      seen.add(k)
      return true
    })
    .sort(byPosition)

  if (kv && (opts.persist || wide)) {
    const before = stored ? BigInt(stored.to) : source.fromBlock - 1n
    const safe = latest - source.confirmations
    if (safe > before) {
      const index: StoredIndex = { v: 1, to: safe.toString(), logs: logs.filter((l) => BigInt(l.b) <= safe) }
      await kv.put(source.key, JSON.stringify(index))
    }
  }
  return logs
}
