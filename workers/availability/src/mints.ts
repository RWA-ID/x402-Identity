import { parseAbiItem, type Address, type PublicClient } from "viem";

import { readLogs, type KvLike, type LogSource, type StoredLog } from "./logIndex.js";

/**
 * The site's mint counter (total + latest SubnameMinted), served from a KV log index.
 *
 * The site used to ask Alchemy for every SubnameMinted from block 0 in one browser request.
 * Alchemy caps eth_getLogs at 10,000 blocks from 2027-02-01, so the history lives here: the
 * index holds every mint, a request reads at most a few 10,000-block windows past it, and the
 * cron keeps it level with the chain.
 */

/** First block with the registrar's code (binary search on eth_getCode, 2026-12-18). */
export const REGISTRAR_DEPLOY_BLOCK = 24_779_603n;
const WINDOW = 10_000n;

const subnameMinted = parseAbiItem(
  "event SubnameMinted(bytes32 indexed parentNode, string label, bytes32 subnameNode, address indexed minter, uint256 fee)",
);

export function mintsSource(client: PublicClient, registrar: Address): LogSource {
  const read = async (fromBlock: bigint, toBlock: bigint): Promise<StoredLog[]> =>
    (await client.getLogs({ address: registrar, event: subnameMinted, fromBlock, toBlock })).map((l) => ({
      b: String(l.blockNumber ?? 0n),
      i: l.logIndex ?? 0,
      tx: l.transactionHash ?? "",
      a: { parentNode: l.args.parentNode ?? "", label: l.args.label ?? "", minter: l.args.minter ?? "" },
    }));
  return {
    key: `logs:subname-minted:${registrar.toLowerCase()}:v1`,
    fromBlock: REGISTRAR_DEPLOY_BLOCK,
    confirmations: 64n,
    latest: () => client.getBlockNumber(),
    tail: read,
    tailWindow: WINDOW,
    bulk: read,
    bulkWindow: WINDOW,
  };
}

export type MintStats = {
  total: number;
  last: { parentNode: string; label: string; minter: string; blockNumber: string; timestamp: number | null } | null;
};

export async function mintStats(client: PublicClient, registrar: Address, kv: KvLike | undefined): Promise<MintStats> {
  const logs = await readLogs(mintsSource(client, registrar), kv);
  const newest = logs[logs.length - 1];
  if (!newest) return { total: 0, last: null };
  const block = await client.getBlock({ blockNumber: BigInt(newest.b) }).catch(() => null);
  return {
    total: logs.length,
    last: {
      parentNode: newest.a.parentNode!,
      label: newest.a.label!,
      minter: newest.a.minter!,
      blockNumber: newest.b,
      timestamp: block ? Number(block.timestamp) * 1000 : null,
    },
  };
}
